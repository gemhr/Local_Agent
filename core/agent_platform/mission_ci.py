"""CI 权威事务写入提示。唤醒后重新查验业务关联，不信任事件摘要中的结论。"""
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from core.agent_platform.missions import Inbox, Event, digest, deny
from core.ci_simulation.models import CIExecutionRow as Execution, ScenarioInstanceRow
from core.incidents.models import IncidentRow, IncidentActionRow, IncidentVerificationRow


async def record(s, instance, kind, source_id, when, ref, *, source="synthetic_ci"):
    if instance.scenario_key != "stale_case_input":
        return
    identity = dict(tenant_id=instance.tenant_id, source=source, source_event_id=source_id)
    signature = digest([instance.instance_id, kind, ref])
    pk = await s.scalar(insert(Inbox).values(**identity, event_pk=uuid4(), event_type=kind,
        subject_type="CI_INSTANCE", subject_id=instance.instance_id, source_version="1", occurred_at=when,
        evidence_ref=ref, payload_digest=signature, safe_summary={"kind": kind})
        .on_conflict_do_nothing(index_elements=list(identity)).returning(Inbox.event_pk))
    if not pk and await s.scalar(select(Inbox.payload_digest).filter_by(**identity)) != signature:
        deny("MISSION_EVENT_CONFLICT", 409)
    return pk


def unmatched(m):
    seen = select(Event.sequence).where(Event.mission_id == m.mission_id,
        Event.source_event_pk == Inbox.event_pk).correlate_except(Event).exists()
    return select(Inbox).where(Inbox.tenant_id == m.tenant_id, Inbox.subject_type == m.subject_type,
        Inbox.subject_id == m.subject_id, ~seen)


async def latest(s, m):
    scope = m.definition_json["scope"]
    query = select(IncidentRow, Execution).join(Execution, IncidentRow.execution_id == Execution.execution_id).where(
        IncidentRow.tenant_id == m.tenant_id, IncidentRow.owner_user_id == m.owner_user_id,
        Execution.instance_id == m.subject_id, Execution.case_id == scope["case"],
        Execution.environment_id == scope["environment"], Execution.outcome == "FAIL")
    if m.facts:
        query = query.where(IncidentRow.incident_id == m.facts["incident"])
    pair = (await s.execute(query.order_by(Execution.completed_at, Execution.execution_id).limit(1))).first()
    if not pair:
        return {}
    incident, origin = pair
    instance = await s.get(ScenarioInstanceRow, m.subject_id)
    result = origin
    fact = dict(incident=incident.incident_id, origin=origin.execution_id)
    checks = await s.scalars(select(IncidentVerificationRow).where(
        IncidentVerificationRow.incident_id == incident.incident_id,
        IncidentVerificationRow.created_by_user_id == m.owner_user_id,
        IncidentVerificationRow.instance_id == m.subject_id,
        IncidentVerificationRow.state_revision == instance.state_revision,
    ).order_by(IncidentVerificationRow.completed_at.desc()).limit(1))
    check = checks.first()
    if check:
        item = next((i for i in check.items if i["case_id"] == origin.case_id), None)
        retest = await s.get(Execution, item["execution_id"]) if item else None
        if (retest and retest.execution_id != origin.execution_id and retest.instance_id == m.subject_id
                and retest.case_id == origin.case_id and retest.environment_id == origin.environment_id
                and retest.state_revision == check.state_revision and retest.completed_at >= origin.completed_at):
            action = await s.scalar(select(IncidentActionRow).where(
                IncidentActionRow.incident_id == incident.incident_id, IncidentActionRow.status == "APPLIED",
                IncidentActionRow.action_kind == "REFRESH_CASE_INPUT",
                IncidentActionRow.confirmed_by_user_id == m.owner_user_id,
                IncidentActionRow.applied_state_revision == check.state_revision,
                IncidentActionRow.confirmed_at <= retest.completed_at))
            if action or retest.outcome == "FAIL":
                result = retest
                fact.update(verification=check.verification_id, action=action.action_id if action else None)
    error = next((x["error"] for x in result.summary["stages"] if x["error"]), None)
    return dict(fact, execution=result.execution_id, digest=result.evidence_digest, outcome=result.outcome,
                case=result.case_id, environment=result.environment_id, error=error)
