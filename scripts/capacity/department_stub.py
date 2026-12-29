"""仅由隔离容量进程加载的确定性业务判定。"""

import json
import os

from core.llm_engine import ScriptedEvaluationLLMEngine


class DepartmentStub(ScriptedEvaluationLLMEngine):
    CAPACITY_INPUT_MARKER = "STAGE44_CAPACITY_INPUT_V2"

    @staticmethod
    def _capacity_payload(request: str):
        if DepartmentStub.CAPACITY_INPUT_MARKER not in request:
            return None
        tail = request.split(DepartmentStub.CAPACITY_INPUT_MARKER, 1)[1].lstrip()
        line = tail.splitlines()[0] if tail else ""
        try:
            value = json.loads(line)
        except (ValueError, TypeError):
            return {"__invalid__": True}
        if (
            not isinstance(value, dict)
            or not isinstance(value.get("source_key"), str)
            or not isinstance(value.get("facts"), dict)
            or not isinstance(value.get("reference"), dict)
        ):
            return {"__invalid__": True}
        return value

    @staticmethod
    def _capacity_decision(payload: dict) -> dict:
        if payload.get("__invalid__"):
            return {
                "schema": "stage44.capacity.decision.v2",
                "error": "INVALID_CAPACITY_INPUT",
            }
        facts = payload["facts"]
        result = {
            "schema": "stage44.capacity.decision.v2",
            "source_key": payload["source_key"],
            "reference": payload["reference"],
            "disposition": "UNKNOWN",
            "final_outcome": "UNKNOWN",
            "rerun_changed": None,
            "reason": "UNCLASSIFIED",
        }
        if facts.get("mode") == "MANUAL_CASE":
            results = [
                item.get("result")
                for item in facts.get("results") or []
                if isinstance(item, dict)
            ]
            if (
                facts.get("job_status") in ("COMPLETED", "FAILED")
                and results
                and all(value in ("PASS", "FAIL") for value in results)
            ):
                outcome = "FAIL" if "FAIL" in results else "PASS"
                result.update(
                    disposition="SETTLED",
                    final_outcome=outcome,
                    reason="SETTLED_FAIL" if outcome == "FAIL" else "SETTLED_PASS",
                )
            elif facts.get("job_status") in ("CANCELLED", "STOPPED"):
                result.update(
                    disposition="INSUFFICIENT_EVIDENCE",
                    final_outcome="CANCELLED",
                    reason="CANCELLED_AFTER_DISPATCH",
                )
            elif not results:
                result.update(
                    disposition="UNKNOWN",
                    final_outcome="UNKNOWN",
                    reason="MISSING_MANUAL_RESULT",
                )
            return result
        if facts.get("mode") != "CI_FROZEN_POSITION":
            return result
        first = facts.get("first") if isinstance(facts.get("first"), dict) else None
        retry = facts.get("rerun") if isinstance(facts.get("rerun"), dict) else None
        if first is None:
            if facts.get("run_status") == "STOPPED":
                result.update(
                    disposition="INSUFFICIENT_EVIDENCE",
                    final_outcome="UNDISPATCHED",
                    reason="NOT_DISPATCHED",
                )
            else:
                result.update(
                    disposition="UNKNOWN",
                    final_outcome="UNKNOWN",
                    reason="MISSING_FIRST_DISPATCH",
                )
            return result
        if first.get("job_status") in ("CANCELLED", "STOPPED"):
            result.update(
                disposition="INSUFFICIENT_EVIDENCE",
                final_outcome="CANCELLED",
                reason="CANCELLED_AFTER_DISPATCH",
            )
            return result
        if retry is not None and retry.get("job_status") in ("CANCELLED", "STOPPED"):
            result.update(
                disposition="INSUFFICIENT_EVIDENCE",
                final_outcome="CANCELLED",
                reason="RERUN_CANCELLED",
            )
            return result
        if (
            not first.get("case_matches")
            or not first.get("revision_matches")
            or (
                retry is not None
                and (not retry.get("case_matches") or not retry.get("revision_matches"))
            )
        ):
            result.update(
                disposition="UNKNOWN",
                final_outcome="UNKNOWN",
                reason="FROZEN_IDENTITY_MISMATCH",
            )
            return result
        if first.get("job_status") not in ("COMPLETED", "FAILED") or first.get(
            "result"
        ) not in ("PASS", "FAIL"):
            result.update(
                disposition="UNKNOWN",
                final_outcome="UNKNOWN",
                reason="FIRST_ROUND_UNSETTLED",
            )
            return result
        if first["result"] == "PASS":
            result.update(
                disposition="SETTLED",
                final_outcome="PASS",
                rerun_changed=False,
                reason="SETTLED_PASS_FIRST_ROUND",
            )
            return result
        if retry is None:
            result.update(
                disposition="UNKNOWN",
                final_outcome="UNKNOWN",
                reason="MISSING_REQUIRED_RERUN",
            )
            return result
        if retry.get("job_status") not in ("COMPLETED", "FAILED") or retry.get(
            "result"
        ) not in ("PASS", "FAIL"):
            result.update(
                disposition="UNKNOWN", final_outcome="UNKNOWN", reason="RERUN_UNSETTLED"
            )
            return result
        changed = retry["result"] != first["result"]
        result.update(
            disposition="SETTLED",
            final_outcome=retry["result"],
            rerun_changed=changed,
            reason="RERUN_CHANGED" if changed else "RERUN_UNCHANGED",
        )
        return result

    def generate(
        self, messages, temperature=0.7, max_tokens=1024, enable_thinking=None
    ):
        system = "\n".join(
            m.get("content", "") for m in messages if m.get("role") == "system"
        )
        request = "\n".join(
            m.get("content", "") for m in messages if m.get("role") == "user"
        )
        payload = self._capacity_payload(request)
        if payload is None or any(
            marker in system
            for marker in ("长期记忆候选提取器", "遗忘目标提取器", "无需工具时仅输出")
        ):
            yield from super().generate(
                messages, temperature, max_tokens, enable_thinking
            )
        elif "LocalAgent Planner" in system:
            yield json.dumps(
                {
                    "schema_version": 1,
                    "decision": "DIRECT_ANSWER",
                    "agent_id": "data_analyst",
                    "reason_code": "DETERMINISTIC_CAPACITY_FACTS",
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        else:
            yield json.dumps(
                self._capacity_decision(payload),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )


if __name__ == "__main__":
    import sys

    if (
        os.environ.get("LOCAL_AGENT_LLM_BACKEND") != "scripted"
        or os.environ.get("LOCAL_AGENT_RUNTIME_PROFILE") != "EPISODIC_EVALUATION_LAYER1"
        or not os.environ.get("LOCAL_AGENT_DATABASE_URL", "").endswith(
            "/stage44_capacity_test"
        )
    ):
        raise SystemExit("仅允许隔离容量配置")

    def local_only(event, args):
        if event == "socket.connect" and args[1][0] not in ("127.0.0.1", "::1"):
            print("BLOCKED_NONLOCAL_CONNECTION", flush=True)
            raise PermissionError("容量服务禁止外联")

    sys.addaudithook(local_only)
    import uvicorn

    import server

    if server.settings.llm_backend != "scripted":
        raise SystemExit("容量服务未使用确定性替身")
    server.ScriptedEvaluationLLMEngine = DepartmentStub
    uvicorn.run(server.app, host="127.0.0.1", port=server.settings.api_port)
