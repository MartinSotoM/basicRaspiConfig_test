from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from typing import Any, Callable, Optional

logger = logging.getLogger("sqc.wifi")

HOTSPOT_CON_NAME = "SQC-Hotspot"
HOTSPOT_SSID = "SQC-LabSens"
HOTSPOT_IP = "192.168.50.1"
NMCLI_BIN = "/usr/bin/nmcli"


def _split_nmcli_terse(line: str) -> list[str]:
    """Divide una linea de 'nmcli -t' respetando ':' y '\\' escapados."""
    parts: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in line:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


class WifiManager:
    """Gestor Wi-Fi / Hotspot basado en NetworkManager (nmcli) con seguro anti-bloqueo."""

    def __init__(
        self,
        *,
        simulation: bool = False,
        iface: str = "wlan0",
        hotspot_con_name: str = HOTSPOT_CON_NAME,
        hotspot_ssid: str = HOTSPOT_SSID,
        hotspot_ip: str = HOTSPOT_IP,
        on_event: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.simulation = simulation
        self.iface = iface
        self.hotspot_con_name = hotspot_con_name
        self.hotspot_ssid = hotspot_ssid
        self.hotspot_ip = hotspot_ip
        self._on_event = on_event

        self._lock = threading.Lock()
        self._connecting = False
        self._target_label = ""
        self._last_message = ""
        self._last_error = ""

        # Estado de simulacion para probar toda la UX desde Windows
        self._sim_mode = "AP"  # AP o WIFI
        self._sim_active_ssid = hotspot_ssid
        self._sim_active_con = hotspot_con_name
        self._sim_active_ip = hotspot_ip
        self._sim_saved: dict[str, dict[str, str]] = {
            "WiFi-LabSens-PUCV": {"name": "WiFi-LabSens-PUCV", "ssid": "WiFi-LabSens-PUCV", "psk": "labsens123"},
            "Casa-Valparaiso": {"name": "Casa-Valparaiso", "ssid": "Casa-Valparaiso", "psk": "casa1234"},
            "Faena-Piloto-Norte": {"name": "Faena-Piloto-Norte", "ssid": "Faena-Piloto-Norte", "psk": "faena1234"},
        }
        self._sim_nearby: list[dict[str, Any]] = [
            {"ssid": "WiFi-LabSens-PUCV", "signal": 78, "security": "WPA2"},
            {"ssid": "iPhone-Martin", "signal": 90, "security": "WPA2"},
            {"ssid": "Observatorio-Norte", "signal": 46, "security": "WPA2"},
            {"ssid": "Red-Abierta-Test", "signal": 34, "security": ""},
        ]

    def _emit(self, msg: str, level: str = "info") -> None:
        if level == "error":
            logger.error(msg)
        elif level == "warning":
            logger.warning(msg)
        else:
            logger.info(msg)
        if self._on_event:
            try:
                self._on_event(msg, level)
            except Exception:
                pass

    def _run(self, cmd: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

    def _nmcli_ro(self, args: list[str], timeout: int = 12) -> subprocess.CompletedProcess:
        return self._run([NMCLI_BIN, *args], timeout=timeout)

    def _nmcli_rw(self, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
        return self._run(["sudo", "-n", NMCLI_BIN, *args], timeout=timeout)

    def _get_iface_ipv4(self, iface: str) -> str:
        try:
            proc = self._run(["ip", "-4", "-o", "addr", "show", "dev", iface], timeout=4)
            m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", proc.stdout or "")
            return m.group(1) if m else ""
        except Exception:
            return ""

    # ----------------------------------------------------------
    # Consulta de estado, redes cercanas y guardadas fuera de rango
    # ----------------------------------------------------------
    def get_overview(self, *, rescan: bool = False) -> dict[str, Any]:
        if self.simulation:
            return self._get_overview_sim()

        scan_note = ""
        if rescan and not self._connecting:
            try:
                self._nmcli_rw(["dev", "wifi", "rescan", "ifname", self.iface], timeout=12)
                time.sleep(0.8)
            except Exception as exc:
                scan_note = f"No se pudo forzar nuevo escaneo ({exc}). Mostrando cache."

        eth_ip = self._get_iface_ipv4("eth0")
        wlan_ip = self._get_iface_ipv4(self.iface)

        # Conexiones guardadas
        saved_profiles: list[dict[str, str]] = []
        active_wifi_con = ""
        try:
            proc = self._nmcli_ro(["-t", "-f", "NAME,TYPE,DEVICE", "connection", "show"], timeout=8)
            for raw in (proc.stdout or "").splitlines():
                if not raw.strip():
                    continue
                cols = _split_nmcli_terse(raw)
                if len(cols) < 3:
                    continue
                name, ctype, dev = cols[0], cols[1], cols[2]
                if ctype not in ("802-11-wireless", "wifi"):
                    continue
                if dev == self.iface:
                    active_wifi_con = name
                if name == self.hotspot_con_name:
                    continue

                # Consultar SSID real y descartar otros perfiles en modo AP
                ssid_val = name
                mode_val = "infrastructure"
                try:
                    p_info = self._nmcli_ro(
                        ["-g", "802-11-wireless.ssid,802-11-wireless.mode", "connection", "show", name],
                        timeout=5,
                    )
                    lines = [ln.strip() for ln in (p_info.stdout or "").splitlines()]
                    if len(lines) >= 1 and lines[0]:
                        ssid_val = lines[0]
                    if len(lines) >= 2 and lines[1]:
                        mode_val = lines[1]
                except Exception:
                    pass
                if mode_val.lower() == "ap":
                    continue
                saved_profiles.append({"name": name, "ssid": ssid_val})
        except Exception as exc:
            self._last_error = f"Error listando conexiones guardadas: {exc}"

        saved_by_ssid = {p["ssid"]: p["name"] for p in saved_profiles}

        # Redes cercanas
        nearby_map: dict[str, dict[str, Any]] = {}
        active_wifi_ssid = ""
        try:
            args = ["-t", "-f", "SSID,SIGNAL,SECURITY,ACTIVE", "dev", "wifi", "list", "ifname", self.iface]
            proc = self._nmcli_ro(args, timeout=12)
            for raw in (proc.stdout or "").splitlines():
                if not raw.strip():
                    continue
                cols = _split_nmcli_terse(raw)
                if len(cols) < 4:
                    continue
                ssid_val, sig_str, sec_val, act_str = cols[0].strip(), cols[1].strip(), cols[2].strip(), cols[3].strip()
                if not ssid_val:
                    continue
                if ssid_val == self.hotspot_ssid and active_wifi_con == self.hotspot_con_name:
                    continue
                try:
                    signal = int(sig_str)
                except Exception:
                    signal = 0
                is_active = act_str.lower() in ("yes", "si", "sí", "*")
                if is_active:
                    active_wifi_ssid = ssid_val

                prev = nearby_map.get(ssid_val)
                if prev is None or signal > prev["signal"] or is_active:
                    con_name = saved_by_ssid.get(ssid_val, "")
                    nearby_map[ssid_val] = {
                        "ssid": ssid_val,
                        "signal": signal,
                        "security": "" if sec_val in ("--", "") else sec_val,
                        "active": is_active,
                        "saved": bool(con_name),
                        "con_name": con_name,
                    }
        except Exception as exc:
            scan_note = f"Error escaneando redes: {exc}"

        if active_wifi_con == self.hotspot_con_name:
            mode = "AP"
            active_ssid = self.hotspot_ssid
            if not nearby_map and not scan_note:
                scan_note = (
                    "En modo Hotspot algunas antenas Wi-Fi limitan el escaneo cercano. "
                    "Pulsa 'Buscar redes' o usa las redes guardadas de abajo."
                )
        elif active_wifi_con:
            mode = "WIFI"
            active_ssid = active_wifi_ssid or active_wifi_con
        elif eth_ip:
            mode = "ETH"
            active_ssid = "Ethernet"
        else:
            mode = "OFF"
            active_ssid = ""

        nearby = sorted(
            nearby_map.values(),
            key=lambda x: (not x["active"], not x["saved"], -x["signal"], x["ssid"].lower()),
        )

        # Redes guardadas que NO estan en alcance ni conectadas
        nearby_ssids = set(nearby_map.keys())
        saved_out_of_range = [
            {"name": p["name"], "ssid": p["ssid"], "in_range": False}
            for p in saved_profiles
            if p["ssid"] not in nearby_ssids and p["name"] != active_wifi_con
        ]
        saved_out_of_range.sort(key=lambda x: x["ssid"].lower())

        return {
            "mode": mode,
            "hotspot_active": active_wifi_con == self.hotspot_con_name,
            "hotspot_con_name": self.hotspot_con_name,
            "hotspot_ssid": self.hotspot_ssid,
            "hotspot_ip": self.hotspot_ip,
            "active_ssid": active_ssid,
            "active_con_name": active_wifi_con,
            "wlan_ip": wlan_ip,
            "eth_ip": eth_ip,
            "nearby": nearby,
            "saved_out_of_range": saved_out_of_range,
            "connecting": self._connecting,
            "target_label": self._target_label,
            "last_message": self._last_message,
            "last_error": self._last_error,
            "scan_note": scan_note,
            "simulation": False,
        }

    def _get_overview_sim(self) -> dict[str, Any]:
        nearby: list[dict[str, Any]] = []
        nearby_ssids = set()
        for item in self._sim_nearby:
            s = item["ssid"]
            nearby_ssids.add(s)
            is_saved = s in self._sim_saved
            nearby.append(
                {
                    "ssid": s,
                    "signal": item["signal"],
                    "security": item["security"],
                    "active": (self._sim_mode == "WIFI" and self._sim_active_ssid == s),
                    "saved": is_saved,
                    "con_name": s if is_saved else "",
                }
            )
        nearby.sort(key=lambda x: (not x["active"], not x["saved"], -x["signal"], x["ssid"].lower()))

        saved_out = [
            {"name": v["name"], "ssid": v["ssid"], "in_range": False}
            for v in self._sim_saved.values()
            if v["ssid"] not in nearby_ssids and v["ssid"] != self._sim_active_ssid
        ]
        saved_out.sort(key=lambda x: x["ssid"].lower())

        return {
            "mode": self._sim_mode,
            "hotspot_active": self._sim_mode == "AP",
            "hotspot_con_name": self.hotspot_con_name,
            "hotspot_ssid": self.hotspot_ssid,
            "hotspot_ip": self.hotspot_ip,
            "active_ssid": self._sim_active_ssid,
            "active_con_name": self._sim_active_con,
            "wlan_ip": self._sim_active_ip,
            "eth_ip": "",
            "nearby": nearby,
            "saved_out_of_range": saved_out,
            "connecting": self._connecting,
            "target_label": self._target_label,
            "last_message": self._last_message,
            "last_error": self._last_error,
            "scan_note": "Modo simulacion PC (prueba redes guardadas, nuevas y clave 'error' para ver el fail-safe).",
            "simulation": True,
        }

    # ----------------------------------------------------------
    # Acciones: Hotspot, conectar a red (con fail-safe), olvidar red
    # ----------------------------------------------------------
    def activate_hotspot(self, *, async_switch: bool = True) -> tuple[bool, str]:
        if self.simulation:
            self._sim_mode = "AP"
            self._sim_active_ssid = self.hotspot_ssid
            self._sim_active_con = self.hotspot_con_name
            self._sim_active_ip = self.hotspot_ip
            self._last_error = ""
            self._last_message = f"SIM: Hotspot '{self.hotspot_ssid}' activo en {self.hotspot_ip}."
            self._emit(self._last_message)
            return True, self._last_message

        if self._connecting:
            return False, "Ya hay un cambio de red en curso. Espera unos segundos."

        def _worker() -> None:
            with self._lock:
                self._connecting = True
                self._target_label = self.hotspot_ssid
                self._last_error = ""
            try:
                time.sleep(1.2)
                proc = self._nmcli_rw(["connection", "up", self.hotspot_con_name], timeout=25)
                if proc.returncode == 0:
                    self._last_message = (
                        f"Hotspot '{self.hotspot_ssid}' activo. Conectate e ingresa a https://{self.hotspot_ip}:5001"
                    )
                    self._emit(self._last_message)
                else:
                    detail = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
                    self._last_error = f"No se pudo levantar Hotspot: {detail}"
                    self._emit(self._last_error, "error")
            except Exception as exc:
                self._last_error = f"Excepcion levantando Hotspot: {exc}"
                self._emit(self._last_error, "error")
            finally:
                with self._lock:
                    self._connecting = False
                    self._target_label = ""

        if async_switch:
            msg = f"Activando Hotspot '{self.hotspot_ssid}' ({self.hotspot_ip}) en 1 s..."
            self._last_message = msg
            threading.Thread(target=_worker, daemon=True).start()
            return True, msg
        _worker()
        return (not self._last_error), (self._last_error or self._last_message)

    def _restore_hotspot_failsafe(self, reason: str) -> None:
        self._last_error = (
            f"{reason}. Se volvió a conectar automáticamente al Hotspot '{self.hotspot_ssid}' ({self.hotspot_ip})."
        )
        self._emit(self._last_error, "warning")
        try:
            self._nmcli_rw(["connection", "up", self.hotspot_con_name], timeout=25)
        except Exception as exc:
            self._emit(f"Error reactivando Hotspot tras fallo: {exc}", "error")

    def connect_wifi(
        self,
        *,
        ssid: str,
        password: str = "",
        con_name: str = "",
        async_switch: bool = True,
    ) -> tuple[bool, str]:
        target_ssid = str(ssid or "").strip()
        target_con = str(con_name or "").strip()
        pwd = str(password or "")

        if not target_ssid and not target_con:
            return False, "Debes indicar el nombre de la red Wi-Fi."

        if self.simulation:
            label = target_ssid or target_con
            net_info = next((n for n in self._sim_nearby if n["ssid"] == target_ssid), None)
            is_saved = label in self._sim_saved or target_con in self._sim_saved
            if is_saved and not pwd:
                saved = self._sim_saved.get(target_con or label)
                if saved and saved["ssid"] not in {n["ssid"] for n in self._sim_nearby}:
                    return False, f"SIM: '{saved['ssid']}' esta guardada pero fuera de alcance ahora."
                self._sim_mode = "WIFI"
                self._sim_active_ssid = saved["ssid"] if saved else label
                self._sim_active_con = saved["name"] if saved else label
                self._sim_active_ip = "192.168.43.120"
                self._last_error = ""
                self._last_message = f"SIM: Conectado a red guardada '{self._sim_active_ssid}' ({self._sim_active_ip})."
                self._emit(self._last_message)
                return True, self._last_message

            needs_pwd = bool(net_info and net_info["security"])
            if pwd == "error" or (needs_pwd and len(pwd) < 8):
                self._sim_mode = "AP"
                self._sim_active_ssid = self.hotspot_ssid
                self._sim_active_con = self.hotspot_con_name
                self._sim_active_ip = self.hotspot_ip
                self._last_error = (
                    f"No se pudo conectar a '{label}' (contraseña incorrecta). "
                    f"Se volvió a conectar automáticamente a '{self.hotspot_ssid}'."
                )
                self._emit(self._last_error, "warning")
                return False, self._last_error

            self._sim_saved[label] = {"name": label, "ssid": label, "psk": pwd}
            self._sim_mode = "WIFI"
            self._sim_active_ssid = label
            self._sim_active_con = label
            self._sim_active_ip = "192.168.43.155"
            self._last_error = ""
            self._last_message = f"SIM: Conectado y guardado '{label}' ({self._sim_active_ip})."
            self._emit(self._last_message)
            return True, self._last_message

        if self._connecting:
            return False, "Ya hay un cambio de red en curso. Espera unos segundos."

        label = target_ssid or target_con

        def _worker() -> None:
            with self._lock:
                self._connecting = True
                self._target_label = label
                self._last_error = ""
            try:
                # Dar margen para que Flask entregue la respuesta JSON antes de soltar el AP
                time.sleep(1.2)
                if target_con and not pwd:
                    proc = self._nmcli_rw(["connection", "up", target_con], timeout=25)
                else:
                    cmd = ["dev", "wifi", "connect", target_ssid, "ifname", self.iface]
                    if pwd:
                        cmd.extend(["password", pwd])
                    proc = self._nmcli_rw(cmd, timeout=30)

                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
                    self._restore_hotspot_failsafe(f"No se pudo conectar a '{label}' ({detail})")
                    return

                # Esperar IP valida distinta de la del Hotspot
                got_ip = ""
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    ip_now = self._get_iface_ipv4(self.iface)
                    if ip_now and ip_now != self.hotspot_ip:
                        got_ip = ip_now
                        break
                    time.sleep(1.0)

                if got_ip:
                    self._last_message = f"Conectado a '{label}' (IP: {got_ip})."
                    self._emit(self._last_message)
                else:
                    self._restore_hotspot_failsafe(f"'{label}' no entrego IP valida en 20 s")
            except Exception as exc:
                self._restore_hotspot_failsafe(f"Error conectando a '{label}': {exc}")
            finally:
                with self._lock:
                    self._connecting = False
                    self._target_label = ""

        if async_switch:
            msg = (
                f"Conectando a '{label}'... Si no logra conectarse en ~25 s, "
                f"se volverá a conectar automáticamente a '{self.hotspot_ssid}'."
            )
            self._last_message = msg
            threading.Thread(target=_worker, daemon=True).start()
            return True, msg

        _worker()
        return (not self._last_error), (self._last_error or self._last_message)

    def forget_network(self, con_name: str) -> tuple[bool, str]:
        name = str(con_name or "").strip()
        if not name:
            return False, "Nombre de red vacío."
        if name == self.hotspot_con_name:
            return False, f"No se permite olvidar el Hotspot de respaldo '{self.hotspot_con_name}'."

        if self.simulation:
            if name in self._sim_saved:
                del self._sim_saved[name]
                if self._sim_active_con == name:
                    self._sim_mode = "AP"
                    self._sim_active_ssid = self.hotspot_ssid
                    self._sim_active_con = self.hotspot_con_name
                    self._sim_active_ip = self.hotspot_ip
                msg = f"SIM: Red guardada '{name}' eliminada."
                self._last_message = msg
                self._emit(msg)
                return True, msg
            return False, f"SIM: No se encontró la red '{name}'."

        try:
            proc = self._nmcli_rw(["connection", "delete", name], timeout=15)
            if proc.returncode == 0:
                msg = f"Red guardada '{name}' olvidada correctamente."
                self._last_message = msg
                self._emit(msg)
                return True, msg
            detail = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
            return False, f"No se pudo olvidar '{name}': {detail}"
        except Exception as exc:
            return False, f"Error olvidando '{name}': {exc}"