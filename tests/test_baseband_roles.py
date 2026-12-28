import json

from core.stage8.baseband_roles import specialist_input


def test_legacy_single_event_input_stays_unchanged():
    event = {key: value for key, value in {
        "job": 42, "env": "E1", "build": "B1", "case_id": "C1", "revision": 2,
        "outcome": "FAIL", "actual_gain": 3, "expected_gain": 2,
    }.items()}
    raw = specialist_input(event)
    for key, value in event.items():
        assert json.dumps(value) in raw or f'"{key}": "{value}"' in raw
    assert "entries" not in raw


def test_large_cancelled_batch_uses_bounded_evidence_sample():
    event = {
        "id": "a" * 32,
        "kind": "INSUFFICIENT_EVIDENCE",
        "entries": [{"case_id": f"C{i}", "job": None, "outcome": "UNSETTLED"} for i in range(207)],
        "jobs": [{"job": None, "status": "CANCELLED"}],
    }
    raw = specialist_input(event)
    assert len(raw) < 4000
    assert '"entry_count": 207' in raw
    assert '"affected_case_count": 207' in raw
    assert '"omitted_entries_count": 201' in raw
    assert raw.count('"case_id"') == 6
