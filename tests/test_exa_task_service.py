import asyncio
import sys
import tempfile
import types
import unittest
from collections import deque
from pathlib import Path
from unittest.mock import AsyncMock

from tools.exa_agent import ExaAgentAPIError, RemoteAgentRun
from tools.exa_task_service import (
    AgentTaskService,
    KeySlotMismatchError,
    key_fingerprint,
)
from tools.exa_tasks import TaskArchive, TaskNotFoundError


def setUpModule():
    try:
        import astrbot.api  # noqa: F401
    except ModuleNotFoundError:
        astrbot = types.ModuleType("astrbot")
        astrbot.__path__ = []
        api = types.ModuleType("astrbot.api")

        class FakeLogger:
            def __getattr__(self, _name):
                return lambda *_args, **_kwargs: None

        api.logger = FakeLogger()
        astrbot.api = api
        sys.modules["astrbot"] = astrbot
        sys.modules["astrbot.api"] = api


def remote(status="running", run_id="agent_run_1", text="", sources=None, cost=None):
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
    def __init__(self):
        self.create_responses = deque()
        self.get_responses = deque()
        self.list_responses = deque()
        self.event_responses = deque()
        self.cancel_response = None
        self.create_calls = []
        self.get_calls = []
        self.list_calls = []
        self.last_task_id = ""
        self.cancel_calls = []
        self.stop_response = None
        self.stop_calls = []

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
        if self.get_responses:
            result = self.get_responses.popleft()
        else:
            result = remote("completed", run_id, text="done")
        if isinstance(result, Exception):
            raise result
        return result

    async def list_runs(self, api_key, **_kwargs):
        self.list_calls.append(api_key)
        if self.list_responses:
            result = self.list_responses.popleft()
        else:
            result = {"data": [], "hasMore": False, "nextCursor": None}
        if callable(result):
            result = result(self)
        if isinstance(result, Exception):
            raise result
        return result

    async def list_all_events(self, _run_id, _api_key, **_kwargs):
        if self.event_responses:
            result = self.event_responses.popleft()
            if isinstance(result, Exception):
                raise result
            return result
        return []

    async def cancel_run(self, run_id, api_key):
        self.cancel_calls.append((run_id, api_key))
        if isinstance(self.cancel_response, Exception):
            raise self.cancel_response
        return self.cancel_response

    async def stop_run(self, run_id, api_key):
        self.stop_calls.append((run_id, api_key))
        if isinstance(self.stop_response, Exception):
            raise self.stop_response
        return self.stop_response


class ExaTaskServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        data_dir = Path(self.temp_dir.name)
        self.archive = TaskArchive(data_dir / "tasks.sqlite3", max_size_mb=10)
        self.client = FakeAgentClient()
        self.notification_calls = []
        self.service = AgentTaskService(
            archive=self.archive,
            client=self.client,
            api_keys=["key-zero", "key-one"],
            data_dir=data_dir,
            max_concurrency=2,
            poll_interval_seconds=0.001,
            status_retry_limit=2,
            notification_sender=self.capture_notification,
            notification_retry_delays=(0, 0),
        )
        await self.service.start()

    async def capture_notification(self, task, body):
        self.notification_calls.append((task.task_id, task.notification_session, body))

    async def wait_for_notification(self, task_id, status):
        for _ in range(200):
            task = await self.archive.get_task(task_id)
            if task.notification_status == status:
                return task
            await asyncio.sleep(0.001)
        self.fail(f"notification did not reach {status}")

    async def asyncTearDown(self):
        await self.service.shutdown()
        # 已取消的协程可能仍有 SQLite 操作在这个测试的线程池里收尾。
        await asyncio.get_running_loop().shutdown_default_executor()
        self.temp_dir.cleanup()

    async def wait_for_status(self, task_id, status):
        for _ in range(200):
            task = await self.archive.get_task(task_id)
            if task.status == status:
                return task
            await asyncio.sleep(0.001)
        self.fail(f"task did not reach {status}")

    async def test_terminal_delivery_enforces_capacity_without_another_command(self):
        self.archive.max_bytes = 128 * 1024
        for fail in (False, True):
            with self.subTest(fail=fail):
                pending = await self.archive.reserve_task(
                    "protected",
                    0,
                    2,
                    notification_session="platform:GroupMessage:group",
                )
                await self.archive.update_task(pending.task_id, status="completed")
                started = asyncio.Event()
                release = asyncio.Event()
                calls = []

                async def send(task, body):
                    calls.append(task.task_id)
                    started.set()
                    await release.wait()
                    if fail:
                        raise RuntimeError("send rejected")

                self.service.notification_sender = send
                self.client.create_responses.append(
                    remote("completed", text="x" * 512_000)
                )
                previous_creates = len(self.client.create_calls)
                outcome = await self.service.create_task(
                    "large result", notification_session="platform:GroupMessage:group"
                )
                try:
                    await asyncio.wait_for(started.wait(), timeout=2)
                    notification = self.service._notifications[outcome.task.task_id]
                    before = await self.archive.capacity_status()
                    self.assertGreater(before.percent, 100)
                finally:
                    release.set()
                await asyncio.wait_for(notification, timeout=3)

                after = await self.archive.capacity_status()
                self.assertLess(after.percent, 100)
                self.assertEqual(len(calls), 3 if fail else 1)
                self.assertEqual(len(self.client.create_calls), previous_creates + 1)
                with self.assertRaises(TaskNotFoundError):
                    await self.archive.get_task(outcome.task.task_id)
                protected = await self.archive.get_task(pending.task_id)
                self.assertEqual(protected.notification_status, "pending")

    async def test_capacity_error_keeps_success_without_resending(self):
        task = await self.archive.reserve_task(
            "capacity failure",
            0,
            1,
            notification_session="platform:GroupMessage:group",
        )
        await self.archive.update_task(
            task.task_id, status="completed", result={"text": "done"}
        )
        self.service.ensure_capacity = AsyncMock(
            side_effect=RuntimeError("cleanup error")
        )

        with self.assertRaisesRegex(RuntimeError, "cleanup error"):
            await self.service._notify_task(task.task_id)
        saved = await self.archive.get_task(task.task_id)
        self.assertEqual(saved.notification_status, "sent")
        self.assertEqual(saved.notification_attempts, 1)
        await self.service._notify_task(task.task_id)
        self.assertEqual(len(self.notification_calls), 1)

    async def test_completed_task_sends_one_result_notification(self):
        self.client.create_responses.append(remote("completed", text="full result"))
        outcome = await self.service.create_task(
            "research",
            notification_session="qq_official:GroupMessage:group-1",
            notification_scene="group",
        )

        sent = await self.wait_for_notification(outcome.task.task_id, "sent")
        self.assertEqual(sent.notification_attempts, 1)
        expected = (
            outcome.task.task_id,
            "qq_official:GroupMessage:group-1",
            "full result",
        )
        self.assertEqual(self.notification_calls, [expected])
        await self.service.get_task(outcome.task.task_id)
        self.assertEqual(len(self.notification_calls), 1)

    async def test_pending_completion_notification_recovers_after_restart(self):
        task = await self.archive.reserve_task(
            "restart delivery",
            0,
            2,
            notification_session="qq_official:GroupMessage:group-2",
            notification_scene="group",
        )
        await self.archive.update_task(
            task.task_id, status="completed", result={"text": "recovered result"}
        )
        await self.service.shutdown()

        self.service = AgentTaskService(
            archive=self.archive,
            client=self.client,
            api_keys=["key-zero", "key-one"],
            data_dir=self.temp_dir.name,
            notification_sender=self.capture_notification,
            notification_retry_delays=(0, 0),
        )
        await self.service.start()

        restored = await self.wait_for_notification(task.task_id, "sent")
        self.assertEqual(restored.notification_attempts, 1)
        expected = (
            task.task_id,
            "qq_official:GroupMessage:group-2",
            "recovered result",
        )
        self.assertEqual(self.notification_calls, [expected])

    async def test_failed_notification_retries_without_recreating_agent_run(self):
        attempts = []

        async def fail_once(task, body):
            attempts.append((task.task_id, body))
            if len(attempts) == 1:
                raise RuntimeError("temporary send failure")

        self.service.notification_sender = fail_once
        self.client.create_responses.append(remote("completed", text="done"))
        outcome = await self.service.create_task(
            "research",
            notification_session="qq_official:FriendMessage:user-1",
        )

        sent = await self.wait_for_notification(outcome.task.task_id, "sent")
        self.assertEqual(sent.notification_attempts, 2)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len(self.client.create_calls), 1)

    async def test_create_and_poll_reuse_the_same_key_slot(self):
        self.client.create_responses.append(remote("running"))
        self.client.get_responses.append(
            remote("completed", text="done", cost={"total": 2})
        )

        outcome = await self.service.create_task("compare frameworks")

        self.assertEqual(outcome.task.key_slot, 0)
        await self.wait_for_status(outcome.task.task_id, "completed")
        self.assertEqual(self.client.create_calls[0][1], "key-zero")
        self.assertTrue(self.client.get_calls)
        self.assertTrue(all(key == "key-zero" for _, key in self.client.get_calls))
        db_bytes = (Path(self.temp_dir.name) / "tasks.sqlite3").read_bytes()
        self.assertNotIn(b"key-zero", db_bytes)
        self.assertNotIn(b"key-one", db_bytes)

    async def test_terminal_sources_recover_after_transient_event_failure(self):
        self.service.source_recovery_delay_seconds = 0.001
        task = await self.archive.reserve_task("sources", 0, 2)
        self.client.event_responses.extend(
            [
                ExaAgentAPIError("events unavailable"),
                [
                    {
                        "event": "agent_run.source.added",
                        "data": {
                            "url": "https://example.com/recovered",
                            "title": "Recovered",
                        },
                    }
                ],
            ]
        )
        terminal = await self.service._apply_remote_run(
            task.task_id, remote("completed", text="done"), "key-zero"
        )
        self.assertEqual(terminal.status, "completed")
        self.assertEqual(terminal.sources, [])
        for _ in range(200):
            restored = await self.archive.get_task(task.task_id)
            if restored.sources:
                break
            await asyncio.sleep(0.001)
        self.assertEqual(restored.sources[0]["url"], "https://example.com/recovered")

    async def test_uncertain_create_reconciles_metadata_without_recreating(self):
        self.client.create_responses.append(
            ExaAgentAPIError("timeout", outcome_uncertain=True)
        )
        self.client.list_responses.append(
            lambda client: {
                "data": [
                    {
                        "id": "agent_run_recovered",
                        "status": "completed",
                        "completedAt": "2026-09-24T01:02:00Z",
                        "request": {"metadata": {"task_id": client.last_task_id}},
                        "output": {"text": "recovered"},
                    }
                ],
                "hasMore": False,
                "nextCursor": None,
            }
        )

        outcome = await self.service.create_task("research")

        self.assertIn("不会自动重建", outcome.warning)
        task = await self.wait_for_status(outcome.task.task_id, "completed")
        self.assertEqual(task.run_id, "agent_run_recovered")
        self.assertEqual(len(self.client.create_calls), 1)

    async def test_reconciled_running_run_gets_a_real_monitor(self):
        self.client.create_responses.append(
            ExaAgentAPIError("timeout", outcome_uncertain=True)
        )
        self.client.list_responses.append(
            lambda client: {
                "data": [
                    {
                        "id": "agent_run_running",
                        "status": "running",
                        "request": {"metadata": {"task_id": client.last_task_id}},
                        "output": {},
                    }
                ],
                "hasMore": False,
                "nextCursor": None,
            }
        )
        self.client.get_responses.append(
            remote("completed", "agent_run_running", text="polled")
        )
        outcome = await self.service.create_task("research")
        task = await self.wait_for_status(outcome.task.task_id, "completed")
        self.assertEqual(task.result_text, "polled")
        self.assertTrue(self.client.get_calls)

    async def test_reconciliation_retries_before_marking_missing_run(self):
        self.service.reconcile_retry_delay_seconds = 0.001
        self.client.create_responses.append(
            ExaAgentAPIError("timeout", outcome_uncertain=True)
        )
        self.client.list_responses.extend(
            [
                {"data": [], "hasMore": False, "nextCursor": None},
                lambda client: {
                    "data": [
                        {
                            "id": "agent_run_delayed",
                            "status": "running",
                            "request": {"metadata": {"task_id": client.last_task_id}},
                            "output": {},
                        }
                    ],
                    "hasMore": False,
                    "nextCursor": None,
                },
            ]
        )
        self.client.get_responses.append(
            remote("completed", "agent_run_delayed", text="delayed")
        )
        outcome = await self.service.create_task("research")
        task = await self.wait_for_status(outcome.task.task_id, "completed")
        self.assertEqual(task.result_text, "delayed")
        self.assertGreaterEqual(len(self.client.list_calls), 2)

    async def test_monitor_resets_404_streak_after_other_error(self):
        self.service.poll_interval_seconds = 0.001
        task = await self.archive.reserve_task("404 streak", 0, 2)
        await self.archive.update_task(
            task.task_id, status="running", run_id="agent_run_404_streak"
        )
        self.client.get_responses.extend(
            [
                ExaAgentAPIError("not found", status=404),
                ExaAgentAPIError("server error", status=500),
                ExaAgentAPIError("not found", status=404),
                ExaAgentAPIError("not found", status=404),
                remote("completed", "agent_run_404_streak", text="recovered"),
            ]
        )
        self.service._schedule_monitor(task.task_id)
        restored = await self.wait_for_status(task.task_id, "completed")
        self.assertEqual(restored.result_text, "recovered")

    async def test_restart_recovers_existing_run(self):
        task = await self.archive.reserve_task("resume", 1, 2)
        await self.archive.update_task(
            task.task_id, status="running", run_id="agent_run_existing"
        )
        self.client.get_responses.append(
            remote("completed", "agent_run_existing", text="resumed")
        )

        restarted = AgentTaskService(
            archive=self.archive,
            client=self.client,
            api_keys=["key-zero", "key-one"],
            data_dir=self.temp_dir.name,
            poll_interval_seconds=0.001,
        )
        await restarted.start()
        try:
            restored = await self.wait_for_status(task.task_id, "completed")
            self.assertEqual(restored.result_text, "resumed")
            self.assertEqual(
                self.client.get_calls[0], ("agent_run_existing", "key-one")
            )
        finally:
            await restarted.shutdown()

    async def test_cancel_uses_bound_key_and_keeps_cost(self):
        task = await self.archive.reserve_task("cancel", 1, 2)
        await self.archive.update_task(
            task.task_id, status="running", run_id="agent_run_cancel"
        )
        self.client.cancel_response = remote(
            "cancelled", "agent_run_cancel", cost={"total": 0.75}
        )

        cancelled = await self.service.cancel_task(task.task_id)

        self.assertEqual(cancelled.status, "cancelled")
        self.assertEqual(cancelled.cost["total"], 0.75)
        self.assertEqual(self.client.cancel_calls, [("agent_run_cancel", "key-one")])

    async def test_cancel_404_keeps_task_active_for_monitor(self):
        task = await self.archive.reserve_task("cancel 404", 0, 2)
        await self.archive.update_task(
            task.task_id, status="running", run_id="agent_run_cancel_404"
        )
        self.client.cancel_response = ExaAgentAPIError("not found", status=404)
        result = await self.service.cancel_task(task.task_id)
        await self.service.shutdown()
        restored = await self.archive.get_task(task.task_id)
        self.assertEqual(result.status, "running")
        self.assertEqual(restored.status, "running")
        self.assertIn("取消接口暂时返回 404", restored.error)

    async def test_stats_refresh_before_run_visible_keeps_task_queued(self):
        task = await self.archive.reserve_task("uncertain", 0, 2)
        result = await self.service.get_task(task.task_id)
        await self.service.shutdown()
        restored = await self.archive.get_task(task.task_id)
        self.assertEqual(result.task.status, "queued")
        self.assertEqual(restored.status, "queued")
        self.assertIn("状态查询", restored.error)

    async def test_stats_refresh_404_keeps_task_running(self):
        task = await self.archive.reserve_task("running", 0, 2)
        await self.archive.update_task(
            task.task_id, status="running", run_id="agent_run_404"
        )
        self.client.get_responses.extend(
            [ExaAgentAPIError("not found", status=404) for _ in range(5)]
        )
        result = await self.service.get_task(task.task_id)
        await self.service.shutdown()
        restored = await self.archive.get_task(task.task_id)
        self.assertEqual(result.task.status, "running")
        self.assertEqual(restored.status, "running")
        self.assertIn("状态暂时不可见", restored.error)

    async def test_cancel_before_run_visible_keeps_task_queued(self):
        task = await self.archive.reserve_task("uncertain", 0, 2)
        result = await self.service.cancel_task(task.task_id)
        self.assertEqual(result.status, "queued")
        self.assertIn("未执行取消", result.error)
        self.assertEqual(self.client.create_calls, [])

    async def test_reordered_keys_fail_closed_without_remote_request(self):
        task = await self.archive.reserve_task(
            "key bound",
            0,
            2,
            key_fingerprint=key_fingerprint("key-zero"),
        )
        await self.archive.update_task(
            task.task_id, status="running", run_id="agent_run_key"
        )
        reordered = AgentTaskService(
            archive=self.archive,
            client=self.client,
            api_keys=["key-one", "key-zero"],
            data_dir=self.temp_dir.name,
            poll_interval_seconds=0.001,
        )
        await reordered.start()
        try:
            with self.assertRaises(KeySlotMismatchError):
                reordered._key_for_task(task)
            self.assertEqual(self.client.get_calls, [])
        finally:
            await reordered.shutdown()

    async def test_missing_remote_run_is_interrupted_and_never_recreated(self):
        task = await self.archive.reserve_task("missing", 0, 2)
        await self.service._reconcile_once(task)

        restored = await self.archive.get_task(task.task_id)
        self.assertEqual(restored.status, "interrupted")
        self.assertEqual(self.client.create_calls, [])

    async def test_stop_task_uses_bound_key_and_applies_remote_state(self):
        task = await self.archive.reserve_task("stop me", 0, 2)
        await self.archive.update_task(
            task.task_id, run_id="agent_run_9", status="running"
        )
        self.client.stop_response = remote(
            "completed", run_id="agent_run_9", text="partial"
        )

        stopped = await self.service.stop_task(task.task_id)

        self.assertEqual(self.client.stop_calls, [("agent_run_9", "key-zero")])
        self.assertEqual(stopped.status, "completed")

    async def test_stop_before_run_visible_keeps_task_active(self):
        task = await self.archive.reserve_task("queued stop", 0, 2)
        self.client.list_responses.append({"data": [], "hasMore": False})

        stopped = await self.service.stop_task(task.task_id)

        self.assertEqual(self.client.stop_calls, [])
        self.assertEqual(stopped.status, "queued")
        self.assertIn("未执行停止", stopped.error)

    async def test_continue_from_completed_task_passes_previous_run(self):
        self.client.create_responses.append(remote("running"))
        first = await self.service.create_task("first question")
        await self.wait_for_status(first.task.task_id, "completed")
        self.client.create_responses.append(remote("running"))

        second = await self.service.create_task(
            "narrow it down",
            previous_task_id=first.task.task_id,
            effort="high",
            output_schema={"type": "object"},
        )

        kwargs = self.client.create_calls[-1][2]
        self.assertEqual(kwargs["previous_run_id"], first.task.run_id)
        self.assertEqual(kwargs["effort"], "high")
        self.assertEqual(kwargs["output_schema"], {"type": "object"})
        self.assertNotEqual(second.task.task_id, first.task.task_id)
        await self.wait_for_status(second.task.task_id, "completed")

    async def test_continue_rejects_non_completed_target(self):
        self.client.create_responses.append(remote("running"))
        self.client.get_responses.append(remote("running"))
        first = await self.service.create_task("still running")

        with self.assertRaises(ValueError):
            await self.service.create_task("again", previous_task_id=first.task.task_id)

    async def test_continue_rejects_foreign_owner_via_sdk(self):
        self.client.create_responses.append(remote("running"))
        self.client.get_responses.append(remote("running"))
        first = await self.service.create_task("owned", owner_plugin_id="other_plugin")

        with self.assertRaises(ValueError):
            await self.service.create_task(
                "again",
                owner_plugin_id="my_plugin",
                previous_task_id=first.task.task_id,
            )

    async def test_command_path_may_continue_any_completed_task(self):
        task = await self.archive.reserve_task(
            "owned", 0, 2, owner_plugin_id="other_plugin"
        )
        await self.archive.update_task(
            task.task_id, status="completed", run_id="agent_run_c"
        )
        self.client.create_responses.append(remote("running"))

        outcome = await self.service.create_task(
            "follow up", previous_task_id=task.task_id
        )

        self.assertEqual(
            self.client.create_calls[-1][2]["previous_run_id"], "agent_run_c"
        )
        self.assertEqual(outcome.task.owner_plugin_id, "")

    async def test_stop_rejection_adds_ultra_guidance(self):
        task = await self.archive.reserve_task("auto stop", 0, 2)
        await self.archive.update_task(
            task.task_id, run_id="agent_run_s", status="running"
        )
        self.client.stop_response = ExaAgentAPIError(
            "Exa Agent API [POST /agent/runs/agent_run_s/stop] HTTP 400", status=400
        )

        with self.assertRaises(ExaAgentAPIError) as caught:
            await self.service.stop_task(task.task_id)

        self.assertIn("ultra", str(caught.exception))
        self.assertIn("/exa cancel", str(caught.exception))

    async def test_create_rejects_invalid_output_schema(self):
        with self.assertRaises(ValueError):
            await self.service.create_task("bad schema", output_schema=[])


if __name__ == "__main__":
    unittest.main()
