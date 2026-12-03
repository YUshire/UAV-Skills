#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
相对位置解算：
基准坐标 + 方位角 + 距离 -> 目标中心坐标

使用 WGS84 Vincenty Direct。
脚本不解析地名或自然语言方向。
"""

import argparse
import json
import math
import sys
from math import atan2, cos, degrees, pi, radians, sin, sqrt, tan
from typing import Tuple

WGS84_A = 6378137.0
WGS84_F = 1 / 298.257223563
WGS84_B = WGS84_A * (1 - WGS84_F)


def emit(status: str, message: str = "", code: int = 0, **extra) -> None:
    result = {"status": status}
    if message:
        result["message"] = message
    result.update(extra)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(code)


def vincenty_direct(
    lon: float,
    lat: float,
    bearing_deg: float,
    distance_m: float,
) -> Tuple[float, float]:
    """WGS84 大地线正解：给定起点、方位角、距离求终点经纬度。"""

    phi1 = radians(lat)
    lambda1 = radians(lon)
    alpha1 = radians(bearing_deg)

    tan_u1 = (1 - WGS84_F) * tan(phi1)
    cos_u1 = 1 / sqrt(1 + tan_u1 ** 2)
    sin_u1 = tan_u1 * cos_u1

    sigma1 = atan2(tan_u1, cos(alpha1))
    sin_alpha = cos_u1 * sin(alpha1)
    cos_sq_alpha = 1 - sin_alpha ** 2
    u_sq = cos_sq_alpha * (WGS84_A ** 2 - WGS84_B ** 2) / WGS84_B ** 2

    a = 1 + u_sq / 16384 * (
        4096 + u_sq * (-768 + u_sq * (320 - 175 * u_sq))
    )
    b = u_sq / 1024 * (
        256 + u_sq * (-128 + u_sq * (74 - 47 * u_sq))
    )

    sigma = distance_m / (WGS84_B * a)

    converged = False
    for _ in range(200):
        cos_2sm = cos(2 * sigma1 + sigma)
        sin_s, cos_s = sin(sigma), cos(sigma)
        delta = (
            b
            * sin_s
            * (
                cos_2sm
                + b / 4
                * (
                    cos_s * (-1 + 2 * cos_2sm ** 2)
                    - b / 6
                    * cos_2sm
                    * (-3 + 4 * sin_s ** 2)
                    * (-3 + 4 * cos_2sm ** 2)
                )
            )
        )
        sigma_new = distance_m / (WGS84_B * a) + delta
        if abs(sigma_new - sigma) < 1e-12:
            sigma = sigma_new
            converged = True
            break
        sigma = sigma_new

    if not converged:
        raise RuntimeError("Vincenty 迭代未收敛")

    sin_s, cos_s = sin(sigma), cos(sigma)
    cos_2sm = cos(2 * sigma1 + sigma)
    tmp = sin_u1 * sin_s - cos_u1 * cos_s * cos(alpha1)

    phi2 = atan2(
        sin_u1 * cos_s + cos_u1 * sin_s * cos(alpha1),
        (1 - WGS84_F) * sqrt(sin_alpha ** 2 + tmp ** 2),
    )

    lambda_delta = atan2(
        sin_s * sin(alpha1),
        cos_u1 * cos_s - sin_u1 * sin_s * cos(alpha1),
    )

    c = WGS84_F / 16 * cos_sq_alpha * (
        4 + WGS84_F * (4 - 3 * cos_sq_alpha)
    )

    L = lambda_delta - (1 - c) * WGS84_F * sin_alpha * (
        sigma + c * sin_s * (
            cos_2sm + c * cos_s * (-1 + 2 * cos_2sm ** 2)
        )
    )

    lambda2 = (lambda1 + L + 3 * pi) % (2 * pi) - pi

    return round(degrees(lambda2), 6), round(degrees(phi2), 6)


def _compute_one(lon: float, lat: float, bearing_raw: float, distance: float, alt: float = 0.0, item_id=None) -> dict:
    values = [lon, lat, alt, bearing_raw, distance]
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in values):
        raise ValueError("所有数值参数必须为有限数")
    if not -180 <= lon <= 180:
        raise ValueError("lon 必须在 [-180, 180] 范围内")
    if not -90 <= lat <= 90:
        raise ValueError("lat 必须在 [-90, 90] 范围内")
    if distance <= 0:
        raise ValueError("distance 必须 > 0")
    bearing = bearing_raw % 360.0
    target_lon, target_lat = vincenty_direct(lon, lat, bearing, distance)
    res = {
        "base_lon": lon,
        "base_lat": lat,
        "base_alt": alt,
        "bearing_deg": bearing,
        "distance_m": distance,
        "center_lon": target_lon,
        "center_lat": target_lat,
        "center_alt": alt,
    }
    if item_id is not None:
        res["id"] = item_id
    return res


def main() -> None:
    ap = argparse.ArgumentParser(description="相对位置解算（WGS84 大地线正解）")
    ap.add_argument("--lon", type=float)
    ap.add_argument("--lat", type=float)
    ap.add_argument("--alt", type=float, default=0.0)
    ap.add_argument("--bearing", type=float)
    ap.add_argument("--distance", type=float)
    ap.add_argument("--batch", type=str, help="JSON 数组批量算偏移: [{\"id\":\"A1\",\"lon\":...,\"lat\":...,\"bearing\":...,\"distance\":...}]")
    ap.add_argument("--batch-file", type=str, help="包含批量偏移 JSON 数组的文件路径")
    args = ap.parse_args()

    if args.batch is not None or args.batch_file is not None:
        try:
            raw_text = args.batch if args.batch is not None else open(args.batch_file, encoding="utf-8").read()
            items = json.loads(raw_text)
        except Exception as exc:
            emit("INVALID_ARGUMENT", f"batch JSON 解析失败: {exc}", 2)
        if not isinstance(items, list) or not items:
            emit("INVALID_ARGUMENT", "batch 须为非空 JSON 数组", 2)
        results = []
        for idx, it in enumerate(items, 1):
            if not isinstance(it, dict):
                emit("INVALID_ARGUMENT", f"batch[{idx}] 须为对象", 2)
            missing = [k for k in ("lon", "lat", "bearing", "distance") if it.get(k) is None]
            if missing:
                emit("MISSING_PARAMETER", f"batch[{idx}] 缺少参数: {', '.join(missing)}", 2, missing=missing)
            try:
                results.append(_compute_one(it["lon"], it["lat"], it["bearing"], it["distance"], it.get("alt", 0.0), it.get("id")))
            except ValueError as exc:
                emit("INVALID_ARGUMENT", f"batch[{idx}]: {exc}", 2)
            except Exception as exc:
                emit("ERROR", f"batch[{idx}]: {exc}", 3)
        emit("OK", code=0, count=len(results), results=results)

    missing = []
    for name in ("lon", "lat", "bearing", "distance"):
        if getattr(args, name) is None:
            missing.append(name)

    if missing:
        emit(
            "MISSING_PARAMETER",
            f"缺少参数: {', '.join(missing)}",
            2,
            missing=missing,
        )

    try:
        out = _compute_one(args.lon, args.lat, args.bearing, args.distance, args.alt)
    except ValueError as exc:
        emit("INVALID_ARGUMENT", str(exc), 2)
    except Exception as exc:
        emit("ERROR", str(exc), 3)

    emit("OK", code=0, **out)


if __name__ == "__main__":
    main()
