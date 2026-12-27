"""工作台定义的编辑和发布，执行合同由原 Agent / Workflow 服务解析。"""

from dataclasses import replace
from uuid import uuid4

from sqlalchemy import select

from core.agent_platform.contracts import CI_REPAIR_BINDING
from core.auth import AUTHORIZATION_OBJECT_NOT_OWNED, AuthError
from core.persistence.models import SpaceRow, WorkspaceAgentRow, WorkspaceWorkflowRow, WorkflowVersionRow
from core.workspace.personal_runtime_devices import PersonalRuntimeDevices
from core.workspace.service import WorkspaceError, WorkspaceService
from core.workspace.runtime_bindings import WorkspaceRuntimeBindings


def _check_revision(current: int, expected: int) -> None:
    if current != expected:
        raise WorkspaceError("WORKSPACE_REVISION_CONFLICT", 409, "The configuration has changed. Reload before editing.")


class WorkspaceConfiguration:
    def __init__(self, database, application, workflow, templates):
        self.database = database
        self.application = application
        self.workflow = workflow
        self.runtime_bindings = WorkspaceRuntimeBindings(database, application)
        self.templates = {key: item for key, item in templates.items() if key in {
            "runtime_handoff", "ci_artifact_handoff", "ci_artifact_review", "ci_repair_review", "dsh_ci_artifact_review",
        }}

    async def get_catalog(self, principal, space_id):
        async with self.database.session() as session:
            access = await WorkspaceService.require_access_in_session(session, principal, space_id)
        agent = self.application.workspace_text_agent()
        targets = self.application.workspace_targets(principal, space_id)
        return {
            "agents": [{
                "id": agent.agent_id, "version": agent.agent_version, "name": agent.display_name,
                "runtime_kinds": ["NATIVE", "OPENCODE"] + (["DSH"] if any(
                    adapter.kind == "DSH" and self.runtime_bindings.execution_eligible(access.space, key)
                    for key, adapter in targets.items()
                ) else []), "input_type": "text",
                "output_type": "text", "supports_configuration": True,
            }],
            "templates": [self._template_view(item) for item in self.templates.values()],
        }

    async def get_runtimes(self, principal, space_id):
        async with self.database.session() as session:
            access = await WorkspaceService.require_access_in_session(session, principal, space_id)
        approved_artifact_instances = {self._template_view(item)["fixed_runtime_instance_id"] for item in self.templates.values()}
        fixed = [
            item for item in self.application.workspace_runtime_instances(principal, space_id)
            if not {"WORKFLOW_CI_ARTIFACT", "WORKFLOW_CI_REPAIR"}.intersection(item["purposes"])
            or item["id"] in approved_artifact_instances
        ]
        for item in fixed:
            if item["kind"] != "NATIVE" and not self.runtime_bindings.execution_eligible(access.space, item["id"]):
                item.update(status="LEGACY_DISABLED", purposes=[])
        bindings = (await self.runtime_bindings.list(principal, space_id))["bindings"]
        return fixed + [item for item in bindings if item["can_execute"]]

    @staticmethod
    def _template_view(template):
        ci = template.result_binding is not None
        repair = template.result_binding == CI_REPAIR_BINDING
        external = next(task for task in template.tasks if task.runtime_kind in {"OPENCODE", "DSH"})
        dsh = external.runtime_kind == "DSH"
        return {
            "id": template.workflow_id, "version": template.workflow_version,
            "instructions_editable": not ci, "requires_ci_input": ci, "approval_phase": template.approval_phase,
            "runtime_purpose": "DSH_WORKFLOW_CI_ARTIFACT" if dsh else "WORKFLOW_CI_REPAIR" if repair else "WORKFLOW_CI_ARTIFACT" if ci else "WORKFLOW_TEXT",
            "fixed_runtime_instance_id": external.runtime_instance_id if ci and not dsh else None,
            "steps": [{
                "id": task.task_id, "agent_id": task.agent_id, "agent_version": task.agent_version,
                "runtime_kind": task.runtime_kind, "instruction": task.instruction,
                "result_contract": ("REPAIR_INPUT", "REPAIR_DIFF", "REPLAY")[position] if repair
                    else ("CI_ARTIFACT" if position == 0 else "CI_STATUS") if ci else "TEXT",
                "requires_approval": task.requires_approval,
            } for position, task in enumerate(template.tasks)],
        }

    def _template(self, template_id, version):
        template = self.templates.get(template_id)
        if template is None or template.workflow_version != version:
            raise WorkspaceError("WORKSPACE_TEMPLATE_UNAVAILABLE", 422, "The template version is unavailable.")
        return template

    @staticmethod
    def _require_template_instance(template, instance_id):
        fixed = WorkspaceConfiguration._template_view(template)["fixed_runtime_instance_id"]
        if fixed is not None and instance_id != fixed:
            raise WorkspaceError("RUNTIME_INSTANCE_PURPOSE_DENIED", 422, "The CI template does not allow this instance.")

    @staticmethod
    def agent_view(row):
        return {
            "id": row.id, "space_id": row.space_id, "owner_user_id": row.owner_user_id,
            "revision": row.revision, "name": row.name, "description": row.description,
            "base_agent_id": row.base_agent_id, "base_agent_version": row.base_agent_version,
            "instructions": row.instructions,
            **({"personal_runtime": row.personal_runtime} if row.personal_runtime else {}),
        }

    @staticmethod
    async def agent_in_space(session, principal, space_id, agent_id):
        row = await session.get(WorkspaceAgentRow, agent_id)
        if row is None or row.space_id != space_id or row.tenant_id != principal.tenant_id:
            raise AuthError(AUTHORIZATION_OBJECT_NOT_OWNED, 404)
        return row

    async def agents(self, principal, space_id, agent_id=None):
        async with self.database.session() as session:
            await WorkspaceService.require_access_in_session(session, principal, space_id)
            if agent_id is not None:
                return self.agent_view(await self.agent_in_space(session, principal, space_id, agent_id))
            rows = await session.scalars(select(WorkspaceAgentRow).where(
                WorkspaceAgentRow.space_id == space_id, WorkspaceAgentRow.tenant_id == principal.tenant_id,
            ).order_by(WorkspaceAgentRow.name, WorkspaceAgentRow.id))
            return [self.agent_view(row) for row in rows]

    async def save_agent(self, principal, space_id, payload, agent_id=None):
        async with self.database.transaction() as session:
            await WorkspaceService.require_write_access_in_session(session, principal, space_id, manage=True)
            self.application.workspace_text_agent(payload.base_agent_id, payload.base_agent_version)
            values = payload.model_dump(exclude={"expected_revision", "personal_runtime"})
            if "personal_runtime" in payload.model_fields_set:
                values["personal_runtime"] = (
                    await PersonalRuntimeDevices.freeze_binding(session, principal, space_id, payload.personal_runtime)
                    if payload.personal_runtime else None
                )
            if agent_id is None:
                row = WorkspaceAgentRow(
                    id=uuid4(), space_id=space_id, tenant_id=principal.tenant_id, owner_user_id=principal.user_id,
                    revision=1, **values,
                )
                session.add(row)
            else:
                row = await self.agent_in_space(session, principal, space_id, agent_id)
                _check_revision(row.revision, payload.expected_revision)
                for key, value in values.items():
                    setattr(row, key, value)
                row.revision += 1
            return self.agent_view(row)

    @staticmethod
    async def _workflow_in_space(session, principal, space_id, workflow_id):
        row = await session.get(WorkspaceWorkflowRow, workflow_id)
        if row is None or row.space_id != space_id or row.tenant_id != principal.tenant_id:
            raise AuthError(AUTHORIZATION_OBJECT_NOT_OWNED, 404)
        return row

    async def _workflow_view(self, session, row, manage):
        versions = (await session.scalars(select(WorkflowVersionRow).where(
            WorkflowVersionRow.workflow_id == row.id, WorkflowVersionRow.definition_snapshot.is_not(None),
        ))).all()
        releases = []
        space = await session.get(SpaceRow, row.space_id)
        for version in sorted(versions, key=lambda item: int(item.workflow_version), reverse=True):
            snapshot = version.definition_snapshot
            definition = snapshot["definition"]
            legacy = any(not self.runtime_bindings.execution_eligible(space, task["runtime_instance_id"])
                         for task in definition["tasks"])
            releases.append({
                "version": version.workflow_version, "name": snapshot["name"], "description": snapshot["description"],
                "definition_digest": version.definition_digest, "requires_ci_input": definition["result_binding"] is not None,
                "runtime_instance_id": (snapshot["dsh_binding"]["runtime_instance_id"] if "dsh_binding" in snapshot else
                    next(task["runtime_instance_id"] for task in definition["tasks"] if task["runtime_kind"] == "OPENCODE")),
                "approval_phase": definition["approval_phase"],
                "steps": definition["tasks"],
                **({"legacy_target": True} if legacy else {}),
            })
        return {
            "id": row.id, "space_id": row.space_id, "template_id": row.template_id, "template_version": row.template_version,
            "name": row.draft["name"] if manage else releases[0]["name"],
            "draft": row.draft if manage else None, "revision": row.revision if manage else None,
            "versions": releases,
        }

    async def workflows(self, principal, space_id, workflow_id=None):
        async with self.database.session() as session:
            access = await WorkspaceService.require_access_in_session(session, principal, space_id)
            manage = access.role in {"OWNER", "ADMIN"}
            if workflow_id is not None:
                row = await self._workflow_in_space(session, principal, space_id, workflow_id)
                if not manage and row.latest_version == 0:
                    raise AuthError(AUTHORIZATION_OBJECT_NOT_OWNED, 404)
                return await self._workflow_view(session, row, manage)
            query = select(WorkspaceWorkflowRow).where(
                WorkspaceWorkflowRow.space_id == space_id, WorkspaceWorkflowRow.tenant_id == principal.tenant_id,
            ).order_by(WorkspaceWorkflowRow.id)
            if not manage:
                query = query.where(WorkspaceWorkflowRow.latest_version > 0)
            return [await self._workflow_view(session, row, manage) for row in (await session.scalars(query)).all()]

    async def copy_workflow(self, principal, space_id, payload):
        async with self.database.transaction() as session:
            access = await WorkspaceService.require_write_access_in_session(session, principal, space_id, manage=True)
            template = self._template(payload.template_id, payload.template_version)
            external = next(task for task in template.tasks if task.runtime_kind in {"OPENCODE", "DSH"})
            purpose = self._template_view(template)
            if access.space.kind != "PERSONAL":
                if external.runtime_kind == "DSH":
                    raise WorkspaceError("WORKSPACE_RUNTIME_LEGACY_TARGET", 409, "团队空间不允许 DSH Workflow")
                await self.runtime_bindings.require_eligible(session, space_id, purpose["fixed_runtime_instance_id"])
            native = next(task for task in template.tasks if task.runtime_kind == "NATIVE")
            draft = {"name": payload.name, "description": "", "runtime_instance_id": None,
                     "external_instruction": external.instruction, "native_instruction": native.instruction}
            row = WorkspaceWorkflowRow(
                id=f"ws_{uuid4().hex}", space_id=space_id, tenant_id=principal.tenant_id, owner_user_id=principal.user_id,
                template_id=template.workflow_id, template_version=template.workflow_version, draft=draft,
                revision=1, latest_version=0,
            )
            session.add(row)
            return await self._workflow_view(session, row, True)

    async def save_workflow(self, principal, space_id, workflow_id, payload):
        async with self.database.transaction() as session:
            await WorkspaceService.require_write_access_in_session(session, principal, space_id, manage=True)
            row = await self._workflow_in_space(session, principal, space_id, workflow_id)
            _check_revision(row.revision, payload.expected_revision)
            template = self._template(row.template_id, row.template_version)
            purpose = self._template_view(template)["runtime_purpose"]
            if template.result_binding is not None and (
                payload.external_instruction is not None or payload.native_instruction is not None
            ):
                raise WorkspaceError("WORKSPACE_WORKFLOW_INSTRUCTIONS_FIXED", 422, "This template has fixed instructions.")
            if payload.runtime_instance_id is not None:
                self._require_template_instance(template, payload.runtime_instance_id)
                if purpose == "DSH_WORKFLOW_CI_ARTIFACT":
                    await self.runtime_bindings.freeze_dsh_workflow(session, principal, space_id, payload.runtime_instance_id)
                else:
                    await self.runtime_bindings.require_eligible(session, space_id, payload.runtime_instance_id)
                    self.application.require_workspace_instance(payload.runtime_instance_id, principal, purpose)
            row.draft = {
                "name": payload.name, "description": payload.description, "runtime_instance_id": payload.runtime_instance_id,
                "external_instruction": payload.external_instruction or row.draft["external_instruction"],
                "native_instruction": payload.native_instruction or row.draft["native_instruction"],
            }
            row.revision += 1
            return await self._workflow_view(session, row, True)

    async def publish(self, principal, space_id, workflow_id, revision):
        async with self.database.transaction() as session:
            await WorkspaceService.require_write_access_in_session(session, principal, space_id, manage=True)
            row = await self._workflow_in_space(session, principal, space_id, workflow_id)
            _check_revision(row.revision, revision)
            template = self._template(row.template_id, row.template_version)
            draft = row.draft
            if not draft["runtime_instance_id"]:
                raise WorkspaceError("WORKSPACE_WORKFLOW_RUNTIME_REQUIRED", 422, "请选择获准的运行实例")
            self._require_template_instance(template, draft["runtime_instance_id"])
            next_version = row.latest_version + 1
            tasks = template.tasks
            dsh_pin = None
            instance_id = draft["runtime_instance_id"]
            if tasks[0].runtime_kind == "DSH":
                dsh_pin = await self.runtime_bindings.freeze_dsh_workflow(session, principal, space_id, instance_id)
                instance_id = dsh_pin["runtime_target_id"]
            await self.runtime_bindings.require_eligible(session, space_id, instance_id)
            if row.published_revision == revision:
                return await self._workflow_view(session, row, True)
            if template.result_binding != CI_REPAIR_BINDING:
                external, native = tasks
                tasks = (
                    replace(external, instruction=draft["external_instruction"], runtime_instance_id=instance_id),
                    replace(native, instruction=draft["native_instruction"]),
                )
            definition = replace(template, workflow_id=workflow_id, workflow_version=str(next_version), tasks=tasks)
            digest, snapshot = self.workflow.publication(principal, definition, **({"dsh_pin": dsh_pin} if dsh_pin else {}))
            snapshot.update(name=draft["name"], description=draft["description"])
            session.add(WorkflowVersionRow(
                workflow_id=workflow_id, workflow_version=str(next_version), definition_digest=digest,
                definition_snapshot=snapshot,
            ))
            row.latest_version = next_version
            row.published_revision = revision
            await session.flush()
            return await self._workflow_view(session, row, True)

    async def publish_graph(self, principal, space_id, payload):
        from core.runtime.execution_aggregate import canonical_payload_digest

        async with self.database.transaction() as session:
            await WorkspaceService.require_write_access_in_session(session, principal, space_id, manage=True)
            definition = self.application.workspace_text_agent()
            from core.workspace.assets import step_pin, validate
            pins = {}
            for index, target in enumerate(payload.targets, 1):
                nodes = [n for n in payload.graph.nodes if n.agent == f"a{index}"]
                if target.version_id:
                    from core.workspace.assets import resolve, require
                    version = await resolve(session, await session.get(SpaceRow, space_id), target.version_id, "AGENT")
                    from core.workspace.asset_routes import admission
                    await admission(session, await session.get(SpaceRow, space_id), principal.user_id, version)
                    require(version.asset_id == target.config_id and version.number == target.revision
                            and version.snapshot["base_agent_version"] == definition.agent_version
                            and version.snapshot["target"] == str(space_id)
                            and version.snapshot["runtime"] == "NATIVE")
                    space = await session.get(SpaceRow, space_id)
                    await validate(session, space, principal, version, self, getattr(self.workflow, "workspace_mcp", None))
                    for node in nodes:
                        pins[node.key] = step_pin(version, node.tools)
                    continue
                if any(n.tools is not None for n in nodes):
                    raise WorkspaceError("TASK_TARGET_DENIED", 409, "旧配置使用原取证合同")
                agent = await self.agent_in_space(session, principal, space_id, target.config_id)
                _check_revision(agent.revision, target.revision)
                if (agent.personal_runtime is not None or agent.base_agent_id != definition.agent_id
                        or agent.base_agent_version != definition.agent_version):
                    raise WorkspaceError("TASK_TARGET_DENIED", 409, "图仅允许已授权 Native 文本配置")
            if payload.signal_ci:
                if len(pins) != 1 or len(payload.graph.nodes) != 1 or payload.graph.visits != 1:
                    raise WorkspaceError("CI_GRAPH_REQUIRED", 422, "CI 调查要求单步固定专业资产")
                pin = next(iter(pins.values()))
                if (not pin["skills"] or len(pin["tools"]) != 1 or not set(pin["tools"]) <= set(pin["allowed"])
                        or "load_skill" not in pin["allowed"] or any(
                            ref["name"] != "get_ci_evidence" or not ref["deployment"].get("taskmesh")
                            for ref in pin["tools"].values())):
                    raise WorkspaceError("CI_SOURCE_DENIED", 403, "CI 调查需要团队技能和专用只读来源")
            snapshot = dict(mode="graph", space_id=str(space_id), tenant_id=principal.tenant_id,
                            agent_version=definition.agent_version, lookup=("task_evidence_line" in definition.allowed_tools
                                and any(not t.version_id for t in payload.targets)),
                            graph_release=payload.model_dump(mode="json"))
            if pins:
                snapshot["step_assets"] = pins
            version = canonical_payload_digest(snapshot)
            key = "graph:"+str(payload.workflow_id)
            if not await session.get(WorkflowVersionRow, (key, version)):
                session.add(WorkflowVersionRow(workflow_id=key, workflow_version=version,
                                              definition_digest=version, definition_snapshot=snapshot))
            return dict(workflow_id=payload.workflow_id, version=version, name=payload.name)

    async def published_graphs(self, principal, space_id):
        async with self.database.session() as session:
            await WorkspaceService.require_access_in_session(session, principal, space_id)
            snapshot = WorkflowVersionRow.definition_snapshot
            rows = await session.scalars(select(WorkflowVersionRow).where(
                snapshot["mode"].astext == "graph", snapshot["space_id"].astext == str(space_id),
                snapshot["tenant_id"].astext == principal.tenant_id).order_by(WorkflowVersionRow.workflow_id))
            return [dict(workflow_id=row.workflow_id[6:], version=row.workflow_version,
                         name=row.definition_snapshot["graph_release"]["name"],
                         **({"signal_ci": True} if row.definition_snapshot["graph_release"].get("signal_ci") else {})) for row in rows]
