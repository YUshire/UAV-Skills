#!/usr/bin/env python3
"""Generate a boundary or parallel sweep route from a geographic area."""

import argparse
import json
import math


EARTH_RADIUS_M = 6_371_008.8
MAX_WAYPOINTS = 10_000
# Accept boundary waypoints exported by older clients at eight decimal places.
ENTRY_TOLERANCE_M = 0.001


def finite(value, name):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return value


def coordinates(lon, lat):
    if not (-180 <= finite(lon, "longitude") <= 180 and -90 <= finite(lat, "latitude") <= 90):
        raise ValueError("longitude/latitude outside WGS84 range")


class LocalFrame:
    """Spherical azimuthal equidistant coordinates, in metres east and north."""

    def __init__(self, lon, lat):
        coordinates(lon, lat)
        self.lon, self.lat = lon, lat
        self.sin_lat = math.sin(math.radians(lat))
        self.cos_lat = 0.0 if abs(lat) == 90 else math.cos(math.radians(lat))

    def to_xy(self, lon, lat):
        coordinates(lon, lat)
        delta = math.radians(math.remainder(lon - self.lon, 360.0))
        s = math.sin(math.radians(lat))
        c = 0.0 if abs(lat) == 90 else math.cos(math.radians(lat))
        east = c * math.sin(delta)
        north = self.cos_lat * s - self.sin_lat * c * math.cos(delta)
        up = self.sin_lat * s + self.cos_lat * c * math.cos(delta)
        horizontal = math.hypot(east, north)
        if up < 0 and horizontal < 1e-15:
            raise ValueError("the antipode has no unique local direction")
        if horizontal == 0:
            return (0.0, 0.0)
        scale = EARTH_RADIUS_M * math.atan2(horizontal, up) / horizontal
        return (east * scale, north * scale)

    def to_gps(self, x, y):
        distance = math.hypot(finite(x, "x"), finite(y, "y"))
        if distance == 0:
            return (self.lon, self.lat)
        angle = distance / EARTH_RADIUS_M
        if angle >= math.pi:
            raise ValueError("area extends beyond the local projection's antipode")
        east = math.sin(angle) * (x / distance)
        north = math.sin(angle) * (y / distance)
        up = math.cos(angle)
        radial = self.cos_lat * up - self.sin_lat * north
        z = self.sin_lat * up + self.cos_lat * north
        lon = math.remainder(self.lon + math.degrees(math.atan2(east, radial)), 360.0)
        lat = math.degrees(math.atan2(z, math.hypot(east, radial)))
        return (lon, lat)


def positive(value, name):
    if finite(value, name) <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def segment_count(distance, spacing):
    if distance > MAX_WAYPOINTS * spacing:
        raise ValueError(f"route exceeds {MAX_WAYPOINTS} waypoints; increase lane spacing")
    return max(1, math.ceil(distance / spacing))


VALID_ENTRY_SIDES = (
    "south", "north", "east", "west",
    "northeast", "southeast", "northwest", "southwest",
)
VALID_DIRECTIONS = ("ccw", "cw")

_ENTRY_SIDE_ALIASES = {
    "s": "south", "n": "north", "e": "east", "w": "west",
    "ne": "northeast", "se": "southeast", "nw": "northwest", "sw": "southwest",
    "南": "south", "正南": "south", "北": "north", "正北": "north",
    "东": "east", "正东": "east", "西": "west", "正西": "west",
    "东北": "northeast", "东南": "southeast", "西北": "northwest", "西南": "southwest",
}


def normalize_entry_side(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"entry_side must be one of {VALID_ENTRY_SIDES}")
    s = value.strip().lower()
    if s in VALID_ENTRY_SIDES:
        return s
    cleaned = s.replace("-", "").replace("_", "").replace(" ", "")
    if cleaned in VALID_ENTRY_SIDES:
        return cleaned
    for suffix in ("方向", "角点", "侧边", "方", "侧", "角", "点"):
        if cleaned.endswith(suffix) and len(cleaned) > len(suffix):
            cleaned = cleaned[:-len(suffix)]
            break
    if cleaned in _ENTRY_SIDE_ALIASES:
        return _ENTRY_SIDE_ALIASES[cleaned]
    raise ValueError(f"entry_side must be one of {VALID_ENTRY_SIDES}")


def _side_anchor(half_x, half_y, entry_side, circle=False):
    side = normalize_entry_side(entry_side)
    if side == "south":
        return (0.0, -half_y)
    if side == "north":
        return (0.0, half_y)
    if side == "west":
        return (-half_x, 0.0)
    if side == "east":
        return (half_x, 0.0)
    dx = (half_x / math.sqrt(2.0)) if circle else half_x
    dy = (half_y / math.sqrt(2.0)) if circle else half_y
    if side == "northeast":
        return (dx, dy)
    if side == "southeast":
        return (dx, -dy)
    if side == "northwest":
        return (-dx, dy)
    if side == "southwest":
        return (-dx, -dy)
    raise ValueError(f"entry_side must be one of {VALID_ENTRY_SIDES}")


def boundary(half_x, half_y, circle, spacing, direction="ccw", entry_side=None):
    if direction not in VALID_DIRECTIONS:
        raise ValueError(f"direction must be one of {VALID_DIRECTIONS}")
    if circle:
        count = max(16, segment_count(2 * math.pi * half_x, spacing))
        if count + 1 > MAX_WAYPOINTS:
            raise ValueError(f"boundary exceeds {MAX_WAYPOINTS} waypoints")
        ring = [(half_x * math.cos(math.tau * i / count), half_x * math.sin(math.tau * i / count))
                for i in range(count)]
    else:
        nx = segment_count(2 * half_x, spacing)
        ny = segment_count(2 * half_y, spacing)
        if 2 * (nx + ny) + 1 > MAX_WAYPOINTS:
            raise ValueError(f"boundary exceeds {MAX_WAYPOINTS} waypoints; increase lane spacing")
        corners = [(-half_x, -half_y), (half_x, -half_y), (half_x, half_y), (-half_x, half_y)]
        ring = []
        for a, b, count in zip(corners, corners[1:] + corners[:1], (nx, ny, nx, ny)):
            ring.extend((a[0] + (b[0] - a[0]) * i / count, a[1] + (b[1] - a[1]) * i / count)
                        for i in range(count))
    if direction == "cw":
        ring = [ring[0]] + list(reversed(ring[1:]))
    if entry_side is not None:
        anchor = _side_anchor(half_x, half_y, entry_side, circle=circle)
        start_idx = min(range(len(ring)), key=lambda i: math.hypot(ring[i][0] - anchor[0], ring[i][1] - anchor[1]))
        ring = ring[start_idx:] + ring[:start_idx]
    return ring + [ring[0]]


def sweep(half_x, half_y, circle, spacing, entry_side=None):
    # Each track bisects a strip. A circle smaller than one strip has a full diameter track.
    side = normalize_entry_side(entry_side)
    vertical = side in ("west", "east")
    span = 2 * half_x if vertical else 2 * half_y
    count = segment_count(span, spacing)
    if 2 * count + 1 > MAX_WAYPOINTS:
        raise ValueError(f"coverage exceeds {MAX_WAYPOINTS} waypoints; increase lane spacing")
    indices = range(count - 1, -1, -1) if side in ("north", "east", "northeast", "northwest") else range(count)
    east_first = side in ("northeast", "southeast")
    points = []
    for step_idx, i in enumerate(indices):
        if vertical:
            x = half_x * ((2 * i + 1) / count - 1)
            extent = math.sqrt(max(0.0, (half_x - x) * (half_x + x))) if circle else half_y
            start_y = extent if step_idx % 2 else -extent
            points.extend([(x, start_y), (x, -start_y)])
        else:
            y = half_y * ((2 * i + 1) / count - 1)
            extent = math.sqrt(max(0.0, (half_y - y) * (half_y + y))) if circle else half_x
            if east_first:
                start_x = -extent if step_idx % 2 else extent
            else:
                start_x = extent if step_idx % 2 else -extent
            points.extend([(start_x, y), (-start_x, y)])
    return points


def horizontal_length(waypoints):
    """Sum spherical distances between successive geographic waypoints, in metres."""
    length = 0.0
    for a, b in zip(waypoints, waypoints[1:]):
        dlat = math.radians(b["latitude"] - a["latitude"])
        dlon = math.radians(math.remainder(b["longitude"] - a["longitude"], 360.0))
        v = (math.sin(dlat / 2)**2 + math.cos(math.radians(a["latitude"]))
             * math.cos(math.radians(b["latitude"])) * math.sin(dlon / 2)**2)
        length += 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1, max(0, v))))
    return length


def query_area(args):
    frame = LocalFrame(args.center_lon, args.center_lat)
    finite(args.center_alt, "center-alt")
    if finite(args.flight_alt, "flight-alt") <= 0:
        raise ValueError("flight-alt must be positive")
    spacing = positive(args.lane, "lane")
    circle = args.shape == "circle"
    if circle:
        half_x = half_y = positive(args.radius, "radius")
        extent = half_x
    elif args.shape == "rectangle":
        half_x, half_y = positive(args.length, "length") / 2, positive(args.width, "width") / 2
        extent = math.hypot(half_x, half_y)
    else:
        raise ValueError("shape must be rectangle or circle")
    if extent >= math.pi * EARTH_RADIUS_M:
        raise ValueError("area extends beyond the local projection's antipode")
    if half_x == 0 or half_y == 0:
        raise ValueError("area dimensions are too small to represent")

    lon, lat = getattr(args, "start_lon", None), getattr(args, "start_lat", None)
    entry_side = normalize_entry_side(getattr(args, "entry_side", None))
    direction = getattr(args, "direction", "ccw") or "ccw"
    if (lon is None) != (lat is None):
        raise ValueError("start-lon and start-lat must be supplied together")
    if lon is not None:
        entry = frame.to_xy(lon, lat)
    elif entry_side is not None:
        entry = _side_anchor(half_x, half_y, entry_side, circle=circle)
    else:
        entry = (0.0, 0.0)
    if circle:
        overflow = math.hypot(*entry) - half_x
    else:
        overflow = max(abs(entry[0]) - half_x, abs(entry[1]) - half_y)
    if overflow > ENTRY_TOLERANCE_M:
        raise ValueError("start point is outside the requested area")

    def waypoint(point):
        longitude, latitude = frame.to_gps(*point)
        return {"longitude": longitude, "latitude": latitude, "altitude": args.flight_alt}

    entry_waypoint = ({"longitude": lon, "latitude": lat, "altitude": args.flight_alt}
                      if lon is not None else waypoint(entry))
    result = {"status": "OK", "map_used": False, "shape": args.shape, "region": "给定区域",
              "bounds_xy": [-half_x, -half_y, half_x, half_y],
              "area_m2": math.pi * half_x**2 if circle else 4 * half_x * half_y,
              "coverage_certified": False}
    if entry_side is not None:
        result["entry_side"] = entry_side
    if args.mode == "boundary":
        points = boundary(half_x, half_y, circle, spacing, direction=direction, entry_side=entry_side)
        approach = [entry_waypoint, waypoint(points[0])]
        result.update(approach_waypoints=approach, approach_length=round(horizontal_length(approach), 3),
                      closed=True, boundary_complete=True, direction=direction)
    elif args.mode == "coverage":
        samples = sweep(half_x, half_y, circle, spacing, entry_side=entry_side)
        points = samples if math.dist(entry, samples[0]) < 1e-8 else [entry, *samples]
        result.update(reachable_samples=len(samples), candidate_samples=len(samples))
    else:
        raise ValueError("mode must be boundary or coverage")
    waypoints = [waypoint(p) for p in points]
    if args.mode == "coverage":
        waypoints[0] = entry_waypoint
    distance = horizontal_length(waypoints)
    if distance == 0:
        raise ValueError("area is too small for distinct geographic waypoints")
    return dict(result, path_length=round(distance, 3), waypoint_count=len(waypoints), waypoints=waypoints)


def _dedupe_points(points, tol=1e-6):
    out = []
    for pt in points:
        if not out or math.hypot(pt[0] - out[-1][0], pt[1] - out[-1][1]) >= tol:
            out.append(pt)
    return out


def _polyline_lengths(points):
    cum = [0.0]
    for a, b in zip(points, points[1:]):
        cum.append(cum[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    return cum


def _interp_point(a, b, ratio, circle_radius=None):
    x = a[0] + (b[0] - a[0]) * ratio
    y = a[1] + (b[1] - a[1]) * ratio
    if circle_radius is not None:
        r = math.hypot(x, y)
        if r > 1e-12:
            x = x * circle_radius / r
            y = y * circle_radius / r
    return (x, y)


def _polyline_slice(points, start_s, end_s, circle_radius=None):
    cum = _polyline_lengths(points)
    total = cum[-1]
    if total <= 0 or end_s <= start_s:
        raise ValueError("polyline segment has zero length")
    start_s = max(0.0, min(total, start_s))
    end_s = max(0.0, min(total, end_s))
    sliced = []

    def point_at(s):
        for i in range(len(points) - 1):
            if cum[i] <= s <= cum[i + 1] or i == len(points) - 2:
                seg = cum[i + 1] - cum[i]
                ratio = 0.0 if seg <= 1e-12 else (s - cum[i]) / seg
                ratio = max(0.0, min(1.0, ratio))
                return _interp_point(points[i], points[i + 1], ratio, circle_radius=circle_radius)
        return points[-1]

    start_pt = point_at(start_s)
    end_pt = point_at(end_s)
    sliced.append(start_pt)
    for idx in range(1, len(points) - 1):
        if start_s + 1e-9 < cum[idx] < end_s - 1e-9:
            sliced.append(points[idx])
    sliced.append(end_pt)
    sliced = _dedupe_points(sliced)
    if len(sliced) == 1:
        sliced = [start_pt, end_pt]
    return sliced


def boundary_segments(half_x, half_y, circle, spacing, count, laps=1, direction="ccw", entry_side=None):
    """Split a perimeter loop (over `laps` turns) into `count` contiguous outer-edge segments."""
    if type(count) is not int or count < 1:
        raise ValueError("count must be a positive integer")
    if type(laps) is not int or laps < 1:
        raise ValueError("laps must be a positive integer")
    eff_spacing = spacing
    if circle:
        circumference = 2.0 * math.pi * half_x
        target_pts = max(64, count * 16)
        eff_spacing = max(circumference / (MAX_WAYPOINTS - 2), min(spacing, circumference / target_pts))
    ring = boundary(half_x, half_y, circle, eff_spacing, direction=direction, entry_side=entry_side)
    ring_len = _polyline_lengths(ring)[-1]
    total_len = ring_len * laps
    n_unroll = max(1, laps)
    unrolled = ring[:-1] * n_unroll + [ring[0]]
    circle_r = half_x if circle else None
    segments = []
    for k in range(count):
        s0 = total_len * k / count
        s1 = total_len * (k + 1) / count
        segments.append(_polyline_slice(unrolled, s0, s1, circle_radius=circle_r))
    return segments


def circle_strip_segments(radius, spacing, count, entry_side=None):
    """Split true-circle parallel sweep strips evenly into `count` non-overlapping parts."""
    if type(count) is not int or count < 1:
        raise ValueError("count must be a positive integer")
    samples = sweep(radius, radius, True, spacing, entry_side=entry_side)
    n_lanes = len(samples) // 2
    if n_lanes >= count:
        strips = [(samples[2 * i], samples[2 * i + 1]) for i in range(n_lanes)]
        lengths = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in strips]
        total = sum(lengths)
        cum = [0.0]
        for w in lengths:
            cum.append(cum[-1] + w)
        splits = [0]
        for k in range(1, count):
            target = total * k / count
            lo = splits[-1] + 1
            hi = n_lanes - (count - k)
            best_idx = min(range(lo, hi + 1), key=lambda idx: abs(cum[idx] - target))
            splits.append(best_idx)
        splits.append(n_lanes)
        segments = []
        for k in range(count):
            pts = []
            for i in range(splits[k], splits[k + 1]):
                pts.extend(strips[i])
            segments.append(_dedupe_points(pts))
        return segments
    total_len = _polyline_lengths(samples)[-1]
    return [
        _polyline_slice(samples, total_len * k / count, total_len * (k + 1) / count)
        for k in range(count)
    ]


def circle_sector_segments(radius, spacing, count, entry_side=None):
    """Split a circle into `count` equal-angle sectors and sweep strictly inside each wedge."""
    if type(count) is not int or count < 1:
        raise ValueError("count must be a positive integer")
    if count == 1:
        return [sweep(radius, radius, True, spacing, entry_side=entry_side)]
    alpha = math.tau / count
    base_angles = {
        "east": 0.0, "northeast": math.pi / 4.0,
        "north": math.pi / 2.0, "northwest": 3.0 * math.pi / 4.0,
        "west": math.pi, "southwest": 5.0 * math.pi / 4.0,
        "south": 1.5 * math.pi, "southeast": 7.0 * math.pi / 4.0,
    }
    theta0 = base_angles.get(normalize_entry_side(entry_side), 0.0)
    y_max = radius if abs(alpha - math.pi) <= 1e-9 else radius * math.sin(alpha / 2.0)
    n_strips = max(2, segment_count(2.0 * y_max, spacing))
    segments = []
    for k in range(count):
        theta_mid = theta0 + (k + 0.5) * alpha
        cos_m, sin_m = math.cos(theta_mid), math.sin(theta_mid)
        pts = []
        for step_idx, i in enumerate(range(n_strips)):
            y = y_max * ((2 * i + 1) / n_strips - 1.0)
            x_min = 0.0 if abs(alpha - math.pi) <= 1e-9 else abs(y) / math.tan(alpha / 2.0)
            x_max = math.sqrt(max(0.0, radius * radius - y * y))
            p_a = (x_min, y) if step_idx % 2 == 0 else (x_max, y)
            p_b = (x_max, y) if step_idx % 2 == 0 else (x_min, y)
            for lx, ly in (p_a, p_b):
                pts.append((lx * cos_m - ly * sin_m, lx * sin_m + ly * cos_m))
        segments.append(_dedupe_points(pts))
    return segments


def query_partitioned_area(args, part_index, part_count, partition_kind, laps=1):
    """Generate one aircraft's partition of a shared boundary or circular coverage area."""
    frame = LocalFrame(args.center_lon, args.center_lat)
    finite(args.center_alt, "center-alt")
    if finite(args.flight_alt, "flight-alt") <= 0:
        raise ValueError("flight-alt must be positive")
    spacing = positive(args.lane, "lane")
    circle = args.shape == "circle"
    if circle:
        half_x = half_y = positive(args.radius, "radius")
        extent = half_x
    elif args.shape == "rectangle":
        half_x, half_y = positive(args.length, "length") / 2, positive(args.width, "width") / 2
        extent = math.hypot(half_x, half_y)
    else:
        raise ValueError("shape must be rectangle or circle")
    if extent >= math.pi * EARTH_RADIUS_M:
        raise ValueError("area extends beyond the local projection's antipode")
    if type(part_count) is not int or part_count < 1:
        raise ValueError("part_count must be a positive integer")
    if type(part_index) is not int or not 0 <= part_index < part_count:
        raise ValueError("part_index out of range")
    entry_side = getattr(args, "entry_side", None)
    direction = getattr(args, "direction", "ccw") or "ccw"
    if partition_kind == "boundary_segment":
        all_parts = boundary_segments(
            half_x, half_y, circle, spacing, part_count,
            laps=laps, direction=direction, entry_side=entry_side,
        )
    elif partition_kind == "circle_strip":
        if not circle:
            raise ValueError("circle_strip requires a circle shape")
        all_parts = circle_strip_segments(half_x, spacing, part_count, entry_side=entry_side)
    elif partition_kind == "circle_sector":
        if not circle:
            raise ValueError("circle_sector requires a circle shape")
        all_parts = circle_sector_segments(half_x, spacing, part_count, entry_side=entry_side)
    else:
        raise ValueError(f"unsupported partition_kind: {partition_kind}")

    points = all_parts[part_index]

    def waypoint(pt):
        longitude, latitude = frame.to_gps(*pt)
        return {"longitude": longitude, "latitude": latitude, "altitude": args.flight_alt}

    waypoints = [waypoint(p) for p in points]
    distance = horizontal_length(waypoints)
    if distance == 0:
        raise ValueError("partitioned segment is too small for distinct geographic waypoints")
    result = {
        "status": "OK",
        "map_used": False,
        "shape": args.shape,
        "region": "给定区域",
        "bounds_xy": [-half_x, -half_y, half_x, half_y],
        "area_m2": math.pi * half_x**2 if circle else 4 * half_x * half_y,
        "coverage_certified": False,
        "partition_kind": partition_kind,
        "part_index": part_index,
        "part_count": part_count,
        "path_length": round(distance, 3),
        "waypoint_count": len(waypoints),
        "waypoints": waypoints,
    }
    if entry_side is not None:
        result["entry_side"] = entry_side
    if partition_kind == "boundary_segment":
        result["closed"] = part_count == 1
        result["boundary_complete"] = False if part_count > 1 else True
        result["direction"] = direction
    return result


def add_arguments(parser):
    parser.add_argument("--center-lon", type=float, required=True)
    parser.add_argument("--center-lat", type=float, required=True)
    parser.add_argument("--center-alt", type=float, default=0)
    parser.add_argument("--shape", choices=("rectangle", "circle"), required=True)
    parser.add_argument("--length", type=float)
    parser.add_argument("--width", type=float)
    parser.add_argument("--radius", type=float)
    parser.add_argument("--mode", choices=("boundary", "coverage"), default="coverage")
    parser.add_argument("--flight-alt", type=float, default=50.0)
    parser.add_argument("--lane", type=float, default=2.0)
    parser.add_argument("--start-lon", type=float)
    parser.add_argument("--start-lat", type=float)
    parser.add_argument("--entry-side", choices=VALID_ENTRY_SIDES)
    parser.add_argument("--direction", choices=VALID_DIRECTIONS, default="ccw")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    args = parser.parse_args()
    try:
        print(json.dumps(query_area(args), ensure_ascii=False, allow_nan=False))
    except ValueError as exc:
        print(json.dumps({"status": "INVALID_ARGUMENT", "message": str(exc)}, ensure_ascii=False))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
