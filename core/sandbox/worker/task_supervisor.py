"""固定 Linux PID 1。独立 UID 和内核 wait 事实构成复用门槛。"""

import base64
import ctypes
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time

if __package__:
    from .workspace_bundle import WIRE_LIMIT, WorkspaceInvalid, validate
else:
    sys.path.insert(0, "/opt/sandbox")
    from workspace_bundle import WIRE_LIMIT, WorkspaceInvalid, validate

UID = 65532
CONTROL = Path("/control")
WORK = "/work"
MAX_OUTPUT = 65536
STOP = False
LIBC = ctypes.CDLL(None, use_errno=True)


def prctl(code, arg):
    if LIBC.prctl(code, arg, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl")


def as_untrusted():
    # PR_CAPBSET_DROP。切换 UID/GID 前剥除包括 SETUID/SETGID/KILL 的整个 bounding set。
    last_cap = int(Path("/proc/sys/kernel/cap_last_cap").read_text())
    for cap in range(last_cap + 1):
        prctl(24, cap)
    os.setgroups([])
    os.setgid(UID)
    os.setuid(UID)
    prctl(38, 1)  # PR_SET_NO_NEW_PRIVS


def stop(*_):
    global STOP
    STOP = True


def quiescent():
    """PID 1 的 ECHILD 才是终点，kill 不提供停止证明。"""
    if os.getpid() != 1:
        raise RuntimeError("private PID namespace required")
    until = time.monotonic() + 1.5
    while time.monotonic() < until:
        try:
            os.kill(-1, signal.SIGKILL)
        except ProcessLookupError:
            pass
        while time.monotonic() < until:
            try:
                reaped, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return True
            if reaped == 0:
                break
        time.sleep(.01)
    return False


def execute(execution, language, script_b64, deadline):
    start = time.monotonic()
    until = start + min(120, deadline - time.time())
    command = {"python": ("/usr/local/bin/python", "-I", "-B", "-u", "-c"), "shell": ("/bin/sh", "-c")}[language]
    stdout, stderr = bytearray(), bytearray()
    streams = (stdout, stderr)
    counts = [0, 0]
    reason = "EXITED"
    if STOP or until <= start:
        return {"execution": execution, "reason": "TIMED_OUT", "exit_code": None, "quiescent": True}
    source = base64.b64decode(script_b64, validate=True).decode("utf-8")
    with subprocess.Popen((*command, source), cwd=WORK, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, preexec_fn=as_untrusted, start_new_session=True,
                          env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": WORK, "TMPDIR": WORK,
                               "LANG": "C.UTF-8"}) as child:
        launch_ms = int((time.monotonic() - start) * 1000)
        with selectors.DefaultSelector() as selector:
            for index, pipe in enumerate((child.stdout, child.stderr)):
                selector.register(pipe, selectors.EVENT_READ, index)
            trailing = MAX_OUTPUT + 65536
            while True:
                if STOP or time.monotonic() >= until:
                    reason = "INTERRUPTED" if STOP else "TIMED_OUT"
                    break
                exited = child.poll() is not None
                ready = selector.select(0 if exited else .025) if selector.get_map() else ()
                if exited and (not ready or trailing <= 0):
                    break
                if not ready and not selector.get_map() and not exited:
                    time.sleep(.01)
                for event, _ in ready:
                    chunk = os.read(event.fd, 8192)
                    if not chunk:
                        selector.unregister(event.fileobj)
                        continue
                    counts[event.data] += len(chunk)
                    streams[event.data].extend(chunk[:MAX_OUTPUT - len(stdout) - len(stderr)])
                    if exited:
                        trailing -= len(chunk)
        code = child.poll()
        if code is None:
            child.kill()
            code = child.wait(timeout=1)
    # 任何残余工作进程都在 PID 1 的子树中。杀掉后持续 wait 到 ECHILD，
    # 包括被重新归属的双重 fork 和主动 setsid。此段没有新的脚本准入。
    clean_start = time.monotonic()
    clean = quiescent()
    result = {
        "execution": execution, "reason": reason, "exit_code": code, "quiescent": clean,
        "launch_ms": launch_ms,
        "duration_ms": int((clean_start - start) * 1000), "quiesce_ms": int((time.monotonic() - clean_start) * 1000),
        "stdout_b64": base64.b64encode(stdout).decode("ascii"), "stderr_b64": base64.b64encode(stderr).decode("ascii"),
        "stdout_observed_bytes": counts[0], "stderr_observed_bytes": counts[1],
        "truncated": sum(counts) > len(stdout) + len(stderr) or reason != "EXITED" or trailing <= 0,
    }
    if clean and code == 0 and reason == "EXITED":
        try:
            began = time.monotonic()
            raw = transfer("export")
            _, metadata = validate(raw)
            atomic("workspace", raw)
            result["workspace"] = metadata
            result["export_ms"] = int((time.monotonic() - began) * 1000)
        except (WorkspaceInvalid, OSError, subprocess.SubprocessError):
            result["reason"] = "WORKSPACE_REJECTED"
    return result


def atomic(name, raw):
    target = CONTROL / name
    staged = CONTROL / (name + ".tmp")
    with staged.open("xb") as output:
        output.write(raw)
    staged.replace(target)


def transfer(command, raw=None):
    return subprocess.run(
        ["/usr/local/bin/python", "-I", "-B", "/opt/sandbox/workspace_bundle.py", command],
        input=raw or b"", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        preexec_fn=as_untrusted, timeout=2, check=True,
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"},
    ).stdout


def run():
    if os.getpid() != 1 or os.geteuid() != 0:
        raise RuntimeError("isolated supervisor PID 1 required")
    prctl(4, 0)  # PR_SET_DUMPABLE
    signal.signal(signal.SIGTERM, stop)
    atomic("ready", b"task-v1")
    last = None
    while not STOP:
        try:
            with (CONTROL / "input").open("rb") as source:
                command = json.loads(source.read(65537))
            (CONTROL / "input").unlink()
        except FileNotFoundError:
            time.sleep(.025)
            continue
        operation, identity, *args = command
        if identity == last:
            raise RuntimeError("duplicate control command")
        last = identity
        if operation == "execute":
            receipt = execute(identity, *args)
        elif operation == "restore":
            expected, = args
            with (CONTROL / "restore").open("rb") as source:
                raw = source.read(WIRE_LIMIT + 1)
            if validate(raw)[1]["digest"] != expected:
                raise WorkspaceInvalid("WORKSPACE_DIGEST")
            transfer("restore", raw)
            receipt = {"restore": identity, "workspace": validate(raw)[1]}
            (CONTROL / "restore").unlink()
        else:
            raise RuntimeError("invalid control command")
        atomic("receipt", json.dumps(receipt, separators=(",", ":")).encode("ascii"))
        if not receipt.get("quiescent", True) or (operation == "execute" and receipt["reason"] != "EXITED"):
            return


if __name__ == "__main__":
    try:
        run()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        # 子进程异常文本可能含完整解释器参数。
        print("SANDBOX_SUPERVISOR_ABORT", type(exc).__name__, file=sys.stderr, flush=True)
        raise SystemExit(1) from None
