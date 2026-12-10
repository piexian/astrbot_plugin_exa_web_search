"""Exa 插件服务的业务实现与请求排空。"""

from __future__ import annotations

import asyncio
import json
import math
import time
from copy import deepcopy
from functools import wraps
from typing import TYPE_CHECKING, Any

from astrbot.core.platform.astr_message_event import current_message_event

from ..service_protocol import ExaService
from .exa_notifications import NotificationRouteError, event_notification_route

if TYPE_CHECKING:
    from ..main import ExaWebSearchPlugin
    from .exa_task_service import AgentTaskService

MAX_OWNER_LENGTH = 128
_MAX_TASK_ID_LENGTH = 128

__all__ = [
    "ExaPublicService",
    "PluginServiceError",
    "task_snapshot",
]


class PluginServiceError(RuntimeError):
    """Exa 业务服务错误，code 供调用方判断原因。"""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _submission(function):
    @wraps(function)
    async def call(self, *args, **kwargs):
        if self._closing.is_set():
            raise PluginServiceError("service_closed", "Exa 服务已经停止接收请求")
        completed = asyncio.Event()
        self._submissions.add(completed)
        try:
            return await function(self, *args, **kwargs)
        finally:
            self._submissions.discard(completed)
            completed.set()

    return call


def _owner_id(value: object) -> str:
    if not isinstance(value, str):
        raise PluginServiceError("invalid_request", "plugin_id 必须是字符串")
    owner = value.strip()
    if not owner or len(owner) > MAX_OWNER_LENGTH or any(ord(c) < 32 for c in owner):
        raise PluginServiceError(
            "invalid_request", "plugin_id 不能为空、过长或含控制字符"
        )
    return owner


def _task_id(value: object) -> str:
    if not isinstance(value, str):
        raise PluginServiceError("invalid_request", "task_id 必须是字符串")
    text = value.strip()
    if not text or len(text) > _MAX_TASK_ID_LENGTH or any(c.isspace() for c in text):
        raise PluginServiceError("invalid_request", "请提供完整的本地任务号 task_id")
    return text


def _output_schema(value: dict[str, Any] | str | None) -> dict[str, Any] | None:
    """在付费请求前将 schema 转为独立的 JSON 对象。"""
    if value is None:
        return None
    try:
        schema = json.loads(value) if isinstance(value, str) else value
        if not isinstance(schema, dict):
            raise TypeError("output_schema 根节点不是对象")
        return json.loads(json.dumps(schema, allow_nan=False))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(
            "output_schema 必须是可序列化的 JSON 对象或其 JSON 文本"
        ) from exc


def task_snapshot(task) -> dict[str, Any]:
    """把 TaskRecord 转成白名单快照，不包含 Key 槽位、指纹、通知会话或路径。"""
    return {
        "task_id": task.task_id,
        "run_id": task.run_id or "",
        "status": task.status,
        "query": task.query,
        "result": deepcopy(task.result),
        "sources": deepcopy(task.sources),
        "cost": deepcopy(task.cost),
        "error": task.error,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "completed_at": task.completed_at,
        "owner_plugin_id": task.owner_plugin_id,
    }


class ExaPublicService(ExaService):
    """执行搜索和归属任务，并跟踪已受理的调用。"""

    def __init__(self, plugin: ExaWebSearchPlugin):
        self._plugin = plugin
        self._initialized = False
        self._closing = asyncio.Event()
        self._closed = False
        self._submissions: set[asyncio.Event] = set()

    def mark_initialized(self) -> None:
        """在注册前标记搜索初始化完成。"""
        self._initialized = True

    async def close(self) -> None:
        """唤醒就绪等待者，等待已受理的请求退出。"""
        self._closing.set()
        try:
            await asyncio.gather(*(event.wait() for event in self._submissions))
        finally:
            self._closed = True

    def _has_api_keys(self) -> bool:
        raw = self._plugin.config.get("exa_api_keys", [])
        keys = [raw] if isinstance(raw, str) else raw
        if not isinstance(keys, (list, tuple)):
            return False
        return any(isinstance(key, str) and key.strip() for key in keys)

    def _status(self) -> dict[str, Any]:
        if self._closed:
            state, reason = "closed", "service_closed"
        elif self._closing.is_set():
            state, reason = "closing", "service_closed"
        elif not self._initialized:
            state, reason = "initializing", None
        elif not self._has_api_keys():
            state, reason = "unavailable", "not_configured"
        else:
            state, reason = "ready", None
        return {
            "state": state,
            "ready": state == "ready",
            "reason": reason,
            "agent_ready": (
                self._plugin._task_service is not None and not self._closing.is_set()
            ),
        }

    async def get_status(self) -> dict[str, Any]:
        return self._status()

    async def capabilities(self) -> dict[str, list[str]]:
        return {
            "features": ["web.search", "web.fetch", "code.search", "research.agent"]
        }

    @_submission
    async def wait_ready(self, timeout: float | None = None) -> dict[str, Any]:
        """等待本地搜索就绪或插件卸载。"""
        if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
            raise ValueError("timeout 必须是非负有限秒数或 None")
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            status = self._status()
            if status["ready"]:
                return status
            if self._closing.is_set():
                raise PluginServiceError("service_closed", "Exa 服务已经停止接收请求")
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise TimeoutError("wait_ready 超时：Exa 搜索仍未就绪")
            delay = 0.1 if remaining is None else min(0.1, remaining)
            try:
                await asyncio.wait_for(self._closing.wait(), timeout=delay)
            except TimeoutError:
                continue

    def _require_ready(self) -> None:
        status = self._status()
        if not status["ready"]:
            raise PluginServiceError(
                status["reason"] or "not_ready",
                f"Exa 搜索服务暂不可用（{status['state']}）",
            )

    def _require_agent(self) -> AgentTaskService:
        service = self._plugin._task_service
        if service is None:
            raise PluginServiceError(
                "feature_disabled", "Exa Agent 任务功能未初始化，请检查插件配置和日志"
            )
        return service

    # ---- 搜索业务 ------------------------------------------------------

    @_submission
    async def search(
        self,
        query: str,
        *,
        num_results: int = 10,
        search_type: str = "auto",
        category: str = "",
        include_domains: str = "",
        exclude_domains: str = "",
        start_published_date: str = "",
        end_published_date: str = "",
        user_location: str = "",
        moderation: bool | None = None,
        objective: str = "",
        system_prompt: str = "",
        output_schema: dict[str, Any] | str | None = None,
        user_identifier: str = "",
        timeout: int | None = None,
    ) -> list[dict[str, Any]]:
        """联网搜索；完整委托 _exa_search，无指令自动重试，返回底层结果列表。"""
        self._require_ready()
        return await self._plugin._exa_search(
            query,
            num_results=num_results,
            search_type=search_type,
            category=category,
            include_domains=include_domains,
            exclude_domains=exclude_domains,
            start_published_date=start_published_date,
            end_published_date=end_published_date,
            user_location=user_location,
            moderation=moderation,
            objective=objective,
            system_prompt=system_prompt,
            output_schema=_output_schema(output_schema),
            user_identifier=user_identifier,
            timeout=timeout,
        )

    @_submission
    async def search_response(
        self,
        query: str,
        *,
        num_results: int = 10,
        search_type: str = "auto",
        category: str = "",
        include_domains: str = "",
        exclude_domains: str = "",
        start_published_date: str = "",
        end_published_date: str = "",
        user_location: str = "",
        moderation: bool | None = None,
        objective: str = "",
        system_prompt: str = "",
        output_schema: dict[str, Any] | str | None = None,
        user_identifier: str = "",
        timeout: int | None = None,
    ) -> dict[str, Any]:
        """联网搜索并返回完整响应（results/notices/output 等）；合成输出用此入口。"""
        self._require_ready()
        return await self._plugin._exa_search_response(
            query,
            num_results=num_results,
            search_type=search_type,
            category=category,
            include_domains=include_domains,
            exclude_domains=exclude_domains,
            start_published_date=start_published_date,
            end_published_date=end_published_date,
            user_location=user_location,
            moderation=moderation,
            objective=objective,
            system_prompt=system_prompt,
            output_schema=_output_schema(output_schema),
            user_identifier=user_identifier,
            timeout=timeout,
        )

    @_submission
    async def fetch(
        self,
        url: str,
        *,
        max_characters: int = 3000,
        max_age_hours: int | None = None,
        timeout: int | None = None,
    ) -> list[dict[str, Any]]:
        """提取网页内容；委托 _exa_extract，返回底层结果列表。"""
        self._require_ready()
        return await self._plugin._exa_extract(
            url,
            max_characters=max_characters,
            max_age_hours=max_age_hours,
            timeout=timeout,
        )

    @_submission
    async def code_context(
        self,
        query: str,
        *,
        tokens_num: str | int = "dynamic",
        timeout: int | None = None,
    ) -> dict[str, Any]:
        """获取代码上下文；委托 _exa_code_context，返回业务字典。"""
        self._require_ready()
        return await self._plugin._exa_code_context(
            query, tokens_num=tokens_num, timeout=timeout
        )

    # ---- Agent 任务 ----------------------------------------------------

    @staticmethod
    def _notification_fields(
        notification: dict[str, str] | None,
    ) -> tuple[str, str, str]:
        if notification is None:
            return "", "", ""
        if not isinstance(notification, dict):
            raise PluginServiceError(
                "invalid_request", "notification 必须是字典或 None"
            )
        for field, value in notification.items():
            if field not in ("umo", "scene", "message_id"):
                raise PluginServiceError(
                    "invalid_request", "notification 只接受 umo、scene 和 message_id"
                )
            if (
                not isinstance(value, str)
                or not value.isprintable()
                or value != value.strip()
            ):
                raise PluginServiceError(
                    "invalid_request",
                    f"notification.{field} 必须是不带首尾空白的可打印字符串",
                )

        event = current_message_event.get()
        if (
            event is None
            or not event._execution_active
            or event.event_kind != "message"
        ):
            raise PluginServiceError(
                "invalid_request", "指定通知目标需要当前活动的入站消息事件"
            )
        if notification.get("umo") != event.unified_msg_origin:
            raise PluginServiceError(
                "invalid_request", "notification.umo 必须与当前活动事件的 UMO 完全一致"
            )
        try:
            umo, scene, message_id = event_notification_route(event)
        except NotificationRouteError as exc:
            raise PluginServiceError("invalid_request", str(exc)) from exc
        for field, actual in (("scene", scene), ("message_id", message_id)):
            hint = notification.get(field)
            if hint and hint != actual:
                raise PluginServiceError(
                    "invalid_request", f"notification.{field} 与当前事件不符"
                )
        return umo, scene, message_id

    @_submission
    async def agent_create(
        self,
        plugin_id: str,
        query: str,
        *,
        notification: dict[str, str] | None = None,
        effort: str = "",
        output_schema: dict[str, Any] | str | None = None,
        previous_task_id: str = "",
    ) -> dict[str, Any]:
        """校验调用参数后，按 plugin_id 预约并创建付费任务。"""
        owner = _owner_id(plugin_id)
        if not isinstance(query, str) or not query.strip():
            raise PluginServiceError("invalid_request", "query 必须是非空字符串")
        text = query.strip()
        session, scene, message_id = self._notification_fields(notification)
        service = self._require_agent()
        outcome = await service.create_task(
            text,
            owner_plugin_id=owner,
            notification_session=session,
            notification_scene=scene,
            notification_message_id=message_id,
            effort=str(effort or "").strip(),
            output_schema=_output_schema(output_schema),
            previous_task_id=str(previous_task_id or "").strip(),
        )
        return {"task": task_snapshot(outcome.task), "warning": outcome.warning}

    async def _owned_task(self, service: AgentTaskService, owner: str, task_id: str):
        """先按完整本地 task_id 精确查询，再校验归属；不做前缀匹配。"""
        task = await service.archive.get_task(_task_id(task_id))
        if task.owner_plugin_id != owner:
            if task.owner_plugin_id:
                raise PluginServiceError("task_forbidden", "任务不属于该插件")
            raise PluginServiceError(
                "task_forbidden", "指令创建的任务只能通过 /exa 指令管理"
            )
        return task

    @_submission
    async def agent_get(self, plugin_id: str, task_id: str) -> dict[str, Any]:
        """查询归属任务；先校验本地归属，再刷新远端状态。

        返回 {"task": 快照, "remote_error": 远端刷新失败信息}。
        """
        owner = _owner_id(plugin_id)
        service = self._require_agent()
        task = await self._owned_task(service, owner, task_id)
        result = await service.get_task(task.task_id, exact=True)
        return {"task": task_snapshot(result.task), "remote_error": result.remote_error}

    @_submission
    async def agent_list(
        self,
        plugin_id: str,
        term: str = "",
        *,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """按归属过滤后列出任务快照；SQL 先按 owner 过滤再 LIMIT。"""
        owner = _owner_id(plugin_id)
        if not isinstance(term, str):
            raise PluginServiceError("invalid_request", "term 必须是字符串")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise PluginServiceError("invalid_request", "limit 必须是 1-100 的整数")
        service = self._require_agent()
        tasks = await service.search_tasks_for_owner(owner, term.strip(), limit)
        return [task_snapshot(task) for task in tasks]

    @_submission
    async def agent_cancel(self, plugin_id: str, task_id: str) -> dict[str, Any]:
        """取消归属任务；归属校验先于任何远端取消请求，返回任务快照。"""
        owner = _owner_id(plugin_id)
        service = self._require_agent()
        task = await self._owned_task(service, owner, task_id)
        cancelled = await service.cancel_task(task.task_id, exact=True)
        return task_snapshot(cancelled)
