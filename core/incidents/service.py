"""业务事务、访问范围与报告封存；不执行 Runtime。"""
from datetime import datetime, timezone
from uuid import uuid4
from sqlalchemy import select, func
from core.ci_simulation import service as simulation
from core.ci_simulation import tlv_input
from core.ci_simulation.models import CIExecutionRow, ScenarioInstanceRow
from core.incidents.models import IncidentRow, InvestigationRow, IncidentActionRow, IncidentVerificationRow
from core.incidents.contracts import CIError
from core.persistence.models import ObjectOwnershipRow

AGENT_ID = "ci_incident_investigator"
AGENT_VERSION = "1.0.0"


def evidence_catalog(execution):
    return [{k: e[k] for k in ("evidence_id", "kind", "availability", "media_type", "digest")} for e in execution.evidence_manifest]


def require_human(principal):
    if principal.principal_kind != "HUMAN":
        raise CIError("CI_HUMAN_REQUIRED", 403)


class IncidentService:
    def __init__(self, database):
        self.database = database

    async def create_scenario(self, principal, key, request_id):
        async with self.database.transaction() as session:
            return await simulation.create_instance(session, principal, key, request_id)

    async def execute(self, principal, instance_id, request_id, **options):
        require_human(principal)
        async with self.database.transaction() as session:
            execution, created = await simulation.execute_instance(session, principal, instance_id, request_id, **options)
            incident = (await session.execute(select(IncidentRow).where(IncidentRow.execution_id == execution.execution_id))).scalar_one_or_none()
            if created and (execution.outcome == "FAIL" or execution.execution_snapshot.get("schema_version") in {"baseband-input.v1", "baseband-input.v2"}):
                incident = IncidentRow(incident_id=str(uuid4()), execution_id=execution.execution_id,
                    tenant_id=principal.tenant_id, owner_user_id=principal.user_id,
                    title=("CI 执行调查 · " if execution.execution_snapshot.get("schema_version") in {"baseband-input.v1", "baseband-input.v2"} else "CI 执行失败 · ") + execution.case_id,
                    status="OPEN", session_id=str(uuid4()), created_at=execution.completed_at)
                session.add(incident)
                await session.flush()
            if created:
                from core.agent_platform.mission_ci import record
                await record(session, await session.get(ScenarioInstanceRow, instance_id), "EXECUTION",
                    execution.execution_id, execution.completed_at, dict(execution=execution.execution_id,
                    incident=incident.incident_id if incident else None, case=execution.case_id,
                    environment=execution.environment_id, digest=execution.evidence_digest))
            return execution, incident, created

    async def owned_incident(self, session, principal, incident_id, *, lock=False):
        query = select(IncidentRow).where(IncidentRow.incident_id == incident_id,
            IncidentRow.tenant_id == principal.tenant_id, IncidentRow.owner_user_id == principal.user_id)
        row = (await session.execute(query.with_for_update().execution_options(populate_existing=True) if lock else query)).scalar_one_or_none()
        if row is None:
            raise CIError("CI_NOT_FOUND", 404)
        return row

    async def resolution_scope(self, session, principal, incident_id, *, lock=False):
        """人工操作统一按 instance → incident 顺序加锁。"""
        require_human(principal)
        incident = await self.owned_incident(session, principal, incident_id)
        origin = await session.get(CIExecutionRow, incident.execution_id)
        if lock and "workflow_source" in origin.execution_snapshot:
            from core.ci_simulation.coverage_execution import lock_task
            linked = await session.get(ScenarioInstanceRow, origin.instance_id)
            await lock_task(session, principal, linked)
        query = select(ScenarioInstanceRow).where(ScenarioInstanceRow.instance_id == origin.instance_id,
            ScenarioInstanceRow.owner_user_id == principal.user_id, ScenarioInstanceRow.tenant_id == principal.tenant_id)
        instance = (await session.execute(query.with_for_update() if lock else query)).scalar_one_or_none()
        if instance is None:
            raise CIError("CI_NOT_FOUND", 404)
        if lock:
            incident = await self.owned_incident(session, principal, incident_id, lock=True)
        return incident, origin, instance

    async def list_incidents(self, principal, limit):
        async with self.database.session() as session:
            rows = (await session.execute(select(IncidentRow).where(IncidentRow.tenant_id == principal.tenant_id,
                IncidentRow.owner_user_id == principal.user_id).order_by(IncidentRow.created_at.desc(), IncidentRow.incident_id).limit(limit))).scalars().all()
            result = []
            for row in rows:
                execution = await session.get(CIExecutionRow, row.execution_id)
                latest = (await session.execute(select(InvestigationRow.investigation_id).where(InvestigationRow.incident_id == row.incident_id)
                    .order_by(InvestigationRow.report_version.desc()).limit(1))).scalar_one_or_none()
                result.append(dict(incident_id=row.incident_id, title=row.title, status=row.status, execution_id=row.execution_id,
                    outcome=execution.outcome, created_at=row.created_at, latest_investigation_id=latest))
            return result

    async def detail(self, principal, incident_id):
        async with self.database.session() as session:
            row, execution, instance = await self.resolution_scope(session, principal, incident_id)
            investigations = (await session.execute(select(InvestigationRow).where(InvestigationRow.incident_id == incident_id)
                .order_by(InvestigationRow.report_version.desc()))).scalars().all()
            from core.incidents.operations import action_payload
            from core.incidents.verification import closure_eligibility, verification_payload
            actions = (await session.execute(select(IncidentActionRow).where(IncidentActionRow.incident_id == incident_id)
                .order_by(IncidentActionRow.created_at.desc(), IncidentActionRow.action_id))).scalars().all()
            verifications = (await session.execute(select(IncidentVerificationRow).where(IncidentVerificationRow.incident_id == incident_id)
                .order_by(IncidentVerificationRow.completed_at.desc(), IncidentVerificationRow.verification_id))).scalars().all()
            from core.incidents.joint_diagnosis import rule_report
            return dict(incident_id=row.incident_id, title=row.title, status=row.status, created_at=row.created_at,
                instance_id=instance.instance_id, state_revision=instance.state_revision,
                closed_at=row.closed_at, closed_by_user_id=row.closed_by_user_id, closure=row.closure_payload,
                actions=[action_payload(a, instance.state_revision) for a in actions],
                verifications=[await verification_payload(session, v, execution) for v in verifications],
                closure_eligibility=await closure_eligibility(session, row, execution, instance),
                workflow_source=execution.summary.get("workflow_source"),
                rule_diagnosis=(rule_report(row.incident_id, execution) if "workflow_source" in execution.execution_snapshot else None),
                diagnosis_source="RULE" if "workflow_source" in execution.execution_snapshot else None, model_execution="NOT_EXECUTED" if "workflow_source" in execution.execution_snapshot else None, planning_model_execution="EXECUTED" if execution.execution_snapshot.get("workflow_source",{}).get("candidate_kind")=="AGENT" else "NOT_EXECUTED",
                execution=execution.summary, evidence=evidence_catalog(execution),
                investigations=[dict(investigation_id=i.investigation_id, run_id=i.run_id, report_version=i.report_version,
                    projection_status=i.projection_status) for i in investigations])

    async def related_execution(self, session, principal, incident_id, execution_id):
        incident, origin, instance = await self.resolution_scope(session, principal, incident_id)
        row = await session.get(CIExecutionRow, execution_id)
        if row is None or row.instance_id != instance.instance_id:
            raise CIError("CI_NOT_FOUND", 404)
        if execution_id != origin.execution_id:
            batches = (await session.execute(select(IncidentVerificationRow).where(IncidentVerificationRow.incident_id == incident_id))).scalars().all()
            if not any(item["execution_id"] == execution_id for batch in batches for item in batch.items):
                raise CIError("CI_NOT_FOUND", 404)
        return row

    async def execution_detail(self, principal, incident_id, execution_id, evidence_id=None):
        async with self.database.session() as session:
            row = await self.related_execution(session, principal, incident_id, execution_id)
            if evidence_id is not None:
                return self.evidence(row, incident_id, evidence_id)
            return dict(execution_id=row.execution_id, state_revision=row.state_revision,
                summary=row.summary, evidence=evidence_catalog(row))

    async def read_evidence(self, principal, incident_id, evidence_id):
        async with self.database.session() as session:
            row = await self.owned_incident(session, principal, incident_id)
            execution = await session.get(CIExecutionRow, row.execution_id)
            return self.evidence(execution, incident_id, evidence_id)

    @staticmethod
    def evidence(execution, incident_id, evidence_id):
        value = next((e for e in execution.evidence_manifest if e["evidence_id"] == evidence_id), None)
        if value is None:
            raise CIError("CI_EVIDENCE_SCOPE_DENIED", 404)
        return dict(incident_id=incident_id, **value)

    async def admit(self, principal, incident_id, request_id, *, run_id=None, session_id=None):
        async with self.database.transaction() as session:
            return await self.admit_in_transaction(session, principal, incident_id, request_id,
                run_id=run_id, session_id=session_id)

    async def admit_in_transaction(self, session, principal, incident_id, request_id, *, run_id=None, session_id=None):
        incident = await self.owned_incident(session, principal, incident_id, lock=True)
        old = (await session.execute(select(InvestigationRow).where(InvestigationRow.incident_id == incident_id,
            InvestigationRow.request_id == request_id))).scalar_one_or_none()
        if old:
            if ((run_id is not None and old.run_id != run_id)
                    or (session_id is not None and old.session_id != session_id)):
                raise CIError("CI_REQUEST_CONFLICT", 409)
            return old, False
        version = (await session.execute(select(func.max(InvestigationRow.report_version)).where(InvestigationRow.incident_id == incident_id))).scalar() or 0
        execution = await session.get(CIExecutionRow, incident.execution_id)
        from core.ci_simulation.baseband import AGENT_ID as BASEBAND_AGENT, SCHEMA
        agent_id = BASEBAND_AGENT if execution.execution_snapshot.get("schema_version") in {SCHEMA, "baseband-input.v2"} else AGENT_ID
        row = InvestigationRow(investigation_id=str(uuid4()), incident_id=incident_id, request_id=request_id,
            report_version=version + 1, run_id=run_id or str(uuid4()), session_id=session_id or incident.session_id, agent_id=agent_id,
            agent_version="1.1.0" if agent_id == BASEBAND_AGENT else AGENT_VERSION, created_at=datetime.now(timezone.utc), projection_status="PENDING")
        session.add(row)
        await session.flush()
        return row, True

    async def investigation(self, principal, incident_id, investigation_id):
        async with self.database.session() as session:
            await self.owned_incident(session, principal, incident_id)
            row = await session.get(InvestigationRow, investigation_id)
            if row is None or row.incident_id != incident_id:
                raise CIError("CI_NOT_FOUND", 404)
            return row

    async def bound_execution(self, run_context, evidence_id=None):
        async with self.database.session() as session:
            row = (await session.execute(select(InvestigationRow).where(InvestigationRow.run_id == run_context.run_id))).scalar_one_or_none()
            if row is None:
                raise CIError("CI_EVIDENCE_SCOPE_DENIED", 404)
            incident = await session.get(IncidentRow, row.incident_id)
            owner = await session.get(ObjectOwnershipRow, ("RUN", row.run_id))
            access = run_context.memory_access_context
            if (owner is None or owner.owner_user_id != incident.owner_user_id or owner.tenant_id != incident.tenant_id
                    or row.agent_id != run_context.data.entry_agent_id or row.session_id != run_context.session_id
                    or access is None or access.tenant_id != incident.tenant_id or access.user_id != str(incident.owner_user_id)
                    or run_context.data.agent_version != row.agent_version):
                raise CIError("CI_EVIDENCE_SCOPE_DENIED", 404)
            execution = await session.get(CIExecutionRow, incident.execution_id)
            if evidence_id is not None:
                return self.evidence(execution, incident.incident_id, evidence_id)
            result = dict(incident_id=incident.incident_id, execution_id=execution.execution_id,
                environment_id=execution.environment_id, case_id=execution.case_id, outcome=execution.outcome,
                completed_at=execution.completed_at.isoformat(), evidence=evidence_catalog(execution))
            if tlv_input.is_file_execution(execution.execution_snapshot):
                result["evidence"] = [e for e in result["evidence"] if e["kind"] in tlv_input.REQUIRED_EVIDENCE_KINDS]
                result["diagnosis_requirements"] = (
                    "stale_case_input_file@1：直接读取并引用目录四项，无需另查技能资源。"
                    "工具参数 evidence_id 必须逐字复制目录中的 UUID，勿填 digest 或文件路径。SCRIPT_BASELINE 提供用例要求。"
                    "若证据支持脚本版本落后导致预检失败，报告使用 AUTOMATION、TEST_OWNER 和 "
                    'failure_mechanism="TLV_INPUT_REVISION_STALE"。'
                )
            return result

    async def seal(self, investigation_id, report, result_digest, error=None):
        async with self.database.transaction() as session:
            row = await session.get(InvestigationRow, investigation_id, with_for_update=True)
            if row.projection_status == "PENDING":
                row.projection_status = "FAILED" if error else "READY"
                row.report_payload, row.runtime_result_digest, row.safe_error_code = report, result_digest, error
                row.projected_at = datetime.now(timezone.utc)
            return row
