# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Breaking changes

- Plugin contract v2 (Phase 6): `setup`/`teardown` are now async-only and receive a `PluginContext` instead of the Bot: `async def setup(self, ctx)`. Plugins written against the Phase 6 commits pushed earlier on 2026-11-29 (which passed the Bot and allowed sync setup) must be ported: register through `ctx.command`/`ctx.event`/`ctx.use`, send through `ctx.send`, spawn background work through `ctx.spawn`.
- `Bot.load_plugin` no longer accepts a `module` argument. Module-based loading happens only through `BotConfig.plugins` and `Bot.load_config_plugins`; only configured plugins can be reloaded, and plugins loaded as objects cannot be reloaded at all.
- Plugins must now declare `api_version` (equal to `rootbot.PLUGIN_API_VERSION`, currently 1) and a non-empty `requires_framework`. `requires_framework` is evaluated as a PEP 440 specifier with the `packaging` library, which is now the framework's one runtime dependency; the previous hand-rolled range syntax is gone.
- `PluginInfo.state` is now a `PluginState` string enum (`loading`/`loaded`/`failed`) instead of a plain string, and `PluginInfo` gained an `error` field.
- `rootbot.voiceio.VoiceSession` gained a required `dropped` member (Phase 5 follow-ups). Custom `VoiceSession` implementations must add it: a read-only property that is `True` once the transport has reported a disconnect, so the bot can tell a dropped session from a healthy one.
- `BotConfig.token` is now a `rootbot.SecretStr` instead of a plain `str` (Phase 2). Reading the field back returns the masked wrapper; call `.reveal()` for the raw token. Passing a plain string when constructing `BotConfig` still works, and `load_token()` still returns a plain `str`.

### Added

- `rootbot.diagnostics`: the setup error table (`SETUP_ERRORS`, IDs RB-E001 to RB-E013) as the single source of truth for setup failures, the `SetupError` exception, and `run_preflight()`, which evaluates the locally checkable entries (token presence, config validity, ffmpeg on PATH, Python version) in table order and fails fast with the table's ID-carrying message. The guide troubleshooting page will be generated from this table.
- `rootbot.deprecation`: `RootBotDeprecationWarning` and `warn_deprecated()` implementing the Q4 light stability promise (a deprecation names its replacement and removal version), `enable_deprecation_logging()` to surface the warnings through logging, and config-key aliases: `BotConfig` loading now applies `CONFIG_KEY_ALIASES` so a renamed key keeps working for one release with a warning.
- Project basics: a risk section at the top of the README (throwaway account, token handling, YouTube terms, the live-stream limitation), `SECURITY.md` (private vulnerability reporting via GitHub), GitHub issue templates, and `CONTRIBUTING.md`.
- `rootbot.plugins.PluginContext`: the narrow facade plugins are handed (registration, send, settings, namespaced `PluginStorage`, clock, logger, tracked `spawn`), plus `PLUGIN_API_VERSION` and `PluginState`, all exported from the top level.
- Plugin context completion (pre-release item 3, additive; `PLUGIN_API_VERSION` stays 1): `PluginContext.pin()` (pin a message the plugin owns, scoped like `edit`), `PluginContext.adopt_recent_messages()` (recover the bot's own earlier messages in a container and adopt their ids for `edit`/`pin`: the restart case), `PluginContext.self_id` (the bot account's user id, once the session is established), `PluginContext.channels()` (a read-only snapshot of a community's channels), and `VoiceFacade.find_member()` (the bounded follow-me presence scan, capped at `MAX_VOICE_CHANNEL_SCAN` = 64 voice channels). Message ownership is now a documented contract in the plugin guide. The music plugin's two documented exceptions are removed: its dashboard (adopt, pin, edit) and its follow-me discovery now go entirely through the plugin context, and its constructor takes only its config plus the test-only voice backend injection.
- New plugin errors: `PluginSetupError`, `PluginConflictError` (command/alias collisions fail the load, naming the command and both plugins), and `PluginTimeoutError` (setup/teardown bounded by the new `BotConfig.plugin_setup_timeout` / `plugin_teardown_timeout`).
- Reload hardening: reload names resolve only against the configured plugin list; reload purges the plugin's own `sys.modules` package prefix before re-importing; a failed reload leaves the plugin unloaded and marked failed with the error, ready to retry; unloading or reloading a plugin with loaded dependents is refused with `PluginDependencyError` listing them.
- Per-community plugin disable now also hides the plugin's commands from that community's help (commands, event handlers and middleware were already gated).

### Changed

- Internal layout restructured: the implementation now lives under `rootbot.core` (bot, client, wire, chat, cache, models) and `rootbot.voice` (session, player, fetch). The historical paths `rootbot.bot`, `rootbot.client`, `rootbot.cache`, `rootbot.models`, `rootbot.voiceio` and `rootbot.voice` remain importable as compatibility shims re-exporting the same surface, scheduled for removal at the next minor bump; `rootbot.wire`, `rootbot.chat` and `rootbot.urlfetch` moved without shims and are reachable only at their new paths. No public name or behaviour changed.
