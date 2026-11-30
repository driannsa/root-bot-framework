# Security policy

## Reporting a vulnerability

Report vulnerabilities privately through GitHub's private
vulnerability reporting:

https://github.com/driannsa/root-bot-framework/security/advisories/new

> Maintainer note: private vulnerability reporting must be
> enabled once in the repository settings (Settings, then
> Security, then "Private vulnerability reporting") before the
> link above accepts reports. Until it is enabled, contact the
> maintainer privately through GitHub instead.

Do not open a public issue for a vulnerability, and do not
include anyone's Root token, Lavalink password, or other
credentials in a report. A report should contain the framework
version, the affected surface, and steps to reproduce.
Reports are handled on a best-effort basis by a single
maintainer: there is no SLA for acknowledgement, triage, or
a fix.

## What counts

In scope, in rough priority order:

- Ways for a playback URL or other remote input to make the
  bot connect somewhere it should not (the SSRF policy in the
  URL fetcher is a security boundary).
- Ways for a chat message or plugin input to leak the bot's
  token or other registered secrets into logs or replies.
- Ways for one community's users to affect another community
  through the bot (settings, queues, voice).
- Authentication or authorization confusion in command
  handling (owner-only commands, cooldowns, the voice gate).

Out of scope:

- Plugins misbehaving. Plugins are trusted operator code
  (ADR-009): they run unsandboxed in the bot's process by
  design, so a malicious plugin is a deployment problem, not
  a framework vulnerability.
- Root's own service and clients. Report those to Root.
- The bot account being banned for running a bot. That risk
  is documented in the README's risk section; it is a terms
  risk, not a software vulnerability.

## The security model in one paragraph

The bot runs as a normal Root user account (use a throwaway
alt, never your main) whose Bearer token is a full login for
that account. The framework treats the token as a secret end
to end: masked in configuration objects, redacted from logs,
and never sent anywhere except Root's API. Keep it that way
when you deploy: environment or `.env` only, never committed,
never shared.

## Supported versions

This project is pre-1.0. Only the latest 0.x release line is
supported: security fixes land there and nowhere else; older
lines are not patched. Under the light stability promise, a
security fix may ship in a patch release, and anything that
must break the API to be safe is called out in the changelog.
