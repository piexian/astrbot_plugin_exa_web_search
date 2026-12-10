"""从消息事件绑定完成通知，并为 QQ 官方适配器恢复延迟发送路由。"""

from collections.abc import Awaitable, Callable

from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.platform import MessageSession, MessageType
from astrbot.api.star import Context

from .exa_tasks import TaskRecord

_QQ_OFFICIAL = {"qq_official", "qq_official_webhook"}


class NotificationRouteError(ValueError):
    """通知目标无法安全投递，切换消息格式也无效。"""


def _parse_session(umo: str) -> MessageSession:
    try:
        session = MessageSession.from_str(umo)
    except ValueError as exc:
        raise NotificationRouteError(
            "notification.umo 必填，格式为“平台 ID:消息类型:会话 ID”"
        ) from exc
    parts = (session.platform_id, session.session_id)
    if not umo.isprintable() or any(not part or part != part.strip() for part in parts):
        raise NotificationRouteError(
            "通知的平台和会话 ID 必须为没有首尾空白的非空可打印字符串"
        )
    return session


def _qq_cache_key(session: MessageSession, scene: str, message_id: str) -> str:
    if session.message_type == MessageType.FRIEND_MESSAGE and scene == "friend":
        return session.session_id
    if session.message_type != MessageType.GROUP_MESSAGE or scene not in (
        "group",
        "channel",
    ):
        raise NotificationRouteError("QQ 通知缺少与消息类型匹配的群或频道路由")
    if scene == "channel" and not message_id:
        raise NotificationRouteError("QQ 频道通知缺少来源消息的 message_id")
    key = session.session_id.rsplit("_", 1)[-1]
    if not key or key != key.strip():
        raise NotificationRouteError("QQ 通知缺少有效的群或频道 ID")
    return key


def event_notification_route(event: AstrMessageEvent) -> tuple[str, str, str]:
    """提取可持久化的原始 UMO、QQ 场景和来源消息 ID。"""
    umo = event.unified_msg_origin
    session = _parse_session(umo)
    if event.get_platform_name() not in _QQ_OFFICIAL:
        return umo, "", ""

    button = event.get_button_interaction()
    if button is None:
        message_id = getattr(event.message_obj, "message_id", "") or ""
    else:
        message_id = button.source_message_id or ""
    if (
        not isinstance(message_id, str)
        or not message_id.isprintable()
        or message_id != message_id.strip()
    ):
        raise NotificationRouteError("QQ 通知的来源 message_id 无效")

    if event.is_private_chat():
        scene, target = "friend", session.session_id
    else:
        raw = getattr(event.message_obj, "raw_message", None)
        group_id = getattr(raw, "group_openid", None)
        channel_id = getattr(raw, "channel_id", None)
        if button is not None:
            button_scene = getattr(raw, "scene", None)
            group_id = group_id if button_scene == "group" else None
            channel_id = channel_id if button_scene == "guild" else None
        if bool(group_id) == bool(channel_id):
            raise NotificationRouteError("无法从当前 QQ 事件确定群或频道路由")
        scene, target = ("group", group_id) if group_id else ("channel", channel_id)

    if _qq_cache_key(session, scene, message_id) != target:
        raise NotificationRouteError("QQ 事件的目标与通知会话 ID 不匹配")
    return umo, scene, message_id


def prepare_notification_delivery(
    context: Context, task: TaskRecord
) -> Callable[[MessageChain], Awaitable[None]]:
    """先校验持久化目标，再为每次发送恢复适配器缓存。"""
    umo = task.notification_session
    session = _parse_session(umo)
    platform = context.get_platform_inst(session.platform_id)
    if platform is None:
        raise NotificationRouteError("AstrBot 未找到任务发起会话对应的平台。")

    cache_key = None
    scene = task.notification_scene
    message_id = task.notification_message_id
    if platform.meta().name in _QQ_OFFICIAL:
        # 旧版可能把带 channel_id 的私聊记为频道，私聊发送只依赖会话 ID。
        if session.message_type == MessageType.FRIEND_MESSAGE:
            scene = "friend"
        cache_key = _qq_cache_key(session, scene, message_id)
        if (
            scene == "group"
            and not message_id
            and not getattr(platform, "_allow_group_proactive_send", False)
        ):
            raise NotificationRouteError(
                "QQ 群通知缺少 message_id，适配器不支持群主动发送"
            )

    async def send(chain: MessageChain) -> None:
        if context.get_platform_inst(session.platform_id) is not platform:
            raise NotificationRouteError("任务发起会话的平台实例已变更")
        if cache_key is not None:
            platform.remember_session_scene(cache_key, scene)
            if message_id:
                platform.remember_session_message_id(cache_key, message_id)
        if not await context.send_message(umo, chain):
            raise NotificationRouteError("AstrBot 未找到任务发起会话对应的平台。")

    return send
