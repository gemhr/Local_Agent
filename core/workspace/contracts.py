"""工作台配置和任务提交的显式输入合同。"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from core.agent_platform.workflow_plans import FixedGraph

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120, pattern=r"^[^\x00]+$")]
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")]
Instruction = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000, pattern=r"^[^\x00]+$")]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000, pattern=r"^[^\x00]*$")]
Revision = Annotated[int, Field(strict=True, ge=1)]


class WorkspaceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PersonalRuntimeBinding(WorkspaceInput):
    device_id: Annotated[str, StringConstraints(pattern=r"^prd:[0-9a-f]{32}$")]
    harness: Literal["OPENCODE", "DSH"]
    revision: Revision


class AgentConfig(WorkspaceInput):
    name: Name
    description: Description = ""
    base_agent_id: Identifier
    base_agent_version: Identifier
    instructions: Instruction
    personal_runtime: PersonalRuntimeBinding | None = None


class AgentUpdate(AgentConfig):
    expected_revision: Revision


class WorkflowCopy(WorkspaceInput):
    template_id: Identifier
    template_version: Identifier
    name: Name


class WorkflowEdit(WorkspaceInput):
    expected_revision: Revision
    name: Name
    description: Description = ""
    runtime_instance_id: Identifier | None = None
    external_instruction: Instruction | None = None
    native_instruction: Instruction | None = None


class WorkflowPublish(WorkspaceInput):
    expected_revision: Revision


class RuntimeBind(WorkspaceInput):
    target_id: Identifier
    name: Name


class RuntimeEdit(WorkspaceInput):
    name: Name
    enabled: bool


class CIInvestigation(WorkspaceInput):
    job_id: Annotated[int, Field(gt=0, strict=True)]
    cluster: Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
    revision: Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class AgentTask(WorkspaceInput):
    regression: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    kind: Literal["AGENT"]
    request_id: UUID
    skill_trial: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    logical_asset: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    asset_version: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    config_id: UUID | None = None
    expected_revision: Revision | None = None
    agent_id: Identifier | None = None
    agent_version: Identifier | None = None
    runtime_kind: Literal["NATIVE", "OPENCODE", "DSH"]
    runtime_instance_id: Identifier | None = None
    input: Instruction
    timeout_seconds: Annotated[int, Field(strict=True, ge=1, le=120)] | None = None
    sandbox: bool = Field(default=False, exclude_if=lambda value: not value)
    sandbox_files: Annotated[dict[str, str], Field(max_length=4)] = Field(
        default_factory=dict, exclude_if=lambda value: not value,
    )

    @model_validator(mode="after")
    def validate_target(self):
        if (self.sandbox and self.runtime_kind != "NATIVE") or (self.sandbox_files and not self.sandbox):
            raise ValueError("Sandbox 文件仅支持启用 Sandbox 的 Native 任务")
        if self.regression and (self.runtime_kind != "NATIVE" or self.agent_id != "core_router"
                                or self.asset_version or self.logical_asset or self.sandbox or self.runtime_instance_id):
            raise ValueError("回归只允许 Native 审批入口")
        if self.skill_trial and not self.asset_version:
            raise ValueError("试用必须指定代表 Agent")
        if self.asset_version or self.logical_asset:
            if ((self.asset_version and self.logical_asset) or self.runtime_kind != "NATIVE" or self.sandbox or self.runtime_instance_id or self.config_id
                    or self.agent_id or self.agent_version or self.expected_revision):
                raise ValueError("正式资产仅可使用固定 Native 版本")
            return self
        if self.config_id is not None:
            if self.agent_id is not None or self.agent_version is not None or self.expected_revision is None:
                raise ValueError("保存的 Agent 要求精确修订号，不能同时选择注册 Agent")
            if self.runtime_instance_id is not None:
                raise ValueError("保存的 Agent 使用修订绑定的 Runtime")
        elif self.agent_id is None or self.agent_version is None or self.expected_revision is not None:
            raise ValueError("必须指定注册 Agent 与版本")
        if self.config_id is None and (self.runtime_kind != "NATIVE") != (self.runtime_instance_id is not None):
            raise ValueError("外部 Runtime 需要实例 ID")
        return self


class WorkflowTaskLaunch(WorkspaceInput):
    kind: Literal["WORKFLOW"]
    request_id: UUID
    workflow_id: Identifier
    version: Identifier
    incident_id: UUID | None = None
    execution_id: UUID | None = None

    @model_validator(mode="after")
    def validate_ci_ids(self):
        if (self.incident_id is None) != (self.execution_id is None):
            raise ValueError("CI 任务须同时提供 incident_id 和 execution_id")
        return self


class EvidenceTarget(WorkspaceInput):
    version_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    config_id: UUID
    revision: Revision
    contains: Annotated[str, Field(min_length=1, max_length=120)]
    after: Identifier | None = None


class TaskLimits(WorkspaceInput):
    input_tokens: int = Field(131072, ge=1, le=1048576, strict=True)
    output_tokens: int = Field(24576, ge=1, le=24576, strict=True)
    total_tokens: int = Field(155648, ge=1, le=1073152, strict=True)
    no_progress: int = Field(3, ge=1, le=12, strict=True)


class EvidenceDefinition(WorkspaceInput):
    limits: TaskLimits = Field(default_factory=TaskLimits)
    kind: Literal["DYNAMIC", "GRAPH"]
    goal: Instruction
    targets: list[EvidenceTarget] = Field(min_length=1, max_length=6)
    graph: FixedGraph | None = None

    @model_validator(mode="after")
    def distinct_targets(self):
        if len(self.targets) == 1 and not self.targets[0].version_id:
            raise ValueError("单一目标仅支持固定版本")
        if self.kind != "GRAPH" and any(t.version_id for t in self.targets):
            raise ValueError("固定版本只允许在确定性图中使用")
        for i, target in enumerate(self.targets):
            if target.after and (self.kind != "DYNAMIC" or target.after not in {f"a{j+1}" for j in range(i)}):
                raise ValueError("顺序验收只能引用前序目标")
        if self.graph:
            if self.kind != "GRAPH" or self.graph.visits > 12:
                raise ValueError("固定图最多允许 12 次访问")
            aliases = {f"a{i+1}" for i in range(len(self.targets))}
            self.graph.validate_catalog(aliases, aliases)
            if {n.agent for n in self.graph.nodes if n.agent} != aliases:
                raise ValueError("固定图必须覆盖全部验收目标")
        if len({(t.config_id, t.contains) for t in self.targets}) != len(self.targets) or any(
                not t.contains.strip() or "\n" in t.contains for t in self.targets):
            raise ValueError("需要不同的配置与单行验收关键词组合")
        return self


class EvidenceTask(EvidenceDefinition):
    request_id: UUID
    source: Instruction


class GraphPublication(EvidenceDefinition):
    signal_ci: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    kind: Literal["GRAPH"]
    graph: FixedGraph
    name: Name
    workflow_id: UUID


class PublishedGraphTask(WorkspaceInput):
    ci: CIInvestigation | None = Field(default=None, exclude_if=lambda v: v is None)
    kind: Literal["PUBLISHED_GRAPH"]
    workflow_id: UUID
    version: Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
    source: Instruction
    request_id: UUID


TaskLaunch = Annotated[AgentTask | WorkflowTaskLaunch | EvidenceTask | PublishedGraphTask, Field(discriminator="kind")]


class TaskCommand(WorkspaceInput):
    request_id: UUID
    revision: Revision
    visit: int = Field(ge=0, strict=True)
    digest: Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
    binding: str | None = Field(default=None, max_length=64)
    supplement: Instruction | None = None
