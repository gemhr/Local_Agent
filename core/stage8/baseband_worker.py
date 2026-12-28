"""本机授权工作区的只读事件消费者。单次扫描可由调度器重复执行。"""

import asyncio
import json
import os
from pathlib import Path
from uuid import UUID

import httpx

from .baseband_investigation import investigate, investigate_selected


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
        experiment = os.environ.get("BASEBAND_PILOT_EXPERIMENT")
        if experiment:
            unit_ids = [value for value in os.environ.get("BASEBAND_PILOT_UNITS", "").split(",") if value]
            if not unit_ids or len(unit_ids) > 2:
                raise ValueError("内测模式必须显式配置 1 到 2 个调查单元")
            if not os.environ.get("BASEBAND_DRY_RUN"):
                await investigate_selected(state, actor, space, client, python, server, directory, experiment, unit_ids)
        else:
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
            if os.environ.get("BASEBAND_DRY_RUN"):
                print(json.dumps({"experiment": os.environ.get("BASEBAND_PILOT_EXPERIMENT"), "selected_units": os.environ.get("BASEBAND_PILOT_UNITS", "").split(","), "model_request_limit": 72, "in_flight_limit": 2, "dry_run": True}))
                return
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
