from __future__ import annotations

from typing import Any, Protocol

from astrbot.api.star import service_contract


@service_contract("exa-web-search")
class ExaService(Protocol):
    """通过提供方的 Exa 账号搜索内容，并按调用插件归属管理付费研究任务。"""

    async def get_status(self) -> dict[str, Any]:
        """返回搜索的 state、ready、reason，以及不依赖当前搜索 Key 的 agent_ready。"""
        ...

    async def capabilities(self) -> dict[str, list[str]]:
        """返回提供方实现的 features 列表，不检查账号权限或余额。"""
        ...

    async def wait_ready(self, timeout: float | None = None) -> dict[str, Any]:
        """按秒等待搜索就绪并返回状态，None 表示不限时；到期抛 TimeoutError，卸载报 service_closed。"""
        ...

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
        """按查询和筛选条件搜索，返回结果列表；output_schema 接受 JSON 对象或其文本。"""
        ...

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
        """按 search 的条件搜索，返回含 results 和可选 notices、output 的完整响应。"""
        ...

    async def fetch(
        self,
        url: str,
        *,
        max_characters: int = 3000,
        max_age_hours: int | None = None,
        timeout: int | None = None,
    ) -> list[dict[str, Any]]:
        """提取指定 URL 的内容并返回结果列表，max_characters 限制正文长度。"""
        ...

    async def code_context(
        self,
        query: str,
        *,
        tokens_num: str | int = "dynamic",
        timeout: int | None = None,
    ) -> dict[str, Any]:
        """按 query 获取代码上下文并返回响应字典，tokens_num 指定令牌数或 dynamic。"""
        ...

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
        """以 plugin_id 预约并创建研究任务，返回 task 和 warning；结果未知时不重复创建。

        notification 为 None 时不通知，无需消息事件；否则仅接受活动入站消息事件（event_kind 为 message），
        且 umo 必须等于该事件的 unified_msg_origin。
        QQ 路由从该事件提取，频道必须有来源消息 ID；非空 scene（group、channel、friend）和 message_id 仅供核对。
        无效通知在预约和付费前报 invalid_request。
        output_schema 接受 JSON 对象或其文本；previous_task_id 可续跑同归属的已完成任务。
        """
        ...

    async def agent_get(self, plugin_id: str, task_id: str) -> dict[str, Any]:
        """用完整本地任务号查询该插件的任务，返回 task 和远端刷新错误 remote_error。"""
        ...

    async def agent_list(
        self, plugin_id: str, term: str = "", *, limit: int = 20
    ) -> list[dict[str, Any]]:
        """返回该插件下匹配 term 的任务快照列表，limit 必须是 1 至 100 的整数。"""
        ...

    async def agent_cancel(self, plugin_id: str, task_id: str) -> dict[str, Any]:
        """按完整本地任务号取消任务并返回快照；归属不符时不发送取消请求。"""
        ...
