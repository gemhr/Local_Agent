"""启动仅接受指定控制面客户端证书的独立 Linux Worker。"""

import argparse
import hashlib
import hmac
import os
from pathlib import Path
import re
import ssl
import sys

import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol

from .docker import Docker
from .contracts import FORMAL_PROFILE, PROFILE, TASK_PROFILE
from .http import create_app
from .ledger import Ledger
from .service import Worker
from .task_docker import TaskDocker
from .task_worker import TaskWorker


def protocol_for(client_sha256):
    class PinnedController(H11Protocol):
        def connection_made(self, transport):
            super().connection_made(transport)
            tls = transport.get_extra_info("ssl_object")
            certificate = tls.getpeercert(binary_form=True) if tls else None
            self.authorized = certificate is not None and hmac.compare_digest(
                hashlib.sha256(certificate).hexdigest(), client_sha256,
            )
            if not self.authorized:
                transport.abort()

        def data_received(self, data):
            if self.authorized:
                super().data_received(data)

    return PinnedController


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--initialize", action="store_true")
    parser.add_argument("--mode", choices=("ephemeral", "task-validation", "checkpointed", "persistent"), default="persistent")
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--deployment", required=True)
    parser.add_argument("--daemon-id", required=True)
    parser.add_argument("--image-id", required=True)
    parser.add_argument("--docker-socket", default="/var/run/docker.sock")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--tls-cert", type=Path)
    parser.add_argument("--tls-key", type=Path)
    parser.add_argument("--client-ca", type=Path)
    parser.add_argument("--client-sha256")
    parser.add_argument("--permit-key-file", type=Path)
    parser.add_argument("--permit-ttl", type=int, default=30)
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("Sandbox Worker requires Linux")
    if args.mode == "persistent":
        parser.error("persistent sandbox writes require verified hard quotas")
    if not (re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", args.deployment)
            and re.fullmatch(r"[A-Za-z0-9:_-]{1,128}", args.daemon_id)
            and re.fullmatch(r"sha256:[a-f0-9]{64}", args.image_id)
            and args.state_dir.is_absolute() and Path(args.docker_socket).is_absolute()):
        parser.error("invalid trusted deployment configuration")
    os.umask(0o077)
    common = (args.state_dir.resolve(), args.deployment, args.daemon_id, args.image_id)
    profile = {"ephemeral": PROFILE, "task-validation": TASK_PROFILE, "checkpointed": FORMAL_PROFILE}[args.mode]
    if args.initialize:
        Ledger(*common, initialize=True, profile=profile).close()
        return
    if not (args.tls_cert and args.tls_key and args.client_ca and args.permit_key_file
            and re.fullmatch(r"[a-f0-9]{64}", args.client_sha256 or "") and 1 <= args.permit_ttl <= 60):
        parser.error("mTLS credentials, pinned controller and bounded permit TTL are required")
    try:
        key_text = args.permit_key_file.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[a-fA-F0-9]{64}", key_text):
            raise ValueError
        key = bytes.fromhex(key_text)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(args.tls_cert, args.tls_key)
        context.load_verify_locations(cafile=args.client_ca)
        context.verify_mode = ssl.CERT_REQUIRED
    except (OSError, ValueError):
        parser.error("invalid Worker TLS or permit credentials")
    ledger = Ledger(*common, profile=profile)
    docker_cls, worker_cls = (TaskDocker, TaskWorker) if profile != PROFILE else (Docker, Worker)
    docker = docker_cls(args.docker_socket, args.daemon_id, args.image_id)
    app = create_app(worker_cls(ledger, docker, args.deployment), key, args.permit_ttl)
    config = uvicorn.Config(app, host=args.host, port=args.port, http=protocol_for(args.client_sha256),
                            ws="none", access_log=False, proxy_headers=False, limit_concurrency=24,
                            timeout_keep_alive=3, timeout_graceful_shutdown=5,
                            ssl_certfile=str(args.tls_cert), ssl_keyfile=str(args.tls_key),
                            h11_max_incomplete_event_size=16384)
    config.load()
    config.ssl = context
    uvicorn.Server(config).run()


if __name__ == "__main__":
    main()
