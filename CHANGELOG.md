# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Breaking changes

- `rootbot.voiceio.VoiceSession` gained a required `dropped` member (Phase 5 follow-ups). Custom `VoiceSession` implementations must add it: a read-only property that is `True` once the transport has reported a disconnect, so the bot can tell a dropped session from a healthy one.
- `BotConfig.token` is now a `rootbot.SecretStr` instead of a plain `str` (Phase 2). Reading the field back returns the masked wrapper; call `.reveal()` for the raw token. Passing a plain string when constructing `BotConfig` still works, and `load_token()` still returns a plain `str`.
