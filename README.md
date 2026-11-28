<div align="center">

# astrbot_plugin_st_preset

**AstrBot × SillyTavern（酒馆）预设迁移插件**

[简体中文](README.md) | [English](README_EN.md)

适用于 AstrBot（v3.4.21+ / v4.x）· 当前版本 2.3.4

</div>

---

将 SillyTavern（酒馆）生态的 **Chat Completion 预设**（`.json`）迁移到 AstrBot，
与原生人格**非破坏性融合**，解决空回/截断/软拒绝、前端标签乱码、思维链泄露三类痛点，
并与记忆/总结插件、MCP/联网工具调用、TTS 语音插件**零冲突共存**。

> ⚠️ 本仓库**不分发任何预设或角色卡文件**——预设是社区作者的成果，版权归各自作者所有。
> 请自行获取 `.json` 预设后用 `/stpreset import` 导入（或放入服务器 `presets/` 目录）。

已用多份社区真实预设完成离线编译测试（21 项用例全通过；仓库不分发任何预设样本）。

## ✨ 核心特性

### 1. 预设编译层（`core/compiler.py`）
- **排序解析**：优先 `prompt_order` 中 `character_id == 100001`，缺失回退 `100000` 或首个有效排序，仅保留 `enabled: true` 条目
- **两遍宏求值**：第一遍剔除 `{{//}}` 注释、`<<<|catgodml|>>>` 控制宏并顺序收集 `{{setvar}}`（支持嵌套花括号）；第二遍展开 `{{getvar}}`、`{{random}}`（兼容 `::` 与 `,` 双语法）、`{{pick}}`、`{{roll}}`、`{{char}}`、`{{user}}`、`{{lastUserMessage}}`、`{{time}}/{{date}}/{{weekday}}` 等运行时宏
- **三段式锚点切片**：以 `charDescription` 与 `chatHistory` 为界切为 `pre_persona` / `post_persona` / `post_history`
- **@D 深度注入**：`injection_position=1` 条目按 `injection_depth` 从聊天末尾倒数插入历史（不混入三段切片）
- **预设自带正则脚本**：执行 `extensions.regex_scripts` 的 promptOnly 语义——交互输入包裹、历史摘要压缩、敏感词断词、思维链对 AI 隐藏等全部生效；JS→Python 正则差异自动转换（变长 lookbehind 依赖 `regex` 模块），已处理内容哈希守卫保证幂等
- **采样参数提取**：温度/top_p 等可一键写入提供商 `custom_extra_body`
- **安全隔离**：只读 `regex_scripts` 纯字符串与数值采样字段，**彻底忽略且绝不执行** `SPreset`/`tavern_helper`/`xiaobai_ext`/`LogUpload` 的任何 JS/HTML/上报逻辑

### 2. 请求注入层（`main.py`）
- `on_llm_request` 低优先级（priority=-100，晚执行）：`[pre_persona, 原生 system_prompt, post_persona]` 非破坏性包裹，`post_history` 紧贴最新用户输入（Gemini 高权重）
- 角色卡绑定（JSON/PNG）后卡描述自动占用 `charDescription` 锚点
- 可选**合成函数防截断传输**（默认关闭）：检测到外部工具/已锁定 `tool_choice` 自动旁路；解包只消费本插件虚拟工具 `st_preset_emit_response`，绝不吞外部工具调用

### 3. 响应清洗与历史去噪层（`core/cleaner.py`）
- `on_llm_response` 高优先级（priority=+100，早执行）：剥离 `<thinking>/<think>/<think_nya>/<report_nya>/<Interleaving>/<disclaimer>/<Reference_Example>/<summary>/<options>/<comment>/<small>/<SUOT>`（含未闭合截断标签，`<Interleaving>` 智能区分"夹叙事"与"纯思考"），解包 `<game>`，下游 TTS/排版插件拿到的永远是干净正文
- 截断空回占位兜底；**会话历史保留原始输出**
- 历史去噪严格 `deepcopy`，绝不原地篡改 AstrBot 持久化历史

### 4. 会话隔离与后台放行（`core/guard.py`）
- 按 `unified_msg_origin` 群聊/私聊独立开关与绑定，状态持久化
- 自动放行总结/记忆提取/MVU 变量更新/结构化 JSON 等后台静默请求，不注入 RP 破限词

### 远程访问（服务器部署）

面板默认只监听 `127.0.0.1`（本机回环），服务器部署时浏览器无法直接打开，两种方式：

1. **公网直连**：插件配置 `webui_host` 改为 `0.0.0.0` 并重载插件 → 云服务器防火墙/安全组放行 `webui_port`（默认 6186）→ 浏览器打开 `http://服务器IP:6186`。绑定非回环地址且未设口令时会自动生成随机口令并打印在 AstrBot 日志（建议同时在配置里固定 `webui_token`）。
2. **SSH 隧道（更安全，无需放行端口）**：`ssh -L 6186:127.0.0.1:6186 用户@服务器`，然后本地打开 `http://127.0.0.1:6186`。

QQ 会话内 `/stpreset webui` 可随时查看运行状态；口令仅对管理员显示。

## 📦 安装

- **从仓库安装（推荐）**：WebUI → 插件 → 从仓库安装 → `https://github.com/guozichaolh/astrbot_plugin_st_preset`
- **ZIP 上传**：下载 Release 附件 zip → WebUI → 从 ZIP 安装

首次加载自动安装 `regex` 依赖（requirements.txt；未装时自动降级为标准库正则，个别变长断言脚本失效并在 `/stpreset info` 中提示）。

## 🚀 指令

```
/stpreset list                    查看预设库
/stpreset use <名称>              本会话绑定并启用
/stpreset toggle [on|off]         开关切换
/stpreset status                  当前会话状态
/stpreset info [名称]             条目/采样参数/正则诊断
/stpreset reload                  重扫预设目录
/stpreset import [链接]           导入预设（发链接，或发指令后直接发 JSON 文件）
/stpreset card                    发送角色卡(JSON/PNG)绑定本会话；/stpreset cardoff 清除
/stpreset params [apply|restore]  采样参数查看/写入提供商(管理员)/恢复(管理员)
```

> 别名：`/preset`、`/预设`、`/tavern` 等价于 `/stpreset`。

## 🧪 离线测试

```bash
python -X utf8 tests/test_compiler.py     # 架构套件（11 项）
python -X utf8 tests/test_merged.py       # 合并特性套件（10 项，用 ../testdata 真实预设）
python -m unittest discover -s tests -v   # 全量
```

## 📁 目录结构

```
astrbot_plugin_st_preset/
├── metadata.yaml / _conf_schema.json / requirements.txt
├── main.py              # Star 入口：on_llm_request(-100)、on_llm_response(+100)、/stpreset 指令组
├── presets/             # 本地预设目录（不随仓库分发；.gitkeep 占位）
├── core/
│   ├── compiler.py      #   预设编译：两遍宏引擎、三段切片、@D 注入、正则/采样挂载
│   ├── regexes.py       #   预设正则脚本引擎（JS→Python 转换、哈希幂等由 main 编排）
│   ├── cleaner.py       #   展示清洗 + 内存历史去噪（深拷贝）
│   ├── guard.py         #   会话状态管理、后台放行、工具冲突检测
│   └── store.py         #   JSON 存储（哈希/卡片/绑定）
└── tests/               #   离线单测（架构套件 + 合并特性套件）
```

## 📄 免责声明

本项目仅提供提示词编排能力，**不包含、不分发任何 SillyTavern 预设或角色卡**；
文中提及的预设名称仅用于说明兼容性，其版权归各自作者所有。请自行获取并使用合法获得的预设，
遵守所接入模型服务商的服务条款与当地法律法规。
## 🖥 控制台（仪表盘内嵌，点开即用）

安装插件后，打开 **AstrBot WebUI → 插件 → 本插件详情 → 「预设控制台」**，点开即用：

- 无需独立端口、无需口令、无需放行防火墙——随仪表盘登录会话自动鉴权
- 预设管理：列表 / 上传 / 删除 / **逐条目启用开关**（写回用户预设副本）
- **三段编译预览**（pre_persona / post_persona / post_history + @D 注入清单）
- 会话绑定与角色卡管理、清洗器 & 正则沙箱试跑
- 运行时配置编辑、采样参数一键写入/恢复提供商 `custom_extra_body`

QQ 会话内 `/stpreset webui` 查看入口状态。

### 独立端口服务（可选，默认关闭）

如需脱离仪表盘独立访问，可在插件配置开启 `webui_enabled`，服务将监听
`127.0.0.1:6186`（`webui_host` 改为 `0.0.0.0` 可公网访问，绑定非回环地址且未设
`webui_token` 时自动生成随机口令并打印在日志；云服务器记得放行端口）。QQ 内
`/stpreset webui` 查看运行状态。

## 📦 安装

- **从仓库安装（推荐）**：WebUI → 插件 → 从仓库安装 → `https://github.com/guozichaolh/astrbot_plugin_st_preset`
- **ZIP 上传**：下载 Release 附件 zip → WebUI → 从 ZIP 安装

首次加载自动安装 `regex` 依赖（requirements.txt；未装时自动降级为标准库正则，个别变长断言脚本失效并在 `/stpreset info` 中提示）。

## 🚀 指令

```
/stpreset list                    查看预设库
/stpreset use <名称>              本会话绑定并启用
/stpreset toggle [on|off]         开关切换
/stpreset status                  当前会话状态
/stpreset info [名称]             条目/采样参数/正则诊断
/stpreset reload                  重扫预设目录
/stpreset import [链接]           导入预设（发链接，或发指令后直接发 JSON 文件）
/stpreset card                    发送角色卡(JSON/PNG)绑定本会话；/stpreset cardoff 清除
/stpreset params [apply|restore]  采样参数查看/写入提供商(管理员)/恢复(管理员)
```

> 别名：`/preset`、`/预设`、`/tavern` 等价于 `/stpreset`。

## 🧪 离线测试

```bash
python -X utf8 tests/test_compiler.py     # 架构套件（11 项）
python -X utf8 tests/test_merged.py       # 合并特性套件（10 项，用 ../testdata 真实预设）
python -m unittest discover -s tests -v   # 全量
```

## 📁 目录结构

```
astrbot_plugin_st_preset/
├── metadata.yaml / _conf_schema.json / requirements.txt
├── main.py              # Star 入口：on_llm_request(-100)、on_llm_response(+100)、/stpreset 指令组
├── presets/             # 本地预设目录（不随仓库分发；.gitkeep 占位）
├── core/
│   ├── compiler.py      #   预设编译：两遍宏引擎、三段切片、@D 注入、正则/采样挂载
│   ├── regexes.py       #   预设正则脚本引擎（JS→Python 转换、哈希幂等由 main 编排）
│   ├── cleaner.py       #   展示清洗 + 内存历史去噪（深拷贝）
│   ├── guard.py         #   会话状态管理、后台放行、工具冲突检测
│   └── store.py         #   JSON 存储（哈希/卡片/绑定）
└── tests/               #   离线单测（架构套件 + 合并特性套件）
```

## 📄 免责声明

本项目仅提供提示词编排能力，**不包含、不分发任何 SillyTavern 预设或角色卡**；
文中提及的预设名称仅用于说明兼容性，其版权归各自作者所有。请自行获取并使用合法获得的预设，
遵守所接入模型服务商的服务条款与当地法律法规。
## 可视化 WebUI（2.2.0 新增）

插件内置独立的异步 WebUI 控制台（基于 AstrBot 原生 `aiohttp`，零额外前端 CDN 依赖），默认监听 `http://127.0.0.1:6186`。

> **安全提示**：绑定非回环地址（如 `0.0.0.0`）且未设置 `webui_token` 时，插件会自动生成随机口令并打印在 AstrBot 日志中（防止公网裸奔）；确知风险可在配置开启 `webui_allow_no_token` 跳过。

- **总览**：实时查看预设数、活跃会话、角色卡与 `regex` 引擎状态，支持拖拽快速导入 `.json` 预设。
- **预设管理与条目开关**：可视化查看 `prompt_order` 中的每个条目及 `charDescription` / `chatHistory` 锚点分界，一键开关单条条目并实时保存；查看采样参数并支持一键写入/恢复提供商 `custom_extra_body`；查看正则脚本与诊断。
- **会话与角色卡**：按 `unified_msg_origin` 管理每个群聊/私聊的开关、预设绑定，并支持上传 PNG/JSON 角色卡。
- **编译预览 & 清洗/正则测试台**：在线模拟两遍宏编译结果、验证思考链标签清洗与预设正则替换效果。
- **配置项**：在插件配置中可调整 `webui_enabled`、`webui_host`（远程访问改 `0.0.0.0`）、`webui_port` 与 `webui_token`（公网暴露时强烈建议设置口令）；也可在 QQ 中输入 `/stpreset webui` 查看运行地址。
