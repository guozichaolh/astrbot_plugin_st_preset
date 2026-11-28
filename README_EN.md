<div align="center">

# astrbot_plugin_st_preset

**SillyTavern preset compatibility for AstrBot**

[简体中文](README.md) | [English](README_EN.md)

</div>

---

Use **SillyTavern Chat Completion presets** (OpenAI preset format JSON) directly on
[AstrBot](https://github.com/AstrBotDevs/AstrBot) (v4.x), seamlessly merged with AstrBot's
native persona system. Tackles empty replies / truncation / soft refusals (OOC hedging),
broken front-end tags leaking into QQ, and reasoning-chain leakage.

Offline compile tests pass (**9/9**) on the following real presets.

> ⚠️ This repository does **not** distribute any preset files — presets are community
> authors' work and remain their property. Obtain the `.json` presets yourself and import
> them via `/preset import` (the `presets/` directory stays empty in the repo; dropping your
> own files there is for personal use only).

- **Kemini Dramatron v3.1** (setvar/getvar variable system + `<interactive_input>` wrapping + history summary compression)
- **Meowssiah / 小猫之神 2.1.7** (catgodml menu markup + `<game>`/`<summary>` output format + chain-of-thought hiding)
- **Ny-Gemini 1.4.5** (Sogon recap + word-breaking jailbreak regex + @D depth injection + many user-role post-history directives)

## ✨ Features

Compiles a SillyTavern preset JSON into an AstrBot LLM request, faithfully reproducing
SillyTavern's assembly semantics:

1. **Order resolution**: iterates `enabled: true` entries by `prompt_order` (character_id 100001 → 100000 fallback)
2. **Macro engine**: `{{setvar}}`/`{{getvar}}`/`{{var}}`/`{{trim}}`/`{{// comments}}`/`{{user}}`/`{{char}}`/`{{random}}`/`{{pick}}`/`{{roll}}`/`{{lastUserMessage}}` etc.; unknown macros are kept verbatim (same as SillyTavern); nested macros resolved innermost-first iteratively; `<<<|catgodml|...>>>` control markup stripped automatically
3. **Three-segment anchor slicing**: splits compiled entries into pre_persona / post_persona / post_history at the `charDescription` and `chatHistory` markers; AstrBot's native system_prompt (persona + contributions from other plugins) is inserted at the `charDescription` anchor by default (`char_desc` mode), fusing "SillyTavern jailbreak skeleton + AstrBot native persona"
4. **High-weight post_history injection**: defaults to `in_prompt` mode — post-history reinforcement / chain-of-thought guidance is merged into the current user message, immediately after the latest input, maximizing Gemini instruction adherence
5. **Depth injection**: entries with `injection_position=1` are inserted into history counting from the end by `injection_depth`
6. **Regex scripts**: executes the preset's bundled `extensions.regex_scripts` (`promptOnly` semantics) — `<interactive_input>` wrapping, history summary compression, word-breaking jailbreak, hiding chain-of-thought from the AI, all functional; JS→Python regex differences are converted automatically; variable-length lookbehinds rely on the `regex` module (in requirements.txt)
7. **Idempotency guard**: v4 persists hook-modified `req.contexts` into conversation history, so a "processed-content hash" guard prevents double-wrapping / double-compression on the next turn
8. **Display cleaning**: `on_llm_response` runs at high priority (executes first) and strips `<thinking>/<think>/<think_nya>/<report_nya>/<Interleaving>/<disclaimer>/<Reference_Example>/<summary>/<options>/<comment>/<small>/<SUOT>` per the checklist and unwraps `<game>`; only clean prose reaches QQ; truncated samples fall back to a placeholder; **conversation history keeps the raw output**

## 🛡️ Plugin-conflict hard constraints

| Constraint | Implementation |
|---|---|
| Never overwrite system_prompt | Default `char_desc` fusion mode keeps native persona / safety instructions / other plugins' contributions intact (`off` mode is opt-in) |
| Never mutate history in place | All history handling operates on copies; original `req.contexts` dicts are never touched (asserted by unit tests) |
| Zero tool-call intrusion | Mounts no synthetic functions, never touches `func_tool`/`tool_choice`; the anti-truncation synthetic function is an optional extension (auto-bypasses when foreign tools are present) |
| Hook priority isolation | `on_llm_request` priority=-100 (runs last — memory/recall plugins finish stuffing context first); `on_llm_response` priority=+100 (runs first — protects downstream TTS/rendering plugins) |
| Silent-request filtering | Requests without a bound conversation (background summarization / memory tasks) or suspected structured-extraction jobs pass straight through — no jailbreak prompt injection |
| Namespace isolation | Single command `/preset` (aliases: tavern/stpreset/预设), standard `_conf_schema.json`; parsing completely ignores `tavern_helper`/`SPreset`/`xiaobai_ext` JS and external URLs — third-party code is never executed |

## 📦 Install

**Option A (recommended): install from repository**
AstrBot WebUI → Plugin Management → Install Plugin → From Repository:
```
https://github.com/guozichaolh/astrbot_plugin_st_preset
```

**Option B: ZIP upload**
Download this repository as ZIP (Code → Download ZIP) → WebUI → Plugin Management → Install from ZIP.

The `regex` dependency is installed automatically on first load (requirements.txt).

## 🚀 Usage

```
/preset list              # preset library (populated after /preset import)
/preset use <name>        # enable for this session (group/private chat)
/preset off / toggle      # disable / toggle for this session
/preset reload            # reload preset library (admin)
/preset import            # import more presets: send a JSON file (or /preset import <url>)
/preset default <name>    # set global default (admin)
/preset info [name]       # entries / sampling params / regex diagnostics
/preset card              # send a character card (JSON/PNG) to bind to this session
/preset set user_name X   # customize {{user}} (same for char_name / assistant_prefill)
/preset params            # view preset sampling params
/preset params apply      # write into the provider's custom_extra_body (auto backup, restorable)
/preset debug on → /preset show   # build debug: inspect assembled system/contexts/prompt
```

### About sampling parameters

AstrBot v4's `ProviderRequest` has no temperature-style sampling fields; the effective path
is the provider's `custom_extra_body` config. `/preset params apply` writes the preset's
temperature/top_p etc. into it (globally effective; original config is backed up automatically
and restorable via `/preset params restore`). Which keys are synced is controlled by the
`sampling_keys` option (no `top_k` by default, since strict endpoints reject unknown params).

### Known limitations

- SillyTavern front-end features (TavernHelper scripts, MVU variable framework, renderable HTML panels, floating menu) are out of scope: their plain-text instruction parts still apply, JS interactions are ignored
- World info markers (worldInfoBefore/After) are wired into the pipeline; lorebook import is planned
- Native AstrBot tools (web search, drawing) coexist with this plugin; structured requests triggered by tools in preset-enabled sessions are passed through by the silent-request guard
- The anti-truncation synthetic-function module (inspired by `soliumbra_reply`/`emit_complete_response_`) has a reserved switch and conflict-bypass policy; full implementation is planned

## 📁 Layout

```
astrbot_plugin_st_preset/
├── metadata.yaml / _conf_schema.json / requirements.txt
├── main.py              # Star entry: commands, on_llm_request(-100), on_llm_response(+100)
├── presets/             # local preset dir (not distributed; drop your own JSONs or use /preset import)
├── core/                # pure-Python compiler layer (decoupled from AstrBot, unit-testable)
│   ├── compiler.py      #   facade (compile_preset: JSON → three-segment structure)
│   ├── preset.py        #   preset parsing (prompts/prompt_order/regex_scripts/sampling)
│   ├── macros.py        #   macro engine (innermost-first iterative evaluation, nested)
│   ├── builder.py       #   anchor slicing + depth injection + message mapping + hash guard
│   ├── regexes.py       #   preset regex script engine (JS→Python conversion)
│   ├── cleaner.py       #   display cleaner (spec tag checklist + truncation fallback)
│   ├── guard.py         #   silent-request detection / tool-conflict policy
│   └── store.py         #   JSON storage (bindings / overrides / hashes / character cards)
└── tests/test_compiler.py  # offline tests (spec's 4 mandatory groups + bundled presets + history denoising)
```

## 🧪 Offline tests

```bash
cd astrbot_plugin_st_preset
python -X utf8 tests/test_compiler.py                          # uses ../testdata samples
python -X utf8 tests/test_compiler.py --presets-dir presets    # uses local presets/ (if present)
```

## 📄 Disclaimer

This project only provides prompt-orchestration capability and **contains and distributes no
SillyTavern presets or character cards**; preset names mentioned above are referenced solely
to describe compatibility and remain the property of their respective authors. Obtain presets
lawfully on your own, and comply with your model provider's terms of service and applicable laws.
