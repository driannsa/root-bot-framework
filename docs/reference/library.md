---
title: "Library Reference — rootbot"
description: "The rootbot Python library module by module: wire (protobuf and grpc-web framing), client, chat, voice and music — the public API the music bot is built on."
---

# Library Reference

The `rootbot` package is the reusable library. It contains no bot
commands — the music bot in `examples/musicbot/` is built only on what
is documented here. All modules use the standard library except
`voice.py`, which uses the LiveKit Python SDK (`livekit==1.3.0`).

## `rootbot.wire`

Minimal protobuf + grpc-web framing, and the GUID codec. Root GUIDs are
encoded as a message of two `fixed64` fields, each half being the
little-endian storage of the big-endian u64 of that GUID half.

| Function | Signature / behaviour |
| --- | --- |
| `varint(n)` | Encode an unsigned varint → `bytes`. |
| `tag(field, wire_type)` | Encode a field tag. |
| `field_varint(field, value)` | A varint field (wire type 0). |
| `field_bytes(field, data)` | A length-delimited field (wire type 2). |
| `field_fixed64(field, value)` | A fixed64 field (wire type 1), little-endian. |
| `guid_message(guid)` | Encode a GUID string as the two-fixed64 message. |
| `parse(buf)` | Decode a buffer → list of `(field_number, value)`; values are `int` for varints, `bytes` otherwise. |
| `try_parse(buf)` | `parse` that returns `None` instead of raising. |
| `find_field(buf, target)` | First length-delimited field with that number, searching nested messages recursively. |
| `find_varint(buf, target)` | First varint field with that number, also recursive. |
| `parse_guid(b)` | Decode a two-fixed64 message back to a GUID string, or `None`. |
| `grpc_frame(payload)` | Wrap a payload in a grpc-web data frame. |
| `grpc_deframe(data)` | Extract the data-frame payload from a grpc-web response body. |

## `rootbot.client`

`RootApi` — authenticated calls to `https://api.rootapp.com`.

```python
from rootbot.client import RootApi

api = RootApi(token)   # token: the account's Bearer token, no "Bearer " prefix
```

| Method | Behaviour |
| --- | --- |
| `call(service, method, payload)` | POST `root.<service>/<method>` with the grpc-web-framed payload and the Bearer header; returns the deframed response body (`bytes`). Raises on HTTP errors. |
| `get_self()` | `UserGrpcService/GetSelf` with an empty payload → raw response. |
| `self_id()` | The account's own user id (GUID string), parsed from `GetSelf` field 10, or `None`. |
| `list_communities()` | `CommunityGrpcService/ListMine` (empty request) → list of `{"id", "name"}` for every community the account belongs to. |
| `list_channels(community_id)` | `CommunityGrpcService/GetExtended` → list of `{"id", "name", "type", "members"}`. `type` is 1 (text) or 4 (voice); `members` is the list of user ids currently in the channel's voice (from `web_rtc_members`), empty for text channels. |
| `webrtc_members(community_id, container_id)` | `WebRtcGrpcService/List` — read-only presence: user ids currently in that voice channel. No join required. |
| `list_messages(container_id, community_id, limit=20)` | `v2.MessageGrpcService/List`, newest first. `limit` is clamped to 10–50 (server requirement). Returns `[{"id", "user_id", "content", "container_id", "user_name"}]`; `user_name` is only set when the author appears in the response's reference maps (mentions), otherwise `None`. |
| `send_message(container_id, community_id, text)` | `v2.MessageGrpcService/Create` (context field omitted, content as `StringValue`) → the new message's id, or `None`. |
| `session_create(community_id, container_id)` | `WebRtcGrpcService/SessionCreate` with `supports_v2=1` → `(backend, url, jwt)`: backend selector varint, LiveKit `wss://` URL, and the join JWT. |

## `rootbot.chat`

`ChatWatcher` — polling reader over a set of containers.

```python
from rootbot.chat import ChatWatcher

watcher = ChatWatcher(api, containers, self_id)
# containers: {container_id: community_id}
```

| Method | Behaviour |
| --- | --- |
| `prime()` | Fetch every watched container once and mark all existing message ids seen, so history never replays as commands. Returns the count primed. |
| `prime_container(container_id)` | Prime a single container; returns its message count. |
| `add_container(container_id, community_id)` | Start watching a container, priming it first. Returns the primed count. |
| `remove_container(container_id)` | Stop watching a container. |
| `poll()` | Fetch all containers and return fresh command messages, oldest first. A message counts as fresh when its id is unseen, it isn't from `self_id`, it has content, and the stripped text starts with `!` or is a single digit (picker replies). Each message dict gains a `community_id`. |
| `send(container_id, text)` | Send a message into a watched container (looks up its community). Returns the new message id. |

## `rootbot.voice`

`Player` — one LiveKit room connection publishing one audio track.
Audio format throughout: **48 kHz, mono, s16le PCM, 20 ms frames**
(960 samples). Module constants: `SAMPLE_RATE = 48000`,
`CHANNELS = 1`, `FRAME_MS = 20`, `SAMPLES_PER_FRAME = 960`.

```python
from rootbot.voice import Player

player = Player(url, jwt)   # url + jwt from RootApi.session_create()
await player.connect()
```

| Member | Behaviour |
| --- | --- |
| `connect()` | Join the room and publish a mic-source `LocalAudioTrack` fed by an internal `AudioSource`. |
| `play_process(proc)` | Pump a PCM-producing process (see `to_pcm`/`stream_*`) into the track, frame by frame, until its stdout ends or `stop_current()` kills it. Honours `paused` and `gain`. Resets the position clock at start. |
| `to_pcm(source_stdout)` | Wrap a byte stream in ffmpeg, decoding to the standard PCM format → `Popen`. |
| `stream_feed(feed_proc)` | Register an arbitrary producer process (e.g. a curl stream) as the feed and return its PCM pump process. |
| `stream_ytdlp(url)` | Start `yt-dlp -f bestaudio` for a URL (resolved next to the Python executable first, then `PATH`) and return its PCM pump process. |
| `set_paused(value)` | Pause/resume the pump. While paused, the pump stops reading, so the producer blocks on its pipe — position is preserved exactly. |
| `played_seconds()` | Pause-adjusted elapsed seconds for the current track. |
| `gain` | Float attribute (1.0 = 100%). Applied per frame via `scale_pcm` when ≠ 1.0. |
| `paused` | Bool attribute reflecting pause state. |
| `play_tone(seconds=10, freq=440)` | Publish a generated sine tone — the simplest end-to-end voice check. |
| `stop_current()` | Kill the pump and feed processes and clear pause state. |
| `disconnect()` | `stop_current()` plus leaving the room. |

`scale_pcm(data, gain)` — module-level helper: multiply s16le samples by
`gain`, clamping to int16 range.

## `rootbot.music`

YouTube/Lavalink helpers.

| Function / member | Behaviour |
| --- | --- |
| `youtube_id(url)` | Extract a video id from `youtu.be`, `watch`, `shorts`, `embed`, and `live` URLs, or `None`. |
| `info_track(track)` | Normalise a Lavalink track object → `{"title", "url", "duration", "author"}` (`duration` in ms), or `None` when it has no URI. |
| `Lavalink(base_url="http://127.0.0.1:2333", password=None, password_file="/root/lavalink/PASSWORD.txt")` | Client for one Lavalink server. |
| `Lavalink.from_env()` | Build from `LAVALINK_BASE` / `LAVALINK_PASSWORD_FILE` environment variables. |
| `password()` | Resolve the server password: constructor value → `LAVALINK_PASSWORD` env → password file → `""`. |
| `available()` | True when a password resolved — i.e. Lavalink playback is usable. |
| `fetch(identifier)` | `GET /v4/loadtracks?identifier=…` with the password header → parsed JSON. |
| `resolve(query)` | Resolve a URL, video id, or search terms (terms become `ytsearch:`) → `(kind, tracks)` where kind is `"track"`, `"search"`, `"playlist"`, or `None`; tracks are normalised dicts. |
| `search(query, limit=5)` | First `limit` tracks from `resolve`. |
| `load(query)` | First track from `resolve`, or `None`. |
| `open_stream(video_id)` | Start `curl` against `<base>/youtube/stream/<videoId>` with the password header → `Popen` whose stdout is the audio byte stream, ready for `Player.stream_feed`. |
