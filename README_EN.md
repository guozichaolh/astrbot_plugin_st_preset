<div align="center">

# astrbot_plugin_st_preset

**SillyTavern preset migration for AstrBot**

[简体中文](README.md) | [English](README_EN.md)

For AstrBot (v3.4.21+ / v4.x) · Current version 2.3.0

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

## 🖥 Console (embedded in the AstrBot dashboard — one click away)

After installing the plugin, open **AstrBot WebUI → Plugins → this plugin's detail →
"预设控制台" (Preset Console)** — no separate port, no token, no firewall changes:
authentication rides on your dashboard login session.

- Presets: list / upload / delete / **per-entry enable toggles** (written back to a
  user-side copy of the preset)
- **Three-segment compile preview** (pre_persona / post_persona / post_history +
  @D depth injection list)
- Session bindings & character cards, cleaner & regex sandbox playground
- Runtime config editing, one-click sampling-param apply/restore into the provider's
  `custom_extra_body`

`/stpreset webui` in any chat shows the entry status.

### Standalone port service (optional, off by default)

To access the console outside the dashboard, enable `webui_enabled` in the plugin config;
the service then listens on `127.0.0.1:6186` (set `webui_host` to `0.0.0.0` for public
access — a random token is auto-generated and printed to the log when binding a
non-loopback address without `webui_token`; remember to open the port in your cloud
firewall). `/stpreset webui` shows the runtime status.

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
