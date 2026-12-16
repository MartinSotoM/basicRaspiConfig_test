from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from astral import Observer
from astral.sun import dawn, dusk, elevation, sunset

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "sqc_config.json"

DEFAULT_CONFIG = {
    "site_name": "LabSens PUCV - Valparaiso",
    "latitude": -33.0446,
    "longitude": -71.6126,
    "elevation_m": 20.0,
    "solar_threshold_deg": -18.0,
}


class SolarSchedule:
    """Calcula elevacion solar, puesta de sol y cuentas regresivas a noche astronomica (-18 deg) en UTC."""

    def __init__(self, config_path: Optional[Path] = None) -> None:
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        self.config = dict(DEFAULT_CONFIG)
        self.observer = Observer(
            latitude=self.config["latitude"],
            longitude=self.config["longitude"],
            elevation=self.config["elevation_m"],
        )
        self.reload_config()

    def reload_config(self) -> dict[str, Any]:
        cfg = dict(DEFAULT_CONFIG)
        if self.config_path.exists():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg.update(loaded)
            except Exception:
                pass

        self.config = {
            "site_name": str(cfg.get("site_name", DEFAULT_CONFIG["site_name"])),
            "latitude": float(cfg.get("latitude", DEFAULT_CONFIG["latitude"])),
            "longitude": float(cfg.get("longitude", DEFAULT_CONFIG["longitude"])),
            "elevation_m": float(cfg.get("elevation_m", DEFAULT_CONFIG["elevation_m"])),
            "solar_threshold_deg": float(cfg.get("solar_threshold_deg", DEFAULT_CONFIG["solar_threshold_deg"])),
        }
        self.observer = Observer(
            latitude=self.config["latitude"],
            longitude=self.config["longitude"],
            elevation=self.config["elevation_m"],
        )
        return dict(self.config)

    def _classify_phase(self, elev_deg: float, threshold_deg: float) -> str:
        if elev_deg > 0.0:
            return "Dia"
        if elev_deg > -6.0:
            return "Crepusculo Civil"
        if elev_deg > -12.0:
            return "Crepusculo Nautico"
        if elev_deg > threshold_deg:
            return "Crepusculo Astronomico"
        return "Noche Astronomica"

    def _find_upcoming_events(self, now_utc: datetime, threshold_deg: float) -> dict[str, Optional[datetime]]:
        """Escanea [-1, 0, +1, +2] dias UTC para evitar cortes de medianoche en Sudamerica."""
        depression = abs(float(threshold_deg))
        sunsets: list[datetime] = []
        dusks: list[datetime] = []
        dawns: list[datetime] = []

        for delta in (-1, 0, 1, 2):
            day = (now_utc + timedelta(days=delta)).date()
            try:
                sunsets.append(sunset(self.observer, date=day, tzinfo=timezone.utc))
            except Exception:
                pass
            try:
                dusks.append(dusk(self.observer, date=day, depression=depression, tzinfo=timezone.utc))
            except Exception:
                pass
            try:
                dawns.append(dawn(self.observer, date=day, depression=depression, tzinfo=timezone.utc))
            except Exception:
                pass

        sunsets.sort()
        dusks.sort()
        dawns.sort()

        next_sunset = next((t for t in sunsets if t > now_utc), None)
        next_dusk = next((t for t in dusks if t > now_utc), None)
        next_dawn = next((t for t in dawns if t > now_utc), None)

        return {
            "next_sunset": next_sunset,
            "next_astro_night": next_dusk,
            "next_astro_dawn": next_dawn,
        }

    def get_status(self, now_utc: Optional[datetime] = None) -> dict[str, Any]:
        now = now_utc or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        else:
            now = now.astimezone(timezone.utc)

        threshold = float(self.config["solar_threshold_deg"])
        elev = float(elevation(self.observer, dateandtime=now))
        capture_allowed = elev <= threshold
        phase = self._classify_phase(elev, threshold)

        events = self._find_upcoming_events(now, threshold)
        next_sunset = events["next_sunset"]
        next_night = events["next_astro_night"]
        next_dawn = events["next_astro_dawn"]

        seconds_to_sunset = int((next_sunset - now).total_seconds()) if next_sunset else None
        seconds_to_night = 0 if capture_allowed else (int((next_night - now).total_seconds()) if next_night else None)
        seconds_to_dawn = int((next_dawn - now).total_seconds()) if next_dawn else None

        # True si todavia falta la puesta de sol antes de llegar a los -18 grados de hoy
        sunset_before_night = bool(
            not capture_allowed
            and next_sunset is not None
            and next_night is not None
            and next_sunset < next_night
        )

        return {
            "site_name": self.config["site_name"],
            "latitude": round(self.config["latitude"], 6),
            "longitude": round(self.config["longitude"], 6),
            "elevation_m": round(self.config["elevation_m"], 1),
            "threshold_deg": threshold,
            "utc_iso": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "sun_elevation_deg": round(elev, 2),
            "phase": phase,
            "capture_allowed": capture_allowed,
            "next_sunset_iso": next_sunset.isoformat() if next_sunset else None,
            "next_astro_night_iso": next_night.isoformat() if next_night else None,
            "next_astro_dawn_iso": next_dawn.isoformat() if next_dawn else None,
            "seconds_to_sunset": seconds_to_sunset,
            "seconds_to_astro_night": seconds_to_night,
            "seconds_to_astro_dawn": seconds_to_dawn,
            "sunset_before_night": sunset_before_night,
        }