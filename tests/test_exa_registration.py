import asyncio
import inspect
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.exa_unit_support import (
    FakeContext,
    FakeFile,
    FakeNotificationEvent,
    FakePlain,
    PluginTestMixin,
)


class FakeController:
    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


class FakeEvent:
    unified_msg_origin = "test-origin"

    def __init__(self, message="确认清理", admin=True):
        self.message = message
        self.admin = admin
        self.stopped = False

    def get_sender_id(self):
        return "admin-1"

    def get_message_str(self):
        return self.message

    def is_admin(self):
        return self.admin

    def stop_event(self):
        self.stopped = True

    def plain_result(self, text):
        return SimpleNamespace(text=text)


class FakeCleanupService:
    def __init__(self):
        self.cleanup_calls = 0

    async def delete_all_terminal(self):
        self.cleanup_calls += 1
        return SimpleNamespace(
            deleted_task_ids=("r-20260924-0001",),
            freed_bytes=1024,
        )


class FakePreviewService:
    async def preview_cleanup(self):
        return SimpleNamespace(
            count=1,
            estimated_bytes=10,
            capacity=SimpleNamespace(warning=""),
        )

    async def capacity_status(self):
        return SimpleNamespace(warning="")

    async def last_cleanup(self):
        return None


class FakeStatsService:
    async def get_task(self, task_id):
        from astrbot_plugin_exa_web_search.tools.exa_tasks import TaskRecord

        task = TaskRecord(
            task_id=task_id,
            run_id="agent_run_1",
            key_slot=0,
            status="completed",
            query="stats route",
            created_at="2026-09-24T01:00:00+00:00",
            updated_at="2026-09-24T01:01:00+00:00",
            completed_at="2026-09-24T01:01:00+00:00",
            result={"text": "done"},
        )
        return SimpleNamespace(task=task, remote_error="")

    async def capacity_status(self):
        from astrbot_plugin_exa_web_search.tools.exa_tasks import CapacityStatus

        return CapacityStatus(0, 100 * 1024 * 1024)

    async def last_cleanup(self):
        return None


class ExaCommandRegistrationTests(PluginTestMixin, unittest.TestCase):
    def test_admin_group_and_every_subcommand_are_registered(self):
        group = self.module.ExaWebSearchPlugin.exa_admin_group
        self.assertEqual(group.command_name, "exa")
        self.assertTrue(group.permission_required)
        expected = {"-r", "-s", "stats", "clean", "cancel", "stop"}
        self.assertEqual(set(group.commands), expected)
        for command in group.commands.values():
            with self.subTest(command=getattr(command, "__command_name__", "")):
                self.assertTrue(getattr(command, "__admin_only__", False))

    def test_public_search_command_remains_unrestricted(self):
        public = self.module.ExaWebSearchPlugin.exa_command
        self.assertEqual(public.__command_name__, "exa")
        self.assertFalse(getattr(public, "__admin_only__", False))

    def test_greedy_parameters_use_framework_compatible_defaults(self):
        public_parameter = inspect.signature(
            self.module.ExaWebSearchPlugin.exa_command
        ).parameters["query"]
        self.assertIs(public_parameter.default, self.module.GreedyStr)
        for name in ("exa_research_command", "exa_stats_command"):
            with self.subTest(name=name):
                parameter = inspect.signature(
                    getattr(self.module.ExaWebSearchPlugin, name)
                ).parameters["query"]
                self.assertIs(parameter.default, inspect.Parameter.empty)


class ExaCleanConfirmationTests(PluginTestMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugin = self.module.ExaWebSearchPlugin(FakeContext(), {})
        self.service = FakeCleanupService()
        self.plugin._task_service = self.service

    async def test_stats_handler_uses_bound_query_argument(self):
        self.plugin._task_service = FakeStatsService()
        command = self.module.ExaWebSearchPlugin.exa_admin_group.commands["stats"]
        result = await anext(
            command(
                self.plugin,
                FakeEvent("exa stats r-20260924-0001"),
                "r-20260924-0001",
            )
        )
        self.assertIn("r-20260924-0001", result.text)
        self.assertIn("stats route", result.text)

    async def test_exact_confirmation_deletes_and_stops_session(self):
        event = FakeEvent("确认清理")
        controller = FakeController()
        await self.plugin._confirm_clean(controller, event)
        self.assertEqual(self.service.cleanup_calls, 1)
        self.assertTrue(controller.stopped)
        self.assertTrue(event.stopped)
        session_id = self.module._admin_session_id(event)
        self.assertIn("已清理", self.plugin._clean_outcomes[session_id])

    async def test_cancel_and_permission_change_do_not_delete(self):
        for message, admin in (("取消", True), ("确认清理", False), ("其他", True)):
            with self.subTest(message=message, admin=admin):
                event = FakeEvent(message, admin=admin)
                controller = FakeController()
                await self.plugin._confirm_clean(controller, event)
                self.assertEqual(self.service.cleanup_calls, 0)
                self.assertTrue(controller.stopped)

    async def test_clean_all_timeout_cancels_without_delete(self):
        service = FakePreviewService()
        self.plugin._task_service = service

        async def timeout(*_args, **_kwargs):
            raise asyncio.TimeoutError

        self.plugin._confirm_clean = timeout
        event = FakeEvent("清理")
        responses = self.plugin.exa_clean_command(event, "all")
        first = await anext(responses)
        second = await anext(responses)
        self.assertIn("确认清理", first.text)
        self.assertIn("超时", second.text)


class ExaCompletionDeliveryTests(PluginTestMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.addAsyncCleanup(asyncio.get_running_loop().shutdown_default_executor)
        self.data_dir = Path(self.temp_dir.name)
        data_patch = patch.object(
            self.module.StarTools, "get_data_dir", return_value=self.data_dir
        )
        data_patch.start()
        self.addCleanup(data_patch.stop)
        self.context = FakeContext()
        self.context.send_message = AsyncMock(return_value=True)
        self.install_qq_platform("qq_official", "qq_official")
        self.plugin = self.module.ExaWebSearchPlugin(self.context, {})
        self.archive = self.module.TaskArchive(self.data_dir / "tasks.sqlite3", 10)
        await self.archive.initialize()
        self.client = SimpleNamespace(create_run=AsyncMock())
        self.service = self.make_service(self.archive)

    def install_qq_platform(self, name, platform_id):
        scenes, message_ids = {}, {}
        platform = SimpleNamespace(
            meta=lambda: SimpleNamespace(name=name, id=platform_id),
            _allow_group_proactive_send=True,
            remember_session_scene=scenes.__setitem__,
            remember_session_message_id=message_ids.__setitem__,
        )
        self.context.platform_manager.platform_insts = [platform]
        return scenes, message_ids

    def make_service(self, archive):
        service = self.module.AgentTaskService(
            archive=archive,
            client=self.client,
            api_keys=["mock-key"],
            data_dir=self.data_dir,
            notification_sender=partial(
                self.plugin._send_agent_completion_notification, archive=archive
            ),
            notification_retry_delays=(0, 0),
        )
        self.addAsyncCleanup(service.shutdown)
        return service

    async def completed_task(
        self,
        body,
        *,
        umo="qq_official:GroupMessage:group-1",
        scene="group",
        message_id="original-message",
    ):
        task = await self.archive.reserve_task(
            "private query",
            0,
            2,
            notification_session=umo,
            notification_scene=scene,
            notification_message_id=message_id,
        )
        return await self.archive.update_task(
            task.task_id, status="completed", result={"text": body}
        )

    def assert_no_exports(self):
        self.assertEqual(list((self.data_dir / "exports").glob("*.md")), [])

    async def test_short_completion_is_only_task_id_and_body(self):
        task = await self.completed_task("完整正文")

        await self.service._notify_task(task.task_id)

        args = self.context.send_message.await_args.args
        self.assertEqual(args[0], task.notification_session)
        self.assertEqual(args[1].chain[0].text, f"{task.task_id}\n\n完整正文")
        self.assertEqual(self.context.send_message.await_count, 1)
        saved = await self.archive.get_task(task.task_id)
        self.assertEqual(saved.notification_status, "sent")
        self.assert_no_exports()

    async def test_qq_delivery_restores_sender_cache_key_but_sends_original_umo(self):
        cases = (
            ("GroupMessage:sender_with_parts_room", "group", "", "room", "group"),
            ("GroupMessage:sender_with_parts_ch", "channel", "src", "ch", "channel"),
            ("FriendMessage:user_id", "", "", "user_id", "friend"),
            ("FriendMessage:user_id", "channel", "dm-src", "user_id", "friend"),
        )
        for adapter in ("qq_official", "qq_official_webhook"):
            for target, scene, message_id, cache_key, expected_scene in cases:
                with self.subTest(adapter=adapter, target=target, scene=scene):
                    umo = f"custom-id:{target}"
                    task = await self.completed_task(
                        "result", umo=umo, scene=scene, message_id=message_id
                    )
                    scenes, message_ids = self.install_qq_platform(adapter, "custom-id")
                    sent = []

                    async def capture(origin, _chain):
                        sent.append((origin, scenes.copy(), message_ids.copy()))
                        return True

                    self.context.send_message.side_effect = capture
                    await self.service._notify_task(task.task_id)
                    ids = {cache_key: message_id} if message_id else {}
                    self.assertEqual(sent, [(umo, {cache_key: expected_scene}, ids)])
                    saved = await self.archive.get_task(task.task_id)
                    self.assertEqual(saved.notification_session, umo)
                    self.assertEqual(saved.notification_status, "sent")

    async def test_missing_persisted_qq_route_fails_without_file_or_text_delivery(self):
        for adapter in ("qq_official", "qq_official_webhook"):
            scenes, message_ids = self.install_qq_platform(adapter, "custom-id")
            scenes["room"], message_ids["room"] = "group", "unrelated-cached-id"
            for scene, message_id in (
                ("", ""),
                ("", "saved"),
                ("channel", ""),
                ("friend", "saved"),
            ):
                with self.subTest(adapter=adapter, scene=scene, message_id=message_id):
                    task = await self.completed_task(
                        "长正文" * 1000,
                        umo="custom-id:GroupMessage:member_room",
                        scene=scene,
                        message_id=message_id,
                    )
                    await self.service._notify_task(task.task_id)
                    saved = await self.archive.get_task(task.task_id)
                    self.assertEqual(saved.notification_status, "failed")
                    self.assertEqual(saved.notification_attempts, 3)
                    self.assertIn("QQ", saved.notification_error)
                    self.assertEqual(saved.notification_text, "")
                    self.assertEqual(saved.notification_text_offset, 0)
                    self.context.send_message.assert_not_awaited()
                    self.assertEqual(scenes, {"room": "group"})
                    self.assertEqual(message_ids, {"room": "unrelated-cached-id"})
                    self.assertFalse((self.data_dir / "exports").exists())

    async def test_text_limit_and_long_file_lifetime(self):
        task = await self.completed_task("placeholder")
        body = "字" * (1500 - len(task.task_id) - 2)
        await self.archive.update_task(task.task_id, result={"text": body})
        await self.service._notify_task(task.task_id)
        component = self.context.send_message.await_args.args[1].chain[0]
        self.assertIsInstance(component, FakePlain)
        self.assert_no_exports()

        body += "字"
        task = await self.completed_task(body)
        paths = []

        async def accept_file(_origin, chain):
            component = chain.chain[0]
            self.assertIsInstance(component, FakeFile)
            path = Path(component.file)
            self.assertEqual(component.name, f"{task.task_id}.md")
            content = path.read_text(encoding="utf-8")
            self.assertEqual(content, f"{task.task_id}\n\n{body}\n")
            paths.append(path)
            return True

        self.context.send_message.side_effect = accept_file
        await self.service._notify_task(task.task_id)
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())
        saved = await self.archive.get_task(task.task_id)
        self.assertEqual(saved.notification_status, "sent")

    async def test_file_rejection_falls_back_to_complete_bounded_text(self):
        body = ("中文正文与链接 https://example.com/article\n\n" * 100) + "最后一段"
        umo = "custom-id:GroupMessage:sender_ch"
        scenes, message_ids = self.install_qq_platform(
            "qq_official_webhook", "custom-id"
        )
        task = await self.completed_task(
            body, umo=umo, scene="channel", message_id="src"
        )
        routes = []
        delivered = []
        files = []

        async def reject_file(origin, chain):
            routes.append((origin, scenes.get("ch"), message_ids.get("ch")))
            scenes.clear()
            message_ids["ch"] = "later-message"
            component = chain.chain[0]
            if isinstance(component, FakeFile):
                files.append(component.name)
                self.assertTrue(Path(component.file).exists())
                raise NotImplementedError("files are unsupported")
            delivered.append(component.text)
            return True

        self.context.send_message.side_effect = reject_file
        await self.service._notify_task(task.task_id)

        self.assertEqual(files, [f"{task.task_id}.md"])
        self.assertEqual(routes, [(umo, "channel", "src")] * (1 + len(delivered)))
        self.assertTrue(all(0 < len(chunk) <= 1500 for chunk in delivered))
        self.assertEqual("".join(delivered), f"{task.task_id}\n\n{body}")
        saved = await self.archive.get_task(task.task_id)
        self.assertEqual(saved.notification_status, "sent")
        self.assertEqual(saved.notification_text, "")
        self.assertEqual(saved.notification_text_offset, 0)
        self.assert_no_exports()
        self.client.create_run.assert_not_awaited()

    async def test_text_retries_resume_without_resending_file_or_delivered_chunks(self):
        for fail_at in (0, 1):
            with self.subTest(fail_at=fail_at):
                task = await self.completed_task("结果正文" * 1000)
                delivered = []
                file_calls = []
                failed = False

                async def fail_one_chunk(_origin, chain):
                    nonlocal failed
                    component = chain.chain[0]
                    if isinstance(component, FakeFile):
                        file_calls.append(component.name)
                        raise NotImplementedError("files are unsupported")
                    if len(delivered) == fail_at and not failed:
                        failed = True
                        raise RuntimeError("text send rejected")
                    delivered.append(component.text)
                    return True

                self.context.send_message.side_effect = fail_one_chunk
                await self.service._notify_task(task.task_id)

                saved = await self.archive.get_task(task.task_id)
                self.assertEqual(saved.notification_status, "sent")
                self.assertEqual(saved.notification_attempts, 2)
                self.assertEqual(len(file_calls), 1)
                expected = f"{task.task_id}\n\n{task.result_text}"
                self.assertEqual("".join(delivered), expected)
                self.assert_no_exports()

    async def test_restart_resumes_snapshot_after_partial_delivery(self):
        task = await self.completed_task("原始正文" * 1000)
        delivered = []

        async def interrupt_second_chunk(_origin, chain):
            component = chain.chain[0]
            if isinstance(component, FakeFile):
                raise NotImplementedError("files are unsupported")
            if delivered:
                raise asyncio.CancelledError
            delivered.append(component.text)
            return True

        self.context.send_message.side_effect = interrupt_second_chunk
        with self.assertRaises(asyncio.CancelledError):
            await self.service._notify_task(task.task_id)
        saved = await self.archive.get_task(task.task_id)
        self.assertEqual(saved.notification_status, "sending")
        self.assertEqual(saved.notification_text_offset, len(delivered[0]))
        await self.service.shutdown()
        await self.archive.update_task(task.task_id, result={"text": "later result"})

        async def accept_remaining(_origin, chain):
            self.assertIsInstance(chain.chain[0], FakePlain)
            delivered.append(chain.chain[0].text)
            return True

        self.context.send_message.side_effect = accept_remaining
        restored_archive = self.module.TaskArchive(self.archive.db_path, 10)
        restored_service = self.make_service(restored_archive)
        await restored_service.start()
        await asyncio.gather(*restored_service._notifications.values())

        restored = await restored_archive.get_task(task.task_id)
        self.assertEqual(restored.notification_status, "sent")
        self.assertEqual(restored.notification_attempts, 2)
        self.assertEqual("".join(delivered), f"{task.task_id}\n\n{task.result_text}")
        self.assert_no_exports()

    async def test_file_timeout_retries_file_without_text_fallback(self):
        task = await self.completed_task("长正文" * 1000)
        paths = []

        async def timeout_once(_origin, chain):
            component = chain.chain[0]
            self.assertIsInstance(component, FakeFile)
            path = Path(component.file)
            self.assertTrue(path.exists())
            paths.append(path)
            if len(paths) == 1:
                raise TimeoutError("delivery outcome unknown")
            return True

        self.context.send_message.side_effect = timeout_once
        await self.service._notify_task(task.task_id)
        saved = await self.archive.get_task(task.task_id)
        self.assertEqual(saved.notification_status, "sent")
        self.assertEqual(saved.notification_attempts, 2)
        self.assertEqual(saved.notification_text, "")
        self.assertEqual(len(paths), 2)
        self.assert_no_exports()

    async def test_file_is_removed_when_upload_is_cancelled(self):
        task = await self.completed_task("长正文" * 1000)
        paths = []

        async def cancel_upload(_origin, chain):
            paths.append(Path(chain.chain[0].file))
            self.assertTrue(paths[0].exists())
            raise asyncio.CancelledError

        self.context.send_message.side_effect = cancel_upload
        with self.assertRaises(asyncio.CancelledError):
            await self.service._notify_task(task.task_id)
        self.assertEqual(len(paths), 1)
        self.assert_no_exports()

    async def test_cleanup_failure_does_not_repeat_successful_delivery(self):
        task = await self.completed_task("长正文" * 1000)
        with patch.object(Path, "unlink", side_effect=PermissionError("file is busy")):
            await self.service._notify_task(task.task_id)
        self.assertEqual(self.context.send_message.await_count, 1)
        saved = await self.archive.get_task(task.task_id)
        self.assertEqual(saved.notification_status, "sent")

    async def test_missing_platform_is_not_marked_as_sent(self):
        task = await self.completed_task("short body")
        self.context.send_message.return_value = False
        await self.service._notify_task(task.task_id)
        saved = await self.archive.get_task(task.task_id)
        self.assertEqual(saved.notification_status, "failed")

    async def test_ordinary_stats_does_not_send_long_result_file(self):
        from astrbot_plugin_exa_web_search.tools.exa_tasks import CapacityStatus

        task = await self.completed_task("长正文" * 1000)
        self.plugin._task_service = SimpleNamespace(
            get_task=AsyncMock(
                return_value=SimpleNamespace(task=task, remote_error="")
            ),
            get_export_task=AsyncMock(),
            capacity_status=AsyncMock(return_value=CapacityStatus(0, 1000)),
            last_cleanup=AsyncMock(return_value=None),
        )
        event = FakeEvent(f"exa stats {task.task_id}")
        event.send = AsyncMock()
        command = self.module.ExaWebSearchPlugin.exa_admin_group.commands["stats"]
        results = [item async for item in command(self.plugin, event, task.task_id)]
        self.assertEqual(len(results), 1)
        self.assertIn("仅显示前 1500", results[0].text)
        event.send.assert_not_awaited()
        self.context.send_message.assert_not_awaited()
        self.plugin._task_service.get_export_task.assert_not_awaited()
        self.assert_no_exports()


class ExaRequestSafetyTests(PluginTestMixin, unittest.IsolatedAsyncioTestCase):
    async def test_invalid_base_url_fails_before_tool_registration(self):
        for base_url in ("", "  ", "not-a-url", "https://api.exa.ai/search"):
            with self.subTest(base_url=base_url):
                context = FakeContext()
                with self.assertRaises(ValueError):
                    self.module.ExaWebSearchPlugin(
                        context, {"exa_base_url": base_url, "exa_api_keys": ["key"]}
                    )
                self.assertEqual(context.tools, [])

    async def test_missing_base_url_uses_explicit_default(self):
        plugin = self.module.ExaWebSearchPlugin(FakeContext(), {})
        self.assertEqual(plugin._base_url, "https://api.exa.ai")

    async def test_retry_after_header_is_passed_through_and_bounded(self):
        class RateLimitedResponse:
            status = 429

            def __init__(self, header):
                self.headers = {"Retry-After": header}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def text(self):
                return '{"error": "rate limited"}'

        class FakeSession:
            def __init__(self, header):
                self.response = RateLimitedResponse(header)

            def post(self, *_args, **_kwargs):
                return self.response

        plugin = self.module.ExaWebSearchPlugin(
            FakeContext(), {"exa_api_keys": ["key"]}
        )
        for header, expected in (
            ("17", 17),
            ("9999", 300),
            ("9" * 5000, 300),
            ("00017", 17),
            ("invalid", None),
        ):
            with self.subTest(header=header):
                plugin._get_session = lambda h=header: FakeSession(h)
                with self.assertRaises(self.module.ExaAPIError) as caught:
                    await plugin._exa_request("/search", {"query": "test"})
                self.assertEqual(caught.exception.retry_after, expected)

    async def test_retry_after_http_date_and_fallback(self):
        future = datetime.now(timezone.utc) + timedelta(seconds=60)
        http_date = format_datetime(future, usegmt=True)
        self.assertLessEqual(self.module._parse_retry_after(http_date), 60)
        self.assertGreater(self.module._parse_retry_after(http_date), 0)
        self.assertEqual(self.module._parse_retry_after("0"), 0)
        self.assertIsNone(self.module._parse_retry_after("nope"))

        plugin = self.module.ExaWebSearchPlugin(
            FakeContext(), {"exa_api_keys": ["key"], "max_retries": 1, "retry_delay": 2}
        )
        for status, retry_after, expected in (
            (429, 17, 17),
            (429, None, 2),
            (500, 17, 2),
        ):
            with self.subTest(retry_after=retry_after):
                plugin._exa_search = AsyncMock(
                    side_effect=[
                        self.module.ExaAPIError(
                            "rate limited", status=status, retry_after=retry_after
                        ),
                        [],
                    ]
                )
                with patch.object(
                    self.module.asyncio, "sleep", new_callable=AsyncMock
                ) as sleeper:
                    result = await plugin._search_with_retry("test")
                self.assertTrue(result["ok"])
                sleeper.assert_awaited_once_with(expected)

    def test_registered_llm_tools_and_agent_parameters(self):
        context = FakeContext()
        self.module.ExaWebSearchPlugin(context, {})
        self.assertEqual(
            sorted(tool.name for tool in context.tools),
            [
                "exa-agent-search",
                "exa-agent-status",
                "exa-code-context",
                "exa-search",
                "web_fetch_exa",
            ],
        )
        agent_tool = next(
            tool for tool in context.tools if tool.name == "exa-agent-search"
        )
        self.assertIn("effort", agent_tool.parameters["properties"])
        self.assertIn("output_schema", agent_tool.parameters["properties"])
        self.assertIn("continue_from", agent_tool.parameters["properties"])
        self.assertEqual(agent_tool.parameters["required"], ["query"])
        status = next(tool for tool in context.tools if tool.name == "exa-agent-status")
        self.assertEqual(set(status.parameters["properties"]), {"task_id"})
        self.assertEqual(status.parameters["required"], ["task_id"])
        self.assertIs(status.parameters["additionalProperties"], False)


class ExaAgentSearchToolTests(PluginTestMixin, unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from astrbot_plugin_exa_web_search.tools.exa_tools import (
            ExaAgentSearchTool,
            build_search_tool_payload,
        )

        cls.tool_type = ExaAgentSearchTool
        cls.build_payload = staticmethod(build_search_tool_payload)

    @staticmethod
    def _event():
        return SimpleNamespace(
            unified_msg_origin="qq:GroupMessage:session",
            get_platform_name=lambda: "qq",
            get_sender_id=lambda: "42",
        )

    def _tool(self, service):
        plugin = SimpleNamespace(_task_service=service, config={})
        return self.tool_type(plugin=plugin)

    async def test_returns_task_id_immediately_without_polling(self):
        import json as _json

        created = {}
        record = self.module.TaskRecord(
            task_id="r-20260924-0007",
            run_id=None,
            key_slot=0,
            status="queued",
            query="research q",
            created_at="",
            updated_at="",
        )

        class Service:
            async def create_task(self, query, **kwargs):
                created.update(kwargs)
                created["query"] = query
                return SimpleNamespace(task=record, warning="")

        result = await self._tool(Service()).run(
            self._event(),
            "research q",
            effort="high",
            output_schema={"type": "object"},
            continue_from="r-1",
        )

        payload = _json.loads(result)
        self.assertEqual(payload["task_id"], "r-20260924-0007")
        self.assertEqual(payload["status"], "queued")
        self.assertEqual(created["query"], "research q")
        self.assertEqual(created["effort"], "high")
        self.assertEqual(created["output_schema"], {"type": "object"})
        self.assertEqual(created["previous_task_id"], "r-1")
        self.assertIs(created["created_by_llm"], True)
        self.assertEqual(created["notification_session"], "qq:GroupMessage:session")

    async def test_command_and_llm_use_the_same_qq_button_source_message(self):
        context = FakeContext()
        plugin = self.module.ExaWebSearchPlugin(context, {})
        task = SimpleNamespace(task_id="r-example", status="running", query="q")
        create = AsyncMock(return_value=SimpleNamespace(task=task, warning=""))
        plugin._task_service = SimpleNamespace(
            create_task=create,
            capacity_status=AsyncMock(return_value=SimpleNamespace(warning="")),
        )
        tool = next(tool for tool in context.tools if tool.name == "exa-agent-search")
        umo = "custom-id:GroupMessage:sender_ch"
        for platform in ("qq_official", "qq_official_webhook"):
            for source in ("channel-message", None):
                with self.subTest(platform=platform, source=source):
                    event = FakeNotificationEvent(
                        umo,
                        platform,
                        raw=SimpleNamespace(scene="guild", channel_id="ch"),
                        message_id="interaction-id",
                        button=SimpleNamespace(source_message_id=source),
                    )
                    event.get_message_str = lambda: "/exa -r q"
                    event.plain_result = str
                    create.reset_mock()
                    command_result = await anext(
                        plugin.exa_research_command(event, "q")
                    )
                    tool_result = await tool.run(event, "q")
                    if source is None:
                        self.assertIn("message_id", command_result)
                        self.assertTrue(
                            tool_result.startswith("Error: invalid_request:")
                        )
                        create.assert_not_awaited()
                    else:
                        self.assertIn(task.task_id, command_result)
                        self.assertIn(task.task_id, tool_result)
                        self.assertEqual(create.await_count, 2)
                        for creation in create.await_args_list:
                            fields = creation.kwargs
                            self.assertEqual(fields["notification_session"], umo)
                            self.assertEqual(fields["notification_scene"], "channel")
                            self.assertEqual(fields["notification_message_id"], source)

    async def test_missing_service_maps_to_agent_unavailable(self):
        result = await self._tool(None).run(self._event(), "q")
        self.assertTrue(result.startswith("Error: agent_unavailable:"))

    async def test_missing_continue_target_maps_to_task_not_found(self):
        from astrbot_plugin_exa_web_search.tools.exa_tasks import TaskNotFoundError

        class Service:
            async def create_task(self, query, **kwargs):
                raise TaskNotFoundError("任务不存在: r-9")

        result = await self._tool(Service()).run(
            self._event(), "q", continue_from="r-9"
        )
        self.assertTrue(result.startswith("Error: task_not_found:"))

    async def test_invalid_schema_maps_to_invalid_request(self):
        class Service:
            async def create_task(self, query, **kwargs):
                raise ValueError("output_schema 必须是非空 JSON 对象")

        result = await self._tool(Service()).run(self._event(), "q", output_schema=[])
        self.assertTrue(result.startswith("Error: invalid_request:"))

    async def test_concurrency_limit_maps_to_dedicated_code(self):
        from astrbot_plugin_exa_web_search.tools.exa_tasks import ConcurrencyLimitError

        class Service:
            async def create_task(self, query, **kwargs):
                raise ConcurrencyLimitError("Agent 并发任务已达到上限（2）。")

        result = await self._tool(Service()).run(self._event(), "q")
        self.assertTrue(result.startswith("Error: concurrency_limit:"))

    def test_build_search_tool_payload_keeps_notices_and_output(self):
        payload = self.build_payload(
            {
                "results": [{"url": "u"}],
                "notices": [{"code": "X"}],
                "output": {"content": "answer"},
            }
        )
        self.assertEqual(
            payload,
            {
                "results": [{"url": "u"}],
                "notices": [{"code": "X"}],
                "output": {"content": "answer"},
            },
        )
        self.assertEqual(self.build_payload({"results": []}), {"results": []})
        self.assertEqual(
            self.build_payload({"results": [1], "notices": [], "output": {}}),
            {"results": [1]},
        )


if __name__ == "__main__":
    unittest.main()
