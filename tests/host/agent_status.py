"""通过宿主工具执行器、WebChat 通知和 SQLite 归档核对 Agent 状态查询。"""

import asyncio
import json
import re
import sqlite3
from contextlib import closing
from functools import partial
from unittest import TestCase
from unittest.mock import patch

STAGED_QUERY = "report with a delayed create and poll"
FINAL_TEXT = "第一段\n\n" + "完整归档正文" * 320 + "\n末行"


def seed_v4_archive(database, session):
    """写入带通知会话的旧记录和日计数器，后续任务由宿主按正常入口预约。"""
    with closing(sqlite3.connect(database)) as db, db:
        db.executescript(
            """
            PRAGMA user_version=4;
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY, run_id TEXT, key_slot INTEGER NOT NULL,
                key_fingerprint TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
                query TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                completed_at TEXT, result_json TEXT NOT NULL DEFAULT '{}',
                sources_json TEXT NOT NULL DEFAULT '[]', request_id TEXT NOT NULL DEFAULT '',
                cost_json TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '',
                owner_plugin_id TEXT NOT NULL DEFAULT '', notification_session TEXT NOT NULL DEFAULT '',
                notification_scene TEXT NOT NULL DEFAULT '', notification_message_id TEXT NOT NULL DEFAULT '',
                notification_status TEXT NOT NULL DEFAULT 'disabled', notification_attempts INTEGER NOT NULL DEFAULT 0,
                notification_error TEXT NOT NULL DEFAULT '', notification_text TEXT NOT NULL DEFAULT '',
                notification_text_offset INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE task_counters (day TEXT PRIMARY KEY, next_value INTEGER NOT NULL);
            INSERT INTO task_counters VALUES (strftime('%Y%m%d', 'now'), 9999),
                                             (strftime('%Y%m%d', 'now', '+1 day'), 9999);
            """
        )
        day = db.execute("SELECT MIN(day) FROM task_counters").fetchone()[0]
        task_id = f"r-{day}-9999"
        db.execute(
            """
            INSERT INTO tasks (task_id, key_slot, status, query, created_at, updated_at,
                result_json, notification_session, notification_status, notification_attempts)
            VALUES (?, 0, 'completed', 'legacy', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP,
                '{"text":"old report"}', ?, 'sent', 1)
            """,
            (task_id, session),
        )
    return task_id


async def invoke_tool(host, event, name, **arguments):
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.astr_agent_runtime.context import AstrAgentContext
    from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor

    tool = host.provider_manager.llm_tools.get_func(name)
    assert tool is not None, name
    context = AstrAgentContext(context=host.star_context, event=event)
    run = ContextWrapper(context=context)
    results = FunctionToolExecutor.execute(tool, run, **arguments)
    (result,) = [item async for item in results]
    (content,) = result.content
    return content.text


async def check_agent_status(host, peer, webchat_command, origin, sdk_id, legacy_id):
    from astrbot.core.platform.sources.webchat.webchat_queue_mgr import (
        webchat_queue_mgr,
    )

    peer.create_responses["command report"] = {
        "status": "completed",
        "output": "command",
    }
    admin, replies = await webchat_command(
        host, "astrbot", "/exa -r command report", "admin"
    )
    match = re.search(r"已创建任务 (r-[0-9-]+)，状态：completed", "\n".join(replies))
    assert admin.is_admin() and match, replies
    command_id = match[1]
    reader, _ = await webchat_command(host, "caller", "/exa help")
    other, _ = await webchat_command(host, "caller", "/exa help", "other")
    assert reader.unified_msg_origin == origin.unified_msg_origin
    assert reader.unified_msg_origin != other.unified_msg_origin
    create = partial(invoke_tool, host, origin, "exa-agent-search")
    status = partial(invoke_tool, host, reader, "exa-agent-status")
    other_status = partial(invoke_tool, host, other, "exa-agent-status")
    status_tool = host.provider_manager.llm_tools.get_func("exa-agent-status")
    agent = status_tool.plugin._task_service
    await asyncio.gather(*agent._notifications.values())
    request_id = reader.message_obj.message_id
    output = webchat_queue_mgr.get_or_create_back_queue(request_id, "conversation")

    async def check_reads(task_id, state, **fields):
        expected = {"task_id": task_id, "status": state, **fields}
        before = len(peer.requests)
        uri = f"{agent.archive.db_path.as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            version = db.execute("PRAGMA data_version").fetchone()
            assert json.loads(await status(task_id=task_id)) == expected
            results = await asyncio.gather(*(status(task_id=task_id) for _ in range(4)))
            assert [json.loads(item) for item in results] == [expected] * len(results)
            denied = await other_status(task_id=task_id)
            assert denied.startswith("Error: task_not_found:"), denied
            assert db.execute("PRAGMA data_version").fetchone() == version
        assert peer.requests[before:] == []
        assert output.empty()

    async def expect_notification(task_id, body=None):
        frame = await asyncio.wait_for(output.get(), timeout=5)
        if body is None:
            assert frame["type"] == "file", frame
            assert frame["data"].endswith(f"|{task_id}.md"), frame
        else:
            assert (frame["type"], frame["data"]) == ("plain", f"{task_id}\n\n{body}")
        assert (await asyncio.wait_for(output.get(), timeout=5))["type"] == "complete"
        await asyncio.gather(*agent._notifications.values())
        saved = await agent.archive.get_task(task_id)
        assert (saved.notification_status, saved.notification_attempts) == ("sent", 1)

    creating = asyncio.create_task(create(query=STAGED_QUERY))
    try:
        task_id = await asyncio.wait_for(peer.reserved.get(), timeout=5)
        assert int(task_id.rsplit("-", 1)[1]) >= 10000
        await check_reads(task_id, "queued")
        before = len(peer.requests)
        missing = await status(task_id="r-20000101-10000")
        assert missing.startswith("Error: task_not_found:"), missing
        for event, hidden in (
            (other, task_id),
            (admin, task_id),
            (admin, command_id),
            (reader, sdk_id),
            (reader, legacy_id),
            (reader, task_id[:-1]),
        ):
            result = await invoke_tool(host, event, "exa-agent-status", task_id=hidden)
            assert result == missing
        with TestCase().assertRaisesRegex(Exception, "Tool handler parameter mismatch"):
            await invoke_tool(
                host,
                other,
                "exa-agent-status",
                task_id=task_id,
                umo=origin.unified_msg_origin,
            )
        for bad in (
            None,
            42,
            "",
            task_id[:10],
            "r-20260924-123",
            "r-２０２６０９２４-1234",
            "r-20260924-１２３４",
            task_id + "\n",
            "%",
            "*",
        ):
            result = await status(task_id=bad)
            assert result.startswith("Error: invalid_request:"), bad
        assert (await status()).startswith("Error: invalid_request:")
        assert peer.requests[before:] == [] and output.empty()

        peer.accept_create.set()
        created = json.loads(await creating)
        assert (created["task_id"], created["status"]) == (task_id, "running")
        await asyncio.wait_for(peer.poll_started.wait(), timeout=5)
        await check_reads(task_id, "running")
        peer.finish_poll.set()
        await expect_notification(task_id)
        with patch.object(agent.archive, "max_bytes", 1024):
            assert (await agent.archive.capacity_status()).percent >= 100
            await check_reads(task_id, "completed", text=FINAL_TEXT)

        both = {"text": "结论", "structured": {"items": [0, False]}}
        for query, fields, body in (
            ("structured only", {"structured": {}}, "{}"),
            ("both outputs", both, "结论"),
        ):
            peer.create_responses[query] = {
                "status": "completed",
                "output": fields,
                "stopReason": "done",
            }
            reply = await create(query=query, output_schema={"type": "object"})
            completed_id = json.loads(reply)["task_id"]
            await expect_notification(completed_id, body)
            await check_reads(completed_id, "completed", **fields)

        peer.create_responses["failed report"] = {
            "status": "failed",
            "error": "private upstream diagnostic",
        }
        failed_id = json.loads(await create(query="failed report"))["task_id"]
        await expect_notification(failed_id, "private upstream diagnostic")
        await check_reads(failed_id, "failed")
    finally:
        peer.accept_create.set()
        peer.finish_poll.set()
        webchat_queue_mgr.remove_back_queue(request_id)
        await creating
    print("PASS: scoped status reads without HTTP, writes or notifications", flush=True)
    return task_id
