# Changelog

## 2.4.0
- **生态兼容适配（面向多插件共存环境）**：
  - 将 `on_llm_request` 优先级调整为 `-1500`，排在 `antipromptinjector(-1000)`、`private_companion`、`memory_companion`、`llm_amnesia`、`angel_eye` 之后执行，并尊重上游 `event.is_stopped()` 中止决定，避免反注入插件将酒馆后置提示词误判为攻击或清洗。
  - AstrBot v4 下 `post_history` 优先通过本轮临时 `req.extra_user_content_parts` (`TextPart`) 注入（新增 `post_history_inject_mode` 配置项，默认 `auto`，v3 自动回退 `req.prompt`），不污染持久化历史与 `memory_companion` 时间线，同时配合 `private_companion` 的 Prompt Cache 缓存优化。
  - 确认响应清洗仅剥离酒馆专属思考/面板标签，完整保留 `private_companion` 的 `<pc_reaction_expression>` 等下游控制标记。
- 新增 `CHANGELOG.md` 消除 AstrBot 插件加载告警。

## 2.3.6
- 收紧 `core/guard.py` 后台任务误判规则，避免记忆/人格插件中的常见词触发误放行。
- 提升注入/跳过/清洗日志至 `INFO` 级别，并新增 `/stpreset debug` 诊断指令。

## 2.3.5
- 修复 AstrBot 仪表盘受限 iframe 中 `localStorage` 抛 `SecurityError` 导致卡在 `Regex: 检查中` 的问题。
- 修复仪表盘 Bridge 路由映射（`config/save`、`sessions/save`）及 `presets`/`sessions` 返回结构。
