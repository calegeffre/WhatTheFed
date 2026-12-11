"""Build and persist separate market and macro-data prediction snapshots."""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Mapping
from .model_config import BATCH_ID, MODEL_CONFIG


MACRO_WEIGHTS = MODEL_CONFIG["macro_weights"]
HOLD_UTILITY = MODEL_CONFIG["hold_utility"]
DATA_TEMPERATURE = MODEL_CONFIG["temperatures"]["medium"]
RECENT_ACTION_HOLD_BOOST = MODEL_CONFIG["recent_action_hold_boost"]
RECENT_ACTION_REVERSAL_PENALTY = MODEL_CONFIG["recent_action_reversal_penalty"]
MODEL_VERSION = MODEL_CONFIG["version"]
PAYLOAD_GLOBALS = {
    "fomc": ("fomc_dashboard_data.js", "__FOMC_DASHBOARD_DATA__"),
    "market": ("market_dashboard_data.js", "__MARKET_DASHBOARD_DATA__"),
    "cpi": ("cpi_dashboard_data.js", "__CPI_DASHBOARD_DATA__"),
    "labor": ("labor_dashboard_data.js", "__LABOR_DASHBOARD_DATA__"),
    "treasury": ("treasury_dashboard_data.js", "__TREASURY_DASHBOARD_DATA__"),
    "policy_rate": ("policy_rate_dashboard_data.js", "__POLICY_RATE_DASHBOARD_DATA__"),
    "breakeven": ("breakeven_dashboard_data.js", "__BREAKEVEN_DASHBOARD_DATA__"),
    "ppi": ("ppi_dashboard_data.js", "__PPI_DASHBOARD_DATA__"),
    "fiscal": ("fiscal_dashboard_data.js", "__FISCAL_DASHBOARD_DATA__"),
    "gdp": ("gdp_dashboard_data.js", "__GDP_DASHBOARD_DATA__"),
}


class PredictionHistoryError(RuntimeError):
    """Raised when a complete model snapshot cannot be produced."""


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _number(value: object) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as error:
        raise PredictionHistoryError(f"Expected a numeric model input, got {value!r}.") from error
    if not math.isfinite(parsed):
        raise PredictionHistoryError(f"Expected a finite model input, got {value!r}.")
    return parsed


def _normalize_triplet(values: object) -> dict[str, float]:
    if not isinstance(values, Mapping):
        raise PredictionHistoryError("Prediction-market probabilities are missing.")
    parsed = {key: _number(values.get(key, 0.0)) for key in ("raise", "hold", "cut")}
    total = sum(parsed.values())
    if total <= 0:
        raise PredictionHistoryError("Prediction-market probabilities sum to zero.")
    return {key: value / total for key, value in parsed.items()}


def _payload_metric(payload: object, key: str) -> float:
    if not isinstance(payload, Mapping) or not isinstance(payload.get("metrics"), Mapping):
        raise PredictionHistoryError(f"Payload containing {key} is missing.")
    return _number(payload["metrics"].get(key))


def _parse_date(value: object, label: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError as error:
        raise PredictionHistoryError(f"{label} is missing or invalid.") from error


def _data_probabilities(
    macro_bias: float, previous_decision: str, temperature: float = DATA_TEMPERATURE,
) -> dict[str, float]:
    utilities = {"raise": macro_bias, "hold": HOLD_UTILITY, "cut": -macro_bias}
    if previous_decision == "raise":
        utilities["hold"] += RECENT_ACTION_HOLD_BOOST
        utilities["cut"] -= RECENT_ACTION_REVERSAL_PENALTY
    elif previous_decision == "cut":
        utilities["hold"] += RECENT_ACTION_HOLD_BOOST
        utilities["raise"] -= RECENT_ACTION_REVERSAL_PENALTY

    weights = {key: math.exp(value * temperature) for key, value in utilities.items()}
    total = sum(weights.values())
    return {key: value / total for key, value in weights.items()}


def calculate_data_prediction(
    macro_inputs: Mapping[str, object],
    previous_decision: str,
    *,
    aggression: str = "medium",
) -> dict[str, object]:
    if aggression not in MODEL_CONFIG["temperatures"]:
        raise PredictionHistoryError(f"Unknown prediction aggression: {aggression}.")
    if previous_decision not in {"raise", "hold", "cut"}:
        raise PredictionHistoryError("Previous FOMC decision is missing or invalid.")
    missing = set(MACRO_WEIGHTS) - set(macro_inputs)
    if missing:
        raise PredictionHistoryError(f"Macro inputs are missing: {', '.join(sorted(missing))}.")
    macro_bias = _clamp(
        sum(
            MACRO_WEIGHTS[key] * _clamp(_number(macro_inputs[key]), -1.0, 1.0)
            for key in MACRO_WEIGHTS
        ),
        -1.0,
        1.0,
    )
    probabilities = _data_probabilities(
        macro_bias, previous_decision, MODEL_CONFIG["temperatures"][aggression],
    )
    decision = max(probabilities, key=probabilities.__getitem__)
    return {
        "decision": decision,
        "confidence": probabilities[decision],
        "macro_bias": macro_bias,
        "probabilities": probabilities,
    }


def calculate_prediction_batch(
    macro_inputs: Mapping[str, object], previous_decision: str,
) -> dict[str, dict[str, object]]:
    return {
        aggression: calculate_data_prediction(
            macro_inputs, previous_decision, aggression=aggression,
        )
        for aggression in MODEL_CONFIG["temperatures"]
    }


def build_prediction_snapshot(
    payloads: Mapping[str, object],
    *,
    captured_at: str | None = None,
) -> dict[str, object]:
    """Calculate separate market and macro-data snapshots used by the browser."""

    market = payloads.get("market")
    fomc = payloads.get("fomc")
    treasury = payloads.get("treasury")
    if not isinstance(market, Mapping) or not isinstance(fomc, Mapping):
        raise PredictionHistoryError("FOMC or prediction-market payload is missing.")

    providers = market.get("providers")
    if not isinstance(providers, Mapping):
        raise PredictionHistoryError("Prediction-market providers are missing.")
    for provider in ("kalshi", "polymarket"):
        provider_payload = providers.get(provider)
        if not isinstance(provider_payload, Mapping):
            raise PredictionHistoryError(f"{provider} market data is missing.")
        _normalize_triplet(provider_payload.get("probabilities"))

    market_probabilities = _normalize_triplet(market.get("blended_probabilities"))
    previous_decision = str(fomc.get("decision", "")).lower()
    if previous_decision not in {"raise", "hold", "cut"}:
        raise PredictionHistoryError("Previous FOMC decision is missing or invalid.")

    if not isinstance(treasury, Mapping) or not isinstance(treasury.get("points"), list):
        raise PredictionHistoryError("Treasury curve data is missing.")
    yields = {
        str(point.get("maturity")): _number(point.get("yield_pct"))
        for point in treasury["points"]
        if isinstance(point, Mapping) and str(point.get("maturity")) in {"2Y", "10Y"}
    }
    if set(yields) != {"2Y", "10Y"}:
        raise PredictionHistoryError("Treasury 2Y or 10Y yield is missing.")

    macro_inputs = {
        "cpi": _payload_metric(payloads.get("cpi"), "cpi_bias"),
        "ppi": _payload_metric(payloads.get("ppi"), "ppi_bias"),
        "labor": _payload_metric(payloads.get("labor"), "labor_bias"),
        "gdp": _payload_metric(payloads.get("gdp"), "gdp_bias"),
        "breakeven": _payload_metric(payloads.get("breakeven"), "breakeven_bias"),
        "treasury": (yields["10Y"] - yields["2Y"]) / 1.5,
        "policyRate": _payload_metric(payloads.get("policy_rate"), "policy_rate_bias"),
        "fiscal": _payload_metric(payloads.get("fiscal"), "fiscal_bias"),
    }
    meeting_date = _parse_date(market.get("target_meeting"), "Target meeting")
    previous_meeting_date = _parse_date(fomc.get("meeting_date"), "Previous FOMC meeting")
    if meeting_date <= previous_meeting_date:
        raise PredictionHistoryError(
            "Target meeting must be later than the previous FOMC meeting."
        )
    variants = calculate_prediction_batch(macro_inputs, previous_decision)
    data_prediction = variants["medium"]
    data_probabilities = data_prediction["probabilities"]
    data_decision = str(data_prediction["decision"])
    market_decision = max(market_probabilities, key=market_probabilities.__getitem__)

    snapshot_time = captured_at or datetime.now(timezone.utc).isoformat()
    return {
        "captured_at": snapshot_time,
        "target_meeting": meeting_date.isoformat(),
        "model_version": MODEL_VERSION,
        "batch_id": BATCH_ID,
        "model_config": MODEL_CONFIG,
        "macro_inputs": macro_inputs,
        "previous_decision": previous_decision,
        "variants": {
            name: {
                "decision": prediction["decision"],
                "confidence": round(float(prediction["confidence"]), 6),
                "probabilities": {
                    key: round(value, 6) for key, value in prediction["probabilities"].items()
                },
            }
            for name, prediction in variants.items()
        },
        "decision": data_decision,
        "confidence": round(data_probabilities[data_decision], 6),
        "bias": round(float(data_prediction["macro_bias"]), 6),
        "probabilities": {key: round(value, 6) for key, value in data_probabilities.items()},
        "market_prediction": {
            "decision": market_decision,
            "confidence": round(market_probabilities[market_decision], 6),
            "probabilities": {key: round(value, 6) for key, value in market_probabilities.items()},
        },
    }


def read_js_payload(path: Path, global_name: str) -> object:
    text = path.read_text(encoding="utf-8").strip()
    prefix = f"window.{global_name} = "
    if not text.startswith(prefix) or not text.endswith(";"):
        raise PredictionHistoryError(f"{path.name} does not contain {global_name}.")
    return json.loads(text[len(prefix) : -1])


def load_dashboard_payloads(data_dir: Path) -> dict[str, object]:
    return {
        key: read_js_payload(data_dir / filename, global_name)
        for key, (filename, global_name) in PAYLOAD_GLOBALS.items()
    }


def merge_history(
    existing_history: object,
    snapshot: Mapping[str, object],
    *,
    generated_at: str | None = None,
) -> dict[str, object]:
    snapshots: list[dict[str, object]] = []
    if isinstance(existing_history, Mapping) and isinstance(existing_history.get("snapshots"), list):
        snapshots = [
            dict(item)
            for item in existing_history["snapshots"]
            if isinstance(item, Mapping)
        ]

    identity = (snapshot.get("target_meeting"), snapshot.get("captured_at"))
    snapshots = [
        item
        for item in snapshots
        if (item.get("target_meeting"), item.get("captured_at")) != identity
    ]
    snapshots.append(dict(snapshot))
    snapshots.sort(key=lambda item: (str(item.get("target_meeting", "")), str(item.get("captured_at", ""))))
    return {
        "generated_at": generated_at or datetime.now(timezone.utc).isoformat(),
        "snapshots": snapshots,
    }


def export_history_js(history: Mapping[str, object], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        "window.__MODEL_PROBABILITY_HISTORY_DATA__ = "
        + json.dumps(history, sort_keys=True, indent=2)
        + ";\n",
        encoding="utf-8",
    )
