from copy import deepcopy
from datetime import date
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
from unittest.mock import Mock

import pytest

from whatthefed.calibration import CalibrationError, evaluate_batches, main, score_prediction, verify_decision_ranges
from whatthefed.forecast_archive import verify_archive
from whatthefed import fomc_ingestion
from whatthefed.fomc_ingestion import FOMCIngestionError, FOMCIngestionService
from whatthefed.model_config import MODEL_CONFIG, load_model_config
from whatthefed.prediction_history import MACRO_WEIGHTS, calculate_prediction_batch


ROOT = Path(__file__).resolve().parents[1]


def snapshot(captured="2026-10-26T12:00:00Z", batch_id="batch-one", bias=0.3):
    return {
        "captured_at": captured, "target_meeting": "2026-10-28",
        "batch_id": batch_id, "model_version": "test",
        "variants": calculate_prediction_batch(dict.fromkeys(MACRO_WEIGHTS, bias), "hold"),
        "market_prediction": {"probabilities": {"raise": 0.2, "hold": 0.7, "cut": 0.1}},
    }


DECISIONS = [{"meeting_date": "2026-10-28", "decision": "hold", "source_url": "https://www.federalreserve.gov/"}]


def test_batch_preserves_direction_and_increases_confidence():
    batch = calculate_prediction_batch(dict.fromkeys(MACRO_WEIGHTS, 0.3), "hold")
    assert {item["decision"] for item in batch.values()} == {"raise"}
    assert batch["low"]["confidence"] < batch["medium"]["confidence"] < batch["high"]["confidence"]
    assert batch["medium"]["probabilities"]["raise"] == pytest.approx(0.5388769689382351, abs=1e-8)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
@pytest.mark.parametrize("previous", ["raise", "hold", "cut"])
@pytest.mark.parametrize("bias", [-0.5, 0.0, 0.5])
def test_browser_python_prediction_batch_parity(previous, bias):
    html = (ROOT / "index.html").read_text()
    start = html.index("    const dataDecisionModel = (() => {")
    end = html.index("    const formatPct", start)
    inputs = dict.fromkeys(MACRO_WEIGHTS, bias)
    script = "const window = {};\n" + (ROOT / "assets/prediction-model.js").read_text() + html[start:end]
    script += (
        "console.log(JSON.stringify(Object.fromEntries(['low','medium','high'].map(aggression => "
        f"[aggression, dataDecisionModel.evaluate({{macroInputs: {json.dumps(inputs)}, previousDecision: '{previous}', aggression}})]))));"
    )
    result = subprocess.run(["node", "-e", script], text=True, capture_output=True, check=True)
    browser = json.loads(result.stdout)
    python = calculate_prediction_batch(inputs, previous)
    for name in python:
        assert browser[name]["probabilities"] == pytest.approx(python[name]["probabilities"])
        assert browser[name]["decision"] == python[name]["decision"]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_prediction_range_shows_endpoint_winners_and_medium_breakdown():
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    start = html.index("    function renderPredictionBatch(")
    end = html.index("    renderPredictionBatch(document", start)
    script = """
class Element {
  constructor() { this.children = []; this.style = {}; this.textContent = ""; }
  replaceChildren() { this.children = []; this.textContent = ""; }
  appendChild(child) { this.children.push(child); }
  append(...children) { this.children.push(...children); }
  setAttribute() {}
}
const document = { createElement: () => new Element() };
const formatPct = value => `${Math.round((value || 0) * 100)}%`;
""" + html[start:end] + """
const result = new Element();
const variants = {
  low: {decision:"raise", confidence:.44, probabilities:{raise:.44,hold:.39,cut:.17}},
  medium: {decision:"raise", confidence:.48, probabilities:{raise:.48,hold:.40,cut:.12}},
  high: {decision:"raise", confidence:.51, probabilities:{raise:.51,hold:.41,cut:.08}},
};
renderPredictionBatch(result, variants);
const labels = result.children[0].children.map(child => child.textContent);
const marker = result.children[1].children[0].style.left;
const breakdown = result.children[2].textContent;
variants.low.confidence = variants.medium.confidence = variants.high.confidence = .4;
renderPredictionBatch(result, variants);
const tied = result.children[1].children[0].style.left;
renderPredictionBatch(result, null);
console.log(JSON.stringify({labels, marker, breakdown, tied, missing:result.textContent}));
"""
    result = subprocess.run(["node", "-e", script], text=True, capture_output=True, check=True)
    payload = json.loads(result.stdout)
    assert payload["labels"] == ["Low: RAISE 44%", "Medium: RAISE 48%", "High: RAISE 51%"]
    assert float(payload["marker"].rstrip("%")) == pytest.approx(4 / 7 * 100)
    assert payload["breakdown"] == "Medium: Raise 48% / Hold 40% / Cut 12%"
    assert payload["tied"] == "50%"
    assert payload["missing"] == "Prediction range unavailable"


def test_shared_config_rejects_unordered_temperatures(tmp_path):
    config = deepcopy(MODEL_CONFIG)
    config["temperatures"]["low"] = config["temperatures"]["high"]
    path = tmp_path / "config.js"
    path.write_text("window.__PREDICTION_MODEL_CONFIG__ = " + json.dumps(config) + ";")
    with pytest.raises(ValueError, match="ordered"):
        load_model_config(path)


def test_scoring_uses_proper_probability_losses():
    score = score_prediction({"raise": 0.2, "hold": 0.7, "cut": 0.1}, "hold")
    assert score["brier_score"] == pytest.approx(0.14)
    assert score["log_loss"] == pytest.approx(0.3566749439)
    assert score["correct"]


def test_evaluation_freezes_latest_eligible_snapshot_and_separates_batches():
    eligible = snapshot()
    earlier = snapshot("2026-10-25T12:00:00Z", bias=-0.9)
    late = snapshot("2026-10-27T01:00:00Z", bias=-0.9)
    post = snapshot("2026-10-29T00:00:00Z", bias=-0.9)
    other = snapshot(batch_id="batch-two", bias=-0.5)
    report = evaluate_batches(
        {"snapshots": [earlier, eligible, late, post, other]}, DECISIONS, as_of=date(2026, 11, 1),
    )
    trials = report["evaluations"][0]["batches"]
    assert len(trials) == 2
    assert trials[0]["captured_at"] == eligible["captured_at"]
    assert trials[0]["variants"]["medium"]["probabilities"] == eligible["variants"]["medium"]["probabilities"]
    assert all(item["medium"]["meeting_count"] == 1 for item in report["summaries"].values())
    assert all(not item["promotion_eligible"] for item in report["summaries"].values())
    assert trials[0]["always_hold"]["brier_score"] == 0


def test_missing_forecasts_and_legacy_history_are_not_reconstructed():
    late = snapshot("2026-10-28T01:00:00Z")
    legacy = {"captured_at": "2026-10-01T00:00:00Z", "target_meeting": "2026-10-28"}
    report = evaluate_batches({"snapshots": [late, legacy]}, DECISIONS, as_of=date(2026, 11, 1))
    assert report["evaluations"][0]["status"] == "no_eligible_forecast"
    assert not report["summaries"]
    assert not evaluate_batches({"snapshots": [legacy]}, DECISIONS, as_of=date(2026, 11, 1))["evaluations"]


def test_future_decisions_and_same_day_decisions_are_not_evaluated():
    report = evaluate_batches({"snapshots": [snapshot()]}, DECISIONS, as_of=date(2026, 10, 28))
    assert not report["evaluations"]


def test_official_outcome_requires_consistent_target_ranges():
    history = {"snapshots": [snapshot()]}
    previous = {"meeting_date": "2026-09-16", "decision": "hold", "target_lower": 4.0, "target_upper": 4.25}
    current = {**DECISIONS[0], "target_lower": 4.0, "target_upper": 4.25}
    verify_decision_ranges([current, previous], history, as_of=date(2026, 11, 1))
    with pytest.raises(CalibrationError, match="conflicts"):
        verify_decision_ranges([previous, {**current, "decision": "cut"}], history, as_of=date(2026, 11, 1))
    with pytest.raises(CalibrationError, match="unavailable"):
        verify_decision_ranges([previous, DECISIONS[0]], history, as_of=date(2026, 11, 1))
    with pytest.raises(CalibrationError, match="preceding"):
        verify_decision_ranges([current], history, as_of=date(2026, 11, 1))


def test_ingestion_keeps_all_decisions_after_24_meetings(monkeypatch):
    dates = [date(2025, 12, 1)] + [
        date(2026 + i // 12, i % 12 + 1, 15) for i in range(25)
    ]
    html = "".join(
        f'<a href="/newsevents/pressreleases/monetary{day:%Y%m%d}a.htm">Statement</a>'
        for day in dates
    )
    service = FOMCIngestionService(Mock(), fetch_text=lambda url: html)
    fetch_selected = Mock(side_effect=lambda urls: urls)
    monkeypatch.setattr(service, "_ingest_urls", fetch_selected)
    urls = service.ingest_since(date(2026, 1, 1))
    assert len(urls) == 26
    assert "monetary20251201a.htm" in urls[-1]


def test_ingestion_fetches_older_calendar_years_and_baseline(monkeypatch):
    def calendar(*dates):
        return "".join(
            f'<a href="/newsevents/pressreleases/monetary{day}a.htm">Statement</a>'
            for day in dates
        )

    pages = {
        "current": calendar("20310115", "20310315"),
        "https://www.federalreserve.gov/monetarypolicy/fomchistorical2030.htm": calendar("20300115"),
        "https://www.federalreserve.gov/monetarypolicy/fomchistorical2029.htm": calendar("20290115", "20290715"),
    }
    service = FOMCIngestionService(Mock(), calendar_url="current", fetch_text=pages.__getitem__)
    monkeypatch.setattr(service, "_ingest_urls", lambda urls: urls)
    urls = service.ingest_since(date(2029, 6, 1))
    assert [url[-13:-5] for url in urls] == ["20310315", "20310115", "20300115", "20290715", "20290115"]


def test_ingestion_fails_when_preceding_statement_is_missing(monkeypatch):
    html = '<a href="/newsevents/pressreleases/monetary20260115a.htm">Statement</a>'
    service = FOMCIngestionService(Mock(), fetch_text=lambda url: html)
    with pytest.raises(FOMCIngestionError, match="preceding"):
        service.ingest_since(date(2026, 1, 1))


def test_ingestion_cli_derives_start_from_frozen_history(tmp_path, monkeypatch):
    history = tmp_path / "history.js"
    history.write_text("window.__MODEL_PROBABILITY_HISTORY_DATA__ = "
                       + json.dumps({"snapshots": [snapshot()]}) + ";")
    service = Mock()
    service.ingest_since.return_value = []
    monkeypatch.setattr(fomc_ingestion, "FOMCIngestionService", lambda **kwargs: service)
    assert fomc_ingestion.main([
        "--db-path", str(tmp_path / "statements.db"), "--forecast-history-js", str(history),
    ]) == 0
    service.ingest_since.assert_called_once_with(date(2026, 10, 26))


def test_archive_rejects_lost_or_changed_snapshots(tmp_path):
    previous = tmp_path / "previous.js"
    current = tmp_path / "current.js"

    def write(path, snapshots):
        path.write_text("window.__MODEL_PROBABILITY_HISTORY_DATA__ = "
                        + json.dumps({"snapshots": snapshots}) + ";")

    original = snapshot()
    write(previous, [original])
    write(current, [original, snapshot(batch_id="batch-two")])
    verify_archive(current, previous)
    write(current, [{**original, "batch_id": "changed"}])
    with pytest.raises(ValueError, match="removes or changes"):
        verify_archive(current, previous)


def test_calibration_cli_scores_verified_statement_and_records_archive_hash(tmp_path):
    history = tmp_path / "history.js"
    decisions = tmp_path / "decisions.js"
    result = tmp_path / "report.json"
    history.write_text("window.__MODEL_PROBABILITY_HISTORY_DATA__ = "
                       + json.dumps({"snapshots": [snapshot()]}) + ";")
    previous = {"meeting_date": "2026-09-16", "decision": "hold", "target_lower": 4.0, "target_upper": 4.25}
    current = {**DECISIONS[0], "target_lower": 4.0, "target_upper": 4.25}
    decisions.write_text("window.__FOMC_HISTORY_DATA__ = "
                         + json.dumps({"2026": [current, previous]}) + ";")
    assert main([
        "--history-file", str(history), "--decisions-file", str(decisions),
        "--as-of", "2026-11-01", "--output", str(result),
    ]) == 0
    payload = json.loads(result.read_text())
    assert len(payload["history_sha256"]) == 64
    assert payload["evaluations"][0]["actual"] == "hold"
    assert payload["evaluations"][0]["status"] == "scored"


@pytest.mark.parametrize("invalid", [float("nan"), -0.1, 1.1])
def test_invalid_archived_probabilities_fail_explicitly(invalid):
    entry = snapshot()
    entry["variants"]["low"]["probabilities"]["hold"] = invalid
    with pytest.raises(CalibrationError, match="finite"):
        evaluate_batches({"snapshots": [entry]}, DECISIONS, as_of=date(2026, 11, 1))


def dispatcher():
    spec = importlib.util.spec_from_file_location("request_tuning", ROOT / "scripts/request-prediction-tuning.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def report():
    payload = evaluate_batches({"snapshots": [snapshot()]}, DECISIONS, as_of=date(2026, 11, 1))
    payload["history_sha256"] = "checksum"
    return payload


@pytest.mark.parametrize("state", ["open", "closed"])
def test_dispatch_deduplicates_already_assigned_or_closed_issues(monkeypatch, state):
    module = dispatcher()
    issue = {
        "number": 1, "title": "[Prediction calibration] October",
        "body": module.marker("2026-10-28:hold"), "state": state,
        "assignees": [{"login": "copilot-swe-agent[bot]"}], "html_url": "https://github.com/test/repo/issues/1",
    }
    api = Mock(return_value=[[issue]])
    monkeypatch.setattr(module, "gh_json", api)
    module.request_tuning(report(), repo="test/repo", base_branch="main")
    api.assert_called_once()


def test_dispatch_creates_then_verifies_copilot_assignment(monkeypatch):
    module = dispatcher()
    issue = {"number": 2, "html_url": "https://github.com/test/repo/issues/2"}
    api = Mock(side_effect=[
        [[]],
        {"data": {"repository": {"suggestedActors": {"nodes": [{"login": "copilot-swe-agent"}]}}}},
        issue,
        {"assignees": [{"login": "copilot-swe-agent[bot]"}]},
    ])
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(module, "gh_json", api)
    module.request_tuning(report(), repo="test/repo", base_branch="main")
    create = api.call_args_list[2]
    assert module.marker("2026-10-28:hold") in create.args[1]["body"]
    assert "PR description must include" in create.args[1]["body"]
    assert create.kwargs["write"]
    assignment = api.call_args_list[3].args[1]
    assert assignment["agent_assignment"]["base_branch"] == "main"
    assert assignment["assignees"] == [module.BOT]


def test_dispatch_links_large_report_artifact_instead_of_failing(monkeypatch):
    module = dispatcher()
    large_report = report()
    large_report["context"] = "x" * 65000
    issue = {"number": 2, "html_url": "https://github.com/test/repo/issues/2"}
    api = Mock(side_effect=[
        [[]],
        {"data": {"repository": {"suggestedActors": {"nodes": [{"login": "copilot-swe-agent"}]}}}},
        issue,
        {"assignees": [{"login": "copilot-swe-agent[bot]"}]},
    ])
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setenv("CALIBRATION_RUN_URL", "https://github.com/test/repo/actions/runs/123")
    monkeypatch.setenv("CALIBRATION_RUN_ID", "123")
    monkeypatch.setattr(module, "gh_json", api)
    module.request_tuning(large_report, repo="test/repo", base_branch="main")
    body = api.call_args_list[2].args[1]["body"]
    assert module.marker("2026-10-28:hold") in body
    assert "prediction-calibration-report-123" in body
    assert "gh run download 123" in body
    assert len(body.encode()) <= 60000
    assert large_report["context"] not in body


def test_dispatch_retries_unassigned_issue_without_creating_duplicate(monkeypatch):
    module = dispatcher()
    issue = {
        "number": 1, "title": "[Prediction calibration] October",
        "body": module.marker("2026-10-28:hold"), "state": "open",
        "assignees": [], "html_url": "https://github.com/test/repo/issues/1",
    }
    api = Mock(side_effect=[
        [[issue]],
        {"data": {"repository": {"suggestedActors": {"nodes": [{"login": "copilot-swe-agent"}]}}}},
        {"assignees": [{"login": "copilot-swe-agent[bot]"}]},
    ])
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(module, "gh_json", api)
    module.request_tuning(report(), repo="test/repo", base_branch="main")
    assert len(api.call_args_list) == 3
    assert api.call_args_list[-1].args[0][-1].endswith("/1/assignees")
