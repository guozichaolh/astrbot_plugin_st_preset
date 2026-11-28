<div align="center">

# astrbot_plugin_st_preset

**SillyTavern preset migration for AstrBot**

[简体中文](README.md) | [English](README_EN.md)

For AstrBot (v3.4.21+ / v4.x) · Current version 2.2.1

</div>

---

Migrate **SillyTavern Chat Completion presets** (`.json`) onto AstrBot with **non-destructive
fusion** into the native persona system. Tackles empty replies / truncation / soft refusals
(OOC hedging), broken front-end tags leaking into QQ, and reasoning-chain leakage — while
coexisting conflict-free with memory/summarizer plugins, MCP/web-search tool calls, and
TTS plugins.

> ⚠️ This repository **does not distribute any preset or character-card files** — presets are
> community authors' work and remain their property. Obtain the `.json` presets yourself and
> import them via `/stpreset import` (or drop them into the server's `presets/` directory).

Offline compile tests pass (**21/21**) against multiple real community presets
(no preset files are shipped in this repository).

## 🖥 WebUI Console (added in 2.2.0)

The plugin ships an embedded async WebUI console (built on AstrBot's native `aiohttp`, zero CDN dependencies) at `http://127.0.0.1:6186` by default — preset CRUD, per-entry toggle editing, three-segment preview, session/card management, cleaner & regex sandbox, runtime config and sampling-param apply/restore. Manage via `/stpreset webui`.

> When binding to a non-loopback address (e.g. `0.0.0.0`) without `webui_token`, the plugin auto-generates a random token and prints it to the AstrBot log. Set your own `webui_token` or enable `webui_allow_no_token` to override.

## ✨ Features

### 1. Preset compiler (`core/compiler.py`)
- **Order resolution**: prefers `character_id == 100001` in `prompt_order`, falls back to
  `100000` or the first valid ordering; keeps `enabled: true` entries only
- **Two-pass macro engine**: pass 1 strips `{{// comments}}` and `<<<|catgodml|>>>` control
  markup while collecting `{{setvar}}` sequentially (nested braces supported); pass 2 expands
  `{{getvar}}`, `{{random}}` (both `::` and `,` syntaxes), `{{pick}}`, `{{roll}}`, `{{char}}`,
  `{{user}}`, `{{lastUserMessage}}`, `{{time}}/{{date}}/{{weekday}}` and more
- **Three-segment anchor slicing**: splits at `charDescription` and `chatHistory` markers into
  `pre_persona` / `post_persona` / `post_history`
- **@D depth injection**: entries with `injection_position=1` are inserted into history
  counting from the end by `injection_depth` (kept out of the three segments)
- **Preset regex scripts**: executes the promptOnly semantics of `extensions.regex_scripts` —
  interactive-input wrapping, history summary compression, sensitive-word breaking,
  chain-of-thought hiding from the AI all work; JS→Python regex
  differences converted automatically (variable-length lookbehinds use the `regex` module),
  with a processed-content hash guard ensuring idempotency
- **Sampling extraction**: temperature/top_p etc. can be written to the provider's
  `custom_extra_body` with one command
- **Security isolation**: reads only the pure find/replace strings and numeric sampling
  fields; `SPreset` / `tavern_helper` / `xiaobai_ext` / `LogUpload` JS, HTML and telemetry
  payloads are completely ignored and never executed

### 2. Request injection (`main.py`)
- `on_llm_request` at low priority (-100, runs late): wraps as
  `[pre_persona, native system_prompt, post_persona]` non-destructively and appends
  `post_history` right after the latest user input (max Gemini adherence)
- A bound character card (JSON/PNG) occupies the `charDescription` anchor automatically
- Optional **synthetic-function anti-truncation transport** (off by default): auto-bypasses
  when foreign tools or a locked `tool_choice` are detected; unwrapping only ever consumes
  this plugin's own virtual tool `st_preset_emit_response`

### 3. Response cleaning & history denoising (`core/cleaner.py`)
- `on_llm_response` at high priority (+100, runs first): strips
  `<thinking>/<think>/<think_nya>/<report_nya>/<Interleaving>/<disclaimer>/<Reference_Example>/<summary>/<options>/<comment>/<small>/<SUOT>`
  (including truncated unclosed tags; `<Interleaving>` intelligently distinguishes
  prose-interleaved from pure-reasoning blocks) and unwraps `<game>` — downstream TTS/render
  plugins only ever see clean prose
- Truncated-empty fallback; **conversation history keeps the raw output**
- History denoising works on a strict `deepcopy` — persisted history is never mutated in place

### 4. Session isolation & background bypass (`core/guard.py`)
- Per-`unified_msg_origin` toggles and preset bindings, persisted
- Auto-bypasses summarization / memory extraction / MVU variable updates / structured JSON
  background requests — no RP prompt injection into utility tasks

### Remote access (server deployments)

The panel listens on `127.0.0.1` only by default, so a browser on your own machine cannot
reach it on a remote server. Two options:

1. **Public access**: set `webui_host` to `0.0.0.0` in the plugin config and reload the
   plugin → open the port in your cloud firewall/security group (default 6186) → open
   `http://SERVER_IP:6186`. When binding a non-loopback address without a token, a random
   token is generated and printed to the AstrBot log (set a fixed `webui_token` instead).
2. **SSH tunnel (safer, no port exposed)**: `ssh -L 6186:127.0.0.1:6186 user@server`, then
   open `http://127.0.0.1:6186` locally.

`/stpreset webui` in any chat shows the runtime status; the token is displayed to admins only.

## 📦 Install

- **From repository (recommended)**: WebUI → Plugins → Install from repository →
  `https://github.com/guozichaolh/astrbot_plugin_st_preset`
- **ZIP upload**: grab the release asset zip → WebUI → Install from ZIP

The `regex` dependency installs automatically on first load (requirements.txt; without it the
plugin degrades to stdlib regex and reports affected scripts in `/stpreset info`).

## 🚀 Commands

```
/stpreset list                    list presets
/stpreset use <name>              bind & enable for this session
/stpreset toggle [on|off]         toggle injection
/stpreset status                  session status
/stpreset info [name]             entries / sampling / regex diagnostics
/stpreset reload                  rescan preset directories
/stpreset import [url]            import a preset (send a link, or the JSON file next)
/stpreset card                    bind a character card (JSON/PNG); /stpreset cardoff clears
/stpreset params [apply|restore]  view / write (admin) / restore sampling params
```

> Aliases: `/preset`, `/预设`, `/tavern` are equivalent to `/stpreset`.

## 🧪 Offline tests

```bash
python -X utf8 tests/test_compiler.py     # architecture suite (11 tests)
python -X utf8 tests/test_merged.py       # merged-feature suite (10 tests, real presets)
python -m unittest discover -s tests -v   # everything
```

## 📄 Disclaimer

This project only provides prompt-orchestration capability and **contains and distributes no
SillyTavern presets or character cards**; preset names mentioned above are referenced solely
to describe compatibility and remain the property of their respective authors. Obtain presets
lawfully on your own, and comply with your model provider's terms of service and applicable
laws.
