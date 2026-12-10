<!-- 更新日志只记录插件用户最终可见的功能变化和插件运行行为变化；仓库整理、开发工具、测试、文档与 CI 等内部改动不记录，未发布版本的中间开发过程和阶段性修复不单独记录，按最终交付的插件用户可见行为归纳。 -->

## v1.3.0 - 2026-12-11

- 插件现在需要 AstrBot 4.30.4 或更高版本。其他插件请通过 `await context.service.require(...)` 获取原生 `exa-web-search` 服务，替换旧的 `get_service(1)` 入口。见[迁移说明](https://github.com/piexian/astrbot_plugin_exa_web_search/blob/v1.3.0/docs/plugin-api.md#从-sdk-v1-迁移)。
- 新增 `exa-agent-status`：凭完整任务号查询升级后由本会话的 `exa-agent-search` 创建的任务，读取最近归档的状态、报告正文或结构化结果，不会重新请求 Exa 或重复发送通知。
- 修复 QQ 官方适配器及其 Webhook 模式在路由缓存失效后无法向原群、频道或私聊发送 Agent 完成通知的问题。其他插件调用 `agent_create` 时，通知只能发回当前入站消息所在的会话。
- GitHub Releases 提供可在 AstrBot 控制台上传安装的插件 ZIP。
- 插件市场增加了作者主页链接。

## v1.2.1 - 2026-11-2

- 更新README的可用兑换码
- 修改配置文件使api key 默认遮罩显示

## v1.2.0 - 2026-10-28

- 搜索新增 `lite` 类型与参数白名单校验；LLM Tool 与 SDK 新增可选 `objective`、`systemPrompt`、`outputSchema` 与匿名 `userIdentifier` 归因开关。
- 搜索响应 `warnings` 记录日志，`notices` 与合成输出 `output` 透传给模型；SDK 新增 `search_response()` 返回完整响应。
- Agent 对齐官方 2026Q4 变更：effort 新增 `ultra`（旧值 `max` 自动映射），费用预算夹取 $1-$100 且仅 auto/ultra 档生效，ultra 档支持时长预算。
- 新增 `/exa stop` 优雅停止（仅 ultra 档，其余指引改用 cancel）与 `/exa -r --continue <任务号>` 续跑已完成任务；SDK 续跑校验任务归属。
- 新增后台 LLM Tool `exa-agent-search`：立即返回任务号，完成后自动通知会话，错误信息面向 agent 调用方结构化。
- 标注 `/context` 为无文档端点；同步 README、插件 API 文档与 code-search skill。

## v1.1.2 - 2026-09-30

- 新增 SDK v1 公开服务门面，其他插件可通过 AstrBot 注册表调用搜索、抓取、代码上下文与 Exa Agent 任务，与指令共用配置、Key 轮询和预算。
- Agent 任务新增 `owner_plugin_id` 归属，SDK 默认不发通知，查询与取消按归属隔离，指令仍可管理全部任务。
- 新增 `docs/plugin-api.md` 接入说明，补充 SDK 契约测试与回归测试。
- 插件卸载时先拒绝新的 SDK 请求，再关闭任务服务与 HTTP 会话。
## v1.1.1 - 2026-09-26

- Agent 任务结束后主动返回任务号和正文，超长结果自动发送以任务号命名的 Markdown 文件。
- 新增通知持久化、重试与重启续发；文件不受支持时分段返回全文，发送结束后清理临时文件，送达后释放快照。
- 修复 `stats` 摘要静默截断，提示全文导出方式；普通查询不自动发文件，仅 `stats -q` 显式导出。
- 修复归档清理预览与容量检查，保护待通知任务，并在通知投递结束后重新检查容量。

## v1.1.0 - 2026-09-24

- 移除已废弃的 `find-similar` 工具。
- 对齐 Exa 搜索契约：搜索类型更新为 `instant`/`fast`/`auto`/`deep-lite`/`deep`/`deep-reasoning`，工具更名 `exa-search`，按官方规则校验垂直分类过滤参数。
- 新增 `exa-code-context` LLM Tool，获取代码示例和实现上下文。
- 新增搜索内容控制：Exa 内容审核开关、`user_location`、`max_age_hours` 内容新鲜度、Highlights 默认返回。
- 新增 Exa Agent 异步研究任务与 `/exa` 管理命令（`-r` 创建、`-s` 查询、`stats`/`clean`/`cancel`），任务归档持久化到 SQLite，支持结果文件发送与容量告警。
- 修复无效 Base URL 回退和 429 限流重试，统一 AGPL-3.0 许可声明。

## v1.0.3 - 2026-06-24

- 将 Exa 搜索类型收敛为 `auto`、`keyword`、`neural`，默认继续使用 `auto`。
- 将内容提取 LLM Tool 从 `exa_extract_web_page` 更名为 `web_fetch_exa`。
- 更新 README 和内置 Skills，避免继续引导模型使用旧搜索类型。

## v1.0.1 - 2026-05-23

- 修复插件内置 Skills 不能被 AstrBot 自动加载的问题。
- 将 Skills 调整为 AstrBot 识别的 `skills/<skill-name>/SKILL.md` 目录结构。
- 更新 README 中的项目结构说明。
