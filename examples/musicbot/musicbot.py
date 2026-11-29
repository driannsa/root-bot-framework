import asyncio
import contextlib
import functools
import json
import os
import random
import sys
import time

from rootbot.bot import Bot
from rootbot.client import RetryPolicy, RootApi
from rootbot.config import BotConfig, load_token
from rootbot.errors import TokenMissingError
from rootbot.models import Message
from rootbot.music import Lavalink, clean_query, youtube_id
from rootbot.voice import Player
from rootbot.voiceio import PlaybackState, TrackProvider, require_ffmpeg

lavalink: TrackProvider = Lavalink.from_env()


def lavalink_resolve(query):
    return lavalink.resolve(query)


def lavalink_search(query, limit=5):
    return lavalink.search(query, limit)


def open_stream(player, url, seek=0):
    video_id = youtube_id(url)
    if video_id and lavalink.available():
        return player.stream_feed(lavalink.open_stream(video_id), seek=seek)
    return player.stream_ytdlp(url, seek=seek)


def _serialized(fn):
    """Run a ServeBot command under the bot's queue lock.

    Queue mutations take effect in the order the commands were
    issued, and two mutations never interleave at an await. The
    playback loop takes the same lock around its track-start
    section, so a track cannot start between a stop's queue clear
    and its interrupt either.

    !play and the search pick do NOT use this decorator: resolving
    a track is slow I/O and holding the lock across it serialized
    every later command behind the resolve (a !stop waited for a
    slow search). They resolve outside the lock instead and land
    the enqueue through ServeBot._finish_play, guarded by the
    queue generation that !stop and !clear bump.
    """

    @functools.wraps(fn)
    async def wrapper(self, *args, **kwargs):
        async with self._queue_lock_for_loop():
            return await fn(self, *args, **kwargs)

    return wrapper


HELP_TEXT = (
    "Commands: !play <url or search>, !pause, !resume, !skip, !stop, !queue, "
    "!np, !vol <0-100>, !loop <off|track|queue>, !shuffle, !autoplay, "
    "!remove <n>, !clear, !ping, !help"
)
PROVIDER_DOWN_REPLY = "Could not reach the music service. Try again in a bit."
PLAY_CANCELLED_REPLY = (
    "Play cancelled: the queue was stopped or cleared while that was loading."
)
VOICE_DROP_REPLY = (
    "Lost the voice connection and could not reconnect. "
    "The queue is kept; use !play to restart playback."
)
IDLE_LEAVE_SECONDS = 300
# Voice reconnect (Phase 5 follow-up): bounded attempts, delays from
# the framework's full-jitter policy (base 1s doubling, capped 30s),
# slept on the bot's Clock so tests advance them deterministically.
RECONNECT_MAX_ATTEMPTS = 5
RECONNECT_POLICY = RetryPolicy(
    max_attempts=RECONNECT_MAX_ATTEMPTS, base_delay=1.0, max_delay=30.0
)
VOICE_WATCHDOG_SECONDS = 5.0
PICK_TIMEOUT_SECONDS = 60
RESCAN_SECONDS = 60
AUTOPLAY_REFILL = 5
HISTORY_KEEP = 50
RECENT_FILTER = 10
DASHBOARD_MARKER = "music dashboard"
DASHBOARD_MIN_EDIT_SECONDS = 10
BOX_WIDTH = 34


def load_cfg():
    candidates = []
    if os.environ.get("ROOTBOT_CONFIG"):
        candidates.append(os.environ["ROOTBOT_CONFIG"])
    here = os.path.dirname(__file__)
    candidates.append(os.path.join(here, "config.json"))
    candidates.append(os.path.join(here, "..", "..", "config.json"))
    for path in candidates:
        if os.path.exists(path):
            return json.load(open(path))
    raise FileNotFoundError("config.json not found; copy config.example.json first")


async def run_blocking(fn, *args):
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, fn, *args)


def fmt_time(seconds):
    if seconds is None:
        return "--:--"
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


def progress_bar(elapsed, total):
    if not total:
        return "-" * 10
    filled = round(10 * elapsed / total)
    filled = max(0, min(10, filled))
    return "=" * filled + "-" * (10 - filled)


def fit_text(text, width):
    text = str(text)
    if len(text) > width:
        return text[: width - 3] + "..."
    return text + " " * (width - len(text))


def box_top(title):
    line = "+- " + fit_text(title, BOX_WIDTH - 8).rstrip() + " "
    return line + "-" * (BOX_WIDTH - len(line) - 1) + "+"


def box_row(text):
    return "| " + fit_text(text, BOX_WIDTH - 4) + " |"


def box_sep():
    return "+" + "-" * (BOX_WIDTH - 2) + "+"


def fenced_box(lines):
    return "```\n" + "\n".join(lines) + "\n```"


def smart_shuffle(items, avoid_first=None):
    remaining = list(items)
    result = []
    last_author = avoid_first
    while remaining:
        counts = {}
        for it in remaining:
            author = it.get("author")
            counts[author] = counts.get(author, 0) + 1
        candidates = [it for it in remaining if it.get("author") != last_author]
        if not candidates:
            candidates = remaining
        pick = max(candidates, key=lambda it: counts[it.get("author")])
        remaining.remove(pick)
        result.append(pick)
        last_author = pick.get("author")
    return result


class MusicPlugin:
    """The music bot as a plugin (Std section 4).

    ServeBot is assembled by loading this plugin through the
    framework's plugin contract, so everything it registers is
    attributed to "music": it can be inspected, disabled per
    community, and unloaded, exactly like any other plugin. The
    plugin is constructed with the ServeBot it assembles: under
    contract v2 a plugin's lifecycle methods receive only the
    narrow PluginContext, so a first-party assembly plugin holds
    its host directly.

    Teardown follows the owner's reload decision (2026-11-29):
    stop playback, leave voice, and leave no tasks behind. The
    framework removes the plugin's handlers; teardown stops the
    playback machinery the bot itself owns.
    """

    name = "music"
    version = "1.0.0"
    api_version = 1
    requires_framework = ">=0.2,<0.3"
    dependencies = ()

    def __init__(self, host):
        self._host = host

    async def setup(self, ctx):
        self._host._register_framework(ctx)

    async def teardown(self, ctx):
        bot = self._host
        bot.interrupted = True
        if bot.player is not None:
            bot.player.stop_current()
        # The playback loop's exit path leaves voice itself when
        # leave_now is set; without it, it would schedule an idle
        # leave and linger as a task after the plugin is gone.
        bot.leave_now = True
        bot.cancel_idle()
        if bot._reconnect_task is not None:
            bot._reconnect_task.cancel()
            bot._reconnect_task = None
        play_task = bot.play_task
        if play_task is not None:
            play_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await play_task
        await bot.leave_voice()
        bot.current = None
        bot.picks.clear()


class ServeBot(Bot):
    def __init__(self, api, cfg):
        super().__init__(
            api=api,
            config=BotConfig(
                prefix="!",
                community_id=cfg.get("community_id"),
                container_id=cfg.get("container_id"),
                communities=cfg.get("communities") or [],
            ),
        )
        self.cfg = cfg
        self.queue = []
        self.player = None
        self.current = None
        self.play_task = None
        self.voice_community = None
        self.loop_mode = "off"
        self.volume = 100
        self.interrupted = False
        self.leave_now = False
        self.picks = {}
        self.idle_task = None
        self.voice_container = None
        self.pending_voice = None
        self.autoplay = False
        self.history = []
        self.dashboard_id = None
        self.dashboard_container = None
        self.dashboard_pinned = False
        self.dashboard_last_content = None
        self.dashboard_last_edit = 0
        self._reconnect_rand = random.random
        self._watchdog_last = 0.0
        self._voice_seen_connected = False
        self._reconnect_task = None
        self._queue_lock = None
        self._queue_lock_loop = None
        self._queue_generation = 0
        # The bot is assembled through the plugin contract: loading
        # MusicPlugin runs the registration with "music" as the
        # attribution scope. Its setup is registration-only
        # bookkeeping through the PluginContext, so the sync loader
        # can drive the (async-only) setup during __init__, before
        # any event loop exists.
        self._load_plugin_sync(MusicPlugin(self))

    def _register_framework(self, fw):
        # fw is the MusicPlugin's PluginContext: every registration
        # below is attributed to "music" by the framework.

        @fw.event
        async def on_ready(bot):
            await self.setup_dashboard()

        @fw.event
        async def on_tick(bot):
            await self.refresh_dashboard()
            await self.voice_watchdog()

        @fw.event
        async def on_message(message):
            text = (message.content or "").strip()
            if len(text) == 1 and text.isdigit():
                if await self.gate(message):
                    await self.handle_pick(message, text)

        @fw.before_dispatch
        async def _gate(ctx):
            return await self.gate(ctx.message)

        @fw.after_dispatch
        async def _dashboard(ctx):
            await self.refresh_dashboard()

        @fw.command("ping")
        async def _ping(ctx):
            await ctx.reply("pong")

        @fw.command("help")
        async def _help(ctx):
            await ctx.reply(HELP_TEXT)

        @fw.command("play")
        async def _play(ctx):
            await self.cmd_play(ctx.message, ctx.args)

        @fw.command("pause")
        async def _pause(ctx):
            await self.cmd_pause(ctx.message)

        @fw.command("resume")
        async def _resume(ctx):
            await self.cmd_resume(ctx.message)

        @fw.command("skip")
        async def _skip(ctx):
            await self.cmd_skip(ctx.message)

        @fw.command("stop")
        async def _stop(ctx):
            await self.cmd_stop(ctx.message)

        @fw.command("queue")
        async def _queue(ctx):
            await self.cmd_queue(ctx.message)

        @fw.command("np")
        async def _np(ctx):
            await self.cmd_np(ctx.message)

        @fw.command("vol")
        async def _vol(ctx):
            await self.cmd_vol(ctx.message, ctx.args)

        @fw.command("loop")
        async def _loop(ctx):
            await self.cmd_loop(ctx.message, ctx.args)

        @fw.command("shuffle")
        async def _shuffle(ctx):
            await self.cmd_shuffle(ctx.message)

        @fw.command("autoplay")
        async def _autoplay(ctx):
            await self.cmd_autoplay(ctx.message, ctx.args)

        @fw.command("remove")
        async def _remove(ctx):
            await self.cmd_remove(ctx.message, ctx.args)

        @fw.command("clear")
        async def _clear(ctx):
            await self.cmd_clear(ctx.message)

    async def say(self, container_id, text):
        await run_blocking(self.watcher.send, container_id, text)

    @property
    def playback_state(self):
        """The typed playback state (Std section 31), derived from
        the one writer of each piece: the playback loop owns
        ``current``, the player owns ``paused``."""
        if self.current is None:
            return PlaybackState.IDLE
        if self.player is not None and self.player.paused:
            return PlaybackState.PAUSED
        return PlaybackState.PLAYING

    def progress_row(self, item, elapsed, paused=False):
        total = item["duration"] / 1000 if item.get("duration") else None
        marker = "||" if paused else ">"
        return (
            f"{marker} {fmt_time(elapsed)} "
            f"{progress_bar(elapsed, total)} {fmt_time(total)}"
        )

    def np_card(self, item, elapsed):
        paused = self.playback_state is PlaybackState.PAUSED
        lines = [
            box_top("NOW PLAYING"),
            box_row(item["title"]),
            box_sep(),
            box_row(self.progress_row(item, elapsed, paused)),
            box_row(f"Vol {self.volume}  Queue: {len(self.queue)}"),
            box_sep(),
        ]
        return fenced_box(lines)

    def dashboard_target(self):
        cid = os.environ.get("ROOTBOT_DASHBOARD_CHANNEL") or self.cfg.get(
            "dashboard_container_id"
        )
        if not cid:
            return None
        community_id = self.container_map().get(cid)
        if community_id is None:
            return None
        return cid, community_id

    def render_dashboard(self):
        lines = [box_top("MUSIC DASHBOARD")]
        if self.current:
            state = self.playback_state
            lines.append(box_row("Status: " + state.value.upper()))
            lines.append(box_row(self.current["title"]))
            elapsed = self.player.played_seconds() if self.player else 0
            lines.append(
                box_row(
                    self.progress_row(
                        self.current, elapsed, state is PlaybackState.PAUSED
                    )
                )
            )
        else:
            lines.append(box_row("Status: IDLE"))
            lines.append(box_row("Nothing playing"))
            lines.append(box_row("!play <song> to start"))
        lines.append(box_sep())
        lines.append(box_row(f"Vol {self.volume}  Loop: {self.loop_mode}"))
        autoplay = "on" if self.autoplay else "off"
        lines.append(box_row(f"Autoplay: {autoplay}"))
        lines.append(box_sep())
        if self.queue:
            lines.append(box_row(f"Up next ({len(self.queue)}):"))
            for i, item in enumerate(self.queue[:5], 1):
                dur = item["duration"] / 1000 if item.get("duration") else None
                lines.append(box_row(f"{i}. {item['title']} ({fmt_time(dur)})"))
            if len(self.queue) > 5:
                lines.append(box_row(f"...and {len(self.queue) - 5} more"))
        else:
            lines.append(box_row("Queue: empty"))
        lines.append(box_sep())
        lines.append(box_row("!play !pause !skip !queue"))
        lines.append(box_row("!help for all commands"))
        lines.append(box_sep())
        return fenced_box(lines)

    async def setup_dashboard(self):
        target = self.dashboard_target()
        if not target:
            print("serve: dashboard disabled (no channel configured/found)", flush=True)
            return
        cid, _community_id = target
        self.dashboard_container = cid
        try:
            recent = await run_blocking(self.watcher.fetch, cid, 50)
        except Exception as e:
            print("serve: dashboard fetch error:", repr(e), flush=True)
            return
        for m in recent:
            content = m.get("content") or ""
            if m["user_id"] == self.self_id and DASHBOARD_MARKER in content.lower():
                self.dashboard_id = m["id"]
                break
        if self.dashboard_id:
            print(f"serve: dashboard adopted message {self.dashboard_id}", flush=True)
            await self.refresh_dashboard(force=True)
            return
        content = self.render_dashboard()
        try:
            mid = await run_blocking(self.watcher.send, cid, content)
        except Exception as e:
            print("serve: dashboard create error:", repr(e), flush=True)
            return
        if not mid:
            print("serve: dashboard create returned no message id", flush=True)
            return
        self.dashboard_id = mid
        self.dashboard_last_content = content
        self.dashboard_last_edit = time.time()
        print(f"serve: dashboard created message {mid}", flush=True)
        try:
            await run_blocking(self.watcher.pin, cid, mid)
            self.dashboard_pinned = True
            print("serve: dashboard pinned", flush=True)
        except Exception as e:
            print(
                "serve: dashboard pin failed (continuing unpinned):",
                repr(e),
                flush=True,
            )

    async def refresh_dashboard(self, force=False):
        if not self.dashboard_id or not self.dashboard_container:
            return
        content = self.render_dashboard()
        if content == self.dashboard_last_content:
            return
        now = time.time()
        if not force and now - self.dashboard_last_edit < DASHBOARD_MIN_EDIT_SECONDS:
            return
        try:
            await run_blocking(
                self.watcher.edit,
                self.dashboard_container,
                self.dashboard_id,
                content,
            )
        except Exception as e:
            print("serve: dashboard edit error:", repr(e), flush=True)
            return
        self.dashboard_last_content = content
        self.dashboard_last_edit = now

    def voice_channels(self, community_id):
        comm = self.communities.get(community_id) or {}
        return [ch for ch in comm.get("channels", []) if ch.get("type") == 4]

    def find_author_voice(self, user_id, community_id):
        for ch in self.voice_channels(community_id):
            try:
                members = self.api.webrtc_members(community_id, ch["id"])
            except Exception as e:
                print("serve: presence error:", repr(e), flush=True)
                continue
            if user_id in members:
                return ch["id"]
        return None

    async def prepare_voice(self, msg):
        if self.player:
            return True
        target = await run_blocking(
            self.find_author_voice, msg["user_id"], msg["community_id"]
        )
        if not target:
            await self.say(
                msg["container_id"], "Join a voice channel first, then !play."
            )
            return False
        self.pending_voice = (msg["community_id"], target)
        return True

    async def gate(self, msg):
        if not self.player or not self.voice_container:
            return True
        try:
            members = await run_blocking(
                self.api.webrtc_members, self.voice_community, self.voice_container
            )
        except Exception as e:
            print("serve: gate presence error:", repr(e), flush=True)
            return True
        if msg["user_id"] in members:
            return True
        await self.say(msg["container_id"], "Join my voice channel to control the bot.")
        return False

    async def ensure_voice(self):
        if self.player:
            return
        if self.pending_voice:
            community_id, target = self.pending_voice
            self.pending_voice = None
        else:
            community_id, target = self.cfg["community_id"], self.cfg["container_id"]
        backend, url, jwt = await run_blocking(
            self.api.session_create, community_id, target
        )
        player = Player(url, jwt)
        player.gain = self.volume / 100.0
        try:
            await player.connect()
        except Exception:
            # Never leave a half-connected player behind: a set
            # player means "voice is ready" everywhere else
            # (prepare_voice, the gate, playback), so a failed join
            # must clear the slot before the error propagates.
            with contextlib.suppress(Exception):
                await player.disconnect()
            raise
        self.player = player
        self.voice_container = target
        self.voice_community = community_id
        print(f"serve: joined voice room {target}", flush=True)

    async def leave_voice(self):
        if self.player:
            await self.player.disconnect()
            self.player = None
            self.voice_container = None
            self.voice_community = None
            print("serve: left voice room", flush=True)

    def voice_dropped(self):
        """True when a voice session exists but its transport died.

        The signal is the player's ``dropped`` flag (set by the
        LiveKit room's disconnect event); players without one read
        as never dropped.
        """
        return self.player is not None and bool(getattr(self.player, "dropped", False))

    async def reconnect_voice(self, notify_container=None):
        """Rejoin the current voice room after a transport drop.

        The dead player is torn down first (disconnect stops and
        reaps its processes), and each attempt goes through
        ensure_voice, so a failed attempt never installs a
        half-connected player. Attempts are bounded
        (RECONNECT_MAX_ATTEMPTS) with the framework's full-jitter
        backoff slept on the bot's Clock. Returns True on success.

        On exhaustion the voice state is cleared and the bot goes
        idle; the queue is kept, and when ``notify_container`` is
        given the failure is reported there. Playback state is not
        touched: resuming the current track is the playback loop's
        job, using the position it tracked.
        """
        community_id, target = self.voice_community, self.voice_container
        if self.player is not None:
            with contextlib.suppress(Exception):
                await self.player.disconnect()
            self.player = None
        if not community_id or not target:
            return False
        for attempt in range(1, RECONNECT_MAX_ATTEMPTS + 1):
            if self.leave_now:
                break
            self.pending_voice = (community_id, target)
            try:
                await self.ensure_voice()
            except Exception as e:
                print(
                    f"serve: voice reconnect attempt {attempt} failed: {e!r}",
                    flush=True,
                )
            if self.player is not None and self.player.connected:
                print("serve: voice reconnected", flush=True)
                return True
            if attempt < RECONNECT_MAX_ATTEMPTS:
                delay = RECONNECT_POLICY.delay_for(attempt, self._reconnect_rand)
                await self.clock.sleep(delay)
        self.voice_container = None
        self.voice_community = None
        if notify_container:
            await self.say(notify_container, VOICE_DROP_REPLY)
        return False

    async def voice_watchdog(self):
        """One watchdog step: notice a dead session while idle.

        Runs from on_tick, gated to one liveness check per
        VOICE_WATCHDOG_SECONDS of bot-clock time. A drop is the
        player's ``dropped`` flag, or ``connected`` having flipped
        to False since a previous check saw it up (the silent case,
        where the transport fired no event). Drops during playback
        belong to the playback loop, which owns the resume; the
        watchdog covers the idle session, where nothing else is
        looking at the player. Idle-drop rule: try to reconnect
        (bounded, via reconnect_voice, in the background so the
        tick never blocks); on failure the voice state is cleared
        and the next !play rejoins from scratch.
        """
        now = self.clock.monotonic()
        if now - self._watchdog_last < VOICE_WATCHDOG_SECONDS:
            return
        self._watchdog_last = now
        player = self.player
        if player is None:
            self._voice_seen_connected = False
            return
        if player.connected:
            self._voice_seen_connected = True
            return
        dropped = bool(getattr(player, "dropped", False)) or (
            self._voice_seen_connected
        )
        self._voice_seen_connected = False
        if (
            not dropped
            or self.play_task is not None
            or self._reconnect_task is not None
        ):
            return
        self._reconnect_task = asyncio.ensure_future(self._watchdog_reconnect())

    async def _watchdog_reconnect(self):
        try:
            await self.reconnect_voice()
        finally:
            self._reconnect_task = None

    def cancel_idle(self):
        if self.idle_task:
            self.idle_task.cancel()
            self.idle_task = None

    def autoplay_enabled(self):
        """Autoplay where the bot is playing: a stored per-community
        setting (T5.6) wins over the runtime !autoplay toggle; with
        nothing stored the toggle is the whole story, exactly as
        before Phase 5."""
        override = self.settings_for(self.voice_community).autoplay
        return self.autoplay if override is None else override

    def idle_leave_seconds(self):
        """Idle-leave delay: per-community override or the default."""
        override = self.settings_for(self.voice_community).idle_leave_seconds
        return IDLE_LEAVE_SECONDS if override is None else override

    async def idle_leave(self):
        try:
            await self.clock.sleep(self.idle_leave_seconds())
            if self.player and not self.current and not self.queue:
                await self.leave_voice()
                print("serve: idle auto-leave", flush=True)
        except asyncio.CancelledError:
            pass

    def schedule_idle_leave(self):
        self.cancel_idle()
        self.idle_task = asyncio.ensure_future(self.idle_leave())

    async def autoplay_refill(self):
        if not self.autoplay_enabled() or self.leave_now or not self.history:
            return False
        last = self.history[-1]
        video_id = youtube_id(last["url"])
        tracks = []
        if video_id:
            mix_url = f"https://www.youtube.com/watch?v={video_id}&list=RD{video_id}"
            try:
                _kind, tracks = await run_blocking(lavalink_resolve, mix_url)
            except Exception as e:
                print("serve: autoplay load error:", repr(e), flush=True)
                tracks = []
        recent = set()
        for item in self.history[-RECENT_FILTER:]:
            vid = youtube_id(item["url"])
            if vid:
                recent.add(vid)
        fresh = []
        for track in tracks:
            vid = youtube_id(track["url"])
            if vid and vid not in recent:
                recent.add(vid)
                fresh.append(track)
            if len(fresh) >= AUTOPLAY_REFILL:
                break
        if not fresh:
            await self.say(last["container_id"], "Autoplay: no related tracks found.")
            return False
        msg = {"container_id": last["container_id"]}
        for track in fresh:
            self.queue.append(self.make_item(track, msg))
        await self.say(last["container_id"], "Autoplay: queued related tracks")
        return True

    def _queue_lock_for_loop(self):
        """The lock serializing queue mutations and playback starts.

        Created lazily per event loop: asyncio locks bind to the
        loop that first waits on them, and tests drive one bot from
        several asyncio.run() calls. Production runs a single loop
        forever, so there the lock is created exactly once.
        """
        loop = asyncio.get_running_loop()
        if self._queue_lock is None or self._queue_lock_loop is not loop:
            self._queue_lock = asyncio.Lock()
            self._queue_lock_loop = loop
        return self._queue_lock

    async def _finish_play(self, msg, generation, apply, *, needs_voice=True):
        """Land a resolved play, unless a stop/clear superseded it.

        ``generation`` is the queue generation the play started
        under, captured before resolving; ``apply`` performs the
        queue mutation (enqueue, playlist append, pick offer).
        Resolution happened outside the queue lock — it is slow
        I/O and must not serialize later commands behind it — so
        the generation is checked twice: once before joining voice
        (a superseded play does not join), and again under the
        queue lock around ``apply`` itself, which makes the check
        and the mutation atomic against the stop/clear that bumps
        the generation under the same lock. A superseded play is
        discarded with a reply: never enqueued, never started.
        """
        cid = msg["container_id"]
        if generation != self._queue_generation:
            await self.say(cid, PLAY_CANCELLED_REPLY)
            return
        if needs_voice and not await self.prepare_voice(msg):
            return
        async with self._queue_lock_for_loop():
            if generation != self._queue_generation:
                stale = True
            else:
                stale = False
                await apply()
        if stale:
            await self.say(cid, PLAY_CANCELLED_REPLY)

    async def playback_loop(self):
        try:
            while True:
                # The track-start section takes the queue lock, so
                # it is atomic against the serialized commands: a
                # stop either lands before it (the queue it cleared
                # stays cleared and nothing starts) or after it
                # (the started track is there for the stop to
                # interrupt). Playback itself runs unlocked.
                async with self._queue_lock_for_loop():
                    if not self.queue:
                        if not await self.autoplay_refill():
                            break
                    item = self.queue.pop(0)
                    self.current = item
                    self.history.append(item)
                    self.history = self.history[-HISTORY_KEEP:]
                    await self.ensure_voice()
                    await self.say(item["container_id"], self.np_card(item, 0))
                duration_s = item["duration"] / 1000 if item.get("duration") else None
                dur_label = f"{duration_s:.0f}s" if duration_s else "unknown"
                print(
                    f"serve: track start: {item['title']} ({dur_label})",
                    flush=True,
                )
                while True:
                    resumed = False
                    offset = 0.0
                    played = 0.0
                    reason = "natural"
                    while True:
                        self.interrupted = False
                        proc = open_stream(self.player, item["url"], seek=offset)
                        try:
                            await self.player.play_process(proc)
                        except Exception:
                            if not self.voice_dropped():
                                raise
                            # The session died mid-track; handled
                            # below as a drop, not a stream error.
                        played = offset + self.player.last_elapsed
                        if self.voice_dropped():
                            # Session drop, not a track event: rejoin
                            # and resume this track at the position
                            # reached. The early-EOF resume budget
                            # below is a different mechanism and is
                            # not consumed by a drop.
                            if await self.reconnect_voice(
                                notify_container=item["container_id"]
                            ):
                                offset = played
                                continue
                            reason = "dropped"
                            break
                        if self.interrupted:
                            reason = "stopped" if self.leave_now else "skipped"
                            break
                        if duration_s and played < duration_s * 0.9 and not resumed:
                            resumed = True
                            offset = played
                            print(
                                f"serve: track early-eof: {item['title']} at "
                                f"{played:.0f}s of {dur_label}, resuming once",
                                flush=True,
                            )
                            continue
                        if duration_s and played < duration_s * 0.9:
                            reason = "early-eof"
                        break
                    print(
                        f"serve: track end: {item['title']} played "
                        f"{played:.0f}s of {dur_label} reason={reason}",
                        flush=True,
                    )
                    if reason in ("skipped", "stopped", "dropped"):
                        break
                    if self.loop_mode == "track":
                        continue
                    if self.loop_mode == "queue":
                        self.queue.append(item)
                    break
                self.current = None
        finally:
            self.current = None
            self.play_task = None
            if self.leave_now:
                self.leave_now = False
                await self.leave_voice()
            else:
                self.schedule_idle_leave()

    def kick_playback(self):
        self.cancel_idle()
        if not self.play_task:
            self.play_task = asyncio.ensure_future(self.playback_loop())

    def make_item(self, track, msg):
        return {
            "title": track["title"],
            "url": track["url"],
            "duration": track.get("duration"),
            "author": track.get("author"),
            "container_id": msg["container_id"],
        }

    async def enqueue(self, msg, track, announce=True):
        self.queue.append(self.make_item(track, msg))
        if announce and (self.current or len(self.queue) > 1):
            await self.say(
                msg["container_id"], f"Queued #{len(self.queue)}: {track['title']}"
            )
        self.kick_playback()

    async def cmd_play(self, msg, arg):
        cid = msg["container_id"]
        if not arg:
            await self.say(cid, "Usage: !play <youtube url or search terms>")
            return
        arg = clean_query(arg)
        # The queue generation this play starts under. Resolution
        # below runs outside the queue lock (slow I/O); if a !stop
        # or !clear lands while it runs, the generation moves and
        # _finish_play discards the result instead of resurrecting
        # playback the user just killed.
        generation = self._queue_generation
        if youtube_id(arg) or arg.startswith("http"):
            try:
                kind, tracks = await run_blocking(lavalink_resolve, arg)
            except Exception as e:
                print("serve: play resolve error:", repr(e), flush=True)
                await self.say(cid, PROVIDER_DOWN_REPLY)
                return
            if not tracks:
                await self.say(cid, "Could not find that track.")
                return
            if kind == "playlist":
                items = [self.make_item(track, msg) for track in tracks]

                async def apply_playlist():
                    for item in items:
                        self.queue.append(item)
                    await self.say(cid, f"Queued playlist: {len(tracks)} tracks")
                    self.kick_playback()

                await self._finish_play(msg, generation, apply_playlist)
            else:
                track = tracks[0]

                async def apply_track():
                    await self.enqueue(msg, track)

                await self._finish_play(msg, generation, apply_track)
            return
        try:
            results = await run_blocking(lavalink_search, arg, 5)
        except Exception as e:
            print("serve: play search error:", repr(e), flush=True)
            await self.say(cid, PROVIDER_DOWN_REPLY)
            return
        if not results:
            await self.say(cid, "Could not find that track.")
            return
        if len(results) == 1:
            track = results[0]

            async def apply_single():
                await self.enqueue(msg, track)

            await self._finish_play(msg, generation, apply_single)
            return
        lines = [box_top("PICK A TRACK")]
        for i, track in enumerate(results, 1):
            dur = track["duration"] / 1000 if track.get("duration") else None
            lines.append(box_row(f"{i}. {track['title']} ({fmt_time(dur)})"))
        lines.append(box_sep())
        lines.append(box_row(f"Reply 1-{len(results)} to pick"))
        lines.append(box_sep())
        card = fenced_box(lines)

        async def apply_pick():
            # The pick carries the search's generation: answering
            # it after a stop/clear discards instead of playing.
            self.picks[(msg["user_id"], cid)] = {
                "tracks": results,
                "expires": time.time() + PICK_TIMEOUT_SECONDS,
                "generation": generation,
            }
            await self.say(cid, card)

        await self._finish_play(msg, generation, apply_pick, needs_voice=False)

    async def handle_pick(self, msg, text):
        key = (msg["user_id"], msg["container_id"])
        pick = self.picks.get(key)
        if not pick:
            return
        if time.time() > pick["expires"]:
            del self.picks[key]
            return
        n = int(text)
        if not 1 <= n <= len(pick["tracks"]):
            return
        track = pick["tracks"][n - 1]
        del self.picks[key]
        # The tracks were resolved by the search that offered the
        # pick, so there is nothing to resolve here; the pick is
        # still a deferred enqueue from before any stop/clear that
        # landed since, so it lands through the same generation
        # guard as a fresh play.
        generation = pick.get("generation", self._queue_generation)

        async def apply_pick():
            await self.enqueue(msg, track)

        await self._finish_play(msg, generation, apply_pick)

    async def cmd_pause(self, msg):
        if not self.current or not self.player:
            await self.say(msg["container_id"], "Nothing is playing.")
        elif self.player.paused:
            await self.say(msg["container_id"], "Already paused.")
        else:
            self.player.set_paused(True)
            await self.say(msg["container_id"], "Paused.")

    async def cmd_resume(self, msg):
        if not self.current or not self.player:
            await self.say(msg["container_id"], "Nothing is playing.")
        elif not self.player.paused:
            await self.say(msg["container_id"], "Not paused.")
        else:
            self.player.set_paused(False)
            await self.say(msg["container_id"], "Resumed.")

    @_serialized
    async def cmd_skip(self, msg):
        if self.current and self.player:
            self.interrupted = True
            self.player.stop_current()
            await self.say(msg["container_id"], "Skipped: " + self.current["title"])
        else:
            await self.say(msg["container_id"], "Nothing is playing.")

    @_serialized
    async def cmd_stop(self, msg):
        # Bump the queue generation first (under the lock, so the
        # bump is atomic against a landing play's check): any play
        # still resolving discards its result instead of
        # enqueueing behind this stop.
        self._queue_generation += 1
        self.queue.clear()
        if self.player:
            self.interrupted = True
            self.player.stop_current()
            if self.play_task:
                self.leave_now = True
            else:
                self.cancel_idle()
                await self.leave_voice()
        await self.say(msg["container_id"], "Stopped.")

    async def cmd_queue(self, msg):
        if not self.queue and not self.current:
            await self.say(msg["container_id"], "Queue is empty.")
            return
        lines = [box_top(f"QUEUE - {len(self.queue)} TRACKS")]
        if self.current:
            lines.append(box_row("> " + self.current["title"]))
        if self.queue:
            if self.current:
                lines.append(box_sep())
            for i, item in enumerate(self.queue[:10], 1):
                dur = item["duration"] / 1000 if item.get("duration") else None
                lines.append(box_row(f"{i}. {item['title']} ({fmt_time(dur)})"))
            if len(self.queue) > 10:
                lines.append(box_row(f"...and {len(self.queue) - 10} more"))
        lines.append(box_sep())
        await self.say(msg["container_id"], fenced_box(lines))

    async def cmd_np(self, msg):
        if not self.current or not self.player:
            await self.say(msg["container_id"], "Nothing is playing.")
            return
        elapsed = self.player.played_seconds()
        await self.say(msg["container_id"], self.np_card(self.current, elapsed))

    async def cmd_vol(self, msg, arg):
        cid = msg["container_id"]
        if not arg:
            await self.say(cid, f"Volume: {self.volume}%")
            return
        try:
            value = int(arg)
        except ValueError:
            await self.say(cid, "Usage: !vol <0-100>")
            return
        self.volume = max(0, min(100, value))
        if self.player:
            self.player.gain = self.volume / 100.0
        await self.say(cid, f"Volume set to {self.volume}%")

    async def cmd_loop(self, msg, arg):
        modes = ["off", "track", "queue"]
        if arg in modes:
            self.loop_mode = arg
        elif not arg:
            self.loop_mode = modes[(modes.index(self.loop_mode) + 1) % len(modes)]
        else:
            await self.say(msg["container_id"], "Usage: !loop <off|track|queue>")
            return
        await self.say(msg["container_id"], f"Loop: {self.loop_mode}")

    @_serialized
    async def cmd_shuffle(self, msg):
        if not self.queue:
            await self.say(msg["container_id"], "Queue is empty.")
            return
        avoid = self.current.get("author") if self.current else None
        self.queue = smart_shuffle(self.queue, avoid_first=avoid)
        await self.say(msg["container_id"], "Smart-shuffled the queue.")

    async def cmd_autoplay(self, msg, arg):
        if arg == "on":
            self.autoplay = True
        elif arg == "off":
            self.autoplay = False
        elif not arg:
            self.autoplay = not self.autoplay
        else:
            await self.say(msg["container_id"], "Usage: !autoplay <on|off>")
            return
        await self.say(
            msg["container_id"], f"Autoplay: {'on' if self.autoplay else 'off'}"
        )

    @_serialized
    async def cmd_remove(self, msg, arg):
        cid = msg["container_id"]
        try:
            n = int(arg)
        except ValueError:
            await self.say(cid, "Usage: !remove <n>")
            return
        if not 1 <= n <= len(self.queue):
            await self.say(cid, "No such queue entry.")
            return
        item = self.queue.pop(n - 1)
        await self.say(cid, "Removed: " + item["title"])

    @_serialized
    async def cmd_clear(self, msg):
        # Same generation bump as !stop: a play resolving across
        # this clear discards rather than refilling the queue.
        self._queue_generation += 1
        count = len(self.queue)
        self.queue.clear()
        if count:
            await self.say(msg["container_id"], f"Cleared {count} queued track(s).")
        else:
            await self.say(msg["container_id"], "Queue is already empty.")

    async def handle(self, msg):
        if not isinstance(msg, Message):
            msg = Message.from_dict(msg)
        await self.dispatch(msg)

    async def run(self):
        await self.start()


async def main():
    try:
        token = load_token()
    except TokenMissingError as e:
        raise SystemExit(str(e))
    cfg = load_cfg()
    api = RootApi(token)
    # Both paths below (serve, and the direct Player smoke paths)
    # convert audio with ffmpeg; fail at startup with the clear
    # message instead of mid-playback with a FileNotFoundError.
    require_ffmpeg()
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        await ServeBot(api, cfg).run()
        return
    backend, url, jwt = api.session_create(cfg["community_id"], cfg["container_id"])
    print("backend:", backend)
    print("livekit url:", url)
    player = Player(url, jwt)
    await player.connect()
    print("joined room as:", player.room.local_participant.identity)
    if len(sys.argv) > 1 and sys.argv[1] == "tone":
        await player.play_tone(seconds=10)
    elif len(sys.argv) > 2 and sys.argv[1] == "play":
        proc = open_stream(player, sys.argv[2])
        await player.play_process(proc)
    await player.disconnect()
    print("done")


if __name__ == "__main__":
    asyncio.run(main())
