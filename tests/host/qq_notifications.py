"""通过 QQ 官方适配器收取事件，并在清空路由缓存后核对通知的出站请求。"""

import asyncio
import secrets
import sqlite3
from contextlib import closing
from unittest.mock import patch
from urllib.parse import urlsplit


async def check_delayed_qq(host, service, database):
    from astrbot.core.platform.astr_message_event import event_context
    from botpy.http import BotHttp
    from botpy.message import DirectMessage, GroupMessage, Message

    outgoing = asyncio.Queue()

    async def local_qq(http, route, **kwargs):
        path = urlsplit(route.url).path
        if route.method == "GET" and path.endswith("/info"):
            return {"group_name": "test group"}
        assert route.method == "POST" and path.endswith("/messages"), (
            route.method,
            path,
        )
        outgoing.put_nowait((path, kwargs["json"]))
        return {"id": "delivered"}

    cases = (
        (
            GroupMessage,
            "on_group_message_create",
            "group",
            {"group_openid": "group", "author": {"member_openid": "member"}},
            "/v2/groups/group/messages",
        ),
        (
            Message,
            "on_at_message_create",
            "channel",
            {
                "channel_id": "channel",
                "author": {"id": "member"},
                "mentions": [{"id": "bot"}],
            },
            "/channels/channel/messages",
        ),
        (
            DirectMessage,
            "on_direct_message_create",
            "friend",
            {"channel_id": "dm-channel", "author": {"id": "member"}},
            "/v2/users/member/messages",
        ),
    )
    with patch.object(BotHttp, "request", local_qq):
        for index, platform_type in enumerate(("qq_official", "qq_official_webhook")):
            platform_id = f"qq-fixture-{index}"
            config = {
                "id": platform_id,
                "type": platform_type,
                "enable": True,
                "appid": "314159",
                "secret": secrets.token_hex(16),
                "enable_group_c2c": True,
                "enable_guild_direct_message": True,
                "unified_webhook_mode": True,
            }
            with patch.object(host.platform_manager, "_start_platform_task"):
                await host.platform_manager.load_platform(config)
            adapter = host.star_context.get_platform_inst(platform_id)
            client = adapter.get_client()
            for message_type, callback, scene, fields, expected_path in cases:
                message_id = f"source-{index}-{scene}"
                data = {"id": message_id, "content": "research", **fields}
                await getattr(client, callback)(
                    message_type(client.api, "dispatch-id", data)
                )
                event = await asyncio.wait_for(host.event_queue.get(), timeout=5)
                host.event_bus._apply_session_isolation(
                    event, {"platform_settings": {"unique_session": True}}
                )
                origin = event.unified_msg_origin
                with event_context(event):
                    result = await service.agent_create(
                        "tests/qq", "research", notification={"umo": origin}
                    )
                task_id = result["task"]["task_id"]
                with closing(sqlite3.connect(database)) as db:
                    saved = db.execute(
                        "SELECT notification_session, notification_scene, notification_message_id FROM tasks WHERE task_id=?",
                        (task_id,),
                    ).fetchone()
                assert saved == (origin, scene, message_id), (platform_type, saved)
                adapter._session_scene.clear()
                adapter._session_last_message_id.clear()
                await service.agent_cancel("tests/qq", task_id)
                path, payload = await asyncio.wait_for(outgoing.get(), timeout=5)
                assert path == expected_path, (platform_type, path)
                text = payload.get("content") or (payload.get("markdown") or {}).get(
                    "content", ""
                )
                assert text.startswith(task_id + "\n"), (platform_type, text)
                if scene == "channel":
                    assert payload["msg_id"] == message_id
    print(
        "PASS: QQ Gateway and Webhook send delayed group, channel and private notifications after cache loss",
        flush=True,
    )
