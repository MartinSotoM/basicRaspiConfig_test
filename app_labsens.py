from __future__ import annotations

import os
import platform
import random
import re
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from flask import Flask, jsonify, render_template, request, send_from_directory
from PIL import Image, ImageDraw, ImageFont

from modules.solar_schedule import SolarSchedule

# ==========================================================
# Deteccion automatica de hardware (Raspberry Pi vs PC)
# ==========================================================
try:
    import RPi.GPIO as GPIO

    HAS_GPIO = True
except Exception:
    GPIO = None
    HAS_GPIO = False

try:
    from luma.core.interface.serial import i2c
    from luma.oled.device import ssd1306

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
# Rutas portables y configuracion general
# ==========================================================
BASE_DIR = Path(__file__).resolve().parent
WEBAPP_DIR = BASE_DIR / "webapp"
PHOTO_FOLDER = BASE_DIR / "fotos"
ACCESSPOPUP_LOCAL_BIN = WEBAPP_DIR / "AccessPopup" / "accesspopup"
ACCESSPOPUP_SYSTEM_BIN = "accesspopup"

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

# Boton a GND con pull-up interno
BUTTON_PIN = 26

# LED RGB anodo comun (LOW = encendido, HIGH = apagado)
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

# Modulo astronomico UTC
solar_schedule = SolarSchedule()

# ==========================================================
# Estado global
# ==========================================================
MSG_LOCK = threading.Lock()
PHOTO_LOCK = threading.Lock()
MSG_QUEUE: deque[str] = deque(maxlen=200)

serial_if = None
oled = None
font_default = None
font_big = None

auto = False
interval_ms = 5 * 60 * 1000
next_auto_shot_ms = 0
exposure_s = 10
photo_count = 0
night_only = False

status_text = "Iniciando..."
status_until_monotonic = 0.0
system_error_latched = False

ssid = "-"
ip_addr = "-"
network_mode = "OFF"  # WIFI / AP / ETH / SIM / OFF
current_led_color = "off"
oled_lines = ["", "", "", ""]
oled_is_on = True

startup_ready = False
startup_fault_latched = False
startup_fault_reason = ""
shutdown_in_progress = False

display_available = False
camera_available = False

last_user_activity = time.monotonic()
last_led_flash = 0.0


# ==========================================================
# Utilidades basicas
# ==========================================================
def now_ms() -> int:
    return int(time.monotonic() * 1000)


def trim(txt: object, max_len: int = 21) -> str:
    return str(txt)[:max_len]


def push_msg(msg: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    with MSG_LOCK:
        MSG_QUEUE.append(f"{stamp} | {msg}")


def pop_msg() -> str:
    with MSG_LOCK:
        if MSG_QUEUE:
            return MSG_QUEUE.popleft()
    return ""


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
        candidates = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
        for path in candidates:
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
    if shutdown_in_progress or startup_fault_latched or not startup_ready:
        return True
    return (time.monotonic() - last_user_activity) < max(DISPLAY_TIMEOUT_S, LED_TIMEOUT_S)


def touch_user_activity() -> None:
    global last_user_activity
    last_user_activity = time.monotonic()
    update_display(force=True)


def current_mode_label() -> str:
    if auto:
        mins = max(1, interval_ms // 60000)
        return f"AUTO {mins}m"
    return "MANUAL"


def safe_run(cmd: list[str], timeout: Optional[int] = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


# ==========================================================
# Display OLED (SSD1306 con apagado automatico a los 120 s)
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
        return True, "Display OK"
    except Exception as exc:
        display_available = False
        oled = None
        return False, f"Display no detectado: {exc}"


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
    if startup_fault_latched or shutdown_in_progress:
        return
    if not outputs_awake():
        led_off_all()
        return
    led_set(color)
    time.sleep(width_s)
    led_off_all()


# ==========================================================
# Estado y mensajes
# ==========================================================
def default_system_status_line() -> str:
    if startup_fault_latched or system_error_latched:
        return "Sistema: Error"
    return "Sistema: OK"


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
        push_msg(status_text)

    if wake_outputs:
        touch_user_activity()
    else:
        update_display(force=False)


def latch_startup_fault(reason: str) -> None:
    global startup_fault_latched, startup_fault_reason
    startup_fault_latched = True
    startup_fault_reason = reason
    set_status(
        f"FALLO: {reason}",
        notify_web=True,
        wake_outputs=True,
        transient_s=3.0,
        error_state=True,
    )
    led_set("red")


# ==========================================================
# Camara, fotos y vista previa JPG
# ==========================================================
def detect_camera() -> tuple[bool, str]:
    global camera_available
    if SIMULATION_MODE:
        camera_available = True
        return True, "Camara simulada OK (Modo PC)"

    try:
        proc = safe_run(["gphoto2", "--auto-detect"], timeout=20)
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        found = any(
            ("usb:" in ln.lower()) or ("ptp" in ln.lower()) or ("canon" in ln.lower())
            for ln in lines
        )
        camera_available = found and proc.returncode == 0
        return (True, "Camara OK") if camera_available else (False, "Camara no detectada")
    except Exception as exc:
        camera_available = False
        return False, f"Camara no detectada: {exc}"


def is_daytime() -> bool:
    return solar_schedule.is_daytime()


def get_latest_photo() -> Optional[str]:
    """Devuelve solo imagenes renderizables por el navegador (.jpg/.jpeg/.png)."""
    if not PHOTO_FOLDER.exists():
        return None
    try:
        candidates = [
            p
            for p in PHOTO_FOLDER.iterdir()
            if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png")
        ]
        if not candidates:
            return None
        latest = max(candidates, key=lambda p: p.stat().st_mtime)
        return latest.name
    except Exception:
        return None


def extract_cr2_preview(cr2_path: Path) -> Optional[Path]:
    """Extrae la miniatura JPG embebida del archivo RAW .cr2 sin alterar el original."""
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
            proc = safe_run(["dcraw", "-e", str(cr2_path)], timeout=15)
            thumb = cr2_path.with_suffix(".thumb.jpg")
            if proc.returncode == 0 and thumb.exists():
                thumb.replace(jpg_path)
                return jpg_path
    except Exception:
        pass
    return None


def generate_simulated_sky_photo(stamp_utc: str, exp_s: int, solar_info: dict) -> Path:
    """Genera una foto simulada ojo de pez del cielo nocturno para pruebas en PC."""
    PHOTO_FOLDER.mkdir(parents=True, exist_ok=True)
    jpg_path = PHOTO_FOLDER / f"{stamp_utc}_SIM.jpg"

    w, h = 640, 480
    cx, cy, radius = w // 2, h // 2, 205
    img = Image.new("RGB", (w, h), (5, 7, 12))
    draw = ImageDraw.Draw(img)

    # Domo celeste (mas claro si hay sol, mas oscuro si es noche astronomica)
    elev = float(solar_info["sun_elevation_deg"])
    sky_r = 25 if elev > -6 else (12 if elev > -18 else 6)
    sky_g = 45 if elev > -6 else (18 if elev > -18 else 10)
    sky_b = 90 if elev > -6 else (38 if elev > -18 else 22)

    draw.ellipse(
        (cx - radius, cy - radius, cx + radius, cy + radius),
        fill=(sky_r, sky_g, sky_b),
        outline=(90, 120, 160),
        width=2,
    )

    # Estrellas simuladas dentro del circulo ojo de pez
    rng = random.Random(stamp_utc)
    star_count = min(400, 90 + exp_s * 12)
    for _ in range(star_count):
        rx = rng.randint(cx - radius + 8, cx + radius - 8)
        ry = rng.randint(cy - radius + 8, cy + radius - 8)
        if (rx - cx) ** 2 + (ry - cy) ** 2 <= (radius - 6) ** 2:
            b = rng.randint(140, 255)
            size = 1 if rng.random() > 0.12 else 2
            draw.ellipse((rx, ry, rx + size, ry + size), fill=(b, b, min(255, b + 15)))

    # Reticula cardinal simple
    font = get_font()
    draw.text((cx - 4, cy - radius + 6), "N", fill=(180, 220, 255), font=font)
    draw.text((cx - 4, cy + radius - 18), "S", fill=(180, 220, 255), font=font)
    draw.text((cx - radius + 8, cy - 6), "E", fill=(180, 220, 255), font=font)
    draw.text((cx + radius - 16, cy - 6), "O", fill=(180, 220, 255), font=font)

    # Telemetria impresa en esquina
    draw.text((12, 10), f"SQC SIMULACION | {solar_info['site_name']}", fill=(140, 255, 160), font=font)
    draw.text((12, 26), f"UTC: {stamp_utc} | Exp: {exp_s}s", fill=(220, 230, 240), font=font)
    draw.text(
        (12, h - 22),
        f"Sol: {solar_info['sun_elevation_deg']} deg ({solar_info['phase']})",
        fill=(255, 220, 130),
        font=font,
    )

    img.save(jpg_path, "JPEG", quality=88)
    return jpg_path


def take_photo(*, source: str = "manual", wake_outputs: bool = True) -> tuple[bool, str, Optional[str]]:
    global photo_count, camera_available

    solar_info = solar_schedule.get_status()
    if night_only and not solar_info["capture_allowed"]:
        msg = (
            f"Foto bloqueada (Solo Noche): Sol a {solar_info['sun_elevation_deg']}° "
            f"({solar_info['phase']}), umbral {solar_info['threshold_deg']}°"
        )
        set_status("Bloq. luz solar", notify_web=True, wake_outputs=wake_outputs, transient_s=3.0)
        return False, msg, None

    if not PHOTO_LOCK.acquire(blocking=False):
        msg = "Foto no ejecutada: captura en curso"
        set_status("Foto ocupada", notify_web=True, wake_outputs=wake_outputs, transient_s=3.0)
        return False, msg, None

    try:
        PHOTO_FOLDER.mkdir(parents=True, exist_ok=True)
        set_status("Tomando foto...", notify_web=True, wake_outputs=wake_outputs, transient_s=3.0)

        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S_UTC")
        exp = max(1, int(exposure_s))

        if SIMULATION_MODE:
            time.sleep(min(1.5, max(0.3, exp * 0.15)))
            jpg_path = generate_simulated_sky_photo(stamp, exp, solar_info)
            photo_count += 1
            camera_available = True
            msg = f"Foto SIM OK ({source}): {jpg_path.name} | exp={exp}s"
            set_status("Foto tomada", notify_web=True, wake_outputs=wake_outputs, transient_s=3.0, error_state=False)
            return True, msg, jpg_path.name

        # Hardware real: liberar procesos residuales de gphoto2
        try:
            subprocess.run(
                ["pkill", "-f", "gphoto2"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except Exception:
            pass
        time.sleep(0.5)

        cr2_path = PHOTO_FOLDER / f"{stamp}.cr2"

        # Disparo BULB en una sola sesion USB/PTP continua (mas estable en Canon)
        cmd = [
            "gphoto2",
            "--set-config",
            "eosremoterelease=Immediate",
            f"--wait-event={exp}s",
            "--set-config",
            "eosremoterelease=Release Full",
            "--wait-event-and-download=15s",
            f"--filename={cr2_path}",
            "--force-overwrite",
        ]
        proc = safe_run(cmd, timeout=exp + 45)
        file_ok = cr2_path.exists() and cr2_path.stat().st_size > 0

        if proc.returncode == 0 and file_ok:
            preview = extract_cr2_preview(cr2_path)
            photo_count += 1
            camera_available = True
            preview_note = f" + preview {preview.name}" if preview else " (sin preview JPG)"
            msg = f"Foto OK ({source}): {cr2_path.name}{preview_note}"
            set_status("Foto tomada", notify_web=True, wake_outputs=wake_outputs, transient_s=3.0, error_state=False)
            return True, msg, preview.name if preview else cr2_path.name

        detail = (proc.stderr or proc.stdout or "sin detalle").strip()
        msg = f"No se pudo tomar la foto: {detail}"
        set_status("Foto fallida", notify_web=True, wake_outputs=wake_outputs, transient_s=3.0, error_state=True)
        camera_available = False
        return False, msg, None

    except Exception as exc:
        msg = f"No se pudo tomar la foto: {exc}"
        set_status("Foto fallida", notify_web=True, wake_outputs=wake_outputs, transient_s=3.0, error_state=True)
        camera_available = False
        return False, msg, None
    finally:
        PHOTO_LOCK.release()


# ==========================================================
# Red offline (Wi-Fi, AP, Ethernet) y AccessPopup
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

    if ssid_now and wlan_ip:
        return ssid_now, wlan_ip, "WIFI"

    if wlan_ip.startswith("192.168.50."):
        return "NewLabSens-AP", wlan_ip, "AP"

    if eth_ip:
        return "Ethernet", eth_ip, "ETH"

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
) -> dict[str, bool]:
    global interval_ms, exposure_s, night_only, next_auto_shot_ms

    changed = {
        "interval_changed": False,
        "exposure_changed": False,
        "night_changed": False,
    }

    if exposure_time is not None:
        try:
            new_exposure = max(1, int(exposure_time))
            if new_exposure != exposure_s:
                exposure_s = new_exposure
                changed["exposure_changed"] = True
        except Exception:
            pass

    if tiempo_min is not None:
        try:
            new_interval_ms = max(1, int(tiempo_min)) * 60 * 1000
            if new_interval_ms != interval_ms:
                interval_ms = new_interval_ms
                changed["interval_changed"] = True
                if auto:
                    next_auto_shot_ms = now_ms() + interval_ms
        except Exception:
            pass

    if night_mode is not None:
        try:
            new_night_only = bool(night_mode)
            if new_night_only != night_only:
                night_only = new_night_only
                changed["night_changed"] = True
        except Exception:
            pass

    return changed


def run_accesspopup(args: list[str]) -> tuple[bool, str]:
    if SIMULATION_MODE:
        return True, "SIMULACION: AccessPopup OK"
    candidates = []
    if ACCESSPOPUP_LOCAL_BIN.exists():
        candidates.append(["sudo", "-n", str(ACCESSPOPUP_LOCAL_BIN)] + args)
    candidates.append(["sudo", "-n", ACCESSPOPUP_SYSTEM_BIN] + args)

    last_error = "accesspopup no disponible"
    for cmd in candidates:
        try:
            proc = safe_run(cmd, timeout=40)
            if proc.returncode == 0:
                return True, (proc.stdout or proc.stderr or "OK").strip()
            last_error = (proc.stderr or proc.stdout or f"codigo {proc.returncode}").strip()
        except Exception as exc:
            last_error = str(exc)
    return False, last_error


def toggle_ap_wifi() -> tuple[bool, str]:
    set_status("Conmutando red...", notify_web=True, wake_outputs=True, transient_s=3.0)
    refresh_network_state()
    if network_mode == "AP":
        ok, detail = run_accesspopup([])
        action_name = "AP -> WIFI"
    else:
        ok, detail = run_accesspopup(["-a"])
        action_name = "WIFI -> AP"

    if ok:
        time.sleep(1 if SIMULATION_MODE else 5)
        refresh_network_state()
        set_status(action_name, notify_web=True, wake_outputs=True, transient_s=3.0, error_state=False)
        return True, action_name

    msg = f"No se pudo conmutar red: {detail}"
    set_status("Error AccessPopup", notify_web=True, wake_outputs=True, transient_s=3.0, error_state=True)
    return False, msg


# ==========================================================
# Acciones de energia del sistema
# ==========================================================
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
        web_msg, display_msg, cmd, fallback = (
            "Reiniciando sistema...",
            "REINICIANDO ...",
            SUDO_REBOOT_CMD,
            "Error reboot",
        )
    elif action == "shutdown":
        web_msg, display_msg, cmd, fallback = (
            "Apagando sistema...",
            "APAGANDO ...",
            SUDO_SHUTDOWN_CMD,
            "Error apagado",
        )
    else:
        shutdown_in_progress = False
        return

    push_msg(web_msg)
    set_status(display_msg, notify_web=False, wake_outputs=True, transient_s=3.0)
    draw_big_message(display_msg)
    time.sleep(2)
    shutdown_display()
    led_off_all()

    try:
        proc = safe_run(cmd, timeout=20)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or f"codigo {proc.returncode}").strip())
    except Exception as exc:
        shutdown_in_progress = False
        set_status(fallback, notify_web=True, wake_outputs=True, transient_s=3.0, error_state=True)
        push_msg(f"No se pudo ejecutar {action}: {exc}")
        led_set("red")


# ==========================================================
# Tareas en segundo plano (boton, LED, supervisor)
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
                if not reboot_sent:
                    if held >= BUTTON_LONGPRESS_AP_S:
                        click_times.clear()
                        threading.Thread(target=toggle_ap_wifi, daemon=True).start()
                    elif held >= BUTTON_DEBOUNCE_S:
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

            last_state = state
            time.sleep(0.02)
        except Exception as exc:
            push_msg(f"Error boton: {exc}")
            time.sleep(0.2)


def heartbeat_led_task() -> None:
    global last_led_flash
    while True:
        if shutdown_in_progress:
            led_off_all()
            time.sleep(0.2)
            continue
        if startup_fault_latched:
            led_set("red")
            time.sleep(0.2)
            continue
        if not startup_ready or not outputs_awake():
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
    global startup_ready, next_auto_shot_ms

    mode_banner = "MODO SIMULACION (PC)" if SIMULATION_MODE else "MODO RASPBERRY PI"
    push_msg(f"Iniciando SQC en {mode_banner}")

    ok_display, msg_display = init_display()
    push_msg(msg_display)
    if ok_display:
        draw_center_message("Iniciando SQC...", msg_display, "")

    ok_camera, msg_camera = detect_camera()
    push_msg(msg_camera)
    refresh_network_state()

    if not ok_display:
        latch_startup_fault("display")
    else:
        set_status("Sistema listo", notify_web=True, wake_outputs=True, transient_s=3.0, error_state=False)
        if not ok_camera:
            push_msg("Aviso: sistema iniciado sin camara")

    startup_ready = True
    next_auto_shot_ms = now_ms() + interval_ms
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

            if auto and not shutdown_in_progress and interval_ms > 0 and now_ms() >= next_auto_shot_ms:
                next_auto_shot_ms = now_ms() + interval_ms
                threading.Thread(
                    target=take_photo,
                    kwargs={"source": "auto", "wake_outputs": False},
                    daemon=True,
                ).start()

            time.sleep(0.1)
        except Exception as exc:
            push_msg(f"Supervisor error: {exc}")
            time.sleep(1.0)


# ==========================================================
# Rutas Flask
# ==========================================================
@app.route("/")
def index():
    return render_template("index.html", photo_name=get_latest_photo())


@app.route("/photos/<filename>")
def get_photo(filename):
    PHOTO_FOLDER.mkdir(parents=True, exist_ok=True)
    return send_from_directory(str(PHOTO_FOLDER), filename)


@app.route("/latest_photo")
def latest_photo():
    return jsonify({"photo_name": get_latest_photo()})


@app.route("/api/status")
def api_status():
    return jsonify(
        {
            "simulation": SIMULATION_MODE,
            "network_mode": network_mode,
            "ssid": ssid,
            "ip_addr": ip_addr,
            "auto": auto,
            "interval_min": interval_ms // 60000,
            "exposure_s": exposure_s,
            "night_only": night_only,
            "photo_count": photo_count,
            "camera_available": camera_available,
            "status_line": effective_status_line(),
            "led_color": current_led_color,
            "oled_awake": oled_is_on,
            "oled_lines": oled_lines,
            "latest_photo": get_latest_photo(),
            "solar": solar_schedule.get_status(),
        }
    )


@app.route("/send_message", methods=["POST"])
def send_message():
    data = request.get_json(silent=True) or {}
    incoming = data.get("message")
    if incoming:
        push_msg(str(incoming))
        return jsonify({"ok": True}), 200
    return jsonify({"message": pop_msg()}), 200


@app.route("/settings", methods=["POST"])
def update_settings():
    data = request.get_json(silent=True) or {}
    touch_user_activity()
    changed = apply_runtime_settings(
        tiempo_min=data.get("time"),
        exposure_time=data.get("exposureTime"),
        night_mode=data.get("nightMode"),
    )

    parts = []
    if changed["night_changed"]:
        parts.append(f"Solo noche={'ON' if night_only else 'OFF'}")
    if changed["exposure_changed"]:
        parts.append(f"Exp={exposure_s}s")
    if changed["interval_changed"]:
        parts.append(f"Auto={interval_ms // 60000} min")

    msg = " | ".join(parts) if parts else "Configuracion sin cambios"
    set_status(msg, notify_web=True, wake_outputs=True, transient_s=3.0, error_state=False)
    return jsonify(
        {
            "message": msg,
            "ok": True,
            "nightOnly": night_only,
            "exposureTime": exposure_s,
            "intervalMin": interval_ms // 60000,
        }
    ), 200


@app.route("/action", methods=["POST"])
def action():
    global auto, interval_ms, next_auto_shot_ms

    data = request.get_json(silent=True) or {}
    button = data.get("button")
    tiempo_min = data.get("time")
    exposure_time = data.get("exposureTime")
    night_mode = data.get("nightMode")

    touch_user_activity()
    apply_runtime_settings(
        tiempo_min=tiempo_min,
        exposure_time=exposure_time,
        night_mode=night_mode,
    )

    if button == "Button 1":
        ok, msg, photo_name = take_photo(source="web", wake_outputs=True)
        return jsonify({"message": msg, "ok": ok, "photo_name": photo_name}), 200

    if button == "Button 2":
        auto = True
        try:
            interval_ms = max(1, int(tiempo_min)) * 60 * 1000
        except Exception:
            interval_ms = 5 * 60 * 1000
        next_auto_shot_ms = now_ms() + interval_ms
        msg = f"Auto ON | cada {interval_ms // 60000} min | exp {exposure_s}s | solo noche={night_only}"
        set_status("Modo automatico", notify_web=True, wake_outputs=True, transient_s=3.0, error_state=False)
        push_msg(msg)
        return jsonify({"message": msg, "ok": True}), 200

    if button == "Button 3":
        auto = False
        msg = "Auto OFF (modo manual)"
        set_status("Modo manual", notify_web=True, wake_outputs=True, transient_s=3.0, error_state=False)
        return jsonify({"message": msg, "ok": True}), 200

    if button == "Shutdown":
        threading.Thread(target=system_power_action, args=("shutdown",), daemon=True).start()
        return jsonify({"message": "Solicitud de apagado enviada...", "ok": True}), 200

    if button == "Reboot":
        threading.Thread(target=system_power_action, args=("reboot",), daemon=True).start()
        return jsonify({"message": "Solicitud de reinicio enviada...", "ok": True}), 200

    return jsonify({"message": "Accion desconocida", "ok": False}), 200


# ==========================================================
# Main
# ==========================================================
if __name__ == "__main__":
    try:
        init_gpio()
        threading.Thread(target=supervisor_task, daemon=True).start()
        threading.Thread(target=heartbeat_led_task, daemon=True).start()
        threading.Thread(target=button_task, daemon=True).start()

        print("=" * 60)
        print(f"SQC LabSens iniciado | Modo: {'SIMULACION PC' if SIMULATION_MODE else 'RASPBERRY PI'}")
        print("Abre en tu navegador: http://127.0.0.1:5001")
        print("=" * 60)
        app.run(host="0.0.0.0", port=5001, debug=False, use_reloader=False)
    finally:
        try:
            shutdown_display()
            led_off_all()
        finally:
            if not SIMULATION_MODE and HAS_GPIO:
                GPIO.cleanup()