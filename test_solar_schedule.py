from datetime import datetime, time as dt_time
from zoneinfo import ZoneInfo

from modules.solar_schedule import SolarSchedule


def old_hardcoded_allows_photo(dt_local: datetime) -> bool:
    """Replica la regla vieja fija de app_labsens.py (bloqueaba de 06:00 a 20:30)."""
    now_t = dt_local.time()
    is_day = dt_time(6, 0, 0) <= now_t <= dt_time(20, 30, 0)
    return not is_day


def main() -> None:
    schedule = SolarSchedule()
    local_tz = ZoneInfo(schedule.config.display_timezone)

    print("=" * 78)
    print(f"SQC - PRUEBA MODULO ASTRONOMICO ({schedule.config.site_name})")
    print(f"Coords: lat={schedule.config.latitude}, lon={schedule.config.longitude} | Umbral: {schedule.config.sun_elevation_threshold_deg}°")
    print("=" * 78)

    # 1. Estado en tiempo real (AHORA)
    now_status = schedule.get_status()
    print("\n[1] ESTADO ACTUAL:")
    print(f"  Hora UTC   : {now_status['utc_iso']}")
    print(f"  Hora Chile : {now_status['local_iso']}")
    print(f"  Elev. Sol  : {now_status['sun_elevation_deg']}° ({now_status['phase']})")
    print(f"  Solo Noche : {'PERMITIDO DISPARAR' if now_status['capture_allowed'] else 'BLOQUEADO (hay luz solar)'}")

    # 2. Comparacion anual: Regla vieja fija (06:00-20:30) vs Astral en UTC
    print("\n[2] COMPARACION VERANO VS INVIERNO (Regla vieja fija vs. Astral UTC):")
    test_cases = [
        ("Invierno (Jun) 19:30", datetime(2026, 6, 21, 19, 30, tzinfo=local_tz)),
        ("Invierno (Jun) 06:30", datetime(2026, 6, 21, 6, 30, tzinfo=local_tz)),
        ("Verano   (Dic) 21:00", datetime(2026, 12, 21, 21, 0, tzinfo=local_tz)),
        ("Verano   (Dic) 22:45", datetime(2026, 12, 21, 22, 45, tzinfo=local_tz)),
        ("Verano   (Dic) 05:30", datetime(2026, 12, 21, 5, 30, tzinfo=local_tz)),
    ]

    header = f"{'Escenario':<22} | {'Sol':>7} | {'Fase cielo':<22} | {'Viejo':<9} | {'Nuevo UTC':<9}"
    print("-" * len(header))
    print(header)
    print("-" * len(header))

    for label, dt_local in test_cases:
        st = schedule.get_status(dt_local)
        old_ok = old_hardcoded_allows_photo(dt_local)
        old_txt = "DISPARA" if old_ok else "BLOQUEA"
        new_txt = "DISPARA" if st["capture_allowed"] else "BLOQUEA"
        mark = " <-- CORREGIDO" if old_ok != st["capture_allowed"] else ""
        print(f"{label:<22} | {st['sun_elevation_deg']:>6.1f}° | {st['phase']:<22} | {old_txt:<9} | {new_txt:<9}{mark}")


if __name__ == "__main__":
    main()