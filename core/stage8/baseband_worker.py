"""本机授权工作区的只读事件消费者。单次扫描可由调度器重复执行。"""

import asyncio
import os
from pathlib import Path
from uuid import UUID

import httpx

from .baseband_investigation import investigate


async def consume(state, space, token, session, python, server, directory):
    actor = await state.auth_service.authenticate("Bearer " + token)
    directory.mkdir(parents=True, exist_ok=True)
    with httpx.Client(
        base_url="http://127.0.0.1:18038/api/",
        cookies={"lab": session},
        timeout=10,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        await investigate(state, actor, space, client, python, server, directory)


async def main():
    import server

    token = os.environ.pop("BASEBAND_WORKSPACE_TOKEN")
    session = os.environ.pop("LAB_SESSION")
    space = UUID(os.environ["BASEBAND_SPACE"])
    directory = Path(os.environ["BASEBAND_OUTBOX"])
    lab = Path(os.environ["BASEBAND_ROOT"]).resolve(strict=True)
    delay = int(os.getenv("BASEBAND_POLL_SECONDS", "0"))
    if delay and delay < 5:
        raise ValueError("轮询间隔至少 5 秒")
    async with server.app.router.lifespan_context(server.app):
        while True:
            await consume(
                server.app.state,
                space,
                token,
                session,
                lab / ".venv/Scripts/python.exe",
                lab / "app/mcp_server.py",
                directory,
            )
            if not delay:
                return
            await asyncio.sleep(delay)


if __name__ == "__main__":
    asyncio.run(main())
