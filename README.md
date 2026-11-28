<div align="center">

# astrbot_plugin_st_preset

**让 AstrBot 兼容 SillyTavern（酒馆）Chat Completion 预设**

[简体中文](README.md) | [English](README_EN.md)

</div>

---

让 [AstrBot](https://github.com/AstrBotDevs/AstrBot)（v4.x）可以直接使用 SillyTavern（酒馆）生态的
**Chat Completion 预设**（OpenAI preset 格式 JSON），并与 AstrBot 原生人格无缝融合，
解决空回/截断/软拒绝（OOC 和稀泥）、前端标签乱码、思维链泄露三类痛点。

已用以下真实预设完成离线编译测试（**9/9**）。

> ⚠️ 本仓库不分发任何预设文件——预设是社区作者的成果，版权与修改权归原作者所有。
> 请自行获取 `.json` 预设后用 `/preset import` 导入（`presets/` 目录留空即可，放入本地文件仅为个人使用）。

- **Kemini Dramatron v3.1**（雪融雪降：setvar/getvar 变量体系 + `<interactive_input>` 交互输入包裹 + 历史摘要压缩）
- **Meowssiah / 小猫之神 2.1.7**（catgodml 菜单标记 + `<game>`/`<summary>` 输出格式 + 思维链隐藏）
- **Ny-Gemini 1.4.5**（Sogon 前情提要 + 断词越狱正则 + @D 深度注入 + 大量 user 角色后置指令）

## ✨ 核心特性

把酒馆预设 JSON「编译」成 AstrBot 的 LLM 请求，忠实复刻酒馆的拼装语义：

1. **排序解析**：按 `prompt_order`（character_id 100001 → 100000 回退）遍历 `enabled: true` 的条目
2. **宏引擎**：`{{setvar}}`/`{{getvar}}`/`{{var}}`/`{{trim}}`/`{{//注释}}`/`{{user}}`/`{{char}}`/`{{random}}`/`{{pick}}`/`{{roll}}`/`{{lastUserMessage}}` 等；未知宏原样保留（与酒馆一致）；嵌套宏（最内层优先）迭代求值；`<<<|catgodml|...>>>` 专有控制宏自动剔除
3. **三段锚点切片**：以 `charDescription` 与 `chatHistory` 标记为界切成 pre_persona / post_persona / post_history；AstrBot 原生 system_prompt（人设 + 其他插件的贡献）默认插在 `charDescription` 锚点位置（`char_desc` 模式），实现"酒馆破限骨架 + AstrBot 原生人格"融合
4. **post_history 高权重注入**：默认 `in_prompt` 模式——后置强化/思维链引导合并进本轮用户消息，紧贴最新输入之后，确保对 Gemini 的高权重指令遵循
5. **深度注入**：`injection_position=1` 的条目按 `injection_depth` 从聊天末尾倒数插入历史
6. **正则脚本**：执行预设自带的 `extensions.regex_scripts`（`promptOnly` 语义）——`<interactive_input>` 包裹、历史摘要压缩、断词越狱、思维链对 AI 隐藏等全部生效；JS→Python 正则差异自动转换，变长 lookbehind 依赖 `regex` 模块（requirements 已带）
7. **幂等保障**：v4 会把钩子改写后的 `req.contexts` 持久化为会话历史，插件用「已处理内容哈希」守卫正则脚本，杜绝下一轮重复包裹/重复压缩
8. **展示清洗**：`on_llm_response` 高优先级（早执行）按清单剥离 `<thinking>/<think>/<think_nya>/<report_nya>/<Interleaving>/<disclaimer>/<Reference_Example>/<summary>/<options>/<comment>/<small>/<SUOT>` 并解包 `<game>`，只向 QQ 发送纯净正文；截断样本有占位兜底；**会话历史保留原始输出**

## 🛡️ 防插件冲突（硬约束）

| 约束 | 实现 |
|---|---|
| 禁止覆盖 system_prompt | 默认 `char_desc` 融合模式，原生人设/安全指令/其他插件贡献全部保留（`off` 模式需主动开启） |
| 严禁原地改历史 | 钩子内所有历史操作在副本上进行，`req.contexts` 原始 dict 永不被篡改（有单测断言） |
| 工具调用零侵入 | 不挂载任何合成函数、不碰 `func_tool`/`tool_choice`；防截断合成函数留作可选扩展（检测到外部工具自动旁路） |
| 钩子顺序隔离 | `on_llm_request` priority=-100（最后执行，记忆/召回插件先塞完资料再套外壳）；`on_llm_response` priority=+100（最早清洗，保护下游 TTS/渲染插件） |
| 静默请求过滤 | 无会话绑定（后台总结/记忆任务）或疑似结构化提取的请求直接放行，不注入破限词 |
| 命名空间隔离 | 单一命令 `/preset`（别名 tavern/stpreset/预设），标准 `_conf_schema.json`；解析预设时完全忽略 `tavern_helper`/`SPreset`/`xiaobai_ext` 的 JS 与外链，绝不执行第三方代码 |

## 📦 安装

**方式一（推荐）：从仓库安装**
AstrBot WebUI → 插件管理 → 安装插件 → 从仓库安装（From Repository），填入本仓库地址：
```
https://github.com/guozichaolh/astrbot_plugin_st_preset
```

**方式二：ZIP 上传**
下载本仓库 zip（Code → Download ZIP）→ WebUI → 插件管理 → 从 ZIP 安装。

首次加载会自动安装 `regex` 依赖（requirements.txt）。

## 🚀 使用

```
/preset list              # 查看预设库（用 /preset import 导入后显示）
/preset use 名称          # 本会话(群/私聊)启用
/preset off / toggle      # 本会话关闭 / 开关切换
/preset reload            # 重载预设库（管理员）
/preset import            # 导入更多预设：发送 JSON 文件（或 /preset import <下载链接>）
/preset default 名称      # 设为全局默认（管理员）
/preset info [名称]       # 条目/采样参数/正则诊断
/preset card              # 发送角色卡 JSON/PNG 绑定本会话（填充 charDescription 等标记）
/preset set user_name 你  # 自定义 {{user}}（char_name / assistant_prefill 同理）
/preset params            # 查看预设采样参数
/preset params apply      # 写入当前提供商 custom_extra_body（自动备份，可 restore）
/preset debug on → /preset show   # 构建调试：查看拼装出的 system/contexts/prompt
```

### 采样参数说明

AstrBot v4 的 `ProviderRequest` 没有温度等采样字段，真正生效路径是提供商配置的
`custom_extra_body`。`/preset params apply` 会把预设的温度/top_p 等写进去（全局生效，
自动备份原配置，`/preset params restore` 恢复）。同步哪些键由配置 `sampling_keys` 控制
（默认不含 `top_k`，因部分严格接口会拒绝未知参数）。

### 已知限制

- 酒馆前端特性（TavernHelper 脚本、MVU 变量框架、可渲染 HTML 面板、悬浮球菜单）不在作用域内：其中纯文本指令部分照常生效，JS 交互部分被忽略
- 世界书标记（worldInfoBefore/After）已接入编译管线，lorebook 导入计划在后续版本
- 联网/画图等 AstrBot 原生工具与本插件可共存；开启预设的会话中工具触发的结构化请求由静默过滤守卫放行
- 合成函数防截断（参考 `soliumbra_reply`/`emit_complete_response_` 思路）已预留开关与冲突降级策略，本体实现计划在后续版本

## 📁 目录结构

```
astrbot_plugin_st_preset/
├── metadata.yaml / _conf_schema.json / requirements.txt
├── main.py              # Star 入口：命令组、on_llm_request(-100)、on_llm_response(+100)
├── presets/             # 本地预设目录（不随仓库分发；可自行放入 JSON 或用 /preset import）
├── core/                # 纯 Python 编译层（与 AstrBot 解耦，可独立测试）
│   ├── compiler.py      #   编译层门面（compile_preset: JSON → 三段结构）
│   ├── preset.py        #   预设解析（prompts/prompt_order/regex_scripts/采样）
│   ├── macros.py        #   宏引擎（最内层优先迭代求值，支持嵌套）
│   ├── builder.py       #   三段切片 + 深度注入 + 消息映射 + 哈希幂等守卫
│   ├── regexes.py       #   酒馆正则脚本引擎（JS→Python 转换）
│   ├── cleaner.py       #   展示清洗器（Spec 标签清单 + 截断兜底）
│   ├── guard.py         #   静默请求识别 / 工具冲突策略
│   └── store.py         #   JSON 存储层（绑定/覆盖/哈希/角色卡）
└── tests/test_compiler.py  # 离线单测（Spec 4 组必测项 + 内置预设 + 历史去噪）
```

## 🧪 离线测试

```bash
cd astrbot_plugin_st_preset
python -X utf8 tests/test_compiler.py                          # 用 ../testdata 样本
python -X utf8 tests/test_compiler.py --presets-dir presets    # 用本地 presets/（如有）
```

## 📄 免责声明

本项目仅提供提示词编排能力，**不包含、不分发任何 SillyTavern 预设或角色卡**；
文中提及的预设名称仅用于说明兼容性，其版权归各自作者所有。
请自行获取并使用合法获得的预设，并遵守所接入模型服务商的服务条款与当地法律法规。
