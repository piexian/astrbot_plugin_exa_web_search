"""在 AstrBot 4.30.4 宿主中用 WebChat 和本地 HTTP 上游验证 Exa 入口。"""

import asyncio
import json
import os
import shutil
import sys
from contextvars import copy_context
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from agent_status import (
    FINAL_TEXT,
    STAGED_QUERY,
    check_agent_status,
    invoke_tool,
    seed_v4_archive,
)
from aiohttp import web
from aiohttp.test_utils import TestServer
from qq_notifications import check_delayed_qq

REPO = Path(__file__).resolve().parents[2]
PLUGIN = "astrbot_plugin_exa_web_search"
PROVIDER = f"piexian/{PLUGIN}"
SERVICE = "exa-web-search"
CONSUMER = "exa_test_consumer"
OWNER = f"tests/{CONSUMER}"
SEARCH_TITLE = "Document from the Exa fixture"
check = TestCase()


class LocalExa:
    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.search_queries = []
        self.created = 0
        self.cancelled = 0
        self.runs = {}
        self.requests = []
        self.create_responses = {}
        self.reserved = asyncio.Queue()
        self.accept_create = asyncio.Event()
        self.poll_started = asyncio.Event()
        self.finish_poll = asyncio.Event()
        self.staged_run = None
        self.app = web.Application(middlewares=[self.record_request])
        self.app.add_routes(
            [
                web.post("/search", self.search),
                web.post("/contents", self.contents),
                web.post("/context", self.context),
                web.post("/agent/runs", self.create),
                web.get("/agent/runs/{run_id}", self.run_status),
                web.get("/agent/runs/{run_id}/events", self.events),
                web.post("/agent/runs/{run_id}/cancel", self.cancel),
            ]
        )

    @web.middleware
    async def record_request(self, request, handler):
        self.requests.append((request.method, request.path))
        return await handler(request)

    async def search(self, request):
        payload = await request.json()
        self.search_queries.append(payload["query"])
        if payload["query"] == "in flight":
            self.entered.set()
            await self.release.wait()
        return web.json_response(
            {"results": [{"title": SEARCH_TITLE}], "output": {"content": "answer"}}
        )

    async def contents(self, request):
        payload = await request.json()
        return web.json_response({"results": [{"url": payload["ids"][0]}]})

    async def context(self, request):
        payload = await request.json()
        return web.json_response({"response": payload["query"]})

    async def create(self, request):
        self.created += 1
        run_id = f"local-{self.created}"
        payload = await request.json()
        query = payload["query"]
        response = self.create_responses.get(query, {"status": "running"})
        if query == STAGED_QUERY:
            self.staged_run = run_id
            self.reserved.put_nowait(payload["metadata"]["task_id"])
            await self.accept_create.wait()
            response = {
                "status": "running",
                "output": {"text": "draft", "structured": {}},
            }
        self.runs[run_id] = response["status"]
        return web.json_response({"id": run_id, **response})

    async def run_status(self, request):
        run_id = request.match_info["run_id"]
        if run_id == self.staged_run and not self.poll_started.is_set():
            self.poll_started.set()
            await self.finish_poll.wait()
            self.runs[run_id] = "completed"
            return web.json_response(
                {"id": run_id, "status": "completed", "output": FINAL_TEXT}
            )
        return web.json_response({"id": run_id, "status": self.runs[run_id]})

    async def events(self, request):
        source = {"event": "source", "data": {"url": "https://example.org/source"}}
        return web.json_response({"data": [source], "hasMore": False})

    async def cancel(self, request):
        self.cancelled += 1
        self.runs[request.match_info["run_id"]] = "cancelled"
        return await self.run_status(request)


async def webchat_command(host, sender, command, conversation="conversation"):
    from astrbot.core.platform.sources.webchat.webchat_queue_mgr import (
        webchat_queue_mgr,
    )

    adapter = host.star_context.get_platform_inst("webchat")
    request_id = f"{sender}-{conversation}-{command}"
    output = webchat_queue_mgr.get_or_create_back_queue(request_id, conversation)
    try:
        payload = {
            "message_id": request_id,
            "message": [{"type": "plain", "text": command}],
        }
        message = await adapter.convert_message((sender, conversation, payload))
        event = adapter.create_event(message)
        config_id = host.astrbot_config_mgr.get_conf_info(event.unified_msg_origin)[
            "id"
        ]
        await host.pipeline_scheduler_mapping[config_id].execute(event)
        return event, [
            item["data"] for item in drain(output) if item["type"] == "plain"
        ]
    finally:
        webchat_queue_mgr.remove_back_queue(request_id)


async def check_chat_entries(host, peer):
    for sender, command, expected, queries in (
        ("caller", "/exaprobe two words", SEARCH_TITLE, ["two words"]),
        ("caller", "/exa", "Exa 联网搜索", []),
        ("astrbot", "/exa two words", SEARCH_TITLE, ["two words"]),
    ):
        start = len(peer.search_queries)
        event, replies = await webchat_command(host, sender, command)
        assert peer.search_queries[start:] == queries
        assert any(expected in text for text in replies), replies

    invoke = partial(invoke_tool, host, event)

    assert json.loads(await invoke("exa-search", query="tool"))["results"] == [
        {"title": SEARCH_TITLE}
    ]
    assert (
        json.loads(await invoke("exa-code-context", query="code"))["response"] == "code"
    )
    url = "https://example.org"
    assert json.loads(await invoke("web_fetch_exa", url=url)) == [{"url": url}]
    assert (await invoke("exa-agent-search", query=" ")).startswith(
        "Error: invalid_request:"
    )


async def check_notification_scope(ctx, service):
    from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
    from astrbot.core.platform.astr_message_event import event_context

    adapter = ctx.get_platform_inst("webchat")
    message = await adapter.convert_message(
        ("caller", "scope", {"message_id": "scope-id"})
    )
    event = adapter.create_event(message)
    target = {"umo": event.unified_msg_origin}
    with event_context(event):
        inherited = copy_context()
        for invalid in (
            {"umo": "bad"},
            {"umo": "webchat:UnknownType:conversation"},
            {"umo": "webchat:FriendMessage:another-conversation"},
            {**target, "scene": "invalid"},
        ):
            with check.assertRaises(RuntimeError) as error:
                await service.agent_create(OWNER, "invalid", notification=invalid)
            assert error.exception.code == "invalid_request"

    wakeup = AgentWakeupEvent(
        context=ctx,
        session=event.session,
        platform_meta=adapter.meta(),
        prompt="test",
        source="cron",
    )
    with event_context(wakeup), check.assertRaises(RuntimeError) as error:
        await service.agent_create(OWNER, "background target", notification=target)
    assert error.exception.code == "invalid_request"

    for context in (None, inherited):
        with check.assertRaises(RuntimeError) as error:
            await asyncio.create_task(
                service.agent_create(OWNER, "inactive", notification=target),
                context=context,
            )
        assert error.exception.code == "invalid_request"


async def exercise(host, root, peer, base_url):
    from astrbot.api.star import ServiceUnavailableError
    from astrbot.core.platform.sources.webchat.webchat_queue_mgr import (
        webchat_queue_mgr,
    )

    ctx = host.star_context
    manager = host.plugin_manager
    consumer = ctx.get_registered_star(CONSUMER)
    assert consumer and consumer.initialized, manager.failed_plugin_dict
    assert ctx.service.probe(PROVIDER, SERVICE), manager.failed_plugin_dict
    changes = consumer.star_cls.binding.changes
    service = await changes.get()
    assert service is await ctx.service.require(PROVIDER, SERVICE, timeout=0)
    assert not any(
        hasattr(service, name)
        for name in ("close", "api_version", "instance_id", "for_api_version")
    )
    assert (await service.get_status())["reason"] == "not_configured"
    with check.assertRaises(TimeoutError):
        await service.wait_ready(timeout=0)
    check.assertCountEqual(
        (await service.capabilities())["features"],
        ["web.search", "web.fetch", "code.search", "research.agent"],
    )
    print("PASS: consumer attached, missing Key and capabilities", flush=True)

    config = root / "data" / "config" / f"{PLUGIN}_config.json"
    config.write_text(
        json.dumps({"exa_api_keys": ["local-test"], "exa_base_url": base_url})
    )
    database = root / "data" / "plugin_data" / PLUGIN / "exa_tasks.sqlite3"
    database.mkdir(parents=True)
    assert await manager.reload(PLUGIN) == (True, None)
    assert await changes.get() is None
    service = await changes.get()
    status = await service.wait_ready(timeout=0)
    assert status["ready"] and not status["agent_ready"]
    assert (await service.search("still available"))[0]["title"] == SEARCH_TITLE
    with check.assertRaises(RuntimeError) as error:
        await service.agent_create(OWNER, "agent unavailable")
    assert error.exception.code == "feature_disabled" and peer.created == 0
    database.rmdir()
    event, _ = await webchat_command(host, "caller", "/exa help")
    assert (
        await invoke_tool(host, event, "exa-agent-status", task_id="r-20260924-0001")
    ).startswith("Error: agent_unavailable:")
    legacy_id = seed_v4_archive(database, event.unified_msg_origin)
    assert await manager.reload(PLUGIN) == (True, None)
    assert await changes.get() is None
    service = await changes.get()
    assert (await service.get_status())["agent_ready"] and database.is_file()
    print("PASS: search survives archive failure; Agent recovers on reload", flush=True)

    await check_chat_entries(host, peer)
    output = webchat_queue_mgr.get_or_create_back_queue("notification", "conversation")
    assert (await service.search_response("q", output_schema={"type": "text"}))[
        "output"
    ] == {"content": "answer"}
    assert await service.fetch("https://example.org") == [
        {"url": "https://example.org"}
    ]
    assert (await service.code_context("code"))["response"] == "code"
    print(
        "PASS: WebChat commands, search tools, full response, fetch and code context",
        flush=True,
    )

    await check_notification_scope(ctx, service)
    assert peer.created == 0 and await service.agent_list(OWNER) == []
    sdk_event, task_ids = await webchat_command(host, "caller", "/exataskprobe")
    (task_id,) = task_ids
    assert peer.created == 1 and task_id.startswith("r-")
    task = (await service.agent_get(OWNER, task_id))["task"]
    assert task["owner_plugin_id"] == OWNER and task["run_id"] == "local-1"
    assert await service.agent_list("other") == []
    with check.assertRaises(RuntimeError) as error:
        await service.agent_cancel("other", task_id)
    assert error.exception.code == "task_forbidden" and peer.cancelled == 0
    assert (await service.agent_cancel(OWNER, task_id))["status"] == "cancelled"
    assert peer.cancelled == 1
    while True:
        frame = await output.get()
        if frame["type"] == "plain":
            assert task_id in frame["data"]
            break
    webchat_queue_mgr.remove_back_queue("notification")
    print(
        "PASS: invalid target before create, Agent ownership, cancel and WebChat notification",
        flush=True,
    )

    archived_id = await check_agent_status(
        host, peer, webchat_command, sdk_event, task_id, legacy_id
    )

    background = await service.agent_create("tests/background", "no notification")
    assert (
        await service.agent_cancel("tests/background", background["task"]["task_id"])
    )["status"] == "cancelled"
    await check_delayed_qq(host, service, database)

    cached_search = service.search
    request = asyncio.create_task(cached_search("in flight"))
    await peer.entered.wait()
    reloading = asyncio.create_task(manager.reload(PLUGIN))
    try:
        assert await changes.get() is None
        assert not reloading.done() and not ctx.service.probe(PROVIDER, SERVICE)
        with check.assertRaises(ServiceUnavailableError):
            await cached_search("stale")
    finally:
        peer.release.set()
    assert await request == [{"title": SEARCH_TITLE}]
    assert await reloading == (True, None)
    rebound = await changes.get()
    assert (
        rebound is not service
        and (await rebound.agent_list(OWNER))[0]["task_id"] == task_id
    )
    archived = await invoke_tool(
        host, sdk_event, "exa-agent-status", task_id=archived_id
    )
    assert json.loads(archived) == {
        "task_id": archived_id,
        "status": "completed",
        "text": FINAL_TEXT,
    }
    await manager.turn_off_plugin(PLUGIN)
    assert await changes.get() is None
    with check.assertRaises(ServiceUnavailableError):
        await ctx.service.require(PROVIDER, SERVICE, timeout=0)
    print(
        "PASS: in-flight drain, stale handle, rebind, persistent archive and disable",
        flush=True,
    )


def drain(queue):
    while not queue.empty():
        yield queue.get_nowait()


async def run(root):
    import astrbot
    from astrbot.core import LogBroker, astrbot_config, db_helper
    from astrbot.core.core_lifecycle import AstrBotCoreLifecycle

    assert astrbot.__version__ == "4.30.4", astrbot.__version__
    print(f"AstrBot {astrbot.__version__}: {astrbot.__file__}", flush=True)
    astrbot_config.update(disable_metrics=True, t2i=False)
    astrbot_config["provider_settings"]["enable"] = False
    astrbot_config["platform_settings"]["enable_id_white_list"] = False
    astrbot_config["platform_settings"]["segmented_reply"]["enable"] = False
    peer = LocalExa()
    async with TestServer(peer.app) as server:
        host = AstrBotCoreLifecycle(LogBroker(), db_helper)
        with (
            patch(
                "astrbot.core.core_lifecycle.update_llm_metadata",
                new_callable=AsyncMock,
            ),
            patch(
                "astrbot.core.utils.t2i.network_strategy.NetworkRenderStrategy.get_official_endpoints",
                new_callable=AsyncMock,
            ),
        ):
            await host.initialize()
        try:
            await exercise(host, root, peer, str(server.make_url("/")))
        finally:
            peer.release.set()
            await host.stop()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="exa-service-") as directory:
        root = Path(directory)
        for name in ("config", "plugins", "plugin_data", "temp"):
            (root / "data" / name).mkdir(parents=True)
        plugins = root / "data" / "plugins"
        shutil.copytree(
            REPO,
            plugins / PLUGIN,
            ignore=shutil.ignore_patterns(".*", "tests", "plans", "__pycache__"),
        )
        shutil.copytree(REPO / "tests/host/consumer", plugins / CONSUMER)
        os.environ.update(
            ASTRBOT_ROOT=directory,
            HOME=directory,
            USERPROFILE=directory,
            NO_PROXY="127.0.0.1,localhost",
        )
        sys.path.insert(0, directory)
        os.chdir(directory)
        asyncio.run(asyncio.wait_for(run(root), timeout=90))
