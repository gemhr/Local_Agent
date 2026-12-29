import json

from core.runtime.multi_agent_planning import (
    DirectAnswerDecision,
    StrictPlanningDecisionParser,
)
from scripts.capacity.department_stub import DepartmentStub


def _query(payload):
    return (
        "STAGE44_CAPACITY_INPUT_V2\n"
        + json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n请只输出判定 JSON。"
    )


def _answer(payload):
    engine = DepartmentStub()
    query = _query(payload)
    return json.loads("".join(engine.generate([{"role": "user", "content": query}])))


def _manual(result):
    return {
        "source_key": f"manual-{result}",
        "reference": {"semantic": "MANUAL_CASE", "case_id": "C1", "revision": 1},
        "facts": {
            "mode": "MANUAL_CASE",
            "run_status": "FAILED",
            "job_status": "COMPLETED",
            "results": [{"ordinal": 1, "result": result}],
        },
    }


def _ci(first, rerun=None, run_status="COMPLETED"):
    return {
        "source_key": "ci-key",
        "reference": {
            "semantic": "CI_FROZEN_POSITION",
            "frozen_position": 1,
            "case_id": "C1",
            "revision": 1,
        },
        "facts": {
            "mode": "CI_FROZEN_POSITION",
            "run_status": run_status,
            "first": first,
            "rerun": rerun,
            "first_dispatched": first is not None,
            "rerun_dispatched": rerun is not None,
        },
    }


def _row(result, status="COMPLETED", revision=1, case_id="C1"):
    return {
        "result": result,
        "job_status": status,
        "job": 1,
        "unit": 2,
        "attempt": 3,
        "case_id": case_id,
        "revision": revision,
        "chunk": 1,
        "ordinal": 1,
        "case_matches": case_id == "C1",
        "revision_matches": revision == 1,
    }


def test_capacity_stub_depends_on_visible_facts_not_fixed_answer():
    passed = _answer(_manual("PASS"))
    failed = _answer(_manual("FAIL"))
    assert passed["schema"] == "stage44.capacity.decision.v2"
    assert passed["disposition"] == "SETTLED" and passed["final_outcome"] == "PASS"
    assert failed["final_outcome"] == "FAIL"
    assert passed["source_key"] != failed["source_key"]
    assert passed != failed


def test_capacity_stub_classifies_rerun_cancellation_and_missing_evidence():
    recovered = _answer(_ci(_row("FAIL"), _row("PASS")))
    assert recovered["disposition"] == "SETTLED"
    assert recovered["final_outcome"] == "PASS"
    assert recovered["rerun_changed"] is True
    unchanged = _answer(_ci(_row("FAIL"), _row("FAIL")))
    assert unchanged["rerun_changed"] is False and unchanged["final_outcome"] == "FAIL"
    missing = _answer(_ci(_row("FAIL")))
    assert (
        missing["disposition"] == "UNKNOWN"
        and missing["reason"] == "MISSING_REQUIRED_RERUN"
    )
    cancelled = _answer(_ci(_row(None, status="CANCELLED")))
    assert cancelled["disposition"] == "INSUFFICIENT_EVIDENCE"
    assert cancelled["final_outcome"] == "CANCELLED"
    undispatched = _answer(_ci(None, run_status="STOPPED"))
    assert (
        undispatched["final_outcome"] == "UNDISPATCHED"
        and undispatched["reason"] == "NOT_DISPATCHED"
    )
    mismatch = _answer(_ci(_row("PASS", revision=2)))
    assert mismatch["disposition"] == "UNKNOWN"
    assert mismatch["reason"] == "FROZEN_IDENTITY_MISMATCH"


def test_capacity_stub_planner_direct_answer_schema_and_fail_closed():
    engine = DepartmentStub()
    query = _query(_manual("PASS"))
    plan = "".join(
        engine.generate(
            [
                {"role": "system", "content": "你是 LocalAgent Planner。只输出 JSON。"},
                {"role": "user", "content": query},
            ]
        )
    )
    parsed = StrictPlanningDecisionParser.parse(plan)
    assert isinstance(parsed, DirectAnswerDecision)
    assert parsed.agent_id == "data_analyst"
    malformed = "".join(
        engine.generate(
            [
                {"role": "user", "content": "STAGE44_CAPACITY_INPUT_V2\nnot-json\n"},
            ]
        )
    )
    assert json.loads(malformed) == {
        "schema": "stage44.capacity.decision.v2",
        "error": "INVALID_CAPACITY_INPUT",
    }
    fixed = "".join(
        engine.generate([{"role": "user", "content": "ordinary capacity probe"}])
    )
    assert fixed == "Layer1 deterministic completion."
    assert _answer(_manual("PASS")) != _answer(_ci(_row("PASS")))


def test_capacity_negative_controls_reject_wrong_state_or_swapped_source():
    expected = {
        "schema": "stage44.capacity.decision.v2",
        "source_key": "a",
        "reference": {"semantic": "MANUAL_CASE", "case_id": "C1", "revision": 1},
        "disposition": "SETTLED",
        "final_outcome": "PASS",
        "rerun_changed": None,
        "reason": "SETTLED_PASS",
    }
    wrong_state = _answer(_manual("FAIL"))
    swapped = _answer({**_manual("PASS"), "source_key": "b"})
    fixed = "Layer1 deterministic completion."
    for negative in (wrong_state, swapped, fixed):
        assert negative != expected
