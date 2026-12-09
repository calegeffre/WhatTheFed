"""Verify that a forecast archive preserves every previously archived snapshot."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Mapping

from .prediction_history import read_js_payload


GLOBAL = "__MODEL_PROBABILITY_HISTORY_DATA__"


def _snapshots(path: Path) -> Counter[str]:
    payload = read_js_payload(path, GLOBAL)
    if not isinstance(payload, Mapping) or not isinstance(payload.get("snapshots"), list):
        raise ValueError(f"{path} is missing the forecast snapshot list.")
    records = []
    for snapshot in payload["snapshots"]:
        if not isinstance(snapshot, Mapping) or not isinstance(snapshot.get("captured_at"), str):
            raise ValueError(f"{path} contains an incomplete forecast snapshot.")
        date.fromisoformat(str(snapshot.get("target_meeting")))
        records.append(json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return Counter(records)


def verify_archive(current: Path, previous: Path | None = None) -> None:
    current_records = _snapshots(current)
    if previous is not None and _snapshots(previous) - current_records:
        raise ValueError("New forecast archive removes or changes previously frozen snapshots.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--current", type=Path, required=True)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args(argv)
    verify_archive(args.current, args.previous)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
