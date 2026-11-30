---
title: "Troubleshooting: RootBot"
description: "Fix the common RootBot failures: dead session tokens and poll errors, YouTube bot checks and SABR streams, OAuth problems, and the in-voice command gate."
---

# Troubleshooting

## The log fills with poll errors

**Symptom:** `serve: poll error: …` repeating in `serve.log`; commands
stop being answered; `GetSelf` fails.

**Usual cause:** the Bearer token died. Token lifetime is unknown, and
logging out of the alt, changing its password, or "log out all devices"
revokes it immediately. There is no refresh flow, repeat the
[Token Capture](/guide/token-capture) and replace `ROOT_TOKEN` in
`.env`, then restart the bot:

```bash
systemctl restart rootbot-musicbot
```

Other causes to rule out: the VPS lost network egress (every API call
times out), or Root changed the API (the client is pre-1.0; field numbers
were mapped from client 0.9.167 and may need re-mapping after an update).

## `!play` can't find anything / search returns nothing

**Symptom:** "Could not find that track." for every query.

Check Lavalink first:

```bash
curl -H "Authorization: <password>" http://127.0.0.1:2333/v4/info
tail -50 <lavalink_dir>/lavalink.log
```

If `/v4/info` fails, Lavalink is down or the password the bot reads
(`LAVALINK_PASSWORD`, else the file named by `LAVALINK_PASSWORD_FILE`)
doesn't match `application.yml`. If neither variable is set at all,
the bot refuses to start with RB-E014; there is no default password
file. If Lavalink is up but tracks won't load, the YouTube
side is the problem, see the next two sections.

## Why not just yt-dlp? (bot-check and SABR background)

The bot's fallback path (yt-dlp) fails from a server for two separate,
stacked reasons:

1. **Bot-check on datacenter IPs.** Without cookies, YouTube answers
   "Sign in to confirm you're not a bot" for every client. The VPS's IP
   reputation is the problem, not the tool, the same request from a
   residential IP works.
2. **SABR forcing on cookie sessions.** With cookies the bot-check goes
   away, but some accounts are flagged so that web clients only receive
   **SABR** streams. yt-dlp cannot download SABR; the practical result is
   "only images are available", storyboard thumbnails and no audio
   formats, on every player client. PO tokens (e.g. via the bgutil
   provider) are generated and accepted, and the formats *still* come
   back URL-less.

The working route avoids both: Lavalink's youtube-source **TV client
with OAuth** (a burner account's refresh token, no browser cookies) gets
normal direct formats even from a datacenter IP. That is why the plugin
must be built from the commit carrying the PlayStation 4 user-agent TV
fix, see [Lavalink](/guide/lavalink).

## Lavalink OAuth problems

- **No device code in the log:** `oauth.enabled: true` must be set and
  `refreshToken` must be empty for the device flow to start.
- **Device code expired:** codes are short-lived; restart Lavalink and
  approve the new code promptly, signed in as the **burner** account.
- **"YouTube access token refreshed successfully" never appears** after
  pasting the refresh token: the token was pasted with quotes/whitespace
  issues, or it belongs to a different flow. Redo the device step and
  copy the token exactly as logged.
- **Tracks load but streams 403/empty:** the cipher server is part of
  playback. If the public demo cipher (`cipher.kikkia.dev`) is down or
  rate-limiting you, self-host yt-cipher and repoint `remoteCipher.url`.

## The bot ignores a community or channel

The bot only sees communities the **alt account is a member of**, and
only channels returned for them. If a community is missing from the
startup log, add/invite the alt there; the 60-second rescan picks it up
without a restart. If the startup log says `discovery=config`, the
`ListMine` call returned nothing and the bot is running on the
`config.json` fallback list, check the token and the log lines above
the startup line for the discovery error.

## Commands work, but the bot won't join voice

- `!play` answers **"Join a voice channel first, then !play."**, the
  follow-me presence check found the command author in no voice channel
  of that community. Sit in a voice channel *before* sending `!play`.
- **"Join my voice channel to control the bot."**, the bot is already
  playing and you are not in its voice channel. While it plays, commands
  (including picker digit replies) are only accepted from members of its
  channel. This gate fails open if the presence call itself errors.
- **Join hangs or the LiveKit signal times out:** the bot needs direct
  internet egress for LiveKit media. A host whose traffic only leaves
  through an HTTP proxy cannot join, the LiveKit SDK does not use the
  proxy for its signal socket.

## Chat API quirks worth knowing

- `MessageList` **requires limit 10–50**. Outside that range the server
  returns HTTP 200 with an empty body and `grpc-status: 3` ("Limit Must
  be between 10 and 50") in the response *headers*. The library clamps
  for you.
- Requests must **omit the context field**, sending it makes
  `MessageCreate`/`SessionCreate` return an empty error. The library
  already omits it; if you hand-roll calls, do the same.
- Messages have **no `created_at`**; ordering comes from time-ordered
  message ids and newest-first List responses. If the bot replays old
  commands after a restart, the seen-ID priming at startup is the thing
  to check.
