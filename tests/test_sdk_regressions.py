"""Exa 原生服务的契约、准入和排空回归。"""

import ast
import asyncio
import inspect
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests.exa_unit_support import (
    PACKAGE,
    PROJECT_ROOT,
    FakeContext,
    FakeNotificationEvent,
    PluginTestMixin,
    active_message_event,
)


def make_service(public_api, raw_keys):
    plugin = SimpleNamespace(config={"exa_api_keys": raw_keys}, _task_service=None)
    service = public_api.ExaPublicService(plugin)
    service.mark_initialized()
    return plugin, service


class ContractTests(PluginTestMixin, unittest.TestCase):
    def contract_surface(self, path):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        (contract,) = (
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "ExaService"
        )
        methods = {}
        for node in contract.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.assertIsInstance(node, ast.AsyncFunctionDef, node.name)
                doc = ast.get_docstring(node)
                self.assertTrue(doc, node.name)
                methods[node.name] = (ast.dump(node.args), ast.dump(node.returns), doc)
        return ast.get_docstring(contract), methods

    def test_protocol_stub_and_implementation_agree(self):
        protocol = self.contract_surface(PROJECT_ROOT / "service_protocol.py")
        stub = self.contract_surface(
            PROJECT_ROOT / "contract/exa-web-search/__init__.pyi"
        )
        self.assertEqual(stub, protocol)
        doc, methods = protocol
        self.assertTrue(doc)
        self.assertEqual(
            set(methods),
            {
                "get_status",
                "capabilities",
                "wait_ready",
                "search",
                "search_response",
                "fetch",
                "code_context",
                "agent_create",
                "agent_get",
                "agent_list",
                "agent_cancel",
            },
        )
        for name in methods:
            with self.subTest(method=name):
                declaration = getattr(self.module.ExaService, name)
                implementation = vars(self.module.ExaPublicService)[name]
                self.assertTrue(inspect.iscoroutinefunction(implementation))
                self.assertEqual(
                    inspect.signature(implementation), inspect.signature(declaration)
                )


class DocumentationExamplesTests(unittest.TestCase):
    def runtime_nodes(self, node):
        yield node
        children = ast.iter_child_nodes(node)
        if isinstance(node, ast.If) and ast.unparse(node.test) in (
            "TYPE_CHECKING",
            "typing.TYPE_CHECKING",
        ):
            children = node.orelse
        for child in children:
            yield from self.runtime_nodes(child)

    def check_example(self, block, document):
        tree = ast.parse(block, filename=document)
        compile(tree, document, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        nodes = list(self.runtime_nodes(tree))
        awaited = {node.value for node in nodes if isinstance(node, ast.Await)}
        requires = 0
        for node in nodes:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                module = getattr(node, "module", "") or ""
                for alias in node.names:
                    self.assertNotIn(PACKAGE, f"{module}.{alias.name}".split("."))
            if not isinstance(node, ast.Call) or not isinstance(
                node.func, ast.Attribute
            ):
                continue
            self.assertNotIn(node.func.attr, {"get_registered_star", "get_service"})
            if node.func.attr == "require":
                self.assertIn(node, awaited)
                self.assertIn(
                    ast.unparse(node.func.value),
                    ("context.service", "self.context.service"),
                )
                ids = [ast.literal_eval(arg) for arg in node.args[:2]]
                self.assertEqual(ids, [f"piexian/{PACKAGE}", "exa-web-search"])
                requires += 1
        return requires

    def test_examples_compile_and_acquire_exa_without_provider_imports(self):
        for document in ("README.md", "docs/plugin-api.md"):
            with self.subTest(document=document):
                text = (PROJECT_ROOT / document).read_text(encoding="utf-8")
                blocks = re.findall(
                    r"^```python[ \t]*\n(.*?)^```[ \t]*$", text, re.M | re.S
                )
                self.assertTrue(blocks, "缺少 Python 接入示例")
                count = sum(self.check_example(block, document) for block in blocks)
                self.assertGreater(
                    count, 0, "缺少 await context.service.require(...) 示例"
                )


class AdmissionTests(PluginTestMixin, unittest.IsolatedAsyncioTestCase):
    async def test_empty_or_invalid_keys_report_unavailable(self):
        for value in (None, 123, {}, [], [None], [False], [123], [" "]):
            with self.subTest(value=value):
                _, service = make_service(self.public_api, value)
                status = await service.get_status()
                self.assertEqual(status["state"], "unavailable")
                self.assertEqual(status["reason"], "not_configured")

    async def test_invalid_query_never_reaches_paid_creation(self):
        plugin, service = make_service(self.public_api, ["fixture-key"])
        create = AsyncMock(side_effect=AssertionError("paid creation reached"))
        plugin._task_service = SimpleNamespace(create_task=create)
        for value in (123, True, ["q"], {"query": "q"}):
            with self.subTest(value=value):
                with self.assertRaises(self.public_api.PluginServiceError) as caught:
                    await service.agent_create("owner", value)
                self.assertEqual(caught.exception.code, "invalid_request")
        create.assert_not_awaited()

    async def test_invalid_notification_is_rejected_before_reservation(self):
        plugin, service = make_service(self.public_api, ["fixture-key"])
        create = AsyncMock(side_effect=AssertionError("reservation reached"))
        plugin._task_service = SimpleNamespace(create_task=create)
        umo = "qq:GroupMessage:group-1"
        event = FakeNotificationEvent(
            umo, "qq_official", raw=SimpleNamespace(group_openid="group-1")
        )
        for notification in (
            True,
            [],
            {},
            {"scene": "group"},
            {"umo": None},
            {"umo": 42},
            {"umo": "bad-origin"},
            {"umo": ":GroupMessage:g"},
            {"umo": "qq:GroupMessage:"},
            {"umo": "qq:Unknown:g"},
            {"umo": "qq:GroupMessage: "},
            {"umo": umo + "\n"},
            {"umo": umo, "extra": "x"},
            {"umo": umo, "message_id": 1},
            {"umo": umo, "message_id": "id\t2"},
            {"umo": umo, "scene": None},
            {"umo": umo, "scene": "guild"},
            {"umo": umo, "scene": "c2c"},
        ):
            with self.subTest(notification=notification), active_message_event(event):
                with self.assertRaises(self.public_api.PluginServiceError) as caught:
                    await service.agent_create("owner", "q", notification=notification)
                self.assertEqual(caught.exception.code, "invalid_request")
        create.assert_not_awaited()

    async def test_notification_requires_a_live_same_origin_event(self):
        plugin, service = make_service(self.public_api, ["fixture-key"])
        create = AsyncMock(side_effect=AssertionError("reservation reached"))
        plugin._task_service = SimpleNamespace(create_task=create)
        umo = "bot:GroupMessage:sender_room"
        event = FakeNotificationEvent(
            umo, "qq_official", raw=SimpleNamespace(group_openid="room")
        )

        async def rejected(target):
            with self.assertRaises(self.public_api.PluginServiceError) as caught:
                await service.agent_create("owner", "q", notification={"umo": target})
            self.assertEqual(caught.exception.code, "invalid_request")

        await rejected(umo)
        release = asyncio.Event()

        async def inherited_call():
            await release.wait()
            self.assertIs(self.public_api.current_message_event.get(), event)
            self.assertFalse(event._execution_active)
            await rejected(umo)

        with active_message_event(event):
            await rejected("bot:GroupMessage:other_room")
            await rejected("other:GroupMessage:sender_room")
            inherited = asyncio.create_task(inherited_call())
        release.set()
        await inherited
        create.assert_not_awaited()


class MainCleanupTests(PluginTestMixin, unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_terminate_drains_requests_before_closing_resources(self):
        plugin = self.module.ExaWebSearchPlugin(FakeContext(), {})
        await plugin.initialize()
        ((_, service),) = plugin.context.provided
        plugin.config["exa_api_keys"] = ["fixture-key"]
        entered, release = asyncio.Event(), asyncio.Event()
        order = []
        error = RuntimeError("search interrupted upstream")

        async def search(*_args, **_kwargs):
            entered.set()
            await release.wait()
            order.append("search")
            raise error

        plugin._exa_search = search
        plugin._task_service = SimpleNamespace(
            shutdown=AsyncMock(side_effect=lambda: order.append("agent"))
        )
        plugin._session = SimpleNamespace(
            closed=False, close=AsyncMock(side_effect=lambda: order.append("http"))
        )
        async with asyncio.timeout(3):
            request = asyncio.create_task(service.search("q"))
            await entered.wait()
            plugin.config["exa_api_keys"].clear()
            waiter = asyncio.create_task(service.wait_ready())
            await asyncio.sleep(0)
            self.assertFalse(waiter.done())
            closing = asyncio.create_task(plugin.terminate())
            try:
                with self.assertRaises(self.public_api.PluginServiceError) as caught:
                    await asyncio.wait_for(waiter, timeout=1)
                self.assertEqual(caught.exception.code, "service_closed")
                with self.assertRaises(self.public_api.PluginServiceError) as caught:
                    await service.agent_list("owner")
                self.assertEqual(caught.exception.code, "service_closed")
                closing.cancel()
                await asyncio.sleep(0)
                self.assertFalse(closing.done())
                self.assertEqual(order, [])
            finally:
                release.set()
                await asyncio.gather(request, closing, return_exceptions=True)
        self.assertIs(request.exception(), error)
        self.assertTrue(closing.cancelled())
        self.assertEqual(order, ["search", "agent", "http"])

    async def test_agent_shutdown_failure_still_closes_http(self):
        plugin = self.module.ExaWebSearchPlugin(FakeContext(), {})
        error = RuntimeError("shutdown probe")
        plugin._task_service = SimpleNamespace(shutdown=AsyncMock(side_effect=error))
        session = SimpleNamespace(closed=False, close=AsyncMock())
        plugin._session = session
        with self.assertRaises(RuntimeError) as caught:
            await plugin.terminate()
        self.assertIs(caught.exception, error)
        session.close.assert_awaited_once()
        self.assertIsNone(plugin._session)
        self.assertIsNone(plugin._task_service)


class OwnerRaceTests(PluginTestMixin, unittest.IsolatedAsyncioTestCase):
    async def test_deleted_owned_task_never_falls_back_to_another_owners_prefix(self):
        from astrbot_plugin_exa_web_search.tools.exa_tasks import TaskNotFoundError

        for method in ("agent_get", "agent_cancel"):
            with (
                self.subTest(method=method),
                tempfile.TemporaryDirectory() as directory,
            ):
                archive = self.module.TaskArchive(Path(directory) / "tasks.sqlite3")
                client = SimpleNamespace(
                    get_run=AsyncMock(
                        side_effect=AssertionError("cross-owner refresh")
                    ),
                    cancel_run=AsyncMock(
                        side_effect=AssertionError("cross-owner cancel")
                    ),
                )
                runtime = self.module.AgentTaskService(
                    archive=archive,
                    client=client,
                    api_keys=["fixture"],
                    data_dir=directory,
                )
                await runtime.start()
                try:
                    a = await archive.reserve_task("a", 0, 2, owner_plugin_id="a")
                    await archive.update_task(a.task_id, status="completed")
                    b = await archive.reserve_task("b", 0, 2, owner_plugin_id="b")
                    await archive.update_task(
                        b.task_id, status="running", run_id="remote-b"
                    )
                    stem = a.task_id.rsplit("-", 1)[0]
                    full_id = stem + "-1000"
                    # Daily sequence 10000 can start with the complete ID for 1000.
                    with sqlite3.connect(archive.db_path) as connection:
                        connection.execute(
                            "UPDATE tasks SET task_id=? WHERE task_id=?",
                            (full_id, a.task_id),
                        )
                        connection.execute(
                            "UPDATE tasks SET task_id=? WHERE task_id=?",
                            (full_id + "0", b.task_id),
                        )
                    original_get = archive.get_task

                    async def read_then_cleanup(task_id):
                        task = await original_get(task_id)
                        if task.task_id == full_id:
                            await archive.delete_task(full_id)
                        return task

                    archive.get_task = read_then_cleanup
                    plugin, facade = make_service(self.public_api, ["fixture"])
                    plugin._task_service = runtime
                    with self.assertRaises(TaskNotFoundError):
                        await getattr(facade, method)("a", full_id)
                    client.get_run.assert_not_awaited()
                    client.cancel_run.assert_not_awaited()
                finally:
                    await runtime.shutdown()
