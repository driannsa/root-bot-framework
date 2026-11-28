# rootbot — a headless bot framework for Root

A framework for building bots for Root (rootapp.com). It runs a normal
user account headlessly as a bot: Bearer-token auth over grpc-web, polled
text-chat commands, and LiveKit voice. A complete music bot built on the
framework is included as the reference example — the framework itself is
bot-agnostic.

## Architecture

- `rootbot/wire.py` — minimal protobuf + grpc-web framing, GUID codec.
- `rootbot/client.py` — `RootApi`: authenticated calls to api.rootapp.com
  (GetSelf, ListMine/GetExtended discovery, chat List/Create, voice
  presence, SessionCreate).
- `rootbot/chat.py` — `ChatWatcher`: polls every watched channel, primes a
  seen-ID set at startup, routes messages per community.
- `rootbot/voice.py` — `Player`: joins the LiveKit room from a
  SessionCreate reply and publishes a mic track fed by ffmpeg PCM, with
  pause and volume.
- `rootbot/music.py` — `Lavalink` client: track resolve/search and the
  audio stream endpoint of a Lavalink sidecar with the youtube-source
  plugin (direct YouTube access from a server IP does not work).
- `examples/musicbot/` — the music bot itself (serve loop + commands),
  written only against the library above.

## Prerequisites

- A Root **alt account** (throwaway, nothing paid attached — see limits).
- A Linux VPS (Ubuntu) with Python 3.11+, ffmpeg, Java 17+, curl.
- A **burner Google account** for the Lavalink YouTube OAuth step.
- The alt's Bearer token, captured once from the real client
  (see `deploy/capture/README.md`).

## Quickstart

1. Capture the token: follow `deploy/capture/README.md` (Proxifier +
   mitmproxy, system proxy OFF, CA in the user store, ~20 s in voice).
2. Configure: copy `.env.example` to `.env` and set `ROOT_TOKEN`; copy
   `config.example.json` to `examples/musicbot/config.json` (the ids are
   only a fallback — serve discovers the alt's communities automatically).
3. Set up Lavalink: see `deploy/lavalink/README.md` — build the
   youtube-source plugin jar, write `application.yml`, and do the one-time
   OAuth device-code approval with the burner account.
4. Deploy: `bash deploy/deploy.sh root@your-vps` (override the SSH command
   with `ROOTBOT_SSH=...` if plain ssh cannot reach the box). This installs
   a venv, systemd units for the bot and Lavalink, and starts both.
5. Run manually instead: `bash examples/musicbot/serve.sh`.

## Music bot commands

`!play <url or search>` (search shows a top-5 picker, playlists enqueue
whole), `!pause`, `!resume`, `!skip`, `!stop`, `!queue`, `!np`, `!vol
<0-100>`, `!loop <off|track|queue>`, `!shuffle` (smart, artist-spread),
`!autoplay` (YouTube Mix refill), `!remove <n>`, `!clear`, `!ping`,
`!help`. The bot joins the voice channel the command author is sitting in
(follow-me), only takes commands from members of its voice channel while
playing, and leaves after 5 idle minutes.

## Tests

`python3 tests/test_serve.py` — stubbed suite (no network, no LiveKit),
62 checks covering wire parsing of ListMine, watcher routing, follow-me,
shuffle, autoplay, cards, and the playback loop.

## Setting reference

`.env` (see `.env.example`): `ROOT_TOKEN` — the alt's session Bearer
token. `LAVALINK_PASSWORD` — Lavalink server password; if empty, read from
`LAVALINK_PASSWORD_FILE` (default `/root/lavalink/PASSWORD.txt`).
`LAVALINK_BASE` — Lavalink REST base (default `http://127.0.0.1:2333`).
`ROOTBOT_CONFIG` — explicit path to the bot config JSON.

`config.json` (see `config.example.json`): `community_id` / `container_id`
— home community and default voice channel, used as the join fallback and
as the discovery fallback seed. `communities` — fallback list of
`{id, name}` used only when API discovery returns nothing.

## Honest limits

- Root's Terms of Use ban reverse engineering and automated use. A
  bot-user account can be banned; use a throwaway alt with nothing paid
  attached, and never your main account.
- Bearer token lifetime is unknown (hours at least). When it dies the log
  fills with poll errors; recapture and replace `ROOT_TOKEN`.
- Chat is plain text only — a user account cannot send real embeds, so
  the bot formats embed-style text cards instead.
- Root is pre-1.0 and changes fast; field numbers in `client.py` come
  from the 0.9.167 client and may need re-mapping after updates.
