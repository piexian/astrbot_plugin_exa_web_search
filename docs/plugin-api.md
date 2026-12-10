# 插件间服务调用

AstrBot 4.30.4 起，同一实例中的其他插件可以通过 `Context.service` 调用 Exa。提供方 ID 是 `piexian/astrbot_plugin_exa_web_search`，服务 ID 是 `exa-web-search`。服务与指令及 LLM 工具共用 Exa 配置、额度和任务归档。

## 获取服务

```python
from astrbot.api import logger
from astrbot.api.star import ServiceUnavailableError


async def search_with_exa(context, query):
    try:
        service = await context.service.require(
            "piexian/astrbot_plugin_exa_web_search", "exa-web-search", timeout=5
        )
        return await service.search(query, num_results=5)
    except ServiceUnavailableError as exc:
        logger.warning("Exa 服务不可用：%s", exc)
    except RuntimeError as exc:
        if getattr(exc, "code", None) != "not_configured":
            raise
        logger.warning("Exa 未配置 API Key，跳过本次搜索")
    return []
```

`require()` 等待服务注册，`timeout=0` 表示立即获取。`probe()` 只检查是否已注册。提供方重载后，旧句柄和已缓存的方法都会失效；下次调用应重新获取。不要在 `initialize()` 中等待尚未注册的服务。

常驻组件可用 `@requires_services([ServiceRequirement("_exa", "piexian/astrbot_plugin_exa_web_search", "exa-web-search")])` 声明字段，再在消费方的 `initialize()` 中调用 `self.context.service.attach(component)`。AstrBot 会在服务上线或下线时注入或移除字段，调用可选的 `on_services_ready()` 和 `on_services_lost()`。必须依赖 Exa 的插件可在自己的 `metadata.yaml` 中声明提供方版本范围。见 [AstrBot 原生服务指南](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.4/docs/zh/dev/star/guides/plugin-services.md)。

完整签名见[服务契约](../service_protocol.py)。需要类型补全时，可将[存根](../contract/exa-web-search/__init__.pyi)复制到消费方的 `typings/exa_contract/__init__.pyi`，在 `TYPE_CHECKING` 中导入 `ExaService`。运行时不需要导入提供方的类或异常。

## 搜索与就绪状态

以下方法都需要 `await`。

| 方法 | 返回值与用途 |
| --- | --- |
| `get_status()` | 返回 `state`、`ready`、`reason` 和独立的 `agent_ready`。缺少 Key 时原生服务仍可获取，搜索状态为 `unavailable/not_configured`。 |
| `wait_ready(timeout=5)` | 等待本地搜索配置就绪，返回同形状态。超时抛出 `TimeoutError`。它不等待 Agent，也不验证网络、权限或余额。 |
| `capabilities()` | 返回 `features` 列表：`web.search`、`web.fetch`、`code.search`、`research.agent`。状态和能力查询不联网。 |
| `search(query, ...)` | 返回搜索结果列表。 |
| `search_response(query, ...)` | 接受与 `search` 相同的参数，返回含 `results` 和可选 `notices`、`output` 的完整响应。合成输出用此方法。 |
| `fetch(url, *, max_characters=3000, max_age_hours=None, timeout=None)` | 返回提取的网页内容列表。 |
| `code_context(query, *, tokens_num="dynamic", timeout=None)` | 返回代码上下文响应字典。 |

搜索支持条数、类型、分类、域名、日期、位置和内容筛选，以及 `objective`、`system_prompt`、`output_schema`、`user_identifier` 和 `timeout`。`output_schema` 可传 JSON 对象或其 JSON 文本。服务调用不会触发 `/exa` 指令的自动重试。

## Agent 任务

```python
owner = "my-team/my-plugin"
outcome = await service.agent_create(owner, "调研 Exa 的搜索能力")
task_id = outcome["task"]["task_id"]
status = await service.agent_get(owner, task_id)
tasks = await service.agent_list(owner, limit=20)
```

| 方法 | 返回值 |
| --- | --- |
| `agent_create(plugin_id, query, *, notification=None, effort="", output_schema=None, previous_task_id="")` | `{"task": snapshot, "warning": str}`；可续跑同一归属的已完成任务。 |
| `agent_get(plugin_id, task_id)` | `{"task": snapshot, "remote_error": str}`。 |
| `agent_list(plugin_id, term="", *, limit=20)` | 归属过滤后的快照列表，`limit` 为 1–100 的整数。 |
| `agent_cancel(plugin_id, task_id)` | 取消后的任务快照。 |

`plugin_id` 是调用方声明的归属标识，最长 128 个字符，不是同进程鉴权凭据。已有调用方应继续使用原标识，以便管理历史任务。查询和取消只接受完整本地任务号，先核对归属再访问远端；指令任务不能通过插件服务管理。所有归属共享并发上限和预算。

创建默认不发通知，也不要求有消息事件。需要通知时，在当前消息处理函数里传 `notification={"umo": event.unified_msg_origin}`。服务只向这条消息的会话发送；如果目标不匹配、事件已结束或 QQ 路由信息不足，会在预约和收费前报 `invalid_request`。

QQ 官方和 Webhook 的群、频道、私聊场景及所需消息 ID 会从事件保存。调用方不用填写 `scene` 或 `message_id`，非空提示只用于核对。旧任务如果缺少区分群与频道的路由信息，通知重试耗尽后记为 `failed`，任务结果仍可查询。

远端创建结果未知时会保留本地任务号并返回 `warning`。调用方应查询已有任务，不要直接重建。

快照只包含 `task_id`、`run_id`、`status`、`query`、`result`、`sources`、`cost`、`error`、`created_at`、`updated_at`、`completed_at` 和 `owner_plugin_id`。

## 从 SDK v1 迁移

- 把 `get_registered_star(...).star_cls.get_service(1)` 换成 `await context.service.require(...)`。新句柄不提供版本协商、`api_version` 或 `instance_id`。
- 把同步的 `get_status()` 和 `capabilities()` 改为异步调用。服务离线或旧句柄失效时捕获 AstrBot 的 `ServiceUnavailableError`。
- 把 `agent_create(..., notify=True, event=event)` 换成 `agent_create(..., notification={"umo": event.unified_msg_origin})`。任务库和归属标识不需要迁移。
- 业务错误保留 `.code`，包括 `not_configured`、`feature_disabled`、`invalid_request`、`task_forbidden` 和等待就绪期间关闭的 `service_closed`；上游 API 错误、参数错误、并发上限和任务不存在仍沿用原业务异常。
