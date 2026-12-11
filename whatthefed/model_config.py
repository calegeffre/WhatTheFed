"""One model configuration shared by Python and the static browser."""

import hashlib
import json
import math
from pathlib import Path


CONFIG_PATH = Path(__file__).resolve().parents[1] / "assets" / "prediction-model.js"
DOMAINS = {"cpi", "ppi", "labor", "gdp", "breakeven", "treasury", "policyRate", "fiscal"}


def load_model_config(path: Path = CONFIG_PATH) -> dict:
    text = path.read_text(encoding="utf-8").strip()
    prefix = "window.__PREDICTION_MODEL_CONFIG__ = "
    if not text.startswith(prefix) or not text.endswith(";"):
        raise ValueError("Invalid shared prediction model assignment.")
    config = json.loads(text[len(prefix):-1])
    if not isinstance(config, dict) or not isinstance(config.get("version"), str) or not config["version"]:
        raise ValueError("Prediction model version is missing.")
    weights = config.get("macro_weights")
    temperatures = config.get("temperatures")
    if not isinstance(weights, dict) or set(weights) != DOMAINS:
        raise ValueError("Prediction model macro weights are incomplete.")
    if not isinstance(temperatures, dict) or set(temperatures) != {"low", "medium", "high"}:
        raise ValueError("Prediction model requires exactly low, medium and high temperatures.")
    values = [
        *weights.values(), *temperatures.values(),
        *(config.get(key) for key in (
            "hold_utility", "recent_action_hold_boost", "recent_action_reversal_penalty",
        )),
    ]
    if not all(isinstance(value, (int, float)) and not isinstance(value, bool)
               and math.isfinite(value) and value >= 0 for value in values):
        raise ValueError("Prediction model parameters must be finite nonnegative numbers.")
    if not math.isclose(sum(weights.values()), 1.0, abs_tol=1e-9):
        raise ValueError("Prediction model macro weights must sum to one.")
    if not 0 < temperatures["low"] < temperatures["medium"] < temperatures["high"] <= 8:
        raise ValueError("Prediction temperatures must be ordered and within (0, 8].")
    if any(config[key] > 1 for key in (
        "hold_utility", "recent_action_hold_boost", "recent_action_reversal_penalty",
    )):
        raise ValueError("Prediction utility adjustments must be within [0, 1].")
    return config


MODEL_CONFIG = load_model_config()
BATCH_ID = hashlib.sha256(
    json.dumps(MODEL_CONFIG, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()[:16]
