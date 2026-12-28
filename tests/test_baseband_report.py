import json

import pytest

from core.stage8.baseband_report import assess


def test_baseband_unknown_and_incomplete_team():
    trace = "b" * 32
    runs = [
        {"role": role, "run_id": role, "output": "待确认"}
        for role in ("feature", "risk", "plan", "case", "guardian", "triage")
    ]
    runs[-1]["output"] = json.dumps({"mechanism": "UNKNOWN", "summary": "证据不足"})
    record = {
        "trace_id": trace,
        "event": {"id": trace, "outcome": "FAIL"},
        "mission": {"runs": runs},
    }
    report = assess(record)
    assert report["decidability"] == "INSUFFICIENT_EVIDENCE"
    assert report["execution_id"] == "triage"
    runs[0]["role"] = "plan"
    with pytest.raises(ValueError, match="role count"):
        assess(record)


def test_baseband_insufficient_evidence_single_triage():
    trace = "c" * 32
    record = {
        "trace_id": trace,
        "input_digest": "d" * 64,
        "event": {"id": trace, "outcome": "UNKNOWN"},
        "mission": {"runs": [{"role": "triage", "run_id": "triage-1", "output": json.dumps({"mechanism": "UNKNOWN", "summary": "取消且证据不足"})}]},
    }
    report = assess(record, allow_triage_only=True)
    assert report["input_digest"] == "d" * 64
    assert report["decidability"] == "INSUFFICIENT_EVIDENCE"
    assert report["uncertainties"]
    with pytest.raises(ValueError, match="outcome"):
        assess(record)
