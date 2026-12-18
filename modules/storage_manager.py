from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

RAW_EXTS = {".cr2", ".cr3", ".raw", ".dng"}
JPG_EXTS = {".jpg", ".jpeg", ".png"}
EST_RAW_MB = 25.0  # ~25 MB por captura (RAW + preview JPG)


class StorageManager:
    """Monitorea espacio del SSD, gestiona campañas en fotos/, exporta ZIP y valida borrado seguro."""

    def __init__(
        self,
        photo_root: Path,
        downloads_log_path: Path,
        *,
        warn_gb: float = 10.0,
        critical_gb: float = 5.0,
        min_free_gb: float = 1.0,
    ) -> None:
        self.photo_root = Path(photo_root)
        self.downloads_log_path = Path(downloads_log_path)
        self.warn_gb = float(warn_gb)
        self.critical_gb = float(critical_gb)
        self.min_free_gb = float(min_free_gb)

        self.photo_root.mkdir(parents=True, exist_ok=True)
        self.downloads_log_path.parent.mkdir(parents=True, exist_ok=True)
        self._zip_tmp_dir = Path(tempfile.gettempdir()) / "sqc_zips"
        self._zip_tmp_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    # ----------------------------------------------------------
    # Registro de descargas/respaldos confirmados
    # ----------------------------------------------------------
    def _read_downloads_log(self) -> dict[str, Any]:
        if not self.downloads_log_path.exists():
            return {}
        try:
            data = json.loads(self.downloads_log_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_downloads_log(self, data: dict[str, Any]) -> None:
        tmp = self.downloads_log_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.downloads_log_path)

    def mark_downloaded(self, folder_name: str, mode: str) -> None:
        with self._lock:
            log = self._read_downloads_log()
            log[folder_name] = {
                "last_download_utc": datetime.now(timezone.utc).isoformat(),
                "mode": mode,
            }
            self._write_downloads_log(log)

    def clear_download_record(self, folder_name: str) -> None:
        with self._lock:
            log = self._read_downloads_log()
            if folder_name in log:
                del log[folder_name]
                self._write_downloads_log(log)

    # ----------------------------------------------------------
    # Uso real del SSD / disco donde vive fotos/
    # ----------------------------------------------------------
    def get_disk_status(self) -> dict[str, Any]:
        self.photo_root.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(self.photo_root)
        gb = 1024.0 ** 3
        total_gb = usage.total / gb
        used_gb = usage.used / gb
        free_gb = usage.free / gb
        used_pct = (usage.used / usage.total * 100.0) if usage.total > 0 else 0.0

        usable_mb = max(0.0, (free_gb - self.min_free_gb) * 1024.0)
        est_photos_left = int(usable_mb // EST_RAW_MB)

        if free_gb < self.min_free_gb:
            level = "full"
            alert_msg = (
                f"SSD SIN ESPACIO ({free_gb:.2f} GB libres < {self.min_free_gb:.0f} GB). "
                "Capturas pausadas para proteger el sistema operativo. Extrae y libera espacio en Galería."
            )
        elif free_gb < self.critical_gb:
            level = "critical"
            alert_msg = (
                f"ALERTA SSD: quedan solo {free_gb:.2f} GB libres (umbral {self.critical_gb:.0f} GB). "
                "Descarga las fotos en Galería y usa Borrado Seguro."
            )
        elif free_gb < self.warn_gb:
            level = "warn"
            alert_msg = f"Espacio bajo en SSD: {free_gb:.2f} GB libres (~{est_photos_left} fotos RAW restantes)."
        else:
            level = "ok"
            alert_msg = ""

        return {
            "total_gb": round(total_gb, 2),
            "used_gb": round(used_gb, 2),
            "free_gb": round(free_gb, 2),
            "used_pct": round(used_pct, 1),
            "est_photos_left": est_photos_left,
            "warn_gb": self.warn_gb,
            "critical_gb": self.critical_gb,
            "min_free_gb": self.min_free_gb,
            "level": level,  # ok / warn / critical / full
            "can_capture": free_gb >= self.min_free_gb,
            "alert_msg": alert_msg,
        }

    def can_capture(self) -> tuple[bool, str]:
        st = self.get_disk_status()
        if st["can_capture"]:
            return True, ""
        return False, st["alert_msg"]

    # ----------------------------------------------------------
    # Validacion segura de rutas y listado de campañas/fotos
    # ----------------------------------------------------------
    def resolve_safe_folder(self, folder_name: str) -> Optional[Path]:
        name = str(folder_name or "").strip()
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            return None
        candidate = (self.photo_root / name).resolve()
        root_resolved = self.photo_root.resolve()
        if candidate.parent != root_resolved or not candidate.exists() or not candidate.is_dir():
            return None
        return candidate

    def resolve_safe_file(self, relpath: str) -> Optional[Path]:
        clean = str(relpath or "").strip().lstrip("/\\")
        if not clean:
            return None
        candidate = (self.photo_root / clean).resolve()
        root_resolved = self.photo_root.resolve()
        try:
            candidate.relative_to(root_resolved)
        except ValueError:
            return None
        if not candidate.exists() or not candidate.is_file():
            return None
        return candidate

    def list_campaigns(self, active_folder_name: str = "") -> list[dict[str, Any]]:
        self.photo_root.mkdir(parents=True, exist_ok=True)
        downloads = self._read_downloads_log()
        now_ts = time.time()
        campaigns: list[dict[str, Any]] = []

        for entry in self.photo_root.iterdir():
            if not entry.is_dir():
                continue

            raw_count = 0
            jpg_count = 0
            other_count = 0
            total_bytes = 0
            oldest_mtime: Optional[float] = None
            newest_mtime: Optional[float] = None

            for f in entry.iterdir():
                if not f.is_file():
                    continue
                try:
                    st = f.stat()
                except Exception:
                    continue
                total_bytes += st.st_size
                ext = f.suffix.lower()
                if ext in RAW_EXTS:
                    raw_count += 1
                elif ext in JPG_EXTS:
                    jpg_count += 1
                else:
                    other_count += 1

                if oldest_mtime is None or st.st_mtime < oldest_mtime:
                    oldest_mtime = st.st_mtime
                if newest_mtime is None or st.st_mtime > newest_mtime:
                    newest_mtime = st.st_mtime

            dir_mtime = newest_mtime or entry.stat().st_mtime
            age_ref = oldest_mtime or entry.stat().st_mtime
            age_days = max(0.0, (now_ts - age_ref) / 86400.0)
            file_count = raw_count + jpg_count + other_count

            dl_info = downloads.get(entry.name)
            last_dl = dl_info.get("last_download_utc") if isinstance(dl_info, dict) else None
            dl_mode = dl_info.get("mode") if isinstance(dl_info, dict) else None

            campaigns.append(
                {
                    "folder_name": entry.name,
                    "is_active": entry.name == active_folder_name,
                    "file_count": file_count,
                    "raw_count": raw_count,
                    "jpg_count": jpg_count,
                    "size_bytes": total_bytes,
                    "size_mb": round(total_bytes / (1024.0 ** 2), 2),
                    "age_days": round(age_days, 1),
                    "weekly_due": bool(file_count > 0 and age_days >= 7.0),
                    "updated_utc": datetime.fromtimestamp(dir_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                    "downloaded": bool(last_dl),
                    "last_download_utc": last_dl,
                    "last_download_mode": dl_mode,
                    "_sort_ts": dir_mtime,
                }
            )

        campaigns.sort(key=lambda c: (not c["is_active"], -c["_sort_ts"]))
        for c in campaigns:
            c.pop("_sort_ts", None)
        return campaigns

    def list_campaign_photos(self, folder_name: str) -> Optional[list[dict[str, Any]]]:
        folder = self.resolve_safe_folder(folder_name)
        if folder is None:
            return None

        # Agrupar por nombre base (para enlazar .jpg de vista previa con su .cr2 cientifico)
        grouped: dict[str, dict[str, Any]] = {}
        for f in folder.iterdir():
            if not f.is_file():
                continue
            ext = f.suffix.lower()
            if ext not in RAW_EXTS and ext not in JPG_EXTS:
                continue
            try:
                st = f.stat()
            except Exception:
                continue

            stem = f.stem
            item = grouped.setdefault(
                stem,
                {
                    "stem": stem,
                    "preview_rel": None,
                    "preview_name": None,
                    "preview_mb": 0.0,
                    "raw_rel": None,
                    "raw_name": None,
                    "raw_mb": 0.0,
                    "mtime": st.st_mtime,
                    "taken_utc": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                },
            )
            rel = f"{folder.name}/{f.name}"
            if ext in JPG_EXTS:
                item["preview_rel"] = rel
                item["preview_name"] = f.name
                item["preview_mb"] = round(st.st_size / (1024.0 ** 2), 2)
            elif ext in RAW_EXTS:
                item["raw_rel"] = rel
                item["raw_name"] = f.name
                item["raw_mb"] = round(st.st_size / (1024.0 ** 2), 2)
            if st.st_mtime > item["mtime"]:
                item["mtime"] = st.st_mtime
                item["taken_utc"] = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        items = sorted(grouped.values(), key=lambda x: -x["mtime"])
        for it in items:
            it.pop("mtime", None)
        return items

    # ----------------------------------------------------------
    # Empaquetado ZIP temporal y borrado seguro
    # ----------------------------------------------------------
    def _cleanup_old_zips(self, max_age_s: int = 1800) -> None:
        cutoff = time.time() - max_age_s
        for p in self._zip_tmp_dir.glob("*.zip"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
            except Exception:
                pass

    def build_campaign_zip(self, folder_name: str, *, mode: str = "all") -> tuple[Optional[Path], Optional[str], str]:
        """Crea un ZIP temporal en disco (sin saturar RAM) y devuelve (ruta_zip, nombre_descarga, error)."""
        folder = self.resolve_safe_folder(folder_name)
        if folder is None:
            return None, None, "Carpeta de campaña no encontrada."

        self._cleanup_old_zips()
        clean_mode = "jpg" if mode == "jpg" else "all"

        files: list[Path] = []
        for f in sorted(folder.iterdir()):
            if not f.is_file():
                continue
            ext = f.suffix.lower()
            if clean_mode == "jpg" and ext not in JPG_EXTS:
                continue
            files.append(f)

        if not files:
            return None, None, "No hay archivos disponibles para descargar en este modo."

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        download_name = f"{folder.name}_{clean_mode}_{stamp}.zip"
        tmp_zip = self._zip_tmp_dir / download_name

        # RAW y JPG ya vienen comprimidos: ZIP_STORED es mucho mas rapido y usa poca CPU en Pi 5
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_STORED) as zf:
            for f in files:
                zf.write(f, arcname=f"{folder.name}/{f.name}")

        self.mark_downloaded(folder.name, clean_mode)
        return tmp_zip, download_name, ""

    def purge_campaign(self, folder_name: str, *, confirmed: bool = False) -> tuple[bool, str, float]:
        """Elimina una carpeta de campaña solo con confirmacion explicita y devuelve MB liberados."""
        if not confirmed:
            return False, "Debes confirmar explícitamente que ya respaldaste los archivos antes de borrar.", 0.0

        folder = self.resolve_safe_folder(folder_name)
        if folder is None:
            return False, "Carpeta de campaña no encontrada.", 0.0

        freed_bytes = 0
        for f in folder.rglob("*"):
            if f.is_file():
                try:
                    freed_bytes += f.stat().st_size
                except Exception:
                    pass

        try:
            shutil.rmtree(folder)
            self.clear_download_record(folder_name)
            freed_mb = round(freed_bytes / (1024.0 ** 2), 2)
            return True, f"Borrado seguro completado en '{folder_name}' ({freed_mb} MB liberados).", freed_mb
        except Exception as exc:
            return False, f"Error eliminando '{folder_name}': {exc}", 0.0