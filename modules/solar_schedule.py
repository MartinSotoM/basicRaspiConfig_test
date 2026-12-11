from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from astral import Observer
from astral.sun import elevation as sun_elevation

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "sqc_config.json"


@dataclass(frozen=True)
class SolarConfig:
    site_name: str
    latitude: float
    longitude: float
    elevation_m: float
    display_timezone: str
    sun_elevation_threshold_deg: float


def load_solar_config(config_path: Optional[Path | str] = None) -> SolarConfig:
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    return SolarConfig(
        site_name=str(data.get("site_name", "LabSens")),
        latitude=float(data["latitude"]),
        longitude=float(data["longitude"]),
        elevation_m=float(data.get("elevation_m", 0.0)),
        display_timezone=str(data.get("display_timezone", "America/Santiago")),
        sun_elevation_threshold_deg=float(data.get("sun_elevation_threshold_deg", -18.0)),
    )


def classify_sky_phase(elev_deg: float) -> str:
    if elev_deg > 0.0:
        return "Dia"
    if elev_deg > -6.0:
        return "Crepusculo civil"
    if elev_deg > -12.0:
        return "Crepusculo nautico"
    if elev_deg > -18.0:
        return "Crepusculo astronomico"
    return "Noche astronomica"


class SolarSchedule:
    """Calcula en UTC puro si el cielo esta suficientemente oscuro para capturar."""

    def __init__(self, config: Optional[SolarConfig] = None, config_path: Optional[Path | str] = None):
        self.config = config or load_solar_config(config_path)
        self.observer = Observer(
            latitude=self.config.latitude,
            longitude=self.config.longitude,
            elevation=self.config.elevation_m,
        )
        self.local_tz = ZoneInfo(self.config.display_timezone)

    def _to_utc(self, dt: Optional[datetime] = None) -> datetime:
        if dt is None:
            return datetime.now(timezone.utc)
        if dt.tzinfo is None:
            raise ValueError("La fecha/hora debe incluir zona horaria (ej. timezone.utc).")
        return dt.astimezone(timezone.utc)

    def get_sun_elevation(self, dt: Optional[datetime] = None) -> float:
        dt_utc = self._to_utc(dt)
        return float(sun_elevation(self.observer, dateandtime=dt_utc))

    def is_night_for_capture(self, dt: Optional[datetime] = None) -> bool:
        """Retorna True si el Sol esta en o bajo el umbral configurado (apto para fotos)."""
        return self.get_sun_elevation(dt) <= self.config.sun_elevation_threshold_deg

    def is_daytime(self, dt: Optional[datetime] = None) -> bool:
        """Equivalente directo para reemplazar el is_daytime() fijo de app_labsens.py."""
        return not self.is_night_for_capture(dt)

    def get_status(self, dt: Optional[datetime] = None) -> dict[str, object]:
        dt_utc = self._to_utc(dt)
        dt_local = dt_utc.astimezone(self.local_tz)
        elev = self.get_sun_elevation(dt_utc)
        capture_allowed = elev <= self.config.sun_elevation_threshold_deg

        return {
            "site_name": self.config.site_name,
            "utc_iso": dt_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "local_iso": dt_local.strftime("%Y-%m-%d %H:%M:%S %Z"),
            "sun_elevation_deg": round(elev, 2),
            "threshold_deg": self.config.sun_elevation_threshold_deg,
            "phase": classify_sky_phase(elev),
            "capture_allowed": capture_allowed,
        }