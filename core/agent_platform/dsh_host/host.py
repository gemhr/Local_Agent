"""单次 DSH 宿主。stdout 只传递有界、已选择字段的 JSON 行。"""

from hashlib import file_digest
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import sys
import threading
from uuid import UUID

from pydantic import BaseModel, ConfigDict


VERSION = "0.2.2rc2"
RUNTIME_SHA256 = "1cc41d5a8745a5b9d47c8604e44f23eb8af2d8ca02b2afa0be101d5f71be6ea4"
PROVIDER = "deepseek-official"
MODEL = "deepseek-flash"
TOOLS = frozenset({"read", "write", "edit"})
WORKSPACE = Path("/workspace")
HOME = Path("/run-dsh/home")
TEMP = Path("/run-dsh/tmp")
PROFILE = Path("/dsh-host/file-only.yml")
MAX_INPUT_BYTES = 256 * 1024
MAX_OUTPUT_BYTES = 16 * 1024
_OUTPUT_LOCK = threading.Lock()


class EmptyResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")


def emit(kind: str, **payload) -> None:
    with _OUTPUT_LOCK:
        print(json.dumps({"kind": kind, **payload}, ensure_ascii=False, separators=(",", ":")), flush=True)


def receive() -> dict | None:
    line = sys.stdin.buffer.readline(MAX_INPUT_BYTES + 1)
    if not line:
        return None
    if len(line) > MAX_INPUT_BYTES or not line.endswith(b"\n"):
        raise ValueError("invalid IPC frame size")
    frame = json.loads(line)
    if not isinstance(frame, dict):
        raise ValueError("invalid IPC frame")
    return frame


class Turn:
    """核对固定版本的单个 root Session 和一次 Prompt 的正式事件。"""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.message_id: str | None = None
        self.early = []
        self.seq = -1
        self.splice_seq: int | None = None
        self.turn: int | None = None
        self.input_seq: int | None = None
        self.assistant_seq: int | None = None
        self.terminal_seq: int | None = None
        self.reason: str | None = None
        self.body: str | None = None
        self.model_steps = 0
        self.retry_events = 0
        self.tool_calls: dict[str, tuple[str, int]] = {}
        self.idle = False

    def bind(self, message_id: str) -> None:
        if str(UUID(message_id)) != message_id:
            raise ValueError("invalid DSH messageId")
        self.message_id = message_id
        emit("accepted", session_id=self.session_id, message_id=message_id)
        for notification in self.early:
            self.observe(notification)
        self.early.clear()

    def observe(self, notification) -> None:
        if notification.method not in {"session.event", "session.status"}:
            return
        if notification.payload["sessionId"] != self.session_id:
            raise ValueError("unexpected SDK Session")
        if self.message_id is None:
            if len(self.early) >= 32:
                raise ValueError("too many events before prompt receipt")
            self.early.append(notification)
            return
        if notification.method == "session.status":
            self.idle = notification.payload["status"] == "idle"
            return
        event = notification.payload["event"]
        seq, kind, data = event["seq"], event["type"], event["data"]
        if type(seq) is not int or seq != self.seq + 1 or seq >= 512:
            raise ValueError("invalid or excessive Session sequence")
        self.seq = seq
        if kind == "agent/inbox/spliced" and data["inserted"]:
            if self.splice_seq is not None or [message["id"] for message in data["inserted"]] != [self.message_id]:
                raise ValueError("unexpected inbox input")
            self.splice_seq = seq
        elif kind == "turn/start":
            if self.splice_seq is None or self.turn is not None or type(data["turn"]) is not int or data["turn"] < 1:
                raise ValueError("unexpected root Turn")
            self.turn = data["turn"]
        elif kind == "user/message" and data["source"]["kind"] == "user":
            if self.turn is None or self.input_seq is not None or data["id"] != self.message_id:
                raise ValueError("unbound user message")
            self.input_seq = seq
        elif kind in {"assistant/message", "tool/call", "tool/result", "turn/end"}:
            if self.input_seq is None or data["turn"] != self.turn or self.terminal_seq is not None:
                raise ValueError("event outside the bound Turn")
            self.observe_turn(kind, data, seq)
        elif kind == "step/start":
            self.model_steps += 1
        elif kind == "llm/retry":
            self.retry_events += 1
        elif kind == "request/header":
            header = data["header"]
            if (
                (header["config"]["provider"], header["config"]["model"]) != (PROVIDER, MODEL)
                or {tool["name"] for tool in header["tools"]} != TOOLS
            ):
                raise ValueError("unexpected model route or tool roster")

    def observe_turn(self, kind: str, data: dict, seq: int) -> None:
        if kind == "assistant/message":
            message = data["message"]
            source = message["source"]
            if (source["provider"], source["model"]) != (PROVIDER, MODEL):
                raise ValueError("unexpected assistant model route")
            parts = message["content"]
            if data.get("interrupted") or any(part["type"] == "tool-call" for part in parts):
                self.assistant_seq = self.body = None
                return
            self.assistant_seq = seq
            self.body = "".join(part["text"] for part in parts if part["type"] == "text")
        elif kind == "tool/call":
            name, call_id = data["name"], data["callId"]
            if name not in TOOLS or call_id in self.tool_calls:
                raise ValueError("unexpected tool call")
            self.tool_calls[call_id] = (name, data["step"])
            emit("tool", name=name, phase="call", seq=seq)
        elif kind == "tool/result":
            message = data["message"]
            name, step = self.tool_calls.pop(message["toolCallId"])
            if data["step"] != step or type(message.get("isError")) is not bool:
                raise ValueError("unbound tool result")
            emit("tool", name=name, phase="failed" if message["isError"] else "completed", seq=seq)
        else:
            self.terminal_seq = seq
            self.reason = data["reason"]["kind"]

    def result(self) -> dict:
        if not self.idle or self.terminal_seq is None or self.tool_calls or not self.model_steps:
            raise ValueError("missing stable DSH Turn terminal")
        evidence = {
            "session_id": self.session_id, "message_id": self.message_id, "turn": self.turn,
            "input_seq": self.input_seq, "assistant_seq": self.assistant_seq, "terminal_seq": self.terminal_seq,
            "model_steps": self.model_steps, "retry_events": self.retry_events,
        }
        if self.reason in {"error", "blocked", "max-tokens"}:
            return {"kind": "turn_failed", "reason": self.reason, "evidence": evidence}
        if self.reason == "aborted":
            return {"kind": "turn_cancelled", "reason": self.reason, "evidence": evidence}
        if (
            self.reason != "completed" or self.assistant_seq is None or not self.body or not self.body.strip()
            or len(self.body.encode("utf-8")) > MAX_OUTPUT_BYTES or "\x00" in self.body
        ):
            raise ValueError("missing or invalid DSH final body")
        return {"kind": "confirmed", "evidence": evidence, "body": self.body}


def main() -> None:
    try:
        from deepseek_harness import HarnessClient, HarnessConfig
        from deepseek_harness_runtime import resolve_bundled_launch_args

        if any(version(package) != VERSION for package in ("deepseek-harness-sdk", "deepseek-harness-runtime-bin")):
            raise ValueError("DSH version mismatch")
        with open(resolve_bundled_launch_args()[0], "rb") as binary:
            if file_digest(binary, "sha256").hexdigest() != RUNTIME_SHA256:
                raise ValueError("DSH executable mismatch")
    except (ImportError, PackageNotFoundError, OSError, ValueError):
        emit("unavailable")
        return
    launch = receive()
    if launch is None:
        return
    session_id, credential = launch["session_id"], launch["credential"]
    if not credential or not session_id.startswith("session-") or str(UUID(session_id[8:])) != session_id[8:]:
        raise ValueError("invalid trusted launch configuration")
    if WORKSPACE.is_symlink() or (WORKSPACE / "out").is_symlink() or not (WORKSPACE / "out").is_dir():
        raise ValueError("missing trusted output directory")
    HOME.mkdir(mode=0o700)
    TEMP.mkdir(mode=0o700)
    runtime_env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(HOME),
        "TMPDIR": str(TEMP), "DSH_HOME": str(HOME), "DSH_RUNTIME_MODE": "exe",
        "DSH_TELEMETRY_DISABLED": "1", "DSH_PERMISSION_MODE": "workspace-write",
        "DSH_PRIMARY_RUNTIME": "", "DSH_MAX_TOKENS_AS_SUCCESS": "false",
        "DEEPSEEK_API_KEY": credential, "DEEPSEEK_BASE_URL": "https://api.deepseek.com/anthropic",
    }
    os.environ.clear()
    os.environ.update(runtime_env)
    config = HarnessConfig(
        dsh_bin="/dsh-host/guard.py", profile="sdk", patches=(str(PROFILE),), dsh_home=str(HOME), cwd=str(HOME),
        initialize_timeout_seconds=25, request_timeout_seconds=120, shutdown_timeout_seconds=5,
    )
    turn = Turn(session_id)
    with HarnessClient(config) as client:
        hello = client.initialize(cwd=str(WORKSPACE), provider=PROVIDER, model=MODEL, max_tokens=2048)
        if hello.serverInfo is None or (hello.serverInfo.name, hello.serverInfo.version) != (
            "deepseek-harness-sdk-runtime", "0.0.1",
        ):
            raise ValueError("unexpected SDK handshake")
        emit("ready", session_id=session_id, sdk=VERSION, runtime=VERSION)
        prompt = receive()
        if prompt is None:
            return
        finishing = threading.Event()
        shutdown_lock = threading.Lock()

        def shutdown_on_eof() -> None:
            # 回执和 session/wait 同步阻塞时，仍可通过公开 SDK 向官方子进程请求 shutdown。
            # 使用原始 fd，正常完成时 daemon 线程不会持有 Python stdin 缓冲锁。
            if os.read(0, 1):
                return
            with shutdown_lock:
                if finishing.is_set():
                    return
                try:
                    client.request("shutdown", None, response_model=EmptyResponse, timeout_seconds=2)
                except Exception:
                    emit("shutdown", ack=False)
                else:
                    emit("shutdown", ack=True)

        threading.Thread(target=shutdown_on_eof, name="dsh-shutdown", daemon=True).start()
        try:
            with client.subscribe_notifications() as subscription:
                message_id = client.session_prompt(
                    session_id, [{"type": "text", "text": prompt["text"]}],
                    on_notification=turn.observe, notification_subscription=subscription,
                )
                turn.bind(message_id)
                client.request(
                    "session/wait", {"sessionId": session_id}, response_model=EmptyResponse,
                    on_notification=turn.observe, notification_subscription=subscription,
                )
        finally:
            finishing.set()
            with shutdown_lock:
                pass
        outcome = turn.result()
    emit(outcome.pop("kind"), **outcome)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # SDK 诊断可能携带 Provider 文本和文件路径。IPC 只输出安全状态。
        emit("host_error")
        sys.exit(1)
