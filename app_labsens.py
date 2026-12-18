from __future__ import annotations

import json
import logging
import os
import platform
import re
import socket
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from flask import (
    Flask,
    after_this_request,
    jsonify,
    render_template,
    request,
    send_file,
    send_from_directory,
)
from PIL import Image, ImageDraw, ImageFont

from modules.camera_controller import CameraController
from modules.runtime_state import RuntimeStateStore
from modules.site_manager import DURATION_PRESETS, SiteManager
from modules.solar_schedule import SolarSchedule
from modules.storage_manager import StorageManager
from modules.tls_cert import ensure_tls_cert
from modules.wifi_manager import WifiManager

# ==========================================================
# Deteccion automatica de hardware (Raspberry Pi vs PC)
# ==========================================================
try:
    import RPi.GPIO as GPIO  # type: ignore[import-not-found]

    HAS_GPIO = True
except Exception:
    GPIO = None
    HAS_GPIO = False

try:
    from luma.core.interface.serial import i2c  # type: ignore[import-not-found]
    from luma.oled.device import ssd1306  # type: ignore[import-not-found]

    HAS_OLED_LIB = True
except Exception:
    i2c = None
    ssd1306 = None
    HAS_OLED_LIB = False

SIMULATION_MODE = (
    os.environ.get("SQC_SIMULATION") == "1"
    or platform.system() != "Linux"
    or not HAS_GPIO
)

# ==========================================================
# Rutas portables y bitacora persistente (logs/sqc.log)
# ==========================================================
BASE_DIR = Path(__file__).resolve().parent
CONFIG_DIR = BASE_DIR / "config"
WEBAPP_DIR = BASE_DIR / "webapp"
PHOTO_FOLDER = BASE_DIR / "fotos"
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "sqc.log"

LOG_DIR.mkdir(parents=True, exist_ok=True)
logger = logging.getLogger("sqc")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _file_handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=2 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    _formatter = logging.Formatter("%(asctime)s UTC | %(levelname)s | %(message)s", "%Y-%m-%d %H:%M:%S")
    _formatter.converter = time.gmtime
    _file_handler.setFormatter(_formatter)
    logger.addHandler(_file_handler)

app = Flask(
    __name__,
    template_folder=str(WEBAPP_DIR / "templates"),
    static_folder=str(WEBAPP_DIR / "static"),
)

DISPLAY_I2C_PORT = 1
DISPLAY_I2C_ADDRESS = 0x3C
DISPLAY_WIDTH = 128
DISPLAY_HEIGHT = 64
DISPLAY_ROTATE = 0

BUTTON_PIN = 26
LED_R_PIN = 23
LED_G_PIN = 24
LED_B_PIN = 12
LED_ON = GPIO.LOW if HAS_GPIO else 0
LED_OFF = GPIO.HIGH if HAS_GPIO else 1

DISPLAY_TIMEOUT_S = 120.0
LED_TIMEOUT_S = 120.0
LED_FLASH_PERIOD_S = 2.0
LED_FLASH_WIDTH_S = 0.08
BUTTON_DEBOUNCE_S = 0.03
BUTTON_LONGPRESS_AP_S = 3.0
BUTTON_LONGPRESS_REBOOT_S = 10.0
TRIPLE_PRESS_WINDOW_S = 1.2

SUDO_REBOOT_CMD = ["sudo", "-n", "/usr/sbin/reboot"]
SUDO_SHUTDOWN_CMD = ["sudo", "-n", "/usr/sbin/shutdown", "-h", "now"]

# ==========================================================
# Estado global y modulos principales
# ==========================================================
MSG_LOCK = threading.Lock()
AUTO_LOCK = threading.Lock()
MSG_QUEUE: deque[str] = deque(maxlen=250)


def push_msg(msg: str, level: str = "info") -> None:
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    line = f"{stamp} | {msg}"
    with MSG_LOCK:
        MSG_QUEUE.append(line)
    if level == "error":
        logger.error(msg)
    elif level == "warning":
        logger.warning(msg)
    else:
        logger.info(msg)


site_manager = SiteManager(CONFIG_DIR, PHOTO_FOLDER)
solar_schedule = SolarSchedule(CONFIG_DIR / "sqc_config.json")
camera_ctrl = CameraController(site_manager.get_active_photo_dir(), simulation=SIMULATION_MODE)
storage_mgr = StorageManager(
    PHOTO_FOLDER,
    CONFIG_DIR / "downloads_log.json",
    warn_gb=10.0,
    critical_gb=5.0,
    min_free_gb=1.0,
)
runtime_store = RuntimeStateStore(CONFIG_DIR / "runtime_state.json")
wifi_mgr = WifiManager(simulation=SIMULATION_MODE, on_event=push_msg)

_boot_state = runtime_store.load()
_restored_auto_on_boot = False

serial_if = None
oled = None
font_default = None
font_big = None

auto = False
interval_s = max(1, int(_boot_state.get("interval_min", 5))) * 60
next_auto_shot_mono: Optional[float] = None
exposure_s = max(1, int(_boot_state.get("exposure_s", 10)))
shoot_now_pref = bool(_boot_state.get("shoot_now", True))
photo_count = 0
night_only = (
    bool(_boot_state["night_only"])
    if _boot_state.get("updated_utc") is not None
    else bool(site_manager.get_active_campaign().get("default_night_only", False))
)

status_text = "Iniciando..."
status_until_monotonic = 0.0
system_error_latched = False

ssid = "-"
ip_addr = "-"
network_mode = "OFF"
current_led_color = "off"
oled_lines = ["", "", "", ""]
oled_is_on = True

startup_ready = False
shutdown_in_progress = False
display_available = False

last_user_activity = time.monotonic()
last_led_flash = 0.0


# ==========================================================
# Utilidades basicas, persistencia y logs
# ==========================================================
def trim(txt: object, max_len: int = 21) -> str:
    return str(txt)[:max_len]


def persist_runtime_state() -> None:
    try:
        runtime_store.save(
            auto=auto,
            interval_min=max(1, interval_s // 60),
            exposure_s=exposure_s,
            night_only=night_only,
            shoot_now=shoot_now_pref,
        )
    except Exception as exc:
        logger.warning("No se pudo guardar runtime_state.json: %s", exc)


def pop_all_msgs() -> list[str]:
    out = []
    with MSG_LOCK:
        while MSG_QUEUE:
            out.append(MSG_QUEUE.popleft())
    return out


def read_recent_logs(max_lines: int = 40) -> list[str]:
    if not LOG_FILE.exists():
        return []
    try:
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-max_lines:]
    except Exception:
        return []


def get_font():
    global font_default
    if font_default is None:
        try:
            font_default = ImageFont.load_default()
        except Exception:
            font_default = None
    return font_default


def get_big_font():
    global font_big
    if font_big is None:
        for path in (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ):
            if os.path.exists(path):
                try:
                    font_big = ImageFont.truetype(path, 22)
                    break
                except Exception:
                    pass
        if font_big is None:
            font_big = get_font()
    return font_big


def outputs_awake() -> bool:
    if shutdown_in_progress or not startup_ready:
        return True
    return (time.monotonic() - last_user_activity) < max(DISPLAY_TIMEOUT_S, LED_TIMEOUT_S)


def touch_user_activity() -> None:
    global last_user_activity
    last_user_activity = time.monotonic()
    update_display(force=True)


def current_mode_label() -> str:
    if auto:
        mins = max(1, interval_s // 60)
        return f"AUTO {mins}m"
    return "MANUAL"


def safe_run(cmd: list[str], timeout: Optional[int] = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def rotate_active_campaign_folder() -> dict:
    """Crea una nueva carpeta limpia con fecha actual para continuar capturando tras un borrado seguro."""
    global photo_count
    camp = site_manager.get_active_campaign()
    now = datetime.now(timezone.utc)
    site_id = camp.get("site_id") or "sitio_sqc"
    mode = camp.get("duration_mode") or "test"
    suffix = DURATION_PRESETS.get(mode, DURATION_PRESETS["test"])["suffix"]
    new_folder = f"{site_id}_{now.strftime('%Y%m%d_%H%M%S')}_{suffix}"

    (PHOTO_FOLDER / new_folder).mkdir(parents=True, exist_ok=True)
    camp["folder_name"] = new_folder
    camp["started_utc"] = now.isoformat()
    camp.pop("expired", None)
    site_manager.campaign_path.write_text(
        json.dumps(camp, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    camera_ctrl.photo_folder = PHOTO_FOLDER / new_folder
    photo_count = 0
    return site_manager.get_active_campaign()


# ==========================================================
# Display OLED (SSD1306)
# ==========================================================
def init_display() -> tuple[bool, str]:
    global serial_if, oled, display_available
    if SIMULATION_MODE or not HAS_OLED_LIB:
        display_available = True
        return True, "Display simulado OK"
    try:
        serial_if = i2c(port=DISPLAY_I2C_PORT, address=DISPLAY_I2C_ADDRESS)
        oled = ssd1306(
            serial_if,
            width=DISPLAY_WIDTH,
            height=DISPLAY_HEIGHT,
            rotate=DISPLAY_ROTATE,
        )
        oled.contrast(255)
        display_available = True
        shutdown_display()
        return True, "Display OLED OK"
    except Exception as exc:
        display_available = False
        oled = None
        return False, f"Sin display OLED conectado ({exc})"


def shutdown_display() -> None:
    global oled_is_on
    oled_is_on = False
    if SIMULATION_MODE or not display_available or oled is None:
        return
    try:
        image = Image.new("1", (oled.width, oled.height), 0)
        oled.display(image)
    except Exception:
        pass


def draw_center_message(line1: str, line2: str = "", line3: str = "") -> None:
    global oled_lines, oled_is_on
    oled_lines = [trim(line1, 20), trim(line2, 20), trim(line3, 20), ""]
    oled_is_on = True
    if SIMULATION_MODE or not display_available or oled is None:
        return
    try:
        image = Image.new("1", (oled.width, oled.height), 0)
        draw = ImageDraw.Draw(image)
        font = get_font()
        for y, txt in zip([8, 26, 44], oled_lines[:3]):
            if txt:
                draw.text((6, y), txt, fill=255, font=font)
        oled.display(image)
    except Exception:
        pass


def draw_big_message(msg: str) -> None:
    global oled_lines, oled_is_on
    oled_lines = [trim(msg, 21), "", "", ""]
    oled_is_on = True
    if SIMULATION_MODE or not display_available or oled is None:
        return
    try:
        image = Image.new("1", (oled.width, oled.height), 0)
        draw = ImageDraw.Draw(image)
        font = get_big_font()
        raw = str(msg).strip()
        lines = raw.split() if " " in raw else [raw]
        lines = [trim(line, 12) for line in lines[:2] if line]
        y_positions = [20] if len(lines) == 1 else [10, 34]
        for y, line in zip(y_positions, lines):
            if hasattr(draw, "textbbox") and font is not None:
                bbox = draw.textbbox((0, 0), line, font=font)
                text_w = bbox[2] - bbox[0]
            else:
                text_w = len(line) * 12
            x = max(0, (oled.width - text_w) // 2)
            draw.text((x, y), line, fill=255, font=font)
        oled.display(image)
    except Exception:
        pass


def update_display(force: bool = False) -> None:
    global oled_lines, oled_is_on
    if not display_available:
        return
    if not force and not outputs_awake():
        shutdown_display()
        return

    if network_mode == "WIFI" and ssid not in ("", "-"):
        net_label = f"SSID:{ssid}"
    elif network_mode == "AP":
        net_label = f"NET:{ssid}" if ssid not in ("", "-") else "NET:AP"
    elif network_mode == "ETH":
        net_label = "NET:ETHERNET"
    elif network_mode == "SIM":
        net_label = "NET:SIMULACION"
    else:
        net_label = f"NET:{network_mode}"

    oled_lines = [
        trim(net_label, 21),
        trim(f"IP:{ip_addr}", 21),
        trim(f"MODO:{current_mode_label()}", 21),
        effective_status_line(),
    ]
    oled_is_on = True

    if SIMULATION_MODE or oled is None:
        return
    try:
        image = Image.new("1", (oled.width, oled.height), 0)
        draw = ImageDraw.Draw(image)
        font = get_font()
        for y, txt in zip([0, 16, 32, 48], oled_lines):
            draw.text((0, y), txt, fill=255, font=font)
        oled.display(image)
    except Exception:
        pass


# ==========================================================
# LED RGB anodo comun
# ==========================================================
def init_gpio() -> None:
    if SIMULATION_MODE or not HAS_GPIO:
        return
    GPIO.setwarnings(False)
    GPIO.setmode(GPIO.BCM)
    GPIO.setup(BUTTON_PIN, GPIO.IN, pull_up_down=GPIO.PUD_UP)
    GPIO.setup(LED_R_PIN, GPIO.OUT)
    GPIO.setup(LED_G_PIN, GPIO.OUT)
    GPIO.setup(LED_B_PIN, GPIO.OUT)
    led_off_all()


def led_off_all() -> None:
    global current_led_color
    current_led_color = "off"
    if SIMULATION_MODE or not HAS_GPIO:
        return
    GPIO.output(LED_R_PIN, LED_OFF)
    GPIO.output(LED_G_PIN, LED_OFF)
    GPIO.output(LED_B_PIN, LED_OFF)


def led_set(color: str) -> None:
    global current_led_color
    led_off_all()
    current_led_color = color
    if SIMULATION_MODE or not HAS_GPIO:
        return
    if color == "red":
        GPIO.output(LED_R_PIN, LED_ON)
    elif color == "green":
        GPIO.output(LED_G_PIN, LED_ON)
    elif color == "blue":
        GPIO.output(LED_B_PIN, LED_ON)


def led_short_flash(color: str, width_s: float = LED_FLASH_WIDTH_S) -> None:
    if shutdown_in_progress or not outputs_awake():
        led_off_all()
        return
    led_set(color)
    time.sleep(width_s)
    led_off_all()


# ==========================================================
# Estado y fotos (organizadas por campaña + freno SSD)
# ==========================================================
def default_system_status_line() -> str:
    return "Sistema: Error" if system_error_latched else "Sistema: OK"


def effective_status_line() -> str:
    if shutdown_in_progress or time.monotonic() < status_until_monotonic:
        return trim(status_text, 21)
    return trim(default_system_status_line(), 21)


def set_status(
    msg: str,
    *,
    notify_web: bool = False,
    wake_outputs: bool = False,
    transient_s: Optional[float] = None,
    error_state: Optional[bool] = None,
) -> None:
    global status_text, status_until_monotonic, system_error_latched

    status_text = str(msg)
    status_until_monotonic = (
        time.monotonic() + max(0.0, transient_s) if transient_s is not None else 0.0
    )
    if error_state is True:
        system_error_latched = True
    elif error_state is False:
        system_error_latched = False

    if notify_web:
        push_msg(status_text, level="error" if error_state else "info")
    if wake_outputs:
        touch_user_activity()
    else:
        update_display(force=False)


def _to_photo_relpath(file_path: Path) -> str:
    try:
        return file_path.resolve().relative_to(PHOTO_FOLDER.resolve()).as_posix()
    except Exception:
        return file_path.name


def get_latest_photo() -> Optional[str]:
    active_dir = site_manager.get_active_photo_dir()
    if not active_dir.exists():
        return None
    try:
        candidates = [
            p
            for p in active_dir.iterdir()
            if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png")
        ]
        if not candidates:
            return None
        newest = max(candidates, key=lambda p: p.stat().st_mtime)
        return _to_photo_relpath(newest)
    except Exception:
        return None


def take_photo(*, source: str = "manual", wake_outputs: bool = True) -> tuple[bool, str, Optional[str]]:
    global photo_count

    ok_disk, disk_err = storage_mgr.can_capture()
    if not ok_disk:
        set_status("SSD lleno (<1GB)", notify_web=False, wake_outputs=wake_outputs, transient_s=5.0, error_state=True)
        push_msg(disk_err, level="error")
        return False, disk_err, None

    active_dir = site_manager.get_active_photo_dir()
    camera_ctrl.photo_folder = active_dir

    solar_info = solar_schedule.get_status()
    if night_only and not solar_info["capture_allowed"]:
        msg = (
            f"Foto bloqueada ({source} | Solo Noche): Sol a {solar_info['sun_elevation_deg']} deg "
            f"({solar_info['phase']}), umbral {solar_info['threshold_deg']} deg"
        )
        set_status("Bloq. luz solar", notify_web=False, wake_outputs=wake_outputs, transient_s=3.0)
        push_msg(msg, level="warning")
        return False, msg, None

    set_status("Tomando foto...", notify_web=True, wake_outputs=wake_outputs, transient_s=4.0)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S_UTC")

    ok, msg, preview_name = camera_ctrl.capture(
        stamp_utc=stamp,
        bulb_exposure_s=exposure_s,
        solar_info=solar_info,
        source=source,
    )
    if ok:
        photo_count += 1
        set_status("Foto tomada", notify_web=False, wake_outputs=wake_outputs, transient_s=3.0, error_state=False)
        push_msg(msg)
        rel_preview = _to_photo_relpath(active_dir / preview_name) if preview_name else None
        return True, msg, rel_preview

    set_status("Foto fallida", notify_web=False, wake_outputs=wake_outputs, transient_s=3.0, error_state=True)
    push_msg(msg, level="error")
    return False, msg, None


# ==========================================================
# Red offline (Wi-Fi, AP, Ethernet) y energia
# ==========================================================
def _get_linux_iface_ipv4(iface: str) -> str:
    try:
        out = subprocess.check_output(
            ["ip", "-4", "-o", "addr", "show", "dev", iface],
            text=True,
            timeout=3,
        )
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", out)
        return m.group(1) if m else ""
    except Exception:
        return ""


def check_network() -> tuple[str, str, str]:
    if SIMULATION_MODE:
        try:
            local_ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            local_ip = "127.0.0.1"
        return "PC-Local", local_ip, "SIM"

    wlan_ip = _get_linux_iface_ipv4("wlan0")
    eth_ip = _get_linux_iface_ipv4("eth0")

    try:
        ssid_now = subprocess.check_output(["iwgetid", "-r"], text=True, timeout=3).strip()
    except Exception:
        ssid_now = ""

    if eth_ip:
        return "Ethernet", eth_ip, "ETH"
    if wlan_ip.startswith("192.168.50.") or wlan_ip.startswith("10.42."):
        return "SQC-LabSens", wlan_ip, "AP"
    if ssid_now and wlan_ip:
        return ssid_now, wlan_ip, "WIFI"
    if wlan_ip:
        return ssid_now or "WLAN", wlan_ip, "WIFI"
    return "-", "-", "OFF"


def refresh_network_state() -> None:
    global ssid, ip_addr, network_mode
    ssid, ip_addr, network_mode = check_network()
    update_display(force=False)


def apply_runtime_settings(
    *,
    tiempo_min: Optional[object] = None,
    exposure_time: Optional[object] = None,
    night_mode: Optional[object] = None,
    shoot_now: Optional[object] = None,
) -> dict[str, bool]:
    global interval_s, exposure_s, night_only, shoot_now_pref, next_auto_shot_mono

    changed = {"interval_changed": False, "exposure_changed": False, "night_changed": False}

    if exposure_time is not None:
        try:
            new_exp = max(1, int(exposure_time))
            if new_exp != exposure_s:
                exposure_s = new_exp
                changed["exposure_changed"] = True
        except Exception:
            pass

    if tiempo_min is not None:
        try:
            new_interval_s = max(1, int(tiempo_min)) * 60
            if new_interval_s != interval_s:
                interval_s = new_interval_s
                changed["interval_changed"] = True
                with AUTO_LOCK:
                    if auto:
                        next_auto_shot_mono = time.monotonic() + interval_s
        except Exception:
            pass

    if night_mode is not None:
        new_night = bool(night_mode)
        if new_night != night_only:
            night_only = new_night
            changed["night_changed"] = True

    if shoot_now is not None:
        shoot_now_pref = bool(shoot_now)

    if any(changed.values()) or shoot_now is not None:
        persist_runtime_state()

    return changed


def system_power_action(action: str) -> None:
    global shutdown_in_progress
    if shutdown_in_progress:
        return

    if SIMULATION_MODE:
        push_msg(f"SIMULACION: accion '{action}' interceptada (tu PC no se apaga ni reinicia)")
        set_status(f"SIM: {action}", notify_web=False, wake_outputs=True, transient_s=3.0)
        return

    shutdown_in_progress = True
    if action == "reboot":
        web_msg, display_msg, cmd = "Reiniciando sistema...", "REINICIANDO ...", SUDO_REBOOT_CMD
    elif action == "shutdown":
        web_msg, display_msg, cmd = "Apagando sistema...", "APAGANDO ...", SUDO_SHUTDOWN_CMD
    else:
        shutdown_in_progress = False
        return

    push_msg(web_msg)
    draw_big_message(display_msg)
    time.sleep(2)
    shutdown_display()
    led_off_all()

    try:
        proc = safe_run(cmd, timeout=20)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or f"rc={proc.returncode}").strip())
    except Exception as exc:
        shutdown_in_progress = False
        push_msg(f"No se pudo ejecutar {action}: {exc}", level="error")
        led_set("red")


# ==========================================================
# Tareas en segundo plano (boton, LED, supervisor automatico)
# ==========================================================
def button_task() -> None:
    if SIMULATION_MODE or not HAS_GPIO:
        return
    press_start = None
    reboot_sent = False
    click_times: deque[float] = deque(maxlen=3)
    last_state = GPIO.input(BUTTON_PIN)

    while True:
        try:
            state = GPIO.input(BUTTON_PIN)
            now = time.monotonic()
            if last_state == GPIO.HIGH and state == GPIO.LOW:
                press_start = now
                reboot_sent = False
                touch_user_activity()
            if state == GPIO.LOW and press_start is not None:
                if (now - press_start) >= BUTTON_LONGPRESS_REBOOT_S and not reboot_sent:
                    reboot_sent = True
                    click_times.clear()
                    threading.Thread(target=system_power_action, args=("reboot",), daemon=True).start()
            if last_state == GPIO.LOW and state == GPIO.HIGH and press_start is not None:
                held = now - press_start
                press_start = None
                if not reboot_sent and held >= BUTTON_DEBOUNCE_S and held < BUTTON_LONGPRESS_AP_S:
                    click_times.append(now)
                    while click_times and (now - click_times[0]) > TRIPLE_PRESS_WINDOW_S:
                        click_times.popleft()
                    if len(click_times) == 3:
                        click_times.clear()
                        threading.Thread(
                            target=take_photo,
                            kwargs={"source": "button", "wake_outputs": True},
                            daemon=True,
                        ).start()
                elif not reboot_sent and held >= BUTTON_LONGPRESS_AP_S and held < BUTTON_LONGPRESS_REBOOT_S:
                    wifi_mgr.activate_hotspot(async_switch=True)
            last_state = state
            time.sleep(0.02)
        except Exception as exc:
            push_msg(f"Error boton: {exc}", level="error")
            time.sleep(0.2)


def heartbeat_led_task() -> None:
    global last_led_flash
    while True:
        if shutdown_in_progress or not startup_ready or not outputs_awake():
            led_off_all()
            time.sleep(0.2)
            continue

        now = time.monotonic()
        if (now - last_led_flash) >= LED_FLASH_PERIOD_S:
            last_led_flash = now
            if network_mode in ("WIFI", "ETH", "SIM"):
                led_short_flash("green")
            elif network_mode == "AP":
                led_short_flash("blue")
            else:
                led_short_flash("red")
        else:
            time.sleep(0.05)


def supervisor_task() -> None:
    global startup_ready, auto, next_auto_shot_mono, _restored_auto_on_boot

    mode_banner = "MODO SIMULACION (PC)" if SIMULATION_MODE else "MODO RASPBERRY PI"
    camp = site_manager.get_active_campaign()
    push_msg(
        f"Iniciando SQC en {mode_banner} | Sitio: {camp.get('site_name')} | Carpeta: fotos/{camp.get('folder_name')}"
    )

    ok_display, msg_display = init_display()
    push_msg(msg_display)
    if ok_display:
        draw_center_message("Iniciando SQC...", msg_display, "")

    ok_cam, msg_cam, _ = camera_ctrl.refresh_state(auto_disable_poweroff=True)
    push_msg(msg_cam, level="info" if ok_cam else "warning")
    refresh_network_state()

    # Recuperacion automatica tras corte de energia / reinicio
    if _boot_state.get("auto") and not site_manager.is_campaign_expired():
        with AUTO_LOCK:
            auto = True
            next_auto_shot_mono = time.monotonic() + 15.0  # 15 s de margen al arrancar
            _restored_auto_on_boot = True
        push_msg(
            f"Recuperación tras corte de energía: retomando Modo AUTO cada {interval_s // 60} min "
            f"(Solo Noche={'ON' if night_only else 'OFF'}). Primera captura en 15 s."
        )

    set_status("Sistema listo", notify_web=True, wake_outputs=True, transient_s=3.0, error_state=False)
    startup_ready = True
    update_display(force=True)

    last_net_check = 0.0
    last_display_refresh = 0.0

    while True:
        try:
            now = time.monotonic()
            if (now - last_net_check) >= 5.0:
                last_net_check = now
                refresh_network_state()

            if (now - last_display_refresh) >= 0.5:
                last_display_refresh = now
                update_display(force=False)

            should_shoot = False
            campaign_finished = False
            with AUTO_LOCK:
                if auto and not shutdown_in_progress:
                    if site_manager.is_campaign_expired():
                        auto = False
                        next_auto_shot_mono = None
                        campaign_finished = True
                    elif next_auto_shot_mono is not None and now >= next_auto_shot_mono:
                        next_auto_shot_mono = now + interval_s
                        should_shoot = True

            if campaign_finished:
                persist_runtime_state()
                msg = "Campaña finalizada: se cumplió la duración programada. Modo Auto detenido."
                set_status("Campaña finalizada", notify_web=False, wake_outputs=True, transient_s=5.0)
                push_msg(msg)

            if should_shoot:
                push_msg(f"Auto: ejecutando captura programada (próxima en {interval_s // 60} min)")
                threading.Thread(
                    target=take_photo,
                    kwargs={"source": "auto", "wake_outputs": False},
                    daemon=True,
                ).start()

            time.sleep(0.15)
        except Exception as exc:
            push_msg(f"Supervisor error: {exc}", level="error")
            time.sleep(1.0)


# ==========================================================
# Rutas Flask principales y Galeria
# ==========================================================
@app.route("/")
def index():
    return render_template("index.html", photo_name=get_latest_photo())


@app.route("/gallery")
def gallery_page():
    return render_template("gallery.html")


@app.route("/photos/<path:filename>")
def get_photo(filename):
    PHOTO_FOLDER.mkdir(parents=True, exist_ok=True)
    return send_from_directory(str(PHOTO_FOLDER), filename)


@app.route("/latest_photo")
def latest_photo():
    return jsonify({"photo_name": get_latest_photo()})


@app.route("/api/logs")
def api_logs():
    return jsonify({"lines": read_recent_logs(40), "log_file": str(LOG_FILE.relative_to(BASE_DIR))})


@app.route("/api/sites")
def api_sites():
    return jsonify(
        {
            "sites": site_manager.list_sites(),
            "campaign": site_manager.get_active_campaign(),
            "duration_presets": {k: v["label"] for k, v in DURATION_PRESETS.items()},
        }
    )


@app.route("/api/location/check", methods=["POST"])
def api_location_check():
    data = request.get_json(silent=True) or {}
    try:
        lat = float(data["latitude"])
        lon = float(data["longitude"])
    except Exception:
        return jsonify({"ok": False, "message": "Coordenadas inválidas"}), 400

    result = site_manager.check_location(lat, lon, radius_m=500.0)
    return jsonify({"ok": True, **result}), 200


@app.route("/api/campaign/start", methods=["POST"])
def api_campaign_start():
    global night_only, photo_count

    data = request.get_json(silent=True) or {}
    touch_user_activity()
    try:
        lat = float(data["latitude"])
        lon = float(data["longitude"])
        elev = float(data.get("elevation_m") or 0.0)
    except Exception:
        return jsonify({"ok": False, "message": "Latitud/Longitud/Altitud inválidas"}), 400

    site_name = str(data.get("site_name") or "").strip()
    duration_mode = str(data.get("duration_mode") or "test")
    site_id = data.get("site_id")
    gps_source = str(data.get("gps_source") or "manual")
    notes = str(data.get("notes") or "")

    campaign = site_manager.activate_campaign(
        site_name=site_name,
        latitude=lat,
        longitude=lon,
        elevation_m=elev,
        duration_mode=duration_mode,
        site_id=site_id,
        gps_source=gps_source,
        notes=notes,
    )

    solar_schedule.reload_config()
    camera_ctrl.photo_folder = site_manager.get_active_photo_dir()
    night_only = bool(campaign.get("default_night_only", False))
    photo_count = 0
    persist_runtime_state()

    site_tag = "NUEVO sitio guardado" if campaign.get("is_new_site") else "Sitio conocido reutilizado"
    msg = (
        f"Campaña activada ({site_tag}): {campaign['site_name']} "
        f"[{campaign['latitude']}, {campaign['longitude']}, {campaign['elevation_m']}m] "
        f"| {campaign['duration_label']} | Solo Noche={'ON' if night_only else 'OFF'} "
        f"| Carpeta: fotos/{campaign['folder_name']}"
    )
    set_status(f"Sitio: {campaign['site_name']}", notify_web=False, wake_outputs=True, transient_s=4.0, error_state=False)
    push_msg(msg)

    return jsonify(
        {
            "ok": True,
            "message": msg,
            "campaign": campaign,
            "sites": site_manager.list_sites(),
            "solar": solar_schedule.get_status(),
            "night_only": night_only,
        }
    ), 200


@app.route("/api/status")
def api_status():
    with AUTO_LOCK:
        is_auto = auto
        rem_s = (
            max(0, int(round(next_auto_shot_mono - time.monotonic())))
            if (auto and next_auto_shot_mono is not None)
            else None
        )

    cam_state = camera_ctrl.get_cached_state()
    return jsonify(
        {
            "simulation": SIMULATION_MODE,
            "network_mode": network_mode,
            "ssid": ssid,
            "ip_addr": ip_addr,
            "auto": is_auto,
            "restored_auto_on_boot": _restored_auto_on_boot,
            "interval_min": interval_s // 60,
            "next_auto_in_s": rem_s,
            "exposure_s": exposure_s,
            "night_only": night_only,
            "shoot_now": shoot_now_pref,
            "photo_count": photo_count,
            "camera_available": cam_state["connected"],
            "camera": cam_state,
            "campaign": site_manager.get_active_campaign(),
            "storage": storage_mgr.get_disk_status(),
            "status_line": effective_status_line(),
            "oled_awake": oled_is_on,
            "oled_lines": oled_lines,
            "latest_photo": get_latest_photo(),
            "solar": solar_schedule.get_status(),
        }
    )


# ==========================================================
# API Camara (incluye intento de desactivar autopoweroff)
# ==========================================================
@app.route("/api/camera/refresh", methods=["POST"])
def api_camera_refresh():
    touch_user_activity()
    ok, msg, state = camera_ctrl.refresh_state(auto_disable_poweroff=True)
    push_msg(msg, level="info" if ok else "warning")
    return jsonify({"ok": ok, "message": msg, "camera": state}), 200


@app.route("/api/camera/disable_poweroff", methods=["POST"])
def api_camera_disable_poweroff():
    touch_user_activity()
    ok, msg, state = camera_ctrl.disable_autopoweroff()
    push_msg(msg, level="info" if ok else "warning")
    return jsonify({"ok": ok, "message": msg, "camera": state}), 200

@app.route("/api/camera/autopoweroff", methods=["POST"])
def api_camera_autopoweroff():
    data = request.get_json(silent=True) or {}
    touch_user_activity()
    try:
        secs = max(0, int(data.get("seconds", 0)))
    except Exception:
        return jsonify({"ok": False, "message": "Valor de segundos inválido"}), 400
    ok, msg, state = camera_ctrl.set_autopoweroff(secs)
    push_msg(msg, level="info" if ok else "warning")
    return jsonify({"ok": ok, "message": msg, "camera": state}), 200

@app.route("/api/camera/settings", methods=["POST"])
def api_camera_settings():
    data = request.get_json(silent=True) or {}
    touch_user_activity()
    ok, msg, state = camera_ctrl.set_settings(data)
    push_msg(msg, level="info" if ok else "warning")
    return jsonify({"ok": ok, "message": msg, "camera": state}), 200


@app.route("/api/camera/sim_dial", methods=["POST"])
def api_camera_sim_dial():
    if not SIMULATION_MODE:
        return jsonify({"ok": False, "message": "Disponible solo en modo simulación PC"}), 400
    state = camera_ctrl.toggle_sim_dial()
    msg = f"SIMULACION: dial girado a {state['dial_mode']}"
    push_msg(msg)
    return jsonify({"ok": True, "message": msg, "camera": state}), 200


# ==========================================================
# API Gestor Wi-Fi y Hotspot
# ==========================================================
@app.route("/api/wifi/status")
def api_wifi_status():
    rescan = request.args.get("rescan") == "1"
    return jsonify(wifi_mgr.get_overview(rescan=rescan)), 200


@app.route("/api/wifi/hotspot", methods=["POST"])
def api_wifi_hotspot():
    touch_user_activity()
    ok, msg = wifi_mgr.activate_hotspot(async_switch=True)
    return jsonify({"ok": ok, "message": msg, "wifi": wifi_mgr.get_overview(rescan=False)}), 200


@app.route("/api/wifi/connect", methods=["POST"])
def api_wifi_connect():
    data = request.get_json(silent=True) or {}
    touch_user_activity()
    ok, msg = wifi_mgr.connect_wifi(
        ssid=str(data.get("ssid") or ""),
        password=str(data.get("password") or ""),
        con_name=str(data.get("con_name") or ""),
        async_switch=True,
    )
    return jsonify({"ok": ok, "message": msg, "wifi": wifi_mgr.get_overview(rescan=False)}), 200


@app.route("/api/wifi/forget", methods=["POST"])
def api_wifi_forget():
    data = request.get_json(silent=True) or {}
    touch_user_activity()
    ok, msg = wifi_mgr.forget_network(str(data.get("con_name") or ""))
    return jsonify({"ok": ok, "message": msg, "wifi": wifi_mgr.get_overview(rescan=False)}), 200


# ==========================================================
# API Galeria, SSD, Descargas ZIP y Borrado Seguro
# ==========================================================
@app.route("/api/gallery/campaigns")
def api_gallery_campaigns():
    active_folder = site_manager.get_active_campaign().get("folder_name", "")
    campaigns = storage_mgr.list_campaigns(active_folder_name=active_folder)
    return jsonify(
        {
            "storage": storage_mgr.get_disk_status(),
            "active_folder": active_folder,
            "campaigns": campaigns,
            "weekly_due_count": sum(1 for c in campaigns if c["weekly_due"]),
        }
    ), 200


@app.route("/api/gallery/campaign/<folder_name>")
def api_gallery_campaign_photos(folder_name):
    photos = storage_mgr.list_campaign_photos(folder_name)
    if photos is None:
        return jsonify({"ok": False, "message": "Campaña no encontrada"}), 404
    return jsonify({"ok": True, "folder_name": folder_name, "photos": photos}), 200


@app.route("/api/gallery/download/<path:relpath>")
def api_gallery_download_file(relpath):
    file_path = storage_mgr.resolve_safe_file(relpath)
    if file_path is None:
        return jsonify({"ok": False, "message": "Archivo no encontrado"}), 404
    return send_file(file_path, as_attachment=True, download_name=file_path.name)


@app.route("/api/gallery/zip/<folder_name>")
def api_gallery_zip(folder_name):
    mode = request.args.get("mode", "all")
    zip_path, download_name, err = storage_mgr.build_campaign_zip(folder_name, mode=mode)
    if zip_path is None or download_name is None:
        return jsonify({"ok": False, "message": err}), 400

    push_msg(f"Galería: paquete ZIP generado para '{folder_name}' (modo={mode})")

    @after_this_request
    def _cleanup(response):
        try:
            zip_path.unlink(missing_ok=True)
        except Exception:
            pass
        return response

    return send_file(zip_path, as_attachment=True, download_name=download_name, mimetype="application/zip")


@app.route("/api/gallery/purge", methods=["POST"])
def api_gallery_purge():
    data = request.get_json(silent=True) or {}
    folder_name = str(data.get("folder_name") or "").strip()
    confirmed = bool(data.get("confirmed", False))
    touch_user_activity()

    active_folder = site_manager.get_active_campaign().get("folder_name", "")
    ok, msg, freed_mb = storage_mgr.purge_campaign(folder_name, confirmed=confirmed)
    if not ok:
        return jsonify({"ok": False, "message": msg}), 400

    rotated_to = None
    if folder_name == active_folder:
        new_camp = rotate_active_campaign_folder()
        rotated_to = new_camp.get("folder_name")
        msg += f" Nueva carpeta activa creada: fotos/{rotated_to}"

    push_msg(msg)
    return jsonify(
        {
            "ok": True,
            "message": msg,
            "freed_mb": freed_mb,
            "rotated_to": rotated_to,
            "storage": storage_mgr.get_disk_status(),
        }
    ), 200


# ==========================================================
# Mensajes, configuracion y acciones de disparo
# ==========================================================
@app.route("/send_message", methods=["POST"])
def send_message():
    data = request.get_json(silent=True) or {}
    incoming = data.get("message")
    if incoming:
        push_msg(str(incoming))
        return jsonify({"ok": True}), 200
    msgs = pop_all_msgs()
    return jsonify({"messages": msgs, "message": "\n".join(msgs)}), 200


@app.route("/settings", methods=["POST"])
def update_settings():
    data = request.get_json(silent=True) or {}
    touch_user_activity()
    changed = apply_runtime_settings(
        tiempo_min=data.get("time"),
        exposure_time=data.get("exposureTime"),
        night_mode=data.get("nightMode"),
        shoot_now=data.get("shootNow"),
    )
    parts = []
    if changed["night_changed"]:
        parts.append(f"Solo noche={'ON' if night_only else 'OFF'}")
    if changed["exposure_changed"]:
        parts.append(f"Exp Bulb={exposure_s}s")
    if changed["interval_changed"]:
        parts.append(f"Intervalo Auto={interval_s // 60} min")

    msg = " | ".join(parts) if parts else "Configuración sin cambios"
    set_status(msg, notify_web=True, wake_outputs=True, transient_s=3.0, error_state=False)
    return jsonify(
        {
            "message": msg,
            "ok": True,
            "nightOnly": night_only,
            "exposureTime": exposure_s,
            "intervalMin": interval_s // 60,
        }
    ), 200


@app.route("/action", methods=["POST"])
def action():
    global auto, interval_s, next_auto_shot_mono

    data = request.get_json(silent=True) or {}
    button = data.get("button")
    tiempo_min = data.get("time")
    exposure_time = data.get("exposureTime")
    night_mode = data.get("nightMode")
    shoot_now = bool(data.get("shootNow", True))

    touch_user_activity()
    apply_runtime_settings(
        tiempo_min=tiempo_min,
        exposure_time=exposure_time,
        night_mode=night_mode,
        shoot_now=shoot_now,
    )

    if button == "Button 1":
        ok, msg, photo_name = take_photo(source="web", wake_outputs=True)
        return jsonify({"message": msg, "ok": ok, "photo_name": photo_name}), 200

    if button == "Button 2":
        with AUTO_LOCK:
            auto = True
            try:
                interval_s = max(1, int(tiempo_min)) * 60
            except Exception:
                interval_s = 5 * 60
            next_auto_shot_mono = time.monotonic() if shoot_now else (time.monotonic() + interval_s)
        persist_runtime_state()
        cam_mode = camera_ctrl.get_cached_state()["dial_mode"]
        first_note = "1ra foto inmediata" if shoot_now else f"1ra foto en {interval_s // 60} min"
        msg = f"Auto ON ({cam_mode}) | cada {interval_s // 60} min | {first_note} | solo noche={night_only}"
        set_status("Modo automático", notify_web=False, wake_outputs=True, transient_s=3.0, error_state=False)
        push_msg(msg)
        return jsonify({"message": msg, "ok": True}), 200

    if button == "Button 3":
        with AUTO_LOCK:
            auto = False
            next_auto_shot_mono = None
        persist_runtime_state()
        msg = "Auto OFF (modo manual)"
        set_status("Modo manual", notify_web=True, wake_outputs=True, transient_s=3.0, error_state=False)
        return jsonify({"message": msg, "ok": True}), 200

    if button == "Shutdown":
        threading.Thread(target=system_power_action, args=("shutdown",), daemon=True).start()
        return jsonify({"message": "Solicitud de apagado enviada...", "ok": True}), 200

    if button == "Reboot":
        threading.Thread(target=system_power_action, args=("reboot",), daemon=True).start()
        return jsonify({"message": "Solicitud de reinicio enviada...", "ok": True}), 200

    return jsonify({"message": "Acción desconocida", "ok": False}), 200


if __name__ == "__main__":
    try:
        init_gpio()
        threading.Thread(target=supervisor_task, daemon=True).start()
        threading.Thread(target=heartbeat_led_task, daemon=True).start()
        threading.Thread(target=button_task, daemon=True).start()

        use_https = os.environ.get("SQC_HTTPS", "1") != "0"
        ssl_ctx = ensure_tls_cert(BASE_DIR / "certs") if use_https else None
        scheme = "https" if ssl_ctx else "http"

        print("=" * 60)
        print(f"SQC LabSens iniciado | Modo: {'SIMULACION PC' if SIMULATION_MODE else 'RASPBERRY PI'}")
        print(f"Bitacora persistente: {LOG_FILE}")
        print(f"Protocolo: {scheme.upper()} | Abre en tu navegador: {scheme}://127.0.0.1:5001")
        print("=" * 60)
        app.run(host="0.0.0.0", port=5001, debug=False, use_reloader=False, ssl_context=ssl_ctx)
    finally:
        try:
            shutdown_display()
            led_off_all()
        finally:
            if not SIMULATION_MODE and HAS_GPIO:
                GPIO.cleanup()