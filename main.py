import asyncio
import hashlib
import json
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import partial
from urllib.parse import urlparse

import aiohttp
import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.utils.session_waiter import (
    SessionController,
    SessionFilter,
    session_waiter,
)

from .service_protocol import ExaService
from .tools.exa_agent import (
    ExaAgentClient,
    normalize_agent_effort,
    normalize_budget_dollars,
    normalize_budget_duration_seconds,
)
from .tools.exa_commands import (
    extract_exa_payload,
    is_reserved_exa_query,
    parse_clean_query,
    parse_research_request,
    parse_search_term,
    parse_stats_query,
)
from .tools.exa_content import build_contents_payload
from .tools.exa_context import build_context_payload
from .tools.exa_files import (
    AUTO_NOTIFICATION_TEXT_LIMIT,
    completion_notification_file,
    format_bytes,
    notification_text_chunks,
    render_completion_notification,
    render_task_list,
    render_task_markdown,
    render_task_stats,
)
from .tools.exa_response import normalize_cost_total
from .tools.exa_search import (
    MIN_TIMEOUT_SECONDS,
    build_search_payload,
    get_result_snippet,
    normalize_search_type,
    resolve_timeout_seconds,
)
from .tools.exa_task_service import AgentTaskService
from .tools.exa_tasks import (
    ConcurrencyLimitError,
    TaskArchive,
    TaskArchiveError,
    TaskRecord,
)
from .tools.public_api import ExaPublicService

PLUGIN_NAME = "astrbot_plugin_exa_web_search"

# 可重试 HTTP 状态码
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503})

# 限制服务端建议的等待时间，避免单次限流长期占用指令。
_MAX_RETRY_AFTER_SECONDS = 300

# Base URL 禁止的端点路径后缀
_DISALLOWED_PATH_SUFFIXES = frozenset(
    {"search", "contents", "answer", "context", "agent", "runs", "events"}
)


# API Key 轮询器


class _KeyRotator:
    """并发安全的 Round-Robin API Key 轮询器。"""

    def __init__(self):
        self._lock = asyncio.Lock()
        self._index = 0

    async def get(self, keys: list[str]) -> str:
        """从 key 列表中获取下一个可用的 key。"""
        if not keys:
            raise ValueError("Exa API Key 列表为空，请在插件配置中添加 API Key。")
        async with self._lock:
            key = keys[self._index % len(keys)]
            self._index += 1
            return key


# Exa API 错误类


class ExaAPIError(Exception):
    """Exa API 请求错误，携带 HTTP 状态码、错误标签和 requestId。"""

    def __init__(
        self,
        message: str,
        status: int = 0,
        tag: str = "",
        request_id: str = "",
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.tag = tag
        self.request_id = request_id
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.status in _RETRYABLE_STATUS_CODES


# 工具函数


def _normalize_base_url(base_url: str) -> str:
    """规范化 Base URL：去尾斜杠、校验协议、拒绝端点路径后缀。"""
    normalized = (base_url or "").strip().rstrip("/")
    if not normalized:
        raise ValueError("Exa API Base URL 不能为空，请配置有效的基础地址。")

    parsed = urlparse(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(
            f"Exa API Base URL 必须以 http:// 或 https:// 开头，当前值: {normalized!r}"
        )

    last_segment = parsed.path.rstrip("/").rsplit("/", 1)[-1].lower()
    if last_segment and last_segment in _DISALLOWED_PATH_SUFFIXES:
        raise ValueError(
            f"Exa API Base URL 应为基础地址，不应包含具体端点路径 "
            f"（如 /search、/contents、/context、/agent），当前值: {normalized!r}"
        )
    return normalized


def _parse_retry_after(value: str | None) -> float | None:
    """解析 429 的秒数或 HTTP 日期；无效值交由指数退避处理。"""
    if not value:
        return None
    text = value.strip()
    if text.isascii() and text.isdigit():
        seconds = text.lstrip("0") or "0"
        if len(seconds) > len(str(_MAX_RETRY_AFTER_SECONDS)):
            return _MAX_RETRY_AFTER_SECONDS
        return min(int(seconds), _MAX_RETRY_AFTER_SECONDS)
    try:
        retry_at = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None:
        return None
    seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
    return min(max(seconds, 0), _MAX_RETRY_AFTER_SECONDS)


def _normalize_count(value, *, default: int, minimum: int, maximum: int) -> int:
    """安全解析整数参数并限制范围。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(n, maximum))


def _normalize_float(value, *, default: float, minimum: float, maximum: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    return max(minimum, min(number, maximum))


def _normalize_timeout(timeout_seconds) -> aiohttp.ClientTimeout:
    """构造 aiohttp 超时对象，确保最小值。"""
    timeout = resolve_timeout_seconds(timeout_seconds)
    return aiohttp.ClientTimeout(total=timeout)


def _format_exa_status_error(statuses: list[dict]) -> str | None:
    """检查响应中的 statuses 字段，返回错误描述或 None。"""
    errors = []
    for item in statuses:
        if item.get("status") == "success":
            continue
        err = item.get("error", {})
        tag = err.get("tag", "UNKNOWN")
        http_code = err.get("httpStatusCode", "")
        url_id = item.get("id", "unknown URL")
        code_info = f" (HTTP {http_code})" if http_code else ""
        errors.append(f"{url_id}: {tag}{code_info}")
    if errors:
        return "Exa 内容提取失败: " + "; ".join(errors)
    return None


def _mask_key(key: str) -> str:
    """脱敏 API Key，保留前 4 后 4 位，中间用 **** 替代。"""
    key = str(key).strip()
    if len(key) <= 8:
        return key[:2] + "****"
    return key[:4] + "****" + key[-4:]


def _admin_session_id(event: AstrMessageEvent) -> str:
    return f"{event.unified_msg_origin}\0{event.get_sender_id()}"


def _derive_user_identifier(event: AstrMessageEvent) -> str:
    """Derive a stable opaque identifier from the sender for Exa attribution."""
    raw = f"{event.get_platform_name()}:{event.get_sender_id() or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class _AdminGroupRouteFilter(filter.CustomFilter):
    def filter(self, event: AstrMessageEvent, _cfg) -> bool:
        return event.get_message_str().strip() != "exa"


class _AdminSessionFilter(SessionFilter):
    def filter(self, event: AstrMessageEvent) -> str:
        return _admin_session_id(event)


# 插件主类
def _notification_scene(event: AstrMessageEvent) -> str:
    if event.get_platform_name() != "qq_official":
        return ""
    raw_message = getattr(event.message_obj, "raw_message", None)
    if getattr(raw_message, "group_openid", None):
        return "group"
    if getattr(raw_message, "channel_id", None):
        return "channel"
    return "friend" if event.is_private_chat() else ""


def _notification_message_id(event: AstrMessageEvent) -> str:
    if event.get_platform_name() != "qq_official":
        return ""
    return str(getattr(event.message_obj, "message_id", "") or "")


class ExaWebSearchPlugin(Star):
    def __init__(self, context: Context, config: dict = None):
        super().__init__(context)
        self.config = config or {}
        self._session: aiohttp.ClientSession | None = None
        self._key_rotator = _KeyRotator()
        self._base_url = _normalize_base_url(
            self.config.get("exa_base_url", "https://api.exa.ai")
        )

        self._task_service: AgentTaskService | None = None
        self._public_service = ExaPublicService(self)
        self._clean_outcomes: dict[str, str] = {}
        # 注册 LLM 函数工具
        from .tools.exa_tools import (
            ExaAgentSearchTool,
            ExaCodeContextTool,
            ExaSearchTool,
            ExaWebFetchTool,
        )

        self.context.add_llm_tools(
            ExaSearchTool(plugin=self),
            ExaCodeContextTool(plugin=self),
            ExaWebFetchTool(plugin=self),
            ExaAgentSearchTool(plugin=self),
        )

    async def _send_agent_completion_notification(
        self, task: TaskRecord, body: str, *, archive: TaskArchive
    ) -> None:
        message = render_completion_notification(task.task_id, body)
        if task.notification_text:
            message = task.notification_text
        elif len(message) <= AUTO_NOTIFICATION_TEXT_LIMIT:
            await self._send_agent_notification_chain(
                task, MessageChain([Comp.Plain(text=message)])
            )
            return
        else:
            try:
                async with completion_notification_file(
                    StarTools.get_data_dir(), task.task_id, body
                ) as path:
                    await self._send_agent_notification_chain(
                        task, MessageChain([Comp.File(name=path.name, file=str(path))])
                    )
            except (
                TimeoutError,
                asyncio.TimeoutError,
                ConnectionError,
                aiohttp.ClientConnectionError,
            ):
                # 网络结果不确定时交给通知重试，避免立即另发一份正文。
                raise
            except Exception as exc:
                logger.warning(
                    "Exa Agent 完成文件发送失败，降级为分段正文: task=%s error=%s",
                    task.task_id,
                    type(exc).__name__,
                )
                task = await archive.begin_notification_text(task.task_id, message)
                message = task.notification_text
            else:
                return

        offset = task.notification_text_offset
        for chunk in notification_text_chunks(message, offset):
            await self._send_agent_notification_chain(
                task, MessageChain([Comp.Plain(text=chunk)])
            )
            offset += len(chunk)
            await archive.advance_notification_text(task.task_id, offset)

    async def _send_agent_notification_chain(
        self, task: TaskRecord, chain: MessageChain
    ) -> None:
        platform_id, _, session_id = task.notification_session.split(":", 2)
        platform_manager = getattr(self.context, "platform_manager", None)
        for platform in getattr(platform_manager, "platform_insts", []):
            if platform.meta().id != platform_id:
                continue
            remember_scene = getattr(platform, "remember_session_scene", None)
            if task.notification_scene and callable(remember_scene):
                remember_scene(session_id, task.notification_scene)
            remember_message_id = getattr(platform, "remember_session_message_id", None)
            if task.notification_message_id and callable(remember_message_id):
                remember_message_id(session_id, task.notification_message_id)
            break

        sent = await self.context.send_message(task.notification_session, chain)
        if not sent:
            raise RuntimeError("AstrBot 未找到任务发起会话对应的平台。")

    async def initialize(self):
        """插件初始化：校验 API Key 并恢复 Agent 任务。"""
        # 检查 API Key
        raw_keys = self.config.get("exa_api_keys", [])
        keys = [
            str(key).strip()
            for key in ([raw_keys] if isinstance(raw_keys, str) else raw_keys)
            if str(key).strip()
        ]
        if not keys:
            logger.warning(
                f"[{PLUGIN_NAME}] 未配置 Exa API Key，"
                f"请前往插件设置填写（获取: https://dashboard.exa.ai/api-keys）"
            )
        else:
            masked = ", ".join(_mask_key(k) for k in keys)
            logger.info(
                f"[{PLUGIN_NAME}] 已加载 {len(keys)} 个 API Key [{masked}]，"
                f"Base URL: {self._base_url}"
            )

        if keys:
            try:
                data_dir = StarTools.get_data_dir()
                archive_max_mb = _normalize_float(
                    self.config.get("task_archive_max_size_mb", 100),
                    default=100.0,
                    minimum=0.001,
                    maximum=100000.0,
                )
                effort = normalize_agent_effort(self.config.get("agent_effort", "auto"))
                budget = normalize_budget_dollars(
                    _normalize_float(
                        self.config.get("agent_budget_max_dollars", 5),
                        default=5.0,
                        minimum=0.0,
                        maximum=1000.0,
                    )
                )
                budget_duration = normalize_budget_duration_seconds(
                    self.config.get("agent_budget_max_duration_seconds", 0)
                )
                client = ExaAgentClient(
                    self._get_session(),
                    self._base_url,
                    proxy=self._get_proxy(),
                    timeout_seconds=max(
                        60,
                        _normalize_count(
                            self.config.get("timeout_seconds", 30),
                            default=60,
                            minimum=60,
                            maximum=300,
                        ),
                    ),
                )
                archive = TaskArchive(data_dir / "exa_tasks.sqlite3", archive_max_mb)
                service = AgentTaskService(
                    archive=archive,
                    client=client,
                    api_keys=keys,
                    data_dir=data_dir,
                    max_concurrency=_normalize_count(
                        self.config.get("agent_max_concurrent", 2),
                        default=2,
                        minimum=1,
                        maximum=20,
                    ),
                    poll_interval_seconds=_normalize_float(
                        self.config.get("agent_poll_interval_seconds", 5),
                        default=5.0,
                        minimum=0.1,
                        maximum=300.0,
                    ),
                    status_retry_limit=_normalize_count(
                        self.config.get("agent_status_retry_limit", 5),
                        default=5,
                        minimum=1,
                        maximum=50,
                    ),
                    effort=effort,
                    budget_max_dollars=budget,
                    budget_max_duration_seconds=budget_duration,
                    notification_sender=partial(
                        self._send_agent_completion_notification, archive=archive
                    ),
                )
                await service.start()
                self._task_service = service
                logger.info(f"[{PLUGIN_NAME}] Agent 任务归档已启用: {data_dir}")
            except Exception as exc:
                logger.error(f"[{PLUGIN_NAME}] Agent 任务归档初始化失败: {exc}")
        self._public_service.mark_initialized()
        try:
            self.context.service.provide((ExaService, self._public_service))
        except Exception:
            await self.terminate()
            raise

    async def terminate(self):
        """排空已经受理的服务请求，再关闭 Agent 和 HTTP 会话。"""
        teardown = asyncio.create_task(self._drain_and_close())
        try:
            await asyncio.shield(teardown)
        except asyncio.CancelledError:
            await asyncio.shield(teardown)
            raise

    async def _drain_and_close(self) -> None:
        await self._public_service.close()
        try:
            if self._task_service:
                try:
                    await self._task_service.shutdown()
                finally:
                    self._task_service = None
        finally:
            if self._session and not self._session.closed:
                try:
                    await self._session.close()
                finally:
                    self._session = None

    def _get_session(self) -> aiohttp.ClientSession:
        """获取或创建 aiohttp 会话。"""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(trust_env=True)
        return self._session

    def _get_proxy(self) -> str | None:
        """获取代理配置。"""
        return self.config.get("proxy", "").strip() or None

    async def _get_api_key(self) -> str:
        """获取下一个可用的 API Key。"""
        raw_keys = self.config.get("exa_api_keys", [])
        keys = [
            str(key).strip()
            for key in ([raw_keys] if isinstance(raw_keys, str) else raw_keys)
            if str(key).strip()
        ]
        return await self._key_rotator.get(keys)

    async def _exa_request(
        self,
        endpoint: str,
        payload: dict,
        timeout: int | None = None,
    ) -> dict:
        """统一的 Exa API 请求方法。

        Args:
            endpoint: API 端点路径（如 "/search"）
            payload: 请求体
            timeout: 超时秒数

        Returns:
            响应 JSON 字典

        Raises:
            ExaAPIError: 请求失败时抛出
        """
        if timeout is None:
            timeout = self.config.get("timeout_seconds", MIN_TIMEOUT_SECONDS)

        api_key = await self._get_api_key()
        url = f"{self._base_url}{endpoint}"
        headers = {
            "x-api-key": api_key,
            "Content-Type": "application/json",
        }
        proxy = self._get_proxy()
        session = self._get_session()

        try:
            async with session.post(
                url,
                json=payload,
                headers=headers,
                timeout=_normalize_timeout(timeout),
                proxy=proxy,
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    # 记录费用信息
                    cost = data.get("costDollars", {})
                    total = normalize_cost_total(cost)
                    logger.debug(f"[{PLUGIN_NAME}] {endpoint} 费用: ${total}")
                    for warning in data.get("warnings") or []:
                        logger.warning(f"[{PLUGIN_NAME}] {endpoint} warning: {warning}")
                    return data

                # 错误处理
                raw_text = await resp.text()
                err_data = {}
                try:
                    err_data = json.loads(raw_text)
                except (json.JSONDecodeError, ValueError):
                    pass
                error_msg = (
                    err_data.get("error", raw_text)
                    if isinstance(err_data, dict)
                    else raw_text
                )
                tag = err_data.get("tag", "") if isinstance(err_data, dict) else ""
                request_id = (
                    err_data.get("requestId", "") if isinstance(err_data, dict) else ""
                )

                if request_id:
                    logger.warning(
                        f"[{PLUGIN_NAME}] Exa 请求失败 "
                        f"[{endpoint}] HTTP {resp.status} "
                        f"tag={tag} requestId={request_id}: {error_msg}"
                    )

                if resp.status == 402:
                    friendly = f"Exa API 额度已耗尽。（{error_msg}）"
                    raise ExaAPIError(
                        friendly,
                        status=resp.status,
                        tag=tag,
                        request_id=request_id,
                    )

                raise ExaAPIError(
                    f"Exa API 请求失败 [{endpoint}]: "
                    f"HTTP {resp.status} [{tag}] {error_msg}",
                    status=resp.status,
                    tag=tag,
                    request_id=request_id,
                    retry_after=(
                        _parse_retry_after(resp.headers.get("Retry-After"))
                        if resp.status == 429
                        else None
                    ),
                )

        except aiohttp.ClientError as e:
            raise ExaAPIError(
                f"Exa API 网络错误 [{endpoint}]: {e}",
                status=0,
            ) from e
        except asyncio.TimeoutError:
            raise ExaAPIError(
                f"Exa API 请求超时 [{endpoint}]（{timeout}s）",
                status=0,
            )

    async def _exa_search_response(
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
        output_schema: object = None,
        user_identifier: str = "",
        timeout: int | None = None,
    ) -> dict:
        """调用 Exa search 端点，返回完整响应（含 notices/output）。"""
        if moderation is None:
            moderation = bool(self.config.get("moderation", False))
        payload = build_search_payload(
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
            output_schema=output_schema,
            user_identifier=user_identifier,
        )
        if timeout is None:
            timeout = self.config.get("timeout_seconds", MIN_TIMEOUT_SECONDS)
        request_timeout = resolve_timeout_seconds(timeout, payload["type"])
        return await self._exa_request("/search", payload, timeout=request_timeout)

    async def _exa_search(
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
        output_schema: object = None,
        user_identifier: str = "",
        timeout: int | None = None,
    ) -> list[dict]:
        """调用 Exa search 端点并返回结果列表。"""
        data = await self._exa_search_response(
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
            output_schema=output_schema,
            user_identifier=user_identifier,
            timeout=timeout,
        )
        return data.get("results", [])

    async def _exa_code_context(
        self,
        query: str,
        *,
        tokens_num: str | int = "dynamic",
        timeout: int | None = None,
    ) -> dict:
        """调用 Exa Code Context 端点获取代码上下文。

        注意：/context 已不在 Exa 官方文档与 OpenAPI spec 中，属无文档端点，
        当前仍在线但可能随时下线；下线后本工具将返回错误。
        """
        payload = build_context_payload(query, tokens_num=tokens_num)
        if timeout is None:
            timeout = self.config.get("timeout_seconds", MIN_TIMEOUT_SECONDS)
        return await self._exa_request("/context", payload, timeout=timeout)

    async def _exa_extract(
        self,
        url: str,
        *,
        max_characters: int = 3000,
        max_age_hours: int | None = None,
        timeout: int | None = None,
    ) -> list[dict]:
        """调用 Exa contents 端点提取网页内容。

        与 Exa 官方保持一致：通过 ids 提取内容。
        """
        payload = build_contents_payload(
            url,
            max_characters=max_characters,
            max_age_hours=max_age_hours,
        )

        data = await self._exa_request("/contents", payload, timeout=timeout)

        # 检查逐 URL 状态
        statuses = data.get("statuses", [])
        if statuses:
            status_error = _format_exa_status_error(statuses)
            if status_error:
                raise ValueError(status_error)

        return data.get("results", [])

    async def _search_with_retry(
        self,
        query: str,
        *,
        num_results: int = 10,
        search_type: str = "auto",
        category: str = "",
    ) -> dict:
        """带重试的搜索方法，仅供 /exa 指令使用。

        Returns:
            dict: {"ok": bool, "results": list,
                "elapsed_ms": float, "retries": int,
                "error": str}
        """
        max_retries = self.config.get("max_retries", 3)
        retry_delay = self.config.get("retry_delay", 1.0)

        start = time.monotonic()
        last_error = ""
        retries = 0

        for attempt in range(max_retries + 1):
            try:
                results = await self._exa_search(
                    query,
                    num_results=num_results,
                    search_type=search_type,
                    category=category,
                )
                elapsed = (time.monotonic() - start) * 1000
                return {
                    "ok": True,
                    "results": results,
                    "elapsed_ms": elapsed,
                    "retries": retries,
                }

            except ExaAPIError as e:
                last_error = str(e)
                if not e.retryable or attempt >= max_retries:
                    break
                retries += 1
                # 指数退避
                delay = retry_delay * (2**attempt)
                if e.status == 429 and e.retry_after is not None:
                    delay = e.retry_after
                logger.info(
                    f"[{PLUGIN_NAME}] 搜索失败（HTTP {e.status}），"
                    f"{delay:.1f}s 后重试 ({retries}/{max_retries})"
                )
                await asyncio.sleep(delay)

            except Exception as e:
                last_error = str(e)
                break

        elapsed = (time.monotonic() - start) * 1000
        return {
            "ok": False,
            "results": [],
            "elapsed_ms": elapsed,
            "retries": retries,
            "error": last_error,
        }

    def _render_sources(
        self,
        results: list[dict],
        *,
        header: str,
        with_snippet: bool,
    ) -> list[str]:
        """渲染来源列表"""
        if not self.config.get("show_sources", True) or not results:
            return []
        max_sources = self.config.get("max_sources", 5)
        if max_sources > 0:
            results = results[:max_sources]
        lines = [f"\n{header}:"]
        for i, item in enumerate(results, 1):
            url = item.get("url", "")
            title = item.get("title", "")
            if title:
                if with_snippet:
                    lines.append(f"  {i}. {title}")
                    lines.append(f"     {url}")
                else:
                    lines.append(f"  {i}. {title}\n     {url}")
            else:
                lines.append(f"  {i}. {url}")
            if with_snippet:
                snippet = get_result_snippet(item)[:200]
                if snippet:
                    lines.append(f"     {snippet}")
        return lines

    def _format_result(self, result: dict) -> str:
        """格式化搜索结果为用户友好的消息（exa 指令输出）。"""
        if not result.get("ok"):
            return f"搜索失败: {result.get('error', '未知错误')}"

        results = result.get("results", [])
        elapsed = result.get("elapsed_ms", 0) / 1000

        if not results:
            return "未找到相关结果。"

        lines = []
        for item in results:
            title = item.get("title", "")
            text = get_result_snippet(item)[:300]
            if title:
                lines.append(f"**{title}**")
            if text:
                lines.append(text)
            lines.append("")

        # 来源列表
        lines.extend(self._render_sources(results, header="来源", with_snippet=False))

        # 耗时和重试
        retry_info = ""
        retries = result.get("retries", 0)
        if retries > 0:
            retry_info = f"，重试 {retries} 次"
        lines.append(f"\n(耗时: {elapsed:.1f}s{retry_info})")

        return "\n".join(lines)

    @filter.command_group("exa")
    @filter.custom_filter(_AdminGroupRouteFilter)
    @filter.permission_type(filter.PermissionType.ADMIN)
    def exa_admin_group(self):
        """注册管理员 Agent 任务指令。"""
        pass

    @filter.permission_type(filter.PermissionType.ADMIN)
    @exa_admin_group.command("-r")
    async def exa_research_command(self, event: AstrMessageEvent, query: GreedyStr):
        """创建异步 Exa Agent 研究任务。"""
        service = self._task_service
        if service is None:
            yield event.plain_result("Agent 任务功能未初始化，请检查插件配置和日志。")
            return
        try:
            query, continue_task_id = parse_research_request(
                extract_exa_payload(event.get_message_str())
            )
            outcome = await service.create_task(
                query,
                notification_session=event.unified_msg_origin,
                notification_scene=_notification_scene(event),
                notification_message_id=_notification_message_id(event),
                previous_task_id=continue_task_id,
            )
            capacity = await service.capacity_status()
        except ConcurrencyLimitError as exc:
            yield event.plain_result(f"无法创建任务：{exc}")
            return
        except (TaskArchiveError, ValueError, RuntimeError) as exc:
            yield event.plain_result(f"创建任务失败：{exc}")
            return
        text = (
            f"已创建任务 {outcome.task.task_id}，状态：{outcome.task.status}。\n"
            f"查询：{outcome.task.query}"
        )
        if outcome.warning:
            text += f"\n\n{outcome.warning}"
        if capacity.warning:
            text += f"\n\n{capacity.warning}"
        yield event.plain_result(text)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @exa_admin_group.command("-s")
    async def exa_search_tasks_command(self, event: AstrMessageEvent, term: str = ""):
        """搜索本地 Agent 任务归档。"""
        service = self._task_service
        if service is None:
            yield event.plain_result("Agent 任务功能未初始化，请检查插件配置和日志。")
            return
        try:
            search_term = parse_search_term(
                extract_exa_payload(event.get_message_str())
            )
            tasks = await service.search_tasks(search_term)
            capacity = await service.capacity_status()
        except (TaskArchiveError, ValueError, RuntimeError) as exc:
            yield event.plain_result(f"查询任务失败：{exc}")
            return
        yield event.plain_result(render_task_list(tasks, search_term, capacity))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @exa_admin_group.command("stats")
    async def exa_stats_command(self, event: AstrMessageEvent, query: GreedyStr):
        """查看任务状态，或用 -q 发送 Markdown 归档。"""
        service = self._task_service
        if service is None:
            yield event.plain_result("Agent 任务功能未初始化，请检查插件配置和日志。")
            return
        try:
            export, task_id = parse_stats_query(query)
            if export:
                task, path = await service.get_export_task(task_id)
                markdown = render_task_markdown(task)
                capacity = await service.capacity_status()
                if capacity.warning:
                    markdown += f"\n\n{capacity.warning}"
                try:
                    await event.send(
                        MessageChain([Comp.File(name=path.name, file=str(path))])
                    )
                except Exception as exc:
                    logger.warning(f"[{PLUGIN_NAME}] 文件发送失败，降级为文本: {exc}")
                    yield event.plain_result(markdown)
                else:
                    message = f"已发送任务归档：{task.task_id}"
                    if capacity.warning:
                        message += f"\n\n{capacity.warning}"
                    yield event.plain_result(message)
                return
            result = await service.get_task(task_id)
            capacity = await service.capacity_status()
            cleanup = await service.last_cleanup()
        except (TaskArchiveError, ValueError, RuntimeError) as exc:
            yield event.plain_result(f"查询任务失败：{exc}")
            return
        except Exception as exc:
            yield event.plain_result(f"查询任务失败：{exc}")
            return
        yield event.plain_result(
            render_task_stats(
                result.task,
                capacity,
                cleanup,
                remote_error=result.remote_error,
            )
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @exa_admin_group.command("clean")
    async def exa_clean_command(self, event: AstrMessageEvent, target: str = ""):
        """删除一个终态任务，或确认后清理全部终态任务。"""
        service = self._task_service
        if service is None:
            yield event.plain_result("Agent 任务功能未初始化，请检查插件配置和日志。")
            return
        try:
            target = parse_clean_query(target)
            if target != "all":
                deleted = await service.delete_task(target)
                capacity = await service.capacity_status()
                text = f"已删除终态任务：{deleted.task_id}"
                if capacity.warning:
                    text += f"\n\n{capacity.warning}"
                yield event.plain_result(text)
                return
            preview = await service.preview_cleanup()
        except (TaskArchiveError, ValueError, RuntimeError) as exc:
            yield event.plain_result(f"清理任务失败：{exc}")
            return
        if preview.count == 0:
            yield event.plain_result("没有可清理的终态任务。")
            return
        session_id = _admin_session_id(event)
        self._clean_outcomes[session_id] = ""
        notice = (
            f"将清理 {preview.count} 个终态任务，预计释放 "
            f"{format_bytes(preview.estimated_bytes)}。\n"
            "请在同一会话回复 `确认清理`；回复其他内容或等待 60 秒将取消。"
        )
        if preview.capacity.warning:
            notice += f"\n\n{preview.capacity.warning}"
        yield event.plain_result(notice)
        try:
            await self._confirm_clean(event, session_filter=_AdminSessionFilter())
        except asyncio.TimeoutError:
            self._clean_outcomes[session_id] = "清理已取消：确认超时。"
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] 清理确认失败: {exc}")
            self._clean_outcomes[session_id] = "清理已取消：确认处理失败。"
        outcome = self._clean_outcomes.pop(session_id, "清理已取消。")
        capacity = await service.capacity_status()
        if capacity.warning:
            outcome += f"\n\n{capacity.warning}"
        yield event.plain_result(outcome)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @exa_admin_group.command("cancel")
    async def exa_cancel_command(self, event: AstrMessageEvent, task_id: str = ""):
        """取消排队或运行中的 Agent 任务。"""
        service = self._task_service
        if service is None:
            yield event.plain_result("Agent 任务功能未初始化，请检查插件配置和日志。")
            return
        if not task_id.strip():
            yield event.plain_result("用法：/exa cancel <任务号>")
            return
        try:
            task = await service.cancel_task(task_id.strip())
            capacity = await service.capacity_status()
        except Exception as exc:
            yield event.plain_result(f"取消任务失败：{exc}")
            return
        text = f"任务 {task.task_id} 状态：{task.status}"
        if task.error:
            text += f"\n\n{task.error}"
        if capacity.warning:
            text += f"\n\n{capacity.warning}"
        yield event.plain_result(text)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @exa_admin_group.command("stop")
    async def exa_stop_command(self, event: AstrMessageEvent, task_id: str = ""):
        """优雅停止运行中的 Agent 任务，保留已收集结果。"""
        service = self._task_service
        if service is None:
            yield event.plain_result("Agent 任务功能未初始化，请检查插件配置和日志。")
            return
        if not task_id.strip():
            yield event.plain_result("用法：/exa stop <任务号>")
            return
        try:
            task = await service.stop_task(task_id.strip())
            capacity = await service.capacity_status()
        except Exception as exc:
            yield event.plain_result(f"停止任务失败：{exc}")
            return
        text = f"任务 {task.task_id} 状态：{task.status}"
        if task.error:
            text += f"\n\n{task.error}"
        if capacity.warning:
            text += f"\n\n{capacity.warning}"
        yield event.plain_result(text)

    @session_waiter(timeout=60, record_history_chains=False)
    async def _confirm_clean(
        self, controller: SessionController, event: AstrMessageEvent
    ) -> None:
        session_id = _admin_session_id(event)
        text = event.get_message_str().strip()
        if text == "确认清理":
            if not event.is_admin():
                self._clean_outcomes[session_id] = "权限已变化，清理未执行。"
            elif self._task_service is None:
                self._clean_outcomes[session_id] = "Agent 任务功能不可用，清理未执行。"
            else:
                try:
                    result = await self._task_service.delete_all_terminal()
                    self._clean_outcomes[session_id] = (
                        f"已清理 {len(result.deleted_task_ids)} 个终态任务，释放 "
                        f"{format_bytes(result.freed_bytes)}。"
                    )
                except Exception as exc:
                    logger.error(f"[{PLUGIN_NAME}] 清理终态任务失败: {exc}")
                    self._clean_outcomes[session_id] = "清理失败，请稍后重试。"
        elif text == "取消":
            self._clean_outcomes[session_id] = "清理已取消。"
        else:
            self._clean_outcomes[session_id] = "回复内容不匹配，清理未执行。"
        event.stop_event()
        controller.stop()

    def _help_text(self) -> str:
        """返回帮助文本。"""
        keys = self.config.get("exa_api_keys", [])
        if keys:
            key_status = ", ".join(_mask_key(k) for k in keys)
        else:
            key_status = "未配置 "
        search_type = normalize_search_type(self.config.get("default_search_type"))
        max_results = self.config.get("max_results", 10)

        return (
            "Exa 联网搜索\n"
            "\n"
            "用法:\n"
            "  /exa help           显示此帮助\n"
            "  /exa <搜索内容>     执行联网搜索\n"
            "\n"
            "示例:\n"
            "  /exa Python 3.12 有什么新特性\n"
            "  /exa 最新的 AI 新闻\n"
            "  /exa SpaceX 最新估值\n"
            "\n"
            "管理员指令:\n"
            "  /exa -r <研究问题> [--continue <任务号>]  创建 Agent 任务\n"
            "  /exa -s [筛选词]         查询本地任务\n"
            "  /exa stats <任务号>      查看任务状态\n"
            "  /exa stats -q <任务号>   发送 Markdown 归档\n"
            "  /exa clean <任务号|all>  清理终态任务\n"
            "  /exa cancel <任务号>     取消活动任务\n"
            "  /exa stop <任务号>      优雅停止并保留结果（仅 ultra 档）\n"
            "调用方式:\n"
            "  - /exa 指令：直接搜索并返回结果\n"
            "  - LLM Tool：模型自动调用 exa-search\n"
            "  - LLM Tool：模型自动调用 exa-code-context\n"
            "  - LLM Tool：模型自动调用 web_fetch_exa\n"
            "  - LLM Tool：模型自动调用 exa-agent-search（后台任务）\n"
            "\n"
            f"当前配置:\n"
            f"  API Key: {key_status}\n"
            f"  Base URL: {self._base_url}\n"
            f"  搜索类型: {search_type}\n"
            f"  最大结果数: {max_results}"
        )

    # AstrBot 4.x uses the default value as the parser type; the class sentinel
    # keeps GreedyStr optional while retaining all remaining arguments.
    @filter.command("exa")
    async def exa_command(self, event: AstrMessageEvent, query: GreedyStr = GreedyStr):
        """执行搜索并返回结果。exa help 显示帮助文本。"""
        if query is GreedyStr:
            query = ""
        query = extract_exa_payload(event.get_message_str()) or query
        query = query.strip()
        if is_reserved_exa_query(query):
            return

        if not query or query.lower() == "help":
            yield event.plain_result(self._help_text())
            return

        # 检查 API Key
        keys = self.config.get("exa_api_keys", [])
        if not keys:
            yield event.plain_result(
                "请先配置 Exa API Key（前往 https://dashboard.exa.ai/api-keys 获取）"
            )
            return

        # 获取配置
        search_type = normalize_search_type(self.config.get("default_search_type"))
        max_results = _normalize_count(
            self.config.get("max_results", 10),
            default=10,
            minimum=1,
            maximum=100,
        )

        # 带重试搜索
        result = await self._search_with_retry(
            query,
            num_results=max_results,
            search_type=search_type,
        )

        yield event.plain_result(self._format_result(result))
