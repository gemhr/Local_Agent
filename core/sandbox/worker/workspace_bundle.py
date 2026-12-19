"""有界 Workspace 正文与规范 Manifest。容器内外使用同一验证规则。"""

import base64
import hashlib
import json
import os
import re
import stat
import sys

MAX_FILES = 24
MAX_FILE = 64 * 1024
MAX_BYTES = 256 * 1024
WIRE_LIMIT = 384 * 1024
MAX_DEPTH = 4
ENTRY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
WINDOWS_DEVICE = re.compile(r"(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", re.I)


class WorkspaceInvalid(ValueError):
    pass


def sha(data):
    return hashlib.sha256(data).hexdigest()


def _parts(path):
    if not isinstance(path, str):
        raise WorkspaceInvalid("WORKSPACE_PATH")
    parts = path.split("/")
    if not (1 <= len(parts) <= MAX_DEPTH and all(
        ENTRY.fullmatch(part) and not part.endswith(".") and not WINDOWS_DEVICE.fullmatch(part.split(".")[0])
        for part in parts
    )):
        raise WorkspaceInvalid("WORKSPACE_PATH")
    return parts


def _wire(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def pack(files):
    entries = [{"path": path, "size": len(raw), "sha256": sha(raw),
                "content": base64.b64encode(raw).decode("ascii")} for path, raw in sorted(files.items())]
    raw = _wire({"version": 1, "files": entries})
    validate(raw)
    return raw


def validate(raw):
    if len(raw) > WIRE_LIMIT:
        raise WorkspaceInvalid("WORKSPACE_WIRE_LIMIT")
    try:
        bundle = json.loads(raw)
        if set(bundle) != {"files", "version"} or type(bundle["version"]) is not int or bundle["version"] != 1:
            raise WorkspaceInvalid("WORKSPACE_MANIFEST")
        entries = bundle["files"]
        if not isinstance(entries, list) or len(entries) > MAX_FILES:
            raise WorkspaceInvalid("WORKSPACE_FILE_COUNT")
        files, paths = {}, {}
        total = 0
        for entry in entries:
            if set(entry) != {"path", "size", "sha256", "content"}:
                raise WorkspaceInvalid("WORKSPACE_MANIFEST")
            path = entry["path"]
            parts = _parts(path)
            if path in files:
                raise WorkspaceInvalid("WORKSPACE_PATH_CONFLICT")
            for index in range(1, len(parts) + 1):
                prefix = "/".join(parts[:index])
                descriptor = (prefix, index == len(parts))
                if paths.setdefault(prefix.lower(), descriptor) != descriptor:
                    raise WorkspaceInvalid("WORKSPACE_PATH_CONFLICT")
            data = base64.b64decode(entry["content"], validate=True)
            if type(entry["size"]) is not int or entry["size"] != len(data) or entry["sha256"] != sha(data):
                raise WorkspaceInvalid("WORKSPACE_DIGEST")
            total += len(data)
            if total > MAX_BYTES or len(data) > MAX_FILE:
                raise WorkspaceInvalid("WORKSPACE_SIZE")
            files[path] = data
        if list(files) != sorted(files) or _wire(bundle) != raw:
            raise WorkspaceInvalid("WORKSPACE_CANONICAL")
        return files, {"digest": sha(raw), "files": len(files), "bytes": total}
    except WorkspaceInvalid:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
        raise WorkspaceInvalid("WORKSPACE_MANIFEST") from exc


def export(directory):
    files = {}
    total = 0

    def walk(fd, path=()):
        nonlocal total
        for name in sorted(os.listdir(fd)):
            parts = (*path, name)
            relative = "/".join(parts)
            _parts(relative)
            before = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(before.st_mode):
                with_dir = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    walk(with_dir, parts)
                finally:
                    os.close(with_dir)
                continue
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise WorkspaceInvalid("WORKSPACE_FILE_TYPE")
            if len(files) >= MAX_FILES or before.st_size > min(MAX_FILE, MAX_BYTES - total):
                raise WorkspaceInvalid("WORKSPACE_SIZE")
            child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(child, "rb") as source:
                opened = os.fstat(source.fileno())
                if opened != before:
                    raise WorkspaceInvalid("WORKSPACE_FILE_CHANGED")
                data = source.read(before.st_size + 1)
                after = os.fstat(source.fileno())
                if len(data) != before.st_size or (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
                    before.st_size, before.st_mtime_ns, before.st_ctime_ns,
                ):
                    raise WorkspaceInvalid("WORKSPACE_FILE_CHANGED")
            total += len(data)
            files[relative] = data

    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        walk(fd)
    finally:
        os.close(fd)
    return pack(files)


def restore(directory, raw, uid):
    files, manifest = validate(raw)
    root = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.listdir(root):
            raise WorkspaceInvalid("WORKSPACE_RESTORE_NOT_EMPTY")
        for path, content in files.items():
            *parents, name = _parts(path)
            fd = os.dup(root)
            try:
                for part in parents:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    os.close(fd)
                    fd = child
                    os.fchown(fd, uid, uid)
                file = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
                with os.fdopen(file, "wb") as output:
                    os.fchown(output.fileno(), uid, uid)
                    output.write(content)
            finally:
                os.close(fd)
    finally:
        os.close(root)
    return manifest


if __name__ == "__main__":
    if sys.argv[1] == "export":
        sys.stdout.buffer.write(export("/work"))
    elif sys.argv[1] == "restore":
        restore("/work", sys.stdin.buffer.read(WIRE_LIMIT + 1), os.getuid())
    else:
        raise ValueError("invalid Workspace operation")
