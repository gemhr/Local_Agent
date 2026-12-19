"""固定 Linux 容器 PID 1。此文件作为固定代码装入镜像的 Python 解释器。"""

import base64
import ctypes
import json
import os
import selectors
import signal
import subprocess
import time

WORK = "/work"
CONTROL = "/control/input"
OUTPUT_LIMIT = 65536
STOP = False


def stop(*_):
    global STOP
    STOP = True


def run():
    # 阻止同 UID 的脚本通过 /proc/1/fd 获取回执管道。
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:
        return
    signal.signal(signal.SIGTERM, stop)
    until = time.monotonic() + 15
    while not STOP and time.monotonic() < until:
        try:
            with open(CONTROL, "rb") as source:
                execution, language, script, deadline = json.loads(source.read(65537))
                script = base64.b64decode(script, validate=True).decode("utf-8")
            os.unlink(CONTROL)
            break
        except FileNotFoundError:
            time.sleep(.025)
    else:
        return
    started = time.monotonic()
    until = started + min(120, deadline - time.time())
    if until <= started or STOP:
        return
    interpreter = {
        "python": ("/usr/local/bin/python", "-I", "-B", "-u", "-c"),
        "shell": ("/bin/sh", "-c"),
    }[language]
    # Python/Popen 在启动前可能失败，例如超出内核参数限制。
    with subprocess.Popen((*interpreter, script), cwd=WORK, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
                               "HOME": WORK, "TMPDIR": WORK}, start_new_session=True) as child:
        with selectors.DefaultSelector() as select:
            for index, stream in enumerate((child.stdout, child.stderr)):
                select.register(stream, selectors.EVENT_READ, index)
            kept = (bytearray(), bytearray())
            counts = [0, 0]
            reason = "EXITED"
            # 直接子进程退出后，最多再读有限缓冲，随后 PID 1 退出并收口命名空间。
            trailing = OUTPUT_LIMIT + 65536
            while True:
                if STOP or time.monotonic() >= until:
                    reason = "INTERRUPTED" if STOP else "TIMED_OUT"
                    if child.poll() is None:
                        child.kill()
                    break
                exited = child.poll() is not None
                ready = select.select(0 if exited else .025) if select.get_map() else ()
                if exited and (not ready or trailing <= 0):
                    break
                if not ready and not select.get_map() and not exited:
                    time.sleep(.015)
                for event, _ in ready:
                    chunk = os.read(event.fd, 8192)
                    if not chunk:
                        select.unregister(event.fileobj)
                        continue
                    index = event.data
                    counts[index] += len(chunk)
                    allowance = OUTPUT_LIMIT - len(kept[0]) - len(kept[1])
                    kept[index].extend(chunk[:allowance])
                    if exited:
                        trailing -= len(chunk)
            code = child.wait(timeout=1)
    print(json.dumps({
        "execution": execution, "reason": reason, "exit_code": code,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "stdout_b64": base64.b64encode(kept[0]).decode("ascii"),
        "stderr_b64": base64.b64encode(kept[1]).decode("ascii"),
        "stdout_observed_bytes": counts[0], "stderr_observed_bytes": counts[1],
        "truncated": sum(counts) > sum(map(len, kept)) or reason != "EXITED" or trailing <= 0,
    }, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    run()
