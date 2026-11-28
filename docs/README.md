---
title: "RootBot Framework — Headless Bot Framework for Root"
description: "A framework for building bots for Root: run a normal user account headlessly — chat commands, LiveKit voice, and more, with a complete music bot included as the reference example. No paid bot slot, no app store."
type: home
heroText: RootBot Framework
tagline: A framework for building bots for Root — run a normal user account headlessly, with a full music bot as the reference example. No bot slot required.
actions:
  - text: Get Started
    link: /guide/
    type: primary
  - text: How It Works
    link: /reference/architecture
    type: secondary
features:
  - title: No paid bot slot
    details: Root sells bot/app slots as paid "Cores". This framework skips the app store entirely — the bot is a regular user account driven over the same API the desktop client uses.
  - title: Token auth, like Discord
    details: One captured Bearer token is the whole login. The framework speaks grpc-web to api.rootapp.com with hand-rolled protobuf — no SDK, no browser, no client process.
  - title: Real voice via LiveKit
    details: A SessionCreate call returns a LiveKit room URL and JWT. The bot joins as a normal participant and publishes a mic track fed by ffmpeg-decoded PCM.
  - title: YouTube that actually works
    details: Direct YouTube access from a server IP is bot-checked and SABR-flagged. A Lavalink sidecar with the youtube-source plugin (TV client + OAuth) does all fetching instead.
  - title: Reference example — a complete music bot
    details: Queue, search picker, playlists, smart shuffle, autoplay, loop modes, follow-me voice joins, and TUI text cards — built only on the public library API, to show what the framework can do.
  - title: Multi-community by default
    details: The bot discovers every community the account belongs to (ListMine), watches all their channels, rescans every 60 seconds, and follows each command author into their own voice channel.
footer: Use a throwaway alt account only — Root's Terms of Use ban automated use. See the Limits page.
---

<div class="term-card">
  <div class="term-head"><span class="term-dot"></span> rootbot serve — live dashboard</div>
  <pre>+- MUSIC DASHBOARD --------------+
| Status: PLAYING                |
| Never Gonna Give You Up        |
| <span class="acc">&gt; 1:24 ======-------- 3:35</span>     |
+--------------------------------+
| Vol 100  Loop: off             |
| Autoplay: on                   |
+--------------------------------+
| Up next (3):                   |
| 1. Take On Me (3:45)           |
| 2. Africa (4:55)               |
+--------------------------------+</pre>
</div>
<p class="term-caption">The bot's entire interface: a pinned dashboard message it edits in place, rendered as ASCII because a user account cannot send real embeds.</p>

## Why this exists

Root markets itself as a Discord alternative with free cosmetics — but its
bot/app layer is paywalled. Installing an app or bot in a community costs a
**Core** (a monthly subscription per community level), and even a bot you
write yourself cannot be fully self-hosted: production installs run inside
Root's cloud and consume a paid slot.

This framework takes the other route. A normal user account can join voice
and send messages, so the framework drives one headlessly:

1. **Capture** the account's session Bearer token once, from the real
   client's own traffic ([Token Capture](/guide/token-capture)).
2. **Poll** chat over the same grpc-web API the client uses, and answer
   `!` commands.
3. **Join voice** by asking the API for a session — it hands back a
   LiveKit URL and JWT, exactly like it does for the desktop client.
4. **Play audio** by publishing an ffmpeg-fed mic track into the room.

The result is a bot that needs no Core, no app registration, and no client
process — just a token, a small Python service, and a Lavalink sidecar.

## Quickstart

```bash
# 1. Capture ROOT_TOKEN from the real client (Windows, one time)
#    -> see the Token Capture guide

# 2. Configure
cp .env.example .env            # set ROOT_TOKEN
cp config.example.json examples/musicbot/config.json

# 3. Set up Lavalink + the YouTube OAuth step (burner Google account)
#    -> see the Lavalink guide

# 4. Deploy to a Linux VPS (installs venv, systemd units, starts both)
bash deploy/deploy.sh root@your-vps
```

Then sit in any voice channel in a community the alt belongs to and type
`!play never gonna give you up` in chat.

Full walkthrough: [Getting Started](/guide/).
