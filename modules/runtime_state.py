from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_STATE: dict[str, Any] = {
    "auto": False,
    "interval_min": 5,
    "exposure_s": 10,
    "night_only": False,
    "shoot_now": True,
    "updated_utc": None,
}


class RuntimeStateStore:
    """Persiste de forma atomica el estado operativo en config/runtime_state.json."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def load(self) -> dict[str, Any]:
        with self._lock:
            state = dict(DEFAULT_STATE)
            if not self.path.exists():
                return state
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state["auto"] = bool(loaded.get("auto", False))
                    state["interval_min"] = max(1, int(loaded.get("interval_min", 5)))
                    state["exposure_s"] = max(1, int(loaded.get("exposure_s", 10)))
                    state["night_only"] = bool(loaded.get("night_only", False))
                    state["shoot_now"] = bool(loaded.get("shoot_now", True))
                    state["updated_utc"] = loaded.get("updated_utc")
            except Exception:
                pass
            return state

    def save(
        self,
        *,
        auto: bool,
        interval_min: int,
        exposure_s: int,
        night_only: bool,
        shoot_now: bool = True,
    ) -> dict[str, Any]:
        payload = {
            "auto": bool(auto),
            "interval_min": max(1, int(interval_min)),
            "exposure_s": max(1, int(exposure_s)),
            "night_only": bool(night_only),
            "shoot_now": bool(shoot_now),
            "updated_utc": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            tmp_path = self.path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp_path.replace(self.path)
        return payload