"""仅在已接纳的材料核验 Run 内查询冻结文本，不处理路径或外部资源。"""
from core.runtime.retry import OperationIdempotency
from core.runtime.tool_adapters import ToolAdapter, ToolAdapterInvocationError, ToolAdapterResponse
from core.runtime.tool_contract import ToolExecutionSpec, ToolSideEffectKind, ToolErrorCategory, ToolInvocation

NAME = "task_evidence_line"


class EvidenceLineTool(ToolAdapter):
    handler_binding_id = "task_evidence_line.v1"
    spec = ToolExecutionSpec(tool_name=NAME, side_effect_kind=ToolSideEffectKind.NONE,
                             idempotency=OperationIdempotency.READ_ONLY, supports_cooperative_cancellation=True,
                             default_timeout_seconds=3, max_output_bytes=32768)

    async def is_available_to_run(self, context):
        return getattr(context, "task_evidence", None) is not None

    def llm_input_schema(self):
        return dict(type="object", properties={}, additionalProperties=False)

    def build_invocation(self, argument_text):
        if argument_text != "{}":
            raise ToolAdapterInvocationError(category=ToolErrorCategory.VALIDATION,
                safe_error_code="TASK_EVIDENCE_ARGUMENTS", safe_message="只接受空参数")
        return ToolInvocation.create(tool_name=NAME, arguments={})

    def invoke_once(self, invocation, context):
        context.raise_if_cancelled()
        if guard := getattr(context.run_context, "mission_guard", None):
            context.event_emitter.parent.submit_coroutine_from_worker(guard())
        data = getattr(context.run_context, "task_evidence", None)
        if not data or invocation.arguments:
            raise ToolAdapterInvocationError(category=ToolErrorCategory.PERMISSION_DENIED,
                safe_error_code="TASK_EVIDENCE_DENIED", safe_message="缺少材料绑定")
        line = next((line for line in data["source"].splitlines() if data["contains"] in line), "")
        return ToolAdapterResponse(line, "text/plain", "已查询当前任务材料")
