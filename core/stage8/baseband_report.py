import hashlib
import json
import re
from collections import Counter


def assess(record, allow_triage_only=False):
    if not isinstance(record, dict):
        raise TypeError("record")
    tid = record.get("trace_id")
    if not isinstance(tid, str) or not re.fullmatch(r"[0-9a-f]{32}", tid):
        raise ValueError("trace_id")
    ev = record.get("event")
    if not isinstance(ev, dict):
        raise TypeError("event")
    if ev.get("id") != tid:
        raise ValueError("event.id")
    if ev.get("outcome") not in (("FAIL", "UNKNOWN") if allow_triage_only else ("FAIL",)):
        raise ValueError("outcome")
    ms = record.get("mission")
    if not isinstance(ms, dict):
        raise TypeError("mission")
    runs = ms.get("runs")
    if not isinstance(runs, list):
        raise TypeError("runs")
    roles = ("feature", "risk", "plan", "case", "triage", "guardian")
    if len(runs) != (1 if allow_triage_only else 6):
        raise ValueError("role count")
    cnt = Counter()
    by = {}
    for r in runs:
        if not isinstance(r, dict):
            raise TypeError("run")
        role = r.get("role")
        cnt[role] += 1
        by.setdefault(role, r)
    for role in (("triage",) if allow_triage_only else roles):
        if cnt.get(role, 0) != 1:
            raise ValueError("role count")
    for role in (("triage",) if allow_triage_only else roles):
        o = by[role].get("output")
        if not isinstance(o, str) or not o.strip():
            raise ValueError("output")
    s = by["triage"]["output"].strip()
    m = re.fullmatch(r"```[a-zA-Z0-9_-]*\r?\n(.*?)\r?\n```", s, re.DOTALL)
    jt = m.group(1) if m else s
    try:
        p = json.loads(jt)
    except json.JSONDecodeError as exc:
        raise ValueError("triage json") from exc
    if not isinstance(p, dict) or set(p.keys()) != {"mechanism", "summary"}:
        raise ValueError("triage shape")
    mech = p["mechanism"]
    if mech not in ("GAIN_MISMATCH", "UNKNOWN"):
        raise ValueError("mechanism")
    sm = p["summary"]
    if (
        not isinstance(sm, str)
        or not sm.strip()
        or not re.search(r"[\u4e00-\u9fff]", sm)
    ):
        raise ValueError("summary")
    d = record.get("input_digest") or hashlib.sha256(
        json.dumps(
            ev, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    if mech == "GAIN_MISMATCH":
        f = {
            "category": "INPUT_CONFIGURATION",
            "mechanism": "GAIN_MISMATCH",
            "owner_role": "TEST_OWNER",
            "recommended_action": "ALIGN_BASEBAND_INPUT",
            "supporting_evidence": [{"evidence_id": tid, "digest": d}],
            "counter_evidence": [],
            "uncertainties": ["同差异分组仅为调查假设，尚未独立确认软件根因"],
        }
    else:
        f = {
            "category": "UNDETERMINED",
            "mechanism": "UNKNOWN",
            "owner_role": "UNKNOWN",
            "recommended_action": "COLLECT_EXECUTION_RECEIPT",
            "supporting_evidence": [{"evidence_id": tid, "digest": d}],
            "counter_evidence": [],
            "uncertainties": ["缺少完整执行结果或独立机制证据，需要人工补证"],
        }
    return {
        "schema_version": "baseband-diagnosis.v1",
        "incident_id": tid,
        "execution_id": by["triage"].get("run_id"),
        "input_digest": d,
        "evidence_summary": sm,
        "decidability": "SUPPORTED"
        if mech == "GAIN_MISMATCH"
        else "INSUFFICIENT_EVIDENCE",
        "candidate_findings": [f],
        "uncertainties": f["uncertainties"],
    }
