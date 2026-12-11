"""Evaluate frozen prediction batches against newly published FOMC decisions."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Mapping

from .prediction_history import read_js_payload


OUTCOMES = ("raise", "hold", "cut")
VARIANTS = ("low", "medium", "high")
MIN_PROMOTION_MEETINGS = 12


class CalibrationError(RuntimeError):
    """Raised when archived evidence cannot be evaluated safely."""


def _timestamp(value: object) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as error:
        raise CalibrationError(f"Invalid forecast timestamp: {value!r}.") from error
    if parsed.tzinfo is None:
        raise CalibrationError("Forecast timestamps must include a timezone.")
    return parsed.astimezone(timezone.utc)


def _probabilities(value: object) -> dict[str, float]:
    if not isinstance(value, Mapping) or set(value) != set(OUTCOMES):
        raise CalibrationError("A forecast must contain raise, hold and cut probabilities.")
    if not all(isinstance(item, (int, float)) and not isinstance(item, bool)
               and math.isfinite(item) and 0 <= item <= 1 for item in value.values()):
        raise CalibrationError("Forecast probabilities must be finite and within [0, 1].")
    total = sum(value.values())
    if not math.isclose(total, 1.0, abs_tol=0.000002):
        raise CalibrationError("Forecast probabilities must sum to one.")
    return {key: float(value[key]) / total for key in OUTCOMES}


def score_prediction(probabilities: object, actual: str) -> dict[str, object]:
    if actual not in OUTCOMES:
        raise CalibrationError(f"Invalid actual decision: {actual}.")
    values = _probabilities(probabilities)
    predicted = max(values, key=values.__getitem__)
    return {
        "probabilities": values,
        "predicted": predicted,
        "correct": predicted == actual,
        "brier_score": sum((values[key] - int(key == actual)) ** 2 for key in OUTCOMES),
        "log_loss": -math.log(max(values[actual], 1e-12)),
    }


def _summary(scores: list[Mapping[str, object]]) -> dict[str, object]:
    count = len(scores)
    return {
        "meeting_count": count,
        "accuracy": sum(bool(item["correct"]) for item in scores) / count,
        "mean_brier_score": sum(float(item["brier_score"]) for item in scores) / count,
        "mean_log_loss": sum(float(item["log_loss"]) for item in scores) / count,
    }


def forecast_start(history: Mapping[str, object]) -> date | None:
    snapshots = [
        item for item in history.get("snapshots", [])
        if isinstance(item, Mapping) and "variants" in item
    ]
    return min((_timestamp(item.get("captured_at")).date() for item in snapshots), default=None)


def verify_decision_ranges(
    decisions: list[Mapping[str, object]], history: Mapping[str, object], *, as_of: date,
) -> None:
    start = forecast_start(history)
    if start is None:
        return
    ordered = sorted(decisions, key=lambda item: date.fromisoformat(str(item.get("meeting_date"))))
    for index, decision in enumerate(ordered):
        meeting_date = date.fromisoformat(str(decision.get("meeting_date")))
        if not start <= meeting_date < as_of:
            continue
        if index == 0:
            raise CalibrationError(f"No preceding official target range for {meeting_date}.")
        ranges = []
        for item in (ordered[index - 1], decision):
            lower, upper = item.get("target_lower"), item.get("target_upper")
            if not all(isinstance(value, (int, float)) and not isinstance(value, bool)
                       and math.isfinite(value) for value in (lower, upper)):
                raise CalibrationError(f"Official target ranges unavailable for {meeting_date}.")
            if not 0 <= lower <= upper <= 100:
                raise CalibrationError(f"Official target ranges invalid for {meeting_date}.")
            ranges.append((lower + upper) / 2)
        delta = ranges[1] - ranges[0]
        actual = "raise" if delta > 0.001 else "cut" if delta < -0.001 else "hold"
        if decision.get("decision") != actual:
            raise CalibrationError(f"Statement decision conflicts with target ranges for {meeting_date}.")


def evaluate_batches(
    history: object, decisions: list[Mapping[str, object]], *, as_of: date,
) -> dict[str, object]:
    if not isinstance(history, Mapping) or not isinstance(history.get("snapshots"), list):
        raise CalibrationError("Frozen forecast archive is missing snapshots.")
    snapshots = []
    for snapshot in history["snapshots"]:
        if not isinstance(snapshot, Mapping):
            raise CalibrationError("Invalid forecast archive entry.")
        if "variants" not in snapshot:
            continue  # Legacy forecasts did not run a three-way experiment.
        if not isinstance(snapshot["variants"], Mapping) or set(snapshot["variants"]) != set(VARIANTS):
            raise CalibrationError("Archived batch is incomplete.")
        if not isinstance(snapshot.get("batch_id"), str) or not snapshot["batch_id"]:
            raise CalibrationError("Archived batch identity is missing.")
        _timestamp(snapshot.get("captured_at"))
        date.fromisoformat(str(snapshot.get("target_meeting")))
        for variant in VARIANTS:
            prediction = snapshot["variants"][variant]
            if not isinstance(prediction, Mapping):
                raise CalibrationError("Archived variant is invalid.")
            _probabilities(prediction.get("probabilities"))
        snapshots.append(snapshot)

    start = min((_timestamp(item["captured_at"]).date() for item in snapshots), default=None)
    outcomes: dict[str, Mapping[str, object]] = {}
    for decision in decisions:
        meeting_date = date.fromisoformat(str(decision.get("meeting_date")))
        if start is None or not start <= meeting_date < as_of:
            continue
        if decision.get("decision") not in OUTCOMES:
            raise CalibrationError("Official decision is missing or invalid.")
        if meeting_date.isoformat() in outcomes and outcomes[meeting_date.isoformat()] != decision:
            raise CalibrationError("Official decisions contain conflicting entries.")
        outcomes[meeting_date.isoformat()] = decision

    evaluations = []
    for meeting_date, decision in sorted(outcomes.items()):
        actual = str(decision["decision"])
        cutoff = datetime.combine(date.fromisoformat(meeting_date), time(), timezone.utc) - timedelta(days=1)
        selected: dict[str, Mapping[str, object]] = {}
        for snapshot in snapshots:
            captured = _timestamp(snapshot["captured_at"])
            if snapshot["target_meeting"] != meeting_date or captured > cutoff:
                continue
            batch_id = snapshot["batch_id"]
            prior = selected.get(batch_id)
            if prior is None or captured > _timestamp(prior["captured_at"]):
                selected[batch_id] = snapshot
        trials = []
        for batch_id, snapshot in sorted(selected.items()):
            market = snapshot.get("market_prediction")
            if not isinstance(market, Mapping):
                raise CalibrationError("Archived market baseline is missing.")
            trials.append({
                "batch_id": batch_id,
                "model_version": snapshot.get("model_version"),
                "captured_at": snapshot["captured_at"],
                "variants": {
                    variant: score_prediction(snapshot["variants"][variant]["probabilities"], actual)
                    for variant in VARIANTS
                },
                "market": score_prediction(market.get("probabilities"), actual),
                "always_hold": score_prediction({"raise": 0.0, "hold": 1.0, "cut": 0.0}, actual),
            })
        evaluations.append({
            "key": f"{meeting_date}:{actual}",
            "meeting_date": meeting_date,
            "actual": actual,
            "source_url": decision.get("source_url"),
            "cutoff": cutoff.isoformat(),
            "status": "scored" if trials else "no_eligible_forecast",
            "batches": trials,
        })

    summaries = {}
    batch_ids = sorted({trial["batch_id"] for item in evaluations for trial in item["batches"]})
    for batch_id in batch_ids:
        trials = [trial for item in evaluations for trial in item["batches"] if trial["batch_id"] == batch_id]
        summaries[batch_id] = {
            **{variant: _summary([trial["variants"][variant] for trial in trials]) for variant in VARIANTS},
            "market": _summary([trial["market"] for trial in trials]),
            "always_hold": _summary([trial["always_hold"] for trial in trials]),
            "promotion_eligible": len(trials) >= MIN_PROMOTION_MEETINGS,
        }
    return {
        "schema_version": 1,
        "as_of": as_of.isoformat(),
        "minimum_promotion_meetings": MIN_PROMOTION_MEETINGS,
        "methodology": [
            "Latest archived forecast per batch at least 24 hours before 00:00 UTC on the meeting date.",
            "One equally weighted observation per meeting; model revisions are scored separately.",
            "Brier score (0 to 2) and log loss: lower is better. Log loss floors probabilities at 1e-12.",
            "Hold decisions count as new decisions. Missing/late forecasts are reported, not reconstructed.",
            "Historical backtests may contain revisions; they are exploratory, not live out-of-sample evidence.",
            "No automatic promotion: require at least 12 meetings and chronological held-out evidence.",
        ],
        "evaluations": evaluations,
        "summaries": summaries,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-file", type=Path, required=True)
    parser.add_argument("--decisions-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    args = parser.parse_args(argv)
    history = read_js_payload(args.history_file, "__MODEL_PROBABILITY_HISTORY_DATA__")
    groups = read_js_payload(args.decisions_file, "__FOMC_HISTORY_DATA__")
    if not isinstance(groups, Mapping) or not all(isinstance(group, list) for group in groups.values()):
        raise CalibrationError("Official statement history is invalid.")
    decisions = [item for group in groups.values() for item in group]
    if not all(isinstance(item, Mapping) for item in decisions):
        raise CalibrationError("Official statement history contains invalid entries.")
    if not isinstance(history, Mapping) or not isinstance(history.get("snapshots"), list):
        raise CalibrationError("Frozen forecast archive is missing snapshots.")
    verify_decision_ranges(decisions, history, as_of=args.as_of)
    report = evaluate_batches(history, decisions, as_of=args.as_of)
    report["history_sha256"] = hashlib.sha256(args.history_file.read_bytes()).hexdigest()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n")
    print(f"Evaluated {len(report['evaluations'])} decisions across {len(report['summaries'])} batches.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
