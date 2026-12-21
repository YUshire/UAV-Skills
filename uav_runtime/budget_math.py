"""Pure nominal battery-reserve and default-altitude arithmetic."""

RESERVE_BATTERY_PERCENT = 20
DEFAULT_REF_ALT_M = 50.0


def effective_altitude_m(max_altitude: float, flight_alt: float | None = None,
                         ref_alt_m: float = DEFAULT_REF_ALT_M) -> float:
    """Data-construction altitude rule: min(ref_alt_m, max_altitude) unless explicitly specified."""
    if flight_alt is not None:
        return flight_alt
    return min(ref_alt_m, max_altitude)


def available_range_m(flight_remain: float, battery_level: float,
                      reserve_percent: float = RESERVE_BATTERY_PERCENT) -> float:
    return flight_remain * (1 - reserve_percent / battery_level)


def available_time_s(max_endurance: float, battery_level: float,
                     reserve_percent: float = RESERVE_BATTERY_PERCENT) -> float:
    """max_endurance is full-charge endurance in minutes, battery_level a percent."""
    return max_endurance * 60 * (battery_level - reserve_percent) / 100


MAX_SPEED_TOKENS = frozenset({"max", "max_speed", "full", "full_speed"})
SLOW_SPEED_TOKENS = frozenset({"slow", "slow_speed", "low", "low_speed"})
CRUISE_SPEED_TOKENS = frozenset({"cruise", "cruise_speed", "normal"})
SLOW_SPEED_RATIO = 0.5


def is_max_speed_token(value) -> bool:
    return isinstance(value, str) and value.strip().lower() in MAX_SPEED_TOKENS


def is_slow_speed_token(value) -> bool:
    return isinstance(value, str) and value.strip().lower() in SLOW_SPEED_TOKENS


def is_cruise_speed_token(value) -> bool:
    return isinstance(value, str) and value.strip().lower() in CRUISE_SPEED_TOKENS


def cruise_speed_for_uav(rec: dict) -> float | None:
    cs = rec.get("cruise_speed")
    if isinstance(cs, (int, float)) and not isinstance(cs, bool) and cs > 0:
        return round(float(cs), 3)
    return None


def slow_speed_for_uav(rec: dict) -> float:
    """Resolve qualitative 'slow' speed as 0.5 * cruise_speed (strictly below cruise)."""
    cs = rec.get("cruise_speed")
    if isinstance(cs, (int, float)) and not isinstance(cs, bool) and cs > 0:
        return round(float(cs) * SLOW_SPEED_RATIO, 2)
    ms = rec.get("max_speed")
    if isinstance(ms, (int, float)) and not isinstance(ms, bool) and ms > 0:
        return round(float(ms) * 0.3, 2)
    return 0.6
