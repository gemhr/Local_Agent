#!/usr/local/bin/python
"""在固定 Linux 宿主上给官方 Runtime 施加文件系统访问边界。"""

import ctypes
import os
from pathlib import Path
import sys

from deepseek_harness_runtime import resolve_bundled_launch_args


class PathRule(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("access", ctypes.c_uint64), ("fd", ctypes.c_int32)]


def checked(result: int) -> int:
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return result


def restrict(runtime: Path) -> None:
    # 受信镜像固定为 Linux amd64。ABI 3 起支持写入截断约束。
    libc = ctypes.CDLL(None, use_errno=True)
    create, add, enforce = 444, 445, 446
    if checked(libc.syscall(create, None, 0, 1)) < 3:
        raise RuntimeError("Landlock ABI 3 is required")
    execute, write_file, read_file, read_dir = (1 << bit for bit in range(4))
    writable = sum(1 << bit for bit in (0, 1, 2, 3, 4, 5, 7, 8, 13, 14))
    handled = ctypes.c_uint64((1 << 15) - 1)
    rules = (
        (read_file | read_dir | execute, (runtime.parent, "/usr/lib", "/usr/local/lib", "/usr/share/zoneinfo")),
        (read_file | read_dir, ("/etc/ssl/certs", "/dsh-host", "/workspace")),
        (writable, ("/workspace/out", os.environ["DSH_HOME"], os.environ["TMPDIR"], "/tmp")),
        (read_file, ("/etc/hosts", "/etc/resolv.conf", "/etc/nsswitch.conf", "/etc/localtime",
                     "/etc/passwd", "/etc/ld.so.cache", "/etc/ssl/openssl.cnf")),
        (read_file | write_file, ("/dev/null", "/dev/urandom", "/dev/random")),
    )
    fd = checked(libc.syscall(create, ctypes.byref(handled), ctypes.sizeof(handled), 0))
    try:
        for access, paths in rules:
            for path in paths:
                if not Path(path).exists():
                    continue
                path_fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
                try:
                    rule = PathRule(access, path_fd)
                    checked(libc.syscall(add, fd, 1, ctypes.byref(rule), 0))
                finally:
                    os.close(path_fd)
        checked(libc.prctl(38, 1, 0, 0, 0))
        checked(libc.syscall(enforce, fd, 0))
    finally:
        os.close(fd)
    try:
        with open("/proc/self/environ", "rb"):
            raise RuntimeError("Landlock did not deny process environment reads")
    except PermissionError:
        pass


if __name__ == "__main__":
    runtime, *fixed = resolve_bundled_launch_args()
    restrict(Path(runtime))
    os.execv(runtime, [runtime, *fixed, *sys.argv[1:]])
