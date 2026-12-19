"""可信快照数据位于预分配的有界文件。发布与槽位权威在 PostgreSQL。"""

import os
from pathlib import Path
import stat
import struct
from uuid import UUID, uuid4

from .worker.workspace_bundle import WIRE_LIMIT, validate

HEADER = struct.Struct("!8s16sI")
MAGIC = b"LASBX001"
MAX_SLOTS = 256


class SnapshotStore:
    def __init__(self, path: Path, slots: int, *, expected_id=None):
        if not 1 <= slots <= MAX_SLOTS or not path.is_absolute():
            raise ValueError("invalid snapshot arena settings")
        self.path = path
        self.slots = slots
        self.size = HEADER.size + slots * WIRE_LIMIT
        self.id = expected_id
        self.identity = None
        if expected_id is None:
            with path.open("rb", buffering=0) as source:
                magic, owner, expected_slots = self._header(source)
                self._check_file(source, magic, expected_slots)
                self.id = UUID(bytes=owner)
                entry = os.fstat(source.fileno())
                self.identity = entry.st_dev, entry.st_ino

    @staticmethod
    def _header(file):
        data = file.read(HEADER.size)
        if len(data) != HEADER.size:
            raise ValueError("snapshot arena header truncated")
        return HEADER.unpack(data)

    def check(self):
        with self.path.open("r+b", buffering=0) as file:
            self._seek(file, 0, 1)
            os.fsync(file.fileno())

    def bind(self, authority):
        # 同一受控目录中的 Arena 和权威标记随部署共同保存。
        marker = self.path.with_name(f".sandbox-{self.id}.authority")
        expected = (authority + "\n").encode("ascii")
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            with marker.open("rb") as source:
                if source.read(len(expected) + 1) != expected:
                    raise ValueError("snapshot arena PostgreSQL authority mismatch")
        else:
            with os.fdopen(fd, "wb") as target:
                target.write(expected)
                target.flush()
                os.fsync(target.fileno())
            if os.name == "posix":
                fd = os.open(marker.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)

    @classmethod
    def initialize(cls, path: Path, slots: int):
        if not 1 <= slots <= MAX_SLOTS or not path.is_absolute():
            raise ValueError("invalid snapshot arena settings")
        marker = uuid4()
        # 顺序实际写满文件；不使用 truncate 建立稀疏空间。失败的文件不能正常打开。
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(HEADER.pack(MAGIC, marker.bytes, slots))
            zero = b"\0" * WIRE_LIMIT
            for _ in range(slots):
                output.write(zero)
            output.flush()
            os.fsync(output.fileno())
        return cls(path, slots)

    def _check_file(self, file, magic, slots):
        entry = os.fstat(file.fileno())
        path_entry = self.path.lstat()
        if (magic != MAGIC or slots != self.slots or entry.st_size != self.size or not stat.S_ISREG(entry.st_mode)
                or not stat.S_ISREG(path_entry.st_mode) or (entry.st_dev, entry.st_ino) != (path_entry.st_dev, path_entry.st_ino)
                or entry.st_nlink != 1 or (hasattr(entry, "st_blocks") and entry.st_blocks * 512 < self.size)
                or getattr(path_entry, "st_file_attributes", 0) & 0xE00):
            raise ValueError("invalid snapshot arena identity or length")

    def _seek(self, file, slot, size):
        magic, store, slots = self._header(file)
        self._check_file(file, magic, slots)
        entry = os.fstat(file.fileno())
        identity = entry.st_dev, entry.st_ino
        if (store != self.id.bytes or (self.identity is not None and identity != self.identity)
                or not 0 <= slot < self.slots or not 0 < size <= WIRE_LIMIT):
            raise ValueError("invalid snapshot slot")
        if self.identity is None:
            self.identity = identity
        file.seek(HEADER.size + slot * WIRE_LIMIT)

    def write(self, slot, raw, digest):
        if validate(raw)[1]["digest"] != digest:
            raise ValueError("snapshot digest mismatch")
        with self.path.open("r+b", buffering=0) as file:
            self._seek(file, slot, len(raw))
            if file.write(raw) != len(raw):
                raise OSError("snapshot short write")
            os.fsync(file.fileno())

    def read(self, slot, size, digest):
        with self.path.open("rb", buffering=0) as file:
            self._seek(file, slot, size)
            raw = file.read(size)
        if len(raw) != size or validate(raw)[1]["digest"] != digest:
            raise ValueError("snapshot digest mismatch")
        return raw


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--initialize", type=Path, required=True)
    parser.add_argument("--slots", type=int, default=64)
    args = parser.parse_args()
    print(SnapshotStore.initialize(args.initialize, args.slots).id)
