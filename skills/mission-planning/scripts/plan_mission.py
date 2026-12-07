#!/usr/bin/env python3
"""Unified declarative UAV mission compiler entrypoint."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from uav_runtime.mission_compiler import main

if __name__ == "__main__":
    raise SystemExit(main())
