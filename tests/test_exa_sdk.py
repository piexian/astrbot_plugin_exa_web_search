"""Exa 插件服务的注册、业务调用与任务归属回归。"""

import asyncio
import json
import sqlite3
import tempfile
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.exa_unit_support import (
    FakeContext,
    FakeNotificationEvent,
    PluginTestMixin,
    active_message_event,
)

SNAPSHOT_FIELDS = {
    "task_id",
    "run_id",
    "status",
    "query",
    "result",
    "sources",
    "cost",
    "error",
    "created_at",
    "updated_at",
    "completed_at",
    "owner_plugin_id",
}


def remote(status="running", run_id="agent_run_1", text="", sources=None, cost=None):
    from astrbot_plugin_exa_web_search.tools.exa_agent import RemoteAgentRun

    return RemoteAgentRun(
        run_id=run_id,
        status=status,
        stop_reason="schema_satisfied" if status == "completed" else None,
        created_at="2026-09-24T01:00:00+00:00",
        completed_at="2026-09-24T01:01:00+00:00" if status == "completed" else None,
        request_id="req-1",
        text=text,
        structured=None,
        sources=sources or [],
        cost=cost or {},
    )


class FakeAgentClient:
    """可计数的 Agent API 替身；hold_get 用于让轮询停在在途状态。"""

    def __init__(self):
        self.create_responses = deque()
        self.get_responses = deque()
        self.list_responses = deque()
        self.cancel_response = None
        self.hold_get = None
        self.create_calls = []
        self.get_calls = []
        self.list_calls = []
        self.cancel_calls = []
        self.last_task_id = ""

    async def create_run(self, query, api_key, **_kwargs):
        self.create_calls.append((query, api_key, _kwargs))
        metadata = _kwargs.get("metadata") or {}
        self.last_task_id = str(metadata.get("task_id") or "")
        result = self.create_responses.popleft()
        if isinstance(result, Exception):
            raise result
        return result

    async def get_run(self, run_id, api_key):
        self.get_calls.append((run_id, api_key))
        if self.hold_get is not None:
            await self.hold_get.wait()
        result = (
            self.get_responses.popleft()
            if self.get_responses
            else remote("completed", run_id, text="done")
        )
        if isinstance(result, Exception):
            raise result
        return result

    async def list_runs(self, api_key, **_kwargs):
        self.list_calls.append(api_key)
        result = (
            self.list_responses.popleft()
            if self.list_responses
            else {"data": [], "hasMore": False, "nextCursor": None}
        )
        if isinstance(result, Exception):
            raise result
        return result

    async def list_all_events(self, _run_id, _api_key, **_kwargs):
        return []

    async def cancel_run(self, run_id, api_key):
        self.cancel_calls.append((run_id, api_key))
        if isinstance(self.cancel_response, Exception):
            raise self.cancel_response
        return self.cancel_response


class _JsonResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status = status
        self._body = body or {}
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self):
        return self._body

    async def text(self):
        return json.dumps(self._body)


class _SearchSession:
    """可计数的 HTTP 替身：记录端点请求并返回固定响应。"""

    def __init__(self, body=None, *, status=200):
        self.body = body if body is not None else {"results": []}
        self.status = status
        self.calls = []

    def post(self, url, *, json=None, headers=None, timeout=None, proxy=None):
        self.calls.append({"url": url, "payload": json, "headers": dict(headers or {})})
        if self.status == 200:
            return _JsonResponse(body=self.body)
        return _JsonResponse(status=self.status, body={"error": "rate limited"})


class MainLifecycleTests(PluginTestMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        data_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addAsyncCleanup(asyncio.get_running_loop().shutdown_default_executor)
        self.enterContext(
            patch.object(self.module.StarTools, "get_data_dir", return_value=data_dir)
        )
        self.context = FakeContext()
        self.plugin = self.module.ExaWebSearchPlugin(
            self.context, {"exa_api_keys": ["key-zero"]}
        )
        self.addAsyncCleanup(self.plugin.terminate)

    async def initialize(self):
        self.assertEqual(self.context.provided, [])
        await self.plugin.initialize()
        (registration,) = self.context.provided
        self.assertIsInstance(registration, tuple)
        contract, implementation = registration
        self.assertIs(contract, self.module.ExaService)
        self.assertIsInstance(implementation, self.module.ExaPublicService)
        return implementation

    async def test_initialized_service_reports_ready(self):
        service = await self.initialize()
        status = {"state": "ready", "ready": True, "reason": None, "agent_ready": True}
        self.assertEqual(await service.get_status(), status)
        self.assertEqual(await service.wait_ready(timeout=0), status)

    async def test_initialization_error_does_not_register(self):
        error = RuntimeError("configuration unavailable")
        self.plugin.config = Mock(spec=dict)
        self.plugin.config.get.side_effect = error
        with self.assertRaises(RuntimeError) as caught:
            await self.plugin.initialize()
        self.assertIs(caught.exception, error)
        self.assertEqual(self.context.provided, [])

    async def test_provide_error_closes_initialized_resources(self):
        error = RuntimeError("registration rejected")
        self.context.service.provide = Mock(side_effect=error)
        with self.assertRaises(RuntimeError) as caught:
            await self.plugin.initialize()
        self.assertIs(caught.exception, error)
        self.context.service.provide.assert_called_once()
        self.assertIsNone(self.plugin._task_service)
        self.assertIsNone(self.plugin._session)

    async def test_agent_initialization_failure_keeps_search_available(self):
        with patch.object(
            self.module.StarTools, "get_data_dir", side_effect=OSError("no data dir")
        ):
            service = await self.initialize()
        self.assertFalse((await service.wait_ready(timeout=0))["agent_ready"])
        with self.assertRaises(self.public_api.PluginServiceError) as caught:
            await service.agent_create("owner", "q")
        self.assertEqual(caught.exception.code, "feature_disabled")
        self.plugin._get_session = lambda: _SearchSession({"results": [{"url": "x"}]})
        self.assertEqual(await service.search("q"), [{"url": "x"}])

    async def test_missing_keys_and_unavailable_agent_have_distinct_errors(self):
        self.plugin.config["exa_api_keys"] = []
        service = await self.initialize()
        status = await service.get_status()
        self.assertEqual(status["state"], "unavailable")
        self.assertEqual(status["reason"], "not_configured")
        self.assertFalse(status["ready"])
        self.assertFalse(status["agent_ready"])
        with self.assertRaises(TimeoutError):
            await service.wait_ready(timeout=0.01)
        with self.assertRaises(self.public_api.PluginServiceError) as caught:
            await service.search("q")
        self.assertEqual(caught.exception.code, "not_configured")
        with self.assertRaises(self.public_api.PluginServiceError) as caught:
            await service.agent_list("owner")
        self.assertEqual(caught.exception.code, "feature_disabled")

        waiter = asyncio.create_task(service.wait_ready(timeout=2))
        await asyncio.sleep(0)
        self.plugin.config["exa_api_keys"] = ["key-zero"]
        self.assertTrue((await waiter)["ready"])
        self.assertFalse((await service.get_status())["agent_ready"])

    async def test_running_agent_manages_owned_task_after_search_keys_cleared(self):
        client = FakeAgentClient()
        client.get_responses.append(remote("running"))
        client.cancel_response = remote("cancelled")
        with patch.object(self.module, "ExaAgentClient", return_value=client):
            service = await self.initialize()
        archive = self.plugin._task_service.archive
        task = await archive.reserve_task("existing", 0, 2, owner_plugin_id="owner")
        task_id = task.task_id
        await archive.update_task(task_id, status="running", run_id="agent_run_1")

        self.plugin.config["exa_api_keys"].clear()
        status = await service.get_status()
        self.assertFalse(status["ready"])
        self.assertEqual(status["reason"], "not_configured")
        self.assertTrue(status["agent_ready"])
        listed = await service.agent_list("owner")
        self.assertEqual([item["task_id"] for item in listed], [task_id])
        refreshed = await service.agent_get("owner", task_id)
        self.assertEqual(refreshed["remote_error"], "")
        self.assertEqual(refreshed["task"]["status"], "running")
        self.assertEqual(client.get_calls, [("agent_run_1", "key-zero")])
        cancelled = await service.agent_cancel("owner", task_id)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(client.cancel_calls, [("agent_run_1", "key-zero")])
        self.assertEqual((await archive.get_task(task_id)).status, "cancelled")

    async def test_status_and_capabilities_have_no_io(self):
        service = await self.initialize()
        with (
            patch.object(
                self.plugin,
                "_get_session",
                side_effect=AssertionError("unexpected HTTP"),
            ),
            patch.object(
                self.plugin._task_service.archive, "capacity_status"
            ) as capacity,
        ):
            self.assertTrue((await service.get_status())["agent_ready"])
            self.assertEqual(
                await service.capabilities(),
                {
                    "features": [
                        "web.search",
                        "web.fetch",
                        "code.search",
                        "research.agent",
                    ]
                },
            )
            capacity.assert_not_awaited()


class SearchBusinessTests(PluginTestMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugin = self.module.ExaWebSearchPlugin(
            FakeContext(), {"exa_api_keys": ["key-zero"]}
        )
        self.facade = self.plugin._public_service
        self.facade.mark_initialized()

    def _attach_session(self, session):
        self.plugin._get_session = lambda: session

    async def test_search_delegates_to_exa_search_without_retry(self):
        session = _SearchSession({"results": [{"url": "https://a.example"}]})
        self._attach_session(session)
        results = await self.facade.search(
            "weather",
            num_results=3,
            search_type="deep",
            category="news",
            include_domains="a.com, b.com",
            start_published_date="2026-01-01",
            user_location="US",
            moderation=True,
            timeout=42,
        )
        self.assertEqual(results, [{"url": "https://a.example"}])
        self.assertEqual(len(session.calls), 1)
        call = session.calls[0]
        self.assertEqual(call["url"], "https://api.exa.ai/search")
        payload = call["payload"]
        self.assertEqual(payload["numResults"], 3)
        self.assertEqual(payload["type"], "deep")
        self.assertEqual(payload["category"], "news")
        self.assertEqual(payload["includeDomains"], ["a.com", "b.com"])
        self.assertEqual(payload["startPublishedDate"], "2026-01-01")
        self.assertEqual(payload["userLocation"], "US")
        self.assertTrue(payload["moderation"])
        self.assertEqual(call["headers"]["x-api-key"], "key-zero")

    async def test_search_response_returns_full_envelope_with_output(self):
        session = _SearchSession(
            {
                "results": [{"url": "https://a.example"}],
                "notices": [{"code": "X"}],
                "output": {"content": "answer"},
            }
        )
        self._attach_session(session)

        data = await self.facade.search_response(
            "weather", output_schema={"type": "text"}
        )

        self.assertEqual(data["results"], [{"url": "https://a.example"}])
        self.assertEqual(data["notices"], [{"code": "X"}])
        self.assertEqual(data["output"], {"content": "answer"})
        self.assertEqual(session.calls[0]["payload"]["outputSchema"], {"type": "text"})

    async def test_search_accepts_json_schema_text_and_rejects_non_json_before_http(
        self,
    ):
        session = _SearchSession()
        self._attach_session(session)
        await self.facade.search("q", output_schema='{"type":"text"}')
        self.assertEqual(session.calls[0]["payload"]["outputSchema"], {"type": "text"})
        for method in (self.facade.search, self.facade.search_response):
            for schema in (
                [],
                "[]",
                "{",
                {"type": "text", "x": object()},
                {"x": float("nan")},
            ):
                with self.subTest(method=method.__name__, schema=schema):
                    with self.assertRaises(ValueError):
                        await method("q", output_schema=schema)
        self.assertEqual(len(session.calls), 1)

    async def test_search_does_not_wrap_command_retry(self):
        session = _SearchSession(status=429)
        self._attach_session(session)
        with self.assertRaises(self.module.ExaAPIError) as caught:
            await self.facade.search("q")
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(len(session.calls), 1)

    async def test_search_rejects_invalid_filters_before_request(self):
        session = _SearchSession()
        self._attach_session(session)
        with self.assertRaises(ValueError):
            await self.facade.search("q", category="people", exclude_domains="x.com")
        self.assertEqual(session.calls, [])

    async def test_fetch_and_code_context_share_business_entry(self):
        session = _SearchSession(
            {"results": [{"id": "https://a.example", "text": "hi"}]}
        )
        self._attach_session(session)
        results = await self.facade.fetch(
            "https://a.example", max_characters=120, max_age_hours=24
        )
        self.assertEqual(results[0]["text"], "hi")
        payload = session.calls[-1]["payload"]
        self.assertEqual(payload["ids"], ["https://a.example"])
        self.assertEqual(payload["text"]["maxCharacters"], 120)
        self.assertEqual(payload["maxAgeHours"], 24)

        session = _SearchSession({"response": "code"})
        self._attach_session(session)
        data = await self.facade.code_context("how to parse yaml", tokens_num=500)
        self.assertEqual(data["response"], "code")
        call = session.calls[-1]
        self.assertEqual(call["url"], "https://api.exa.ai/context")
        self.assertEqual(call["payload"]["tokensNum"], 500)

    async def test_unconfigured_search_never_makes_requests(self):
        session = _SearchSession()
        self._attach_session(session)
        self.plugin.config["exa_api_keys"].clear()
        for method in (
            self.facade.search,
            self.facade.search_response,
            self.facade.fetch,
            self.facade.code_context,
        ):
            with self.subTest(method=method.__name__):
                with self.assertRaises(self.public_api.PluginServiceError) as caught:
                    await method("q")
                self.assertEqual(caught.exception.code, "not_configured")
        self.assertEqual(session.calls, [])


class AgentBusinessTests(PluginTestMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.data_dir = Path(self.temp_dir.name)
        self.context = FakeContext()
        self.plugin = self.module.ExaWebSearchPlugin(
            self.context, {"exa_api_keys": ["key-zero"]}
        )
        self.archive = self.module.TaskArchive(self.data_dir / "tasks.sqlite3", 10)
        self.client = FakeAgentClient()
        self.notifications = []
        self.service = self.module.AgentTaskService(
            archive=self.archive,
            client=self.client,
            api_keys=["key-zero", "key-one"],
            data_dir=self.data_dir,
            poll_interval_seconds=0.001,
            reconcile_retry_delay_seconds=0.001,
            notification_sender=self.capture_notification,
            notification_retry_delays=(0, 0),
        )
        await self.service.start()
        self.plugin._task_service = self.service
        self.facade = self.plugin._public_service
        self.facade.mark_initialized()

    async def capture_notification(self, task, body):
        self.notifications.append((task.task_id, task.notification_session, body))

    async def asyncTearDown(self):
        await self.service.shutdown()
        await asyncio.get_running_loop().shutdown_default_executor()

    async def create_task(self, owner="owner-a", query="research", **kwargs):
        self.client.create_responses.append(remote("running", "agent_run_1"))
        return await self.facade.agent_create(owner, query, **kwargs)

    async def test_create_returns_whitelisted_snapshot(self):
        result = await self.create_task()
        self.assertEqual(set(result["task"]), SNAPSHOT_FIELDS)
        self.assertEqual(result["warning"], "")
        task = result["task"]
        self.assertTrue(task["task_id"].startswith("r-"))
        self.assertEqual(task["status"], "running")
        self.assertEqual(task["run_id"], "agent_run_1")
        self.assertEqual(task["owner_plugin_id"], "owner-a")
        self.assertNotIn("key_slot", task)
        self.assertNotIn("key_fingerprint", task)
        self.assertNotIn("notification_session", task)
        # 归属在远端创建请求之前已落盘。
        saved = await self.archive.get_task(task["task_id"])
        self.assertEqual(saved.owner_plugin_id, "owner-a")
        self.assertEqual(len(self.client.create_calls), 1)

    async def test_default_creates_without_notification(self):
        self.client.create_responses.append(remote("completed", text="done"))
        result = await self.facade.agent_create("owner-a", "research")
        task_id = result["task"]["task_id"]
        saved = await self.archive.get_task(task_id)
        self.assertEqual(saved.notification_status, "disabled")
        self.assertEqual(saved.notification_session, "")
        self.assertEqual(saved.status, "completed")
        self.assertEqual(self.notifications, [])

    async def test_qq_notification_persists_event_route_on_both_adapters(self):
        cases = (
            ("GroupMessage:sender_room", {"group_openid": "room"}, "group", "msg", {}),
            ("GroupMessage:sender_room", {"group_openid": "room"}, "group", "", {}),
            ("GroupMessage:sender_ch", {"channel_id": "ch"}, "channel", "ch-msg", {}),
            (
                "FriendMessage:user_id",
                {"channel_id": "dm"},
                "friend",
                "dm-msg",
                {"scene": "friend", "message_id": "dm-msg"},
            ),
        )
        self.service.max_concurrency = 2 * len(cases)
        self.client.hold_get = asyncio.Event()
        for platform in ("qq_official", "qq_official_webhook"):
            for index, (target, raw, scene, message_id, hints) in enumerate(cases):
                with self.subTest(platform=platform, target=target, hints=hints):
                    umo = f"instance:{target}"
                    event = FakeNotificationEvent(
                        umo, platform, raw=SimpleNamespace(**raw), message_id=message_id
                    )
                    self.client.create_responses.append(
                        remote("running", f"{platform}-{index}")
                    )
                    with active_message_event(event):
                        result = await self.facade.agent_create(
                            "owner", "q", notification={"umo": umo, **hints}
                        )
                    saved = await self.archive.get_task(result["task"]["task_id"])
                    self.assertEqual(saved.notification_session, umo)
                    self.assertEqual(saved.notification_scene, scene)
                    self.assertEqual(saved.notification_message_id, message_id)
                    self.assertEqual(saved.notification_status, "pending")

    async def test_active_agent_wakeup_can_only_create_without_notification(self):
        umo = "matrix:FriendMessage:person"
        wakeup = FakeNotificationEvent(umo, "matrix")
        wakeup.event_kind = "agent_wakeup"
        with (
            active_message_event(wakeup),
            patch.object(
                self.archive, "reserve_task", wraps=self.archive.reserve_task
            ) as reserve,
        ):
            with self.assertRaises(self.public_api.PluginServiceError) as caught:
                await self.facade.agent_create("owner", "q", notification={"umo": umo})
            self.assertEqual(caught.exception.code, "invalid_request")
            reserve.assert_not_awaited()
            self.assertEqual(self.client.create_calls, [])

            self.client.create_responses.append(remote("completed", text="done"))
            result = await self.facade.agent_create("owner", "q", notification=None)
            reserve.assert_awaited_once()
        saved = await self.archive.get_task(result["task"]["task_id"])
        self.assertEqual(saved.status, "completed")
        self.assertEqual(saved.notification_status, "disabled")
        self.assertEqual(len(self.client.create_calls), 1)
        self.assertEqual(self.notifications, [])

    async def test_non_qq_notification_uses_only_the_active_umo(self):
        umo = "matrix:OtherMessage:room:thread"
        event = FakeNotificationEvent(umo, "matrix", message_id="not-a-qq-id")
        with active_message_event(event):
            with self.assertRaises(self.public_api.PluginServiceError) as caught:
                await self.facade.agent_create(
                    "owner", "q", notification={"umo": umo, "message_id": "not-a-qq-id"}
                )
            self.assertEqual(caught.exception.code, "invalid_request")
            self.assertEqual(self.client.create_calls, [])
            result = await self.create_task(
                notification={"umo": umo, "scene": "", "message_id": ""}
            )
        saved = await self.archive.get_task(result["task"]["task_id"])
        self.assertEqual(saved.notification_session, umo)
        self.assertEqual(saved.notification_scene, "")
        self.assertEqual(saved.notification_message_id, "")

    async def test_invalid_qq_routes_never_reserve_or_charge(self):
        umo = "bot:GroupMessage:member_room"
        for platform in ("qq_official", "qq_official_webhook"):
            for raw, message_id, hints in (
                ({}, "msg", {"scene": "group"}),
                ({"group_openid": "room", "channel_id": "room"}, "msg", {}),
                ({"group_openid": "another"}, "msg", {}),
                ({"group_openid": "room"}, "msg", {"scene": "channel"}),
                ({"channel_id": "room"}, "msg", {"message_id": "forged"}),
                ({"channel_id": "room"}, "", {"message_id": "caller-supplied"}),
                ({"channel_id": "room"}, "", {}),
            ):
                event = FakeNotificationEvent(
                    umo, platform, raw=SimpleNamespace(**raw), message_id=message_id
                )
                with (
                    self.subTest(platform=platform, raw=raw, hints=hints),
                    active_message_event(event),
                    patch.object(
                        self.archive, "reserve_task", wraps=self.archive.reserve_task
                    ) as reserve,
                ):
                    with self.assertRaises(
                        self.public_api.PluginServiceError
                    ) as caught:
                        await self.facade.agent_create(
                            "owner", "q", notification={"umo": umo, **hints}
                        )
                    self.assertEqual(caught.exception.code, "invalid_request")
                    reserve.assert_not_awaited()
        self.assertEqual(self.client.create_calls, [])

    async def test_agent_validates_schema_before_reservation(self):
        with patch.object(
            self.archive, "reserve_task", wraps=self.archive.reserve_task
        ) as reserve:
            for schema in ([], "[]", "{", {}, {"nested": {1, 2}}):
                with self.subTest(schema=schema), self.assertRaises(ValueError):
                    await self.facade.agent_create("owner", "q", output_schema=schema)
            reserve.assert_not_awaited()
        self.assertEqual(self.client.create_calls, [])
        await self.create_task(output_schema='{"type":"object"}')
        self.assertEqual(
            self.client.create_calls[0][2]["output_schema"], {"type": "object"}
        )

    async def test_invalid_owner_and_query_rejected_before_charge(self):
        for plugin_id, query in (
            ("", "q"),
            ("   ", "q"),
            (None, "q"),
            (123, "q"),
            ("ok", "   "),
            ("ok", None),
        ):
            with self.subTest(plugin_id=plugin_id, query=query):
                with self.assertRaises(self.public_api.PluginServiceError) as caught:
                    await self.facade.agent_create(plugin_id, query)
                self.assertEqual(caught.exception.code, "invalid_request")
        self.assertEqual(self.client.create_calls, [])

    async def test_get_and_cancel_require_full_task_id_and_ownership(self):
        from astrbot_plugin_exa_web_search.tools.exa_tasks import TaskNotFoundError

        self.client.hold_get = asyncio.Event()
        result = await self.create_task(owner="owner-a")
        task_id = result["task"]["task_id"]

        with self.assertRaises(self.public_api.PluginServiceError) as caught:
            await self.facade.agent_get("owner-b", task_id)
        self.assertEqual(caught.exception.code, "task_forbidden")
        with self.assertRaises(self.public_api.PluginServiceError) as caught:
            await self.facade.agent_cancel("owner-b", task_id)
        self.assertEqual(caught.exception.code, "task_forbidden")
        self.assertEqual(self.client.cancel_calls, [])

        # 只接受完整本地 task_id，不做前缀匹配。
        with self.assertRaises(TaskNotFoundError):
            await self.facade.agent_get("owner-a", task_id[:11])
        with self.assertRaises(TaskNotFoundError):
            await self.facade.agent_cancel("owner-a", "r-99999999-9999")

    async def test_command_tasks_stay_out_of_sdk_reach(self):
        command_task = await self.archive.reserve_task("manual", 0, 2)
        for action in ("get", "cancel"):
            with self.subTest(action=action):
                method = (
                    self.facade.agent_get
                    if action == "get"
                    else self.facade.agent_cancel
                )
                with self.assertRaises(self.public_api.PluginServiceError) as caught:
                    await method("owner-a", command_task.task_id)
                self.assertEqual(caught.exception.code, "task_forbidden")
        self.assertEqual(self.client.cancel_calls, [])

    async def test_agent_get_refreshes_and_reports_snapshot(self):
        # 直接预约本地记录，不启动会同时调用 get_run 的后台监视器。
        task = await self.archive.reserve_task(
            "research", 1, 2, owner_plugin_id="owner-a"
        )
        run_id = "run-on-demand"
        await self.archive.update_task(task.task_id, status="running", run_id=run_id)
        self.client.get_responses.append(
            remote(
                "completed",
                run_id,
                text="fresh result",
                sources=[{"url": "https://example.org"}],
            )
        )

        outcome = await self.facade.agent_get("owner-a", task.task_id)

        self.assertEqual(self.client.get_calls, [(run_id, "key-one")])
        self.assertEqual(outcome["remote_error"], "")
        self.assertEqual(set(outcome["task"]), SNAPSHOT_FIELDS)
        self.assertEqual(outcome["task"]["task_id"], task.task_id)
        self.assertEqual(outcome["task"]["status"], "completed")
        self.assertEqual(outcome["task"]["result"]["text"], "fresh result")

    async def test_agent_cancel_checks_ownership_before_network(self):
        self.client.hold_get = asyncio.Event()
        result = await self.create_task(owner="owner-a")
        task_id = result["task"]["task_id"]
        self.client.cancel_response = remote("cancelled", "agent_run_1")
        snapshot = await self.facade.agent_cancel("owner-a", task_id)
        self.assertEqual(set(snapshot), SNAPSHOT_FIELDS)
        self.assertEqual(snapshot["status"], "cancelled")
        self.assertEqual(len(self.client.cancel_calls), 1)

    async def test_agent_list_filters_owner_before_limit(self):
        for index in range(30):
            owner = "owner-a" if index % 2 == 0 else "owner-b"
            await self.archive.reserve_task(
                "shared topic", 0, 1000, owner_plugin_id=owner
            )
        listed = await self.facade.agent_list("owner-a")
        self.assertEqual(len(listed), 15)
        self.assertEqual({item["owner_plugin_id"] for item in listed}, {"owner-a"})
        self.assertTrue(all(set(item) == SNAPSHOT_FIELDS for item in listed))
        limited = await self.facade.agent_list("owner-a", "shared topic", limit=5)
        self.assertEqual(len(limited), 5)
        self.assertEqual({item["owner_plugin_id"] for item in limited}, {"owner-a"})
        # 全局前 20 条混有两个归属，证明 owner 过滤先于 LIMIT。
        global_view = await self.archive.search_tasks("shared topic", 20)
        self.assertEqual(len(global_view), 20)
        self.assertEqual(len({task.owner_plugin_id for task in global_view}), 2)

    async def test_agent_list_validates_arguments(self):
        await self.archive.reserve_task("q", 0, 1000, owner_plugin_id="owner-a")
        for plugin_id, term, limit in (
            ("", "", 20),
            ("owner-a", 5, 20),
            ("owner-a", "", True),
            ("owner-a", "", 0),
            ("owner-a", "", 101),
            ("owner-a", "", "5"),
        ):
            with self.subTest(limit=limit, term=term):
                with self.assertRaises(self.public_api.PluginServiceError) as caught:
                    await self.facade.agent_list(plugin_id, term, limit=limit)
                self.assertEqual(caught.exception.code, "invalid_request")
        listed = await self.facade.agent_list("owner-a", "", limit=1)
        self.assertEqual(len(listed), 1)

    async def test_owners_share_concurrency_limit(self):
        self.service.max_concurrency = 1
        self.client.hold_get = asyncio.Event()
        first = await self.create_task(owner="owner-a")
        self.assertEqual(first["task"]["status"], "running")
        with self.assertRaises(self.module.ConcurrencyLimitError):
            await self.create_task(owner="owner-b", query="second")
        self.client.cancel_response = remote("cancelled", "agent_run_1")
        await self.facade.agent_cancel("owner-a", first["task"]["task_id"])
        second = await self.create_task(owner="owner-b", query="second")
        self.assertTrue(second["task"]["task_id"].startswith("r-"))

    async def test_unknown_create_outcome_keeps_task_and_warns(self):
        from astrbot_plugin_exa_web_search.tools.exa_agent import ExaAgentAPIError

        self.client.create_responses.append(
            ExaAgentAPIError("timeout", outcome_uncertain=True)
        )
        result = await self.facade.agent_create("owner-a", "research")
        self.assertIn("不会自动重建", result["warning"])
        task_id = result["task"]["task_id"]
        self.assertTrue(task_id.startswith("r-"))
        self.assertEqual(len(self.client.create_calls), 1)
        outcome = await self.facade.agent_get("owner-a", task_id)
        self.assertEqual(outcome["task"]["task_id"], task_id)
        self.assertIn(outcome["task"]["status"], {"queued", "interrupted"})

    async def test_facade_close_rejects_new_agent_requests(self):
        await self.facade.close()
        status = await self.facade.get_status()
        self.assertEqual(status["state"], "closed")
        self.assertFalse(status["agent_ready"])
        for coro in (
            self.create_task(),
            self.facade.agent_list("owner-a"),
        ):
            with self.subTest(coro=type(coro).__qualname__):
                with self.assertRaises(self.public_api.PluginServiceError) as caught:
                    await coro
                self.assertEqual(caught.exception.code, "service_closed")


class LegacyArchiveMigrationTests(PluginTestMixin, unittest.IsolatedAsyncioTestCase):
    async def test_owner_column_added_without_losing_old_records(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        db_path = Path(temp_dir.name) / "legacy.sqlite3"
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                """
                CREATE TABLE tasks (
                    task_id TEXT PRIMARY KEY, run_id TEXT, key_slot INTEGER NOT NULL,
                    key_fingerprint TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
                    query TEXT NOT NULL, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, completed_at TEXT,
                    result_json TEXT NOT NULL DEFAULT '{}',
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    request_id TEXT NOT NULL DEFAULT '',
                    cost_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT NOT NULL DEFAULT ''
                )
                """
            )
            connection.execute(
                """
                INSERT INTO tasks (
                    task_id, key_slot, status, query, created_at, updated_at
                ) VALUES ('r-20260901-0001', 0, 'completed', 'legacy', 'c', 'u')
                """
            )

        archive = self.module.TaskArchive(db_path, 10)
        await archive.initialize()
        restored = await archive.get_task("r-20260901-0001")
        self.assertEqual(restored.query, "legacy")
        self.assertEqual(restored.status, "completed")
        self.assertEqual(restored.result_text, "")
        self.assertEqual(restored.owner_plugin_id, "")
        self.assertEqual(restored.notification_status, "disabled")

        # 同库继续写入带归属的新任务；指令全局查询与归属查询并存。
        reserved = await archive.reserve_task("new task", 0, 10, owner_plugin_id="p/a")
        self.assertEqual(reserved.owner_plugin_id, "p/a")
        everyone = await archive.search_tasks("")
        self.assertEqual({task.owner_plugin_id for task in everyone}, {"", "p/a"})
        owned = await archive.search_tasks("", owner_plugin_id="p/a")
        self.assertEqual([task.task_id for task in owned], [reserved.task_id])

    async def test_task_snapshot_uses_whitelist(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        archive = self.module.TaskArchive(Path(temp_dir.name) / "db.sqlite3", 10)
        await archive.initialize()
        task = await archive.reserve_task("q", 0, 2, owner_plugin_id="p/a")
        snapshot = self.public_api.task_snapshot(task)
        self.assertEqual(set(snapshot), SNAPSHOT_FIELDS)


if __name__ == "__main__":
    unittest.main()
