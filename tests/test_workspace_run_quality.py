import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4, uuid5

import httpx
import pytest

from core.runtime.events import (RuntimeEvent, RuntimeEventType, RunCompletedPayload,
    TimeoutPayload, ToolApprovalDecidedPayload, ToolCompletedPayload)
from core.runtime.event_journal_store import JournalRecord, journal_row_values
from core.workspace import run_quality as q
from core.workspace.evaluation_client import EvaluationBinding, QualityExample
from core.workspace.service import WorkspaceService
from tests.test_stage6_wp2_ownership import _create_user, _principal


async def setup_quality(db):
    actor = _principal(await _create_user(db, ("USER",)), "USER")
    ws = WorkspaceService(db)
    team = (await ws.create_team(actor, "quality")).space.id
    b = EvaluationBinding(space=team, tenant=actor.tenant_id, organization=uuid4(), project=uuid4(),
        quality_key_env="LOCAL_AGENT_QUALITY_KEY_TEST",
        quality_examples={"Q": QualityExample(answers=["A"], criteria="C")})
    client = SimpleNamespace(bindings={(b.tenant, team): b}, secret=uuid4().bytes)
    return SimpleNamespace(workspace_service=ws, evaluation_client=client), actor, b


def submission(actor, b):
    rid = str(uuid4())
    pin = dict(id=str(uuid4()), logical=str(uuid4()), role="STABLE", generation=1, skills={})
    return q.Run(run_id=rid, request_id=uuid4(), tenant_id=b.tenant, space_id=b.space,
        owner_user_id=actor.user_id, request_digest=q.digest(rid), configuration=dict(asset=pin))


@pytest.mark.asyncio
async def test_sweep_authorization_and_unknown_retry(clean_database, monkeypatch):
    db = clean_database
    state, actor, b = await setup_quality(db)
    client = state.evaluation_client
    monkeypatch.setenv(b.quality_key_env, uuid4().hex)
    sent = []
    def receive(request):
        sent.append((request.headers["Idempotency-Key"], request.content))
        if len(sent) == 1:
            raise httpx.ReadTimeout("response lost")
        return httpx.Response(503 if len(sent) == 2 else 200)

    async def pending():
        run = submission(actor, b)
        pin = run.configuration["asset"]
        key = (run.run_id, b.project, q.PROJECTION)
        body = dict(run=run.run_id, tenant=b.tenant, space=str(b.space), logical=pin["logical"],
                    version=pin["id"], input="Q", answer="A", criteria="C",
                    id=str(uuid5(b.project, f"{b.tenant}/{b.space}/{run.run_id}/{q.PROJECTION}")))
        async with db.transaction() as s:
            s.add(run)
            s.add(q.Delivery(run_id=key[0], project=b.project, projection=q.PROJECTION, evidence=body,
                next_attempt=datetime.now(UTC), attempts=0))
        return key

    async def inspect(key, retry=False):
        async with db.transaction() as s:
            row = await s.get(q.Delivery, key)
            if retry:
                assert row.next_attempt > datetime.now(UTC)
                row.next_attempt = datetime.now(UTC)
            else:
                assert row.next_attempt is None
            return row.receipt

    async with httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(receive)) as http:
        client.http = http
        key = await pending()
        with pytest.raises(httpx.ReadTimeout):
            await q.sweep(state, client, b)
        assert (await inspect(key, True))["unknown"]
        await q.sweep(state, client, b)
        assert (await inspect(key, True))["unknown"]
        await q.sweep(state, client, b)
        assert (await inspect(key))["status"] == "CONFIRMED"
        assert len(sent) == 3 and len(set(sent)) == 1 and json.loads(sent[0][1])["answer"] == "A"
        for changes in [dict(quality_examples={}), dict(quality_key_env=None), dict(space=uuid4()),
                        dict(project=uuid4()), dict(quality_examples={"other": b.quality_examples["Q"]}),
                        dict(quality_examples={"Q": QualityExample(answers=["B"], criteria="C")}),
                        dict(quality_examples={"Q": QualityExample(answers=["A"], criteria="D")})]:
            key = await pending()
            updated = b.model_copy(update=changes)
            state.evaluation_client = SimpleNamespace(bindings={(b.tenant, updated.space): updated},
                                                       http=http, secret=client.secret)
            await q.sweep(state, client, b)
            assert (await inspect(key))["status"] == "QUARANTINED"
            assert len(sent) == 3

        state.evaluation_client = client
        key = await pending()
        original = q.authorization
        def revoke_after_claim(current, delivery, run):
            decision = original(current, delivery, run)
            current.bindings[(b.tenant, b.space)] = b.model_copy(update=dict(quality_examples={}))
            return decision
        with monkeypatch.context() as patch:
            patch.setattr(q, "authorization", revoke_after_claim)
            await q.sweep(state, client, b)
        assert (await inspect(key))["reason"] == "CONTENT_REVOKED" and len(sent) == 3
        client.bindings[(b.tenant, b.space)] = b
        for changed in (True, False):
            key = await pending()
            async with db.transaction() as s:
                row = await s.get(q.Delivery, key)
                row.receipt = dict(status="UNKNOWN", unknown=True, digest=q.digest(row.evidence))
                if changed:
                    row.evidence = dict(row.evidence, answer="B")
                    b.quality_examples["Q"].answers.append("B")
                else:
                    b.quality_examples.clear()
            await q.sweep(state, client, b)
            receipt = await inspect(key)
            assert receipt["unknown"] and receipt["reason"] == ("CONTENT_CHANGED" if changed else "CONTENT_REVOKED")
            assert len(sent) == 3


@pytest.mark.asyncio
async def test_quality_runtime_signals_and_current_verdict(clean_database):
    db = clean_database
    state, actor, b = await setup_quality(db)
    now = datetime.now(UTC)
    cases = [("FAILED", "DEADLINE_EXCEEDED"), ("FAILED", "PROVIDER_TIMEOUT"), ("FAILED", "INTERNAL"),
             ("CANCELLED", None), ("FAILED", "TOOL_APPROVAL_REJECTED"), ("FAILED", "TOOL_PERMISSION_DENIED"),
             ("SUCCEEDED", None), ("UNKNOWN", None), ("FAILED", None)]
    ids = []
    async with db.transaction() as s:
        for i, (status, code) in enumerate(cases):
            row = submission(actor, b)
            s.add(row)
            ids.append(row.run_id)
            events = []
            if i == 4:
                events.append(("TOOL_APPROVAL_DECIDED", ToolApprovalDecidedPayload(
                    "approval", "a"*64, "b"*64, "REJECTED", "c"*64)))
            if i == 5:
                events.append(("TOOL_COMPLETED", ToolCompletedPayload("tool", False, code)))
            if i == 8:
                events.append(("TIMEOUT", TimeoutPayload("runtime")))
            events.append(("RUN_COMPLETED", RunCompletedPayload(status, "COMPLETED" if i == 6 else "UNHANDLED_ERROR", safe_error_code=code)))
            s.add(q.Control(run_id=row.run_id, state="CLOSED", terminal_sequence=len(events), created_at=now-timedelta(seconds=1)))
            for seq, (kind, payload) in enumerate(events, 1):
                ev = RuntimeEvent(RuntimeEvent.CURRENT_SCHEMA_VERSION, str(uuid4()), row.run_id, uuid4().hex,
                                  seq, RuntimeEventType(kind), now, "fixture", payload)
                s.add(q.Event(**journal_row_values(JournalRecord.from_event(ev))))
    async def send(*args):
        return 200, dict(items=[dict(run=ids[i], observation=str(j), result=str(j), body_available=True, ordinal=j, outcome="MATERIALIZED", verdict=v)
            for i in (0, 1) for j, v in enumerate(["INCONCLUSIVE", "PASS", "FAIL"][:2+i])]), None
    state.evaluation_client.send = send
    result = await q.report(state, actor, b.space, role="STABLE")
    items = {r["run"]: r for r in result["items"]}
    assert {i for i, k in enumerate(ids) if items[k]["timed_out"]} == {0, 1, 8}
    assert items[ids[2]]["technical_failure"]
    assert items[ids[4]]["approval_denied"] == items[ids[5]]["denied"] == 1
    assert not any(items[ids[i]]["technical_failure"] for i in (3, 4, 5, 6, 7))
    assert [items[k]["business"] for k in ids[:2]] == ["PASS", "FAIL"]
    assert [items[k]["status"] for k in ids] == [x[0] for x in cases]

    async def unavailable(*args):
        raise q.WorkspaceError("EVALUATION_UNAVAILABLE", 503, "offline")
    state.evaluation_client.send = unavailable
    result = await q.report(state, actor, b.space, source="NONE")
    assert not result["available"] and not result["items"]


def test_current_evidence_group_and_late_missing():
    def work(order, verdict, **changes):
        row = dict(ordinal=order, observation=str(order), result=str(order), verdict=verdict,
                   body_available=True, required=True, outcome="MATERIALIZED")
        return {**row, **changes}

    missing = work(5, "INCONCLUSIVE", body_available=False)
    history = [missing]
    assert q.effective_quality(history) == ("UNKNOWN", None)
    for order, verdict in enumerate(["PASS", "FAIL", "PASS"], 1):
        current = work(order, verdict)
        history.insert(0, current)
        assert q.effective_quality(history) == (verdict, current)
    for outcome in ("NOT_SAMPLED", "ALREADY_SAMPLED", "SKIPPED_BUDGET"):
        assert q.effective_quality(history + [work(6, "", outcome=outcome)])[0] == "PASS"
    for verdict in ("", "INCONCLUSIVE", "ERROR"):
        unknown = work(4, verdict)
        assert q.effective_quality(history + [unknown])[0] == "UNKNOWN"
        assert q.effective_quality([work(4, "PASS"), unknown])[0] == "UNKNOWN"
        assert q.effective_quality([unknown, work(4, "FAIL")])[0] == "FAIL"
    assert q.effective_quality([work(4, "PASS"), work(4, "", required=False)])[0] == "PASS"


@pytest.mark.asyncio
async def test_signed_quality_batches_keep_verified_runs():
    binding = SimpleNamespace(tenant="tenant", space=uuid4())
    async def check(n, failures=(), status=503, mixed=True, omit=False):
        calls = []
        async def send(actor, b, manage, method, path):
            ids = path.split("/")[-1].split(",")
            calls.append(len(ids))
            if len(calls) in failures:
                raise q.WorkspaceError("unavailable", status, "controlled")
            return 200, dict(items=[dict(run=k, observation=k, outcome="MATERIALIZED",
                ordinal=1, body_available=True, result=k, verdict="PASS" if int(k)%3==0 else "FAIL")
                for k in reversed(ids) if mixed and int(k)%3!=2 and not (omit and k=="0")],
                unobserved=[k for k in ids if not mixed or int(k)%3==2]), None
        client = SimpleNamespace(bindings={(binding.tenant, binding.space):binding}, send=send)
        items = [dict(run=str(i), targeted=[str(i)] if i%3==1 else [], quality=[], sample="UNKNOWN") for i in range(n)]
        await q.query_quality(SimpleNamespace(evaluation_client=client), None, binding, True, items)
        assert calls == [min(20,n-i) for i in range(0,n,20)][:2 if status==403 else None]
        for i, item in enumerate(items):
            if status==403 or i//20+1 in failures or (omit and not i):
                assert item["sample"]=="UNKNOWN" and not item["quality"]
            else:
                assert item["sample"]==(("RANDOM","TARGETED","NONE")[i%3] if mixed else "NONE")
                assert all(x["run"]==str(i) for x in item["quality"])
                assert q.effective_quality(item["quality"])[0]==(("PASS","FAIL","UNKNOWN")[i%3] if mixed else "UNKNOWN")
        return sum(x["sample"]=="UNKNOWN" for x in items)

    for n in (1,20,21,100):
        assert await check(n)==0
    for failures in ([1],[2],[5],[2,4],[1,2,3,4,5]):
        assert await check(100,failures)==20*len(failures)
    assert await check(100,[2],mixed=False)==20
    assert await check(100,[2],403)==100
    assert await check(100,omit=True)==1
    assert await check(100)==0


@pytest.mark.asyncio
async def test_failure_review_tracks_effective_observation_and_current_consent(clean_database):
    db = clean_database
    state, actor, binding = await setup_quality(db)
    binding.releases["AGENT"] = SimpleNamespace(profile="test")
    binding.profiles["test"] = SimpleNamespace(run={"evaluators": [{"metrics": [{}]}]})
    run = submission(actor, binding)
    rid, pin = run.run_id, run.configuration["asset"]
    projection = q.PROJECTION + ".negative"
    observation = str(uuid5(binding.project, f"{binding.tenant}/{binding.space}/{rid}/{projection}"))
    body = dict(id=observation, run=rid, tenant=binding.tenant, space=str(binding.space),
                logical=pin["logical"], version=pin["id"], input="Q", answer="A", criteria="C",
                reasons=["NEGATIVE_FEEDBACK"])
    async with db.transaction() as s:
        s.add(run)
        s.add(q.Control(run_id=rid, state="CLOSED", terminal_sequence=1, created_at=datetime.now(UTC)))
        s.add(q.Delivery(run_id=rid, project=binding.project, projection=projection, attempts=1,
                         receipt=dict(status="CONFIRMED", observation=observation), evidence=body))

    posts = []
    current = dict(run=rid, outcome="MATERIALIZED", body_available=True, ordinal=2, observation=observation,
                   result=str(uuid4()), verdict="FAIL")
    async def send(actor, b, manage, method, path, **kwargs):
        if method == "POST":
            posts.append(kwargs["body"]["source"])
            return 200, dict(id=str(uuid4())), None
        return 200, dict(items=[
            dict(current, ordinal=1, observation="previous", result="old"),
            current,
            dict(current, ordinal=3, observation="late", result="missing", body_available=False, verdict="INCONCLUSIVE")
        ]), None

    state.evaluation_client.send = send
    request = dict(issue="JUDGE_FAIL", result=current["result"])
    item = await q.review(state, actor, binding.space, rid, request)
    assert await q.review(state, actor, binding.space, rid, request) == item
    assert posts == [dict(type="ONLINE_RESULT", result_id=current["result"])]
    binding.quality_examples.clear()
    row = (await q.report(state, actor, binding.space))["items"][0]
    assert row["business"] == "FAIL" and not row["evidence"] and not row["deliveries"]
    with pytest.raises(q.WorkspaceError):
        await q.review(state, actor, binding.space, rid, request)
    assert len(posts) == 1
