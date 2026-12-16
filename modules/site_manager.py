from __future__ import annotations

import json
import math
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

DURATION_PRESETS: dict[str, dict[str, Any]] = {
    "test": {
        "label": "Solo pruebas (dia/noche)",
        "days": None,
        "default_night_only": False,
        "suffix": "pruebas",
    },
    "1_night": {
        "label": "1 noche (24 h)",
        "days": 1,
        "default_night_only": True,
        "suffix": "1noche",
    },
    "1_week": {
        "label": "1 semana (7 dias)",
        "days": 7,
        "default_night_only": True,
        "suffix": "1semana",
    },
    "continuous": {
        "label": "Continuo / Indefinido",
        "days": None,
        "default_night_only": True,
        "suffix": "continuo",
    },
}


def slugify(text: str) -> str:
    norm = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", norm).strip("_").lower()
    return cleaned or "sitio_sqc"


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Distancia en metros entre dos coordenadas geograficas."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


class SiteManager:
    """Gestiona sitios visitados (sites.json), campana activa (campaign.json) y sqc_config.json."""

    def __init__(self, config_dir: Path, photo_root: Path) -> None:
        self.config_dir = Path(config_dir)
        self.photo_root = Path(photo_root)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.photo_root.mkdir(parents=True, exist_ok=True)

        self.sqc_config_path = self.config_dir / "sqc_config.json"
        self.sites_path = self.config_dir / "sites.json"
        self.campaign_path = self.config_dir / "campaign.json"

        self._ensure_initialized()

    def _read_json(self, path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default

    def _write_json(self, path: Path, data: Any) -> None:
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    def _ensure_initialized(self) -> None:
        base_cfg = self._read_json(
            self.sqc_config_path,
            {
                "site_name": "LabSens PUCV - Valparaiso",
                "latitude": -33.0446,
                "longitude": -71.6126,
                "elevation_m": 20.0,
                "solar_threshold_deg": -18.0,
            },
        )
        if not self.sqc_config_path.exists():
            self._write_json(self.sqc_config_path, base_cfg)

        sites = self._read_json(self.sites_path, [])
        if not isinstance(sites, list) or not sites:
            now_iso = datetime.now(timezone.utc).isoformat()
            sites = [
                {
                    "id": slugify(base_cfg.get("site_name", "labsens_pucv")),
                    "name": base_cfg.get("site_name", "LabSens PUCV - Valparaiso"),
                    "latitude": float(base_cfg.get("latitude", -33.0446)),
                    "longitude": float(base_cfg.get("longitude", -71.6126)),
                    "elevation_m": float(base_cfg.get("elevation_m", 20.0)),
                    "visits": 1,
                    "created_utc": now_iso,
                    "last_visited_utc": now_iso,
                }
            ]
            self._write_json(self.sites_path, sites)

        campaign = self._read_json(self.campaign_path, None)
        if not isinstance(campaign, dict) or not campaign.get("folder_name"):
            first = sites[0]
            now = datetime.now(timezone.utc)
            default_campaign = {
                "site_id": first["id"],
                "site_name": first["name"],
                "latitude": first["latitude"],
                "longitude": first["longitude"],
                "elevation_m": first["elevation_m"],
                "duration_mode": "test",
                "duration_label": DURATION_PRESETS["test"]["label"],
                "folder_name": f"{first['id']}_{now.strftime('%Y%m%d')}_pruebas",
                "started_utc": now.isoformat(),
                "ends_utc": None,
                "gps_source": "config",
                "notes": "Sesion inicial",
            }
            self._write_json(self.campaign_path, default_campaign)

    def list_sites(self) -> list[dict[str, Any]]:
        sites = self._read_json(self.sites_path, [])
        return sites if isinstance(sites, list) else []

    def get_active_campaign(self) -> dict[str, Any]:
        camp = self._read_json(self.campaign_path, {})
        if isinstance(camp, dict):
            camp = dict(camp)
            camp["expired"] = self.is_campaign_expired(camp)
        return camp

    def get_active_photo_dir(self) -> Path:
        camp = self._read_json(self.campaign_path, {})
        folder = camp.get("folder_name") if isinstance(camp, dict) else ""
        target = (self.photo_root / folder) if folder else self.photo_root
        target.mkdir(parents=True, exist_ok=True)
        return target

    def is_campaign_expired(self, camp: Optional[dict[str, Any]] = None) -> bool:
        c = camp if camp is not None else self._read_json(self.campaign_path, {})
        ends_iso = c.get("ends_utc") if isinstance(c, dict) else None
        if not ends_iso:
            return False
        try:
            ends_dt = datetime.fromisoformat(ends_iso)
            if ends_dt.tzinfo is None:
                ends_dt = ends_dt.replace(tzinfo=timezone.utc)
            return datetime.now(timezone.utc) >= ends_dt
        except Exception:
            return False

    def check_location(self, lat: float, lon: float, radius_m: float = 500.0) -> dict[str, Any]:
        """Comprueba si unas coordenadas corresponden a un sitio ya visitado (< radius_m)."""
        sites = self.list_sites()
        best_site: Optional[dict[str, Any]] = None
        best_dist: Optional[float] = None

        for s in sites:
            try:
                d = haversine_m(lat, lon, float(s["latitude"]), float(s["longitude"]))
            except Exception:
                continue
            if best_dist is None or d < best_dist:
                best_dist = d
                best_site = s

        matched = bool(best_site is not None and best_dist is not None and best_dist <= radius_m)
        return {
            "matched": matched,
            "radius_m": radius_m,
            "distance_m": round(best_dist, 1) if best_dist is not None else None,
            "site": best_site if matched else None,
            "nearest_site": best_site,
        }

    def activate_campaign(
        self,
        *,
        site_name: str,
        latitude: float,
        longitude: float,
        elevation_m: float = 0.0,
        duration_mode: str = "test",
        site_id: Optional[str] = None,
        gps_source: str = "manual",
        notes: str = "",
        threshold_deg: Optional[float] = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        clean_name = str(site_name).strip() or f"Sitio {latitude:.3f}, {longitude:.3f}"
        mode = duration_mode if duration_mode in DURATION_PRESETS else "test"
        preset = DURATION_PRESETS[mode]

        sites = self.list_sites()
        target_site: Optional[dict[str, Any]] = None

        if site_id:
            target_site = next((s for s in sites if s.get("id") == site_id), None)

        if target_site is None:
            check = self.check_location(latitude, longitude, radius_m=500.0)
            if check["matched"] and check["site"] is not None:
                matched_id = check["site"]["id"]
                if slugify(clean_name) == matched_id or clean_name == check["site"]["name"]:
                    target_site = next((s for s in sites if s.get("id") == matched_id), None)

        if target_site is not None:
            target_site["name"] = clean_name
            target_site["latitude"] = round(float(latitude), 6)
            target_site["longitude"] = round(float(longitude), 6)
            target_site["elevation_m"] = round(float(elevation_m), 1)
            target_site["visits"] = int(target_site.get("visits", 1)) + 1
            target_site["last_visited_utc"] = now_iso
            resolved_id = target_site["id"]
            is_new_site = False
        else:
            base_id = slugify(clean_name)
            existing_ids = {s.get("id") for s in sites}
            resolved_id = base_id
            idx = 2
            while resolved_id in existing_ids:
                resolved_id = f"{base_id}_{idx}"
                idx += 1

            target_site = {
                "id": resolved_id,
                "name": clean_name,
                "latitude": round(float(latitude), 6),
                "longitude": round(float(longitude), 6),
                "elevation_m": round(float(elevation_m), 1),
                "visits": 1,
                "created_utc": now_iso,
                "last_visited_utc": now_iso,
            }
            sites.append(target_site)
            is_new_site = True

        self._write_json(self.sites_path, sites)

        # Sincronizar config/sqc_config.json para SolarSchedule y compatibilidad
        sqc_cfg = self._read_json(self.sqc_config_path, {})
        if not isinstance(sqc_cfg, dict):
            sqc_cfg = {}
        sqc_cfg["site_name"] = clean_name
        sqc_cfg["latitude"] = round(float(latitude), 6)
        sqc_cfg["longitude"] = round(float(longitude), 6)
        sqc_cfg["elevation_m"] = round(float(elevation_m), 1)
        if threshold_deg is not None:
            sqc_cfg["solar_threshold_deg"] = float(threshold_deg)
        elif "solar_threshold_deg" not in sqc_cfg:
            sqc_cfg["solar_threshold_deg"] = -18.0
        self._write_json(self.sqc_config_path, sqc_cfg)

        # Crear carpeta de campana y calcular vencimiento
        folder_name = f"{resolved_id}_{now.strftime('%Y%m%d_%H%M')}_{preset['suffix']}"
        (self.photo_root / folder_name).mkdir(parents=True, exist_ok=True)

        ends_utc = (now + timedelta(days=preset["days"])).isoformat() if preset["days"] else None
        campaign = {
            "site_id": resolved_id,
            "site_name": clean_name,
            "latitude": round(float(latitude), 6),
            "longitude": round(float(longitude), 6),
            "elevation_m": round(float(elevation_m), 1),
            "duration_mode": mode,
            "duration_label": preset["label"],
            "default_night_only": bool(preset["default_night_only"]),
            "folder_name": folder_name,
            "started_utc": now_iso,
            "ends_utc": ends_utc,
            "gps_source": gps_source,
            "notes": str(notes or "").strip(),
            "is_new_site": is_new_site,
            "expired": False,
        }
        self._write_json(self.campaign_path, campaign)
        return campaign