from __future__ import annotations

import logging
import random
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger("sqc.camera")

ALLOWED_CAMERA_SETTINGS = ("iso", "aperture", "shutterspeed", "imageformat")

SIM_CHOICES = {
    "iso": ["Auto", "100", "200", "400", "800", "1600", "3200", "6400"],
    "aperture": ["2.8", "4", "5.6", "8", "11", "16", "22"],
    "shutterspeed": ["1/1000", "1/250", "1/60", "1/10", "0.5", "1", "2", "5", "10", "15", "30"],
    "imageformat": ["RAW", "RAW + Small Fine JPEG", "Large Fine JPEG"],
}


class CameraController:
    """Controlador thread-safe para Canon EOS via gphoto2 (hibrido M/B + lectura autopoweroff)."""

    def __init__(self, photo_folder: Path, *, simulation: bool = False) -> None:
        self.photo_folder = Path(photo_folder)
        self.simulation = simulation
        self._lock = threading.Lock()
        self._font = None

        self._state: dict[str, Any] = {
            "connected": simulation,
            "model": "Canon EOS 6D Mark II (SIM)" if simulation else "No detectada",
            "dial_mode": "BULB",
            "dial_raw": "Bulb" if simulation else "-",
            "battery": "88% (SIM)" if simulation else "-",
            "iso": {"current": "1600", "choices": list(SIM_CHOICES["iso"]), "readonly": False},
            "aperture": {"current": "4", "choices": list(SIM_CHOICES["aperture"]), "readonly": False},
            "shutterspeed": {"current": "2", "choices": list(SIM_CHOICES["shutterspeed"]), "readonly": False},
            "imageformat": {"current": "RAW", "choices": list(SIM_CHOICES["imageformat"]), "readonly": False},
            "autopoweroff_s": 480 if simulation else None,
            "autopoweroff_label": "8 min (480 s)" if simulation else "Sin leer",
            "autopoweroff_disabled": False if simulation else None,
            "autopoweroff_note": (
                "SIM: Desconexión automática activa (8 min). Prueba el botón para intentar desactivarla."
                if simulation
                else ""
            ),
            "last_sync_utc": None,
        }

    def _safe_run(self, cmd: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

    def _get_font(self):
        if self._font is None:
            try:
                self._font = ImageFont.load_default()
            except Exception:
                self._font = None
        return self._font

    def _parse_gphoto_config(self, stdout: str) -> dict[str, Any]:
        current = ""
        readonly = False
        choices: list[str] = []
        for raw_line in stdout.splitlines():
            line = raw_line.strip()
            if line.startswith("Current:"):
                current = line.split(":", 1)[1].strip()
            elif line.startswith("Readonly:"):
                readonly = line.split(":", 1)[1].strip() == "1"
            else:
                m = re.match(r"^Choice:\s+\d+\s+(.+)$", line)
                if m:
                    choices.append(m.group(1).strip())
        return {"current": current, "choices": choices, "readonly": readonly}

    def _get_config(self, key: str, timeout: int = 10) -> Optional[dict[str, Any]]:
        try:
            proc = self._safe_run(["gphoto2", "--get-config", key], timeout=timeout)
            if proc.returncode != 0:
                return None
            return self._parse_gphoto_config(proc.stdout or "")
        except Exception as exc:
            logger.debug("Error leyendo config %s: %s", key, exc)
            return None

    def _parse_seconds(self, raw_val: str) -> Optional[int]:
        txt = str(raw_val or "").strip().lower()
        if not txt:
            return None
        if txt in ("0", "off", "disable", "disabled", "none"):
            return 0
        m = re.search(r"(\d+)", txt)
        if m:
            try:
                return int(m.group(1))
            except Exception:
                return None
        return None

    def _format_poweroff_label(self, secs: Optional[int]) -> str:
        if secs is None:
            return "No reportado"
        if secs == 0:
            return "Desactivado"
        if secs >= 60 and secs % 60 == 0:
            return f"{secs // 60} min ({secs} s)"
        if secs >= 60:
            return f"{round(secs / 60, 1)} min ({secs} s)"
        return f"{secs} s"

    def _classify_dial(self, dial_raw: str, shutter_raw: str) -> str:
        d = (dial_raw or "").strip().lower()
        s = (shutter_raw or "").strip().lower()
        if "bulb" in d or s == "bulb":
            return "BULB"
        if "manual" in d or d == "m":
            return "MANUAL"
        if d and d != "-":
            return "OTHER"
        return "UNKNOWN"

    def _estimate_manual_timeout(self, shutter_val: str) -> int:
        s = (shutter_val or "").strip().lower()
        try:
            if "/" in s:
                return 35
            secs = float(s)
            return max(35, int(secs) + 30)
        except Exception:
            return 45

    def get_cached_state(self) -> dict[str, Any]:
        return {
            "connected": self._state["connected"],
            "model": self._state["model"],
            "dial_mode": self._state["dial_mode"],
            "dial_raw": self._state["dial_raw"],
            "battery": self._state["battery"],
            "iso": dict(self._state["iso"]),
            "aperture": dict(self._state["aperture"]),
            "shutterspeed": dict(self._state["shutterspeed"]),
            "imageformat": dict(self._state["imageformat"]),
            "autopoweroff_s": self._state["autopoweroff_s"],
            "autopoweroff_label": self._state["autopoweroff_label"],
            "autopoweroff_disabled": self._state["autopoweroff_disabled"],
            "autopoweroff_note": self._state["autopoweroff_note"],
            "last_sync_utc": self._state["last_sync_utc"],
        }

    # ----------------------------------------------------------
    # Deteccion y autopoweroff
    # ----------------------------------------------------------
    def detect(self) -> tuple[bool, str]:
        if self.simulation:
            self._state["connected"] = True
            return True, "Camara simulada OK (Modo PC)"
        with self._lock:
            return self._detect_unlocked()

    def _detect_unlocked(self) -> tuple[bool, str]:
        try:
            proc = self._safe_run(["gphoto2", "--auto-detect"], timeout=15)
            text = (proc.stdout or "") + "\n" + (proc.stderr or "")
            for ln in text.splitlines():
                low = ln.lower()
                if "usb:" in low or "ptp" in low or "canon" in low:
                    model = ln.split("usb:")[0].strip() if "usb:" in low else ln.strip()
                    self._state["connected"] = True
                    self._state["model"] = model or "Camara Canon"
                    return True, f"Camara OK: {self._state['model']}"
            self._state["connected"] = False
            self._state["model"] = "No detectada"
            self._state["dial_mode"] = "UNKNOWN"
            return False, "Camara no detectada"
        except Exception as exc:
            self._state["connected"] = False
            self._state["model"] = "No detectada"
            return False, f"Camara no detectada: {exc}"

    def _check_and_disable_autopoweroff_unlocked(self, *, attempt_disable: bool = True) -> None:
        cfg = self._get_config("autopoweroff", timeout=8)
        if cfg is None:
            self._state["autopoweroff_s"] = None
            self._state["autopoweroff_label"] = "No reportado"
            self._state["autopoweroff_disabled"] = None
            self._state["autopoweroff_note"] = (
                "La cámara no reportó autopoweroff por USB; verifica manualmente en el menú amarillo."
            )
            return

        secs = self._parse_seconds(cfg.get("current", ""))
        if secs == 0:
            self._state["autopoweroff_s"] = 0
            self._state["autopoweroff_label"] = "Desactivado"
            self._state["autopoweroff_disabled"] = True
            self._state["autopoweroff_note"] = ""
            return

        if attempt_disable and not cfg.get("readonly", False):
            try:
                self._safe_run(["gphoto2", "--set-config", "autopoweroff=0"], timeout=10)
                recheck = self._get_config("autopoweroff", timeout=8)
                recheck_secs = self._parse_seconds(recheck.get("current", "")) if recheck else None
                if recheck_secs == 0:
                    self._state["autopoweroff_s"] = 0
                    self._state["autopoweroff_label"] = "Desactivado (software)"
                    self._state["autopoweroff_disabled"] = True
                    self._state["autopoweroff_note"] = ""
                    logger.info("autopoweroff desactivado por software en la camara.")
                    return
                if recheck_secs is not None:
                    secs = recheck_secs
            except Exception as exc:
                logger.debug("No se pudo ajustar autopoweroff=0: %s", exc)

        self._state["autopoweroff_s"] = secs
        self._state["autopoweroff_label"] = self._format_poweroff_label(secs)
        self._state["autopoweroff_disabled"] = False
        self._state["autopoweroff_note"] = (
            f"Desconexión automática activa ({self._state['autopoweroff_label']}). "
            "Si no permite apagarla por USB, desactívala en Menú amarillo → Desconexión auto."
        )

    def set_autopoweroff(self, seconds: int) -> tuple[bool, str, dict[str, Any]]:
        """Configura autopoweroff en segundos (0 = desactivar) y verifica el valor real."""
        target_s = max(0, int(seconds))
        if self.simulation:
            self._state["autopoweroff_s"] = target_s
            self._state["autopoweroff_label"] = self._format_poweroff_label(target_s) + " (SIM)"
            self._state["autopoweroff_disabled"] = target_s == 0
            self._state["autopoweroff_note"] = (
                ""
                if target_s == 0
                else f"SIM: Desconexión automática configurada en {self._format_poweroff_label(target_s)}."
            )
            msg = (
                "SIM: Apagado automático desactivado."
                if target_s == 0
                else f"SIM: Apagado automático ajustado a {self._format_poweroff_label(target_s)}."
            )
            return True, msg, self.get_cached_state()

        if not self._lock.acquire(blocking=False):
            return False, "Cámara ocupada en una captura.", self.get_cached_state()
        try:
            proc = self._safe_run(["gphoto2", "--set-config", f"autopoweroff={target_s}"], timeout=10)
            self._check_and_disable_autopoweroff_unlocked(attempt_disable=False)
            actual_s = self._state["autopoweroff_s"]
            if proc.returncode == 0 and actual_s == target_s:
                msg = (
                    "Desconexión automática desactivada por software."
                    if target_s == 0
                    else f"Desconexión automática ajustada a {self._state['autopoweroff_label']}."
                )
                return True, msg, self.get_cached_state()
            detail = (proc.stderr or proc.stdout or "").strip()
            msg = (
                f"La cámara mantuvo desconexión automática en {self._state['autopoweroff_label']}. "
                "Ajústala manualmente en Menú amarillo → Desconexión auto."
            )
            if detail:
                logger.warning("set_autopoweroff(%s) detalle: %s", target_s, detail)
            return False, msg, self.get_cached_state()
        finally:
            self._lock.release()

    def disable_autopoweroff(self) -> tuple[bool, str, dict[str, Any]]:
        return self.set_autopoweroff(0)

    def refresh_state(self, *, auto_disable_poweroff: bool = True) -> tuple[bool, str, dict[str, Any]]:
        """Lee dial fisico, ISO, apertura, velocidad, formato, bateria y autopoweroff."""
        if self.simulation:
            self._state["last_sync_utc"] = time.strftime("%H:%M:%S UTC", time.gmtime())
            return True, f"Camara SIM sincronizada ({self._state['dial_mode']})", self.get_cached_state()

        if not self._lock.acquire(blocking=False):
            return False, "Camara ocupada en una captura", self.get_cached_state()

        try:
            ok, det_msg = self._detect_unlocked()
            if not ok:
                return False, det_msg, self.get_cached_state()

            dial_cfg = self._get_config("autoexposuremodedial")
            shutter_cfg = self._get_config("shutterspeed")
            iso_cfg = self._get_config("iso")
            aperture_cfg = self._get_config("aperture")
            fmt_cfg = self._get_config("imageformat")
            bat_cfg = self._get_config("batterylevel")

            dial_raw = dial_cfg["current"] if dial_cfg else ""
            shutter_raw = shutter_cfg["current"] if shutter_cfg else ""

            self._state["dial_raw"] = dial_raw or "-"
            self._state["dial_mode"] = self._classify_dial(dial_raw, shutter_raw)
            self._state["battery"] = bat_cfg["current"] if bat_cfg and bat_cfg["current"] else "-"

            if iso_cfg:
                self._state["iso"] = iso_cfg
            if aperture_cfg:
                self._state["aperture"] = aperture_cfg
            else:
                self._state["aperture"] = {"current": "Manual", "choices": [], "readonly": True}
            if shutter_cfg:
                self._state["shutterspeed"] = shutter_cfg
            if fmt_cfg:
                self._state["imageformat"] = fmt_cfg

            self._check_and_disable_autopoweroff_unlocked(attempt_disable=auto_disable_poweroff)

            self._state["last_sync_utc"] = time.strftime("%H:%M:%S UTC", time.gmtime())
            msg = (
                f"Camara sincronizada | Dial: {self._state['dial_mode']} ({self._state['dial_raw']}) "
                f"| ISO: {self._state['iso']['current']} | Bat: {self._state['battery']} "
                f"| AutoPowerOff: {self._state['autopoweroff_label']}"
            )
            logger.info(msg)
            return True, msg, self.get_cached_state()
        except Exception as exc:
            msg = f"Error leyendo parametros de camara: {exc}"
            logger.error(msg)
            return False, msg, self.get_cached_state()
        finally:
            self._lock.release()

    def toggle_sim_dial(self) -> dict[str, Any]:
        if not self.simulation:
            return self.get_cached_state()
        if self._state["dial_mode"] == "BULB":
            self._state["dial_mode"] = "MANUAL"
            self._state["dial_raw"] = "Manual"
        else:
            self._state["dial_mode"] = "BULB"
            self._state["dial_raw"] = "Bulb"
        self._state["last_sync_utc"] = time.strftime("%H:%M:%S UTC", time.gmtime())
        return self.get_cached_state()

    def set_settings(self, updates: dict[str, str]) -> tuple[bool, str, dict[str, Any]]:
        filtered = {
            k: str(v).strip()
            for k, v in updates.items()
            if k in ALLOWED_CAMERA_SETTINGS and v is not None and str(v).strip() != ""
        }
        if not filtered:
            return False, "Sin parametros validos para modificar", self.get_cached_state()

        if self.simulation:
            applied = []
            for k, v in filtered.items():
                self._state[k]["current"] = v
                applied.append(f"{k}={v}")
            msg = "Camara SIM actualizada: " + ", ".join(applied)
            return True, msg, self.get_cached_state()

        if not self._lock.acquire(blocking=False):
            return False, "No se puede ajustar: captura en curso", self.get_cached_state()

        try:
            applied = []
            errors = []
            for key, val in filtered.items():
                proc = self._safe_run(["gphoto2", "--set-config", f"{key}={val}"], timeout=12)
                if proc.returncode == 0:
                    applied.append(f"{key}={val}")
                    refreshed = self._get_config(key)
                    if refreshed:
                        self._state[key] = refreshed
                else:
                    detail = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
                    errors.append(f"{key}: {detail}")

            if errors and not applied:
                msg = "Error ajustando camara: " + " | ".join(errors)
                logger.warning(msg)
                return False, msg, self.get_cached_state()

            msg = "Camara ajustada: " + ", ".join(applied)
            if errors:
                msg += " (avisos: " + " | ".join(errors) + ")"
            logger.info(msg)
            return True, msg, self.get_cached_state()
        except Exception as exc:
            msg = f"Excepcion ajustando camara: {exc}"
            logger.error(msg)
            return False, msg, self.get_cached_state()
        finally:
            self._lock.release()

    # ----------------------------------------------------------
    # Extraccion de preview JPG y captura simulada / real
    # ----------------------------------------------------------
    def extract_cr2_preview(self, cr2_path: Path) -> Optional[Path]:
        jpg_path = cr2_path.with_suffix(".jpg")
        try:
            if shutil.which("exiftool"):
                proc = subprocess.run(
                    ["exiftool", "-b", "-PreviewImage", str(cr2_path)],
                    capture_output=True,
                    timeout=15,
                )
                if proc.returncode == 0 and proc.stdout:
                    jpg_path.write_bytes(proc.stdout)
                    return jpg_path

            if shutil.which("dcraw"):
                proc = self._safe_run(["dcraw", "-e", str(cr2_path)], timeout=15)
                thumb = cr2_path.with_suffix(".thumb.jpg")
                if proc.returncode == 0 and thumb.exists():
                    thumb.replace(jpg_path)
                    return jpg_path
        except Exception as exc:
            logger.warning("No se pudo extraer preview JPG de %s: %s", cr2_path.name, exc)
        return None

    def _generate_simulated_photo(
        self, stamp_utc: str, mode: str, exp_label: str, solar_info: dict[str, Any]
    ) -> Path:
        self.photo_folder.mkdir(parents=True, exist_ok=True)
        jpg_path = self.photo_folder / f"{stamp_utc}_SIM.jpg"

        w, h = 640, 480
        cx, cy, radius = w // 2, h // 2, 200
        img = Image.new("RGB", (w, h), (5, 7, 12))
        draw = ImageDraw.Draw(img)

        elev = float(solar_info["sun_elevation_deg"])
        sky = (25, 45, 90) if elev > -6 else ((12, 18, 38) if elev > -18 else (6, 10, 22))
        draw.ellipse(
            (cx - radius, cy - radius, cx + radius, cy + radius),
            fill=sky,
            outline=(90, 120, 160),
            width=2,
        )

        rng = random.Random(stamp_utc)
        for _ in range(220):
            rx = rng.randint(cx - radius + 8, cx + radius - 8)
            ry = rng.randint(cy - radius + 8, cy + radius - 8)
            if (rx - cx) ** 2 + (ry - cy) ** 2 <= (radius - 6) ** 2:
                b = rng.randint(140, 255)
                size = 1 if rng.random() > 0.12 else 2
                draw.ellipse((rx, ry, rx + size, ry + size), fill=(b, b, min(255, b + 15)))

        font = self._get_font()
        iso_v = self._state["iso"]["current"]
        ap_v = self._state["aperture"]["current"]
        fmt_v = self._state["imageformat"]["current"]
        draw.text((12, 10), f"SQC SIM ({mode}) | {solar_info['site_name']}", fill=(140, 255, 160), font=font)
        draw.text((12, 26), f"UTC: {stamp_utc} | Exp: {exp_label} | ISO {iso_v} | f/{ap_v}", fill=(220, 230, 240), font=font)
        draw.text(
            (12, h - 22),
            f"Sol: {solar_info['sun_elevation_deg']} deg ({solar_info['phase']}) | {fmt_v}",
            fill=(255, 220, 130),
            font=font,
        )
        img.save(jpg_path, "JPEG", quality=88)
        return jpg_path

    def capture(
        self,
        *,
        stamp_utc: str,
        bulb_exposure_s: int,
        solar_info: dict[str, Any],
        source: str = "manual",
    ) -> tuple[bool, str, Optional[str]]:
        if not self._lock.acquire(blocking=False):
            return False, "Foto no ejecutada: captura en curso", None

        try:
            self.photo_folder.mkdir(parents=True, exist_ok=True)

            if self.simulation:
                mode = self._state["dial_mode"]
                exp_label = f"{bulb_exposure_s}s" if mode == "BULB" else f"{self._state['shutterspeed']['current']}s"
                time.sleep(0.5)
                jpg_path = self._generate_simulated_photo(stamp_utc, mode, exp_label, solar_info)
                msg = (
                    f"Foto SIM OK ({source} | {mode}): {jpg_path.name} "
                    f"| exp={exp_label} | ISO={self._state['iso']['current']}"
                )
                logger.info(msg)
                return True, msg, jpg_path.name

            dial_cfg = self._get_config("autoexposuremodedial", timeout=8)
            shutter_cfg = self._get_config("shutterspeed", timeout=8)
            if dial_cfg or shutter_cfg:
                dial_raw = dial_cfg["current"] if dial_cfg else self._state["dial_raw"]
                shutter_raw = shutter_cfg["current"] if shutter_cfg else self._state["shutterspeed"]["current"]
                self._state["dial_raw"] = dial_raw or "-"
                self._state["dial_mode"] = self._classify_dial(dial_raw, shutter_raw)
                if shutter_cfg:
                    self._state["shutterspeed"] = shutter_cfg

            mode = self._state["dial_mode"]
            target_base = self.photo_folder / stamp_utc
            exp = max(1, int(bulb_exposure_s))

            if mode == "BULB":
                cmd = [
                    "gphoto2",
                    "--set-config",
                    "eosremoterelease=Immediate",
                    f"--wait-event={exp}s",
                    "--set-config",
                    "eosremoterelease=Release Full",
                    "--wait-event-and-download=15s",
                    f"--filename={target_base}.%C",
                    "--force-overwrite",
                ]
                timeout_s = exp + 45
                exp_label = f"{exp}s BULB"
            else:
                cmd = [
                    "gphoto2",
                    "--capture-image-and-download",
                    f"--filename={target_base}.%C",
                    "--force-overwrite",
                ]
                shutter_cur = self._state["shutterspeed"].get("current", "")
                timeout_s = self._estimate_manual_timeout(shutter_cur)
                exp_label = f"{shutter_cur}s ({mode})"

            logger.info("Ejecutando captura %s (%s): %s", mode, source, " ".join(cmd))
            proc = self._safe_run(cmd, timeout=timeout_s)

            created = sorted(
                p for p in self.photo_folder.glob(f"{stamp_utc}.*") if p.is_file() and p.stat().st_size > 0
            )
            if proc.returncode == 0 and created:
                self._state["connected"] = True
                jpg_files = [p for p in created if p.suffix.lower() in (".jpg", ".jpeg")]
                raw_files = [p for p in created if p.suffix.lower() in (".cr2", ".cr3", ".raw")]

                preview_path = jpg_files[0] if jpg_files else None
                if preview_path is None and raw_files:
                    preview_path = self.extract_cr2_preview(raw_files[0])

                names = ", ".join(p.name for p in created)
                preview_note = f" | preview={preview_path.name}" if preview_path else " | sin preview JPG"
                msg = f"Foto OK ({source} | {exp_label}): {names}{preview_note}"
                logger.info(msg)
                return True, msg, (preview_path.name if preview_path else created[0].name)

            detail = (proc.stderr or proc.stdout or "sin detalle").strip()
            msg = f"Error captura ({mode}): {detail}"
            logger.error(msg)
            return False, msg, None

        except Exception as exc:
            msg = f"Excepcion capturando foto: {exc}"
            logger.error(msg)
            return False, msg, None
        finally:
            self._lock.release()