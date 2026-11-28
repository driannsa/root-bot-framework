import asyncio
import json
import os
import sys
import time

from rootbot.chat import ChatWatcher
from rootbot.client import RootApi
from rootbot.music import Lavalink, clean_query, youtube_id
from rootbot.voice import Player

lavalink = Lavalink.from_env()


def lavalink_resolve(query):
    return lavalink.resolve(query)


def lavalink_search(query, limit=5):
    return lavalink.search(query, limit)


def open_stream(player, url, seek=0):
    video_id = youtube_id(url)
    if video_id and lavalink.available():
        return player.stream_feed(lavalink.open_stream(video_id), seek=seek)
    return player.stream_ytdlp(url, seek=seek)

HELP_TEXT = (
    "Commands: !play <url or search>, !pause, !resume, !skip, !stop, !queue, "
    "!np, !vol <0-100>, !loop <off|track|queue>, !shuffle, !autoplay, "
    "!remove <n>, !clear, !ping, !help"
)
IDLE_LEAVE_SECONDS = 300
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


class ServeBot:
    def __init__(self, api, cfg):
        self.api = api
        self.cfg = cfg
        self.queue = []
        self.player = None
        self.current = None
        self.play_task = None
        self.watcher = None
        self.communities = {}
        self.self_id = None
        self.voice_community = None
        self.last_discover = 0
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

    async def say(self, container_id, text):
        await run_blocking(self.watcher.send, container_id, text)

    def progress_row(self, item, elapsed, paused=False):
        total = item["duration"] / 1000 if item.get("duration") else None
        marker = "||" if paused else ">"
        return (
            f"{marker} {fmt_time(elapsed)} "
            f"{progress_bar(elapsed, total)} {fmt_time(total)}"
        )

    def np_card(self, item, elapsed):
        paused = bool(self.player and self.player.paused)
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
            paused = bool(self.player and self.player.paused)
            lines.append(box_row("Status: " + ("PAUSED" if paused else "PLAYING")))
            lines.append(box_row(self.current["title"]))
            elapsed = self.player.played_seconds() if self.player else 0
            lines.append(box_row(self.progress_row(self.current, elapsed, paused)))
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
            print("serve: dashboard pin failed (continuing unpinned):", repr(e), flush=True)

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
            await self.say(msg["container_id"], "Join a voice channel first, then !play.")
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
        self.player = Player(url, jwt)
        self.player.gain = self.volume / 100.0
        await self.player.connect()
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

    def cancel_idle(self):
        if self.idle_task:
            self.idle_task.cancel()
            self.idle_task = None

    async def idle_leave(self):
        try:
            await asyncio.sleep(IDLE_LEAVE_SECONDS)
            if self.player and not self.current and not self.queue:
                await self.leave_voice()
                print("serve: idle auto-leave", flush=True)
        except asyncio.CancelledError:
            pass

    def schedule_idle_leave(self):
        self.cancel_idle()
        self.idle_task = asyncio.ensure_future(self.idle_leave())

    async def autoplay_refill(self):
        if not self.autoplay or self.leave_now or not self.history:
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

    async def playback_loop(self):
        try:
            while True:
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
                        await self.player.play_process(proc)
                        played = offset + self.player.last_elapsed
                        if self.interrupted:
                            reason = "stopped" if self.leave_now else "skipped"
                            break
                        if (
                            duration_s
                            and played < duration_s * 0.9
                            and not resumed
                        ):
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
                    if reason in ("skipped", "stopped"):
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
            await self.say(msg["container_id"], f"Queued #{len(self.queue)}: {track['title']}")
        self.kick_playback()

    async def cmd_play(self, msg, arg):
        cid = msg["container_id"]
        if not arg:
            await self.say(cid, "Usage: !play <youtube url or search terms>")
            return
        arg = clean_query(arg)
        if youtube_id(arg) or arg.startswith("http"):
            kind, tracks = await run_blocking(lavalink_resolve, arg)
            if not tracks:
                await self.say(cid, "Could not find that track.")
                return
            if not await self.prepare_voice(msg):
                return
            if kind == "playlist":
                for track in tracks:
                    self.queue.append(self.make_item(track, msg))
                await self.say(cid, f"Queued playlist: {len(tracks)} tracks")
                self.kick_playback()
            else:
                await self.enqueue(msg, tracks[0])
            return
        results = await run_blocking(lavalink_search, arg, 5)
        if not results:
            await self.say(cid, "Could not find that track.")
            return
        if len(results) == 1:
            if not await self.prepare_voice(msg):
                return
            await self.enqueue(msg, results[0])
            return
        self.picks[(msg["user_id"], cid)] = {
            "tracks": results,
            "expires": time.time() + PICK_TIMEOUT_SECONDS,
        }
        lines = [box_top("PICK A TRACK")]
        for i, track in enumerate(results, 1):
            dur = track["duration"] / 1000 if track.get("duration") else None
            lines.append(box_row(f"{i}. {track['title']} ({fmt_time(dur)})"))
        lines.append(box_sep())
        lines.append(box_row(f"Reply 1-{len(results)} to pick"))
        lines.append(box_sep())
        await self.say(cid, fenced_box(lines))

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
        if not await self.prepare_voice(msg):
            return
        await self.enqueue(msg, track)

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

    async def cmd_skip(self, msg):
        if self.current and self.player:
            self.interrupted = True
            self.player.stop_current()
            await self.say(msg["container_id"], "Skipped: " + self.current["title"])
        else:
            await self.say(msg["container_id"], "Nothing is playing.")

    async def cmd_stop(self, msg):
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

    async def cmd_clear(self, msg):
        count = len(self.queue)
        self.queue.clear()
        if count:
            await self.say(msg["container_id"], f"Cleared {count} queued track(s).")
        else:
            await self.say(msg["container_id"], "Queue is already empty.")

    async def handle(self, msg):
        content = msg["content"].strip()
        cid = msg["container_id"]
        if len(content) == 1 and content.isdigit():
            if await self.gate(msg):
                await self.handle_pick(msg, content)
            return
        parts = content.split(None, 1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        print(f"serve: command {cmd} from {msg.get('user_name') or msg['user_id']}", flush=True)
        if not await self.gate(msg):
            return
        if cmd == "!ping":
            await self.say(cid, "pong")
        elif cmd == "!play":
            await self.cmd_play(msg, arg)
        elif cmd == "!pause":
            await self.cmd_pause(msg)
        elif cmd == "!resume":
            await self.cmd_resume(msg)
        elif cmd == "!skip":
            await self.cmd_skip(msg)
        elif cmd == "!stop":
            await self.cmd_stop(msg)
        elif cmd == "!queue":
            await self.cmd_queue(msg)
        elif cmd == "!np":
            await self.cmd_np(msg)
        elif cmd == "!vol":
            await self.cmd_vol(msg, arg)
        elif cmd == "!loop":
            await self.cmd_loop(msg, arg)
        elif cmd == "!shuffle":
            await self.cmd_shuffle(msg)
        elif cmd == "!autoplay":
            await self.cmd_autoplay(msg, arg)
        elif cmd == "!remove":
            await self.cmd_remove(msg, arg)
        elif cmd == "!clear":
            await self.cmd_clear(msg)
        elif cmd == "!help":
            await self.say(cid, HELP_TEXT)
        await self.refresh_dashboard()

    def discover(self):
        found = []
        try:
            found = self.api.list_communities()
        except Exception as e:
            print("serve: ListMine error:", repr(e), flush=True)
        source = "api"
        if not found:
            source = "config"
            found = self.cfg.get("communities") or [
                {"id": self.cfg["community_id"], "name": None}
            ]
        communities = {}
        for comm in found:
            try:
                channels = self.api.list_channels(comm["id"])
            except Exception as e:
                print("serve: GetExtended error:", repr(e), flush=True)
                channels = []
            communities[comm["id"]] = {"name": comm.get("name"), "channels": channels}
        home = communities.get(self.cfg["community_id"])
        if home is not None:
            ids = [ch["id"] for ch in home["channels"]]
            if self.cfg["container_id"] not in ids:
                home["channels"].append(
                    {"id": self.cfg["container_id"], "name": None, "type": 4, "members": []}
                )
        return communities, source

    def container_map(self):
        mapping = {}
        for cid, comm in self.communities.items():
            for ch in comm["channels"]:
                mapping[ch["id"]] = cid
        return mapping

    async def rescan(self):
        self.last_discover = time.time()
        try:
            communities, _source = await run_blocking(self.discover)
        except Exception as e:
            print("serve: rescan error:", repr(e), flush=True)
            return
        self.communities = communities
        new_map = self.container_map()
        names = {}
        for comm in communities.values():
            for ch in comm["channels"]:
                names[ch["id"]] = ch.get("name")
        for cid in list(self.watcher.containers):
            if cid not in new_map:
                self.watcher.remove_container(cid)
                print(f"serve: unwatched container {cid}", flush=True)
        for cid, comm_id in new_map.items():
            if cid not in self.watcher.containers:
                primed = await run_blocking(self.watcher.add_container, cid, comm_id)
                comm_name = (communities.get(comm_id) or {}).get("name")
                print(
                    f"serve: watch container {cid} ({names.get(cid)}) [{comm_name}] primed {primed}",
                    flush=True,
                )

    async def run(self):
        self.self_id = await run_blocking(self.api.self_id)
        self.communities, source = await run_blocking(self.discover)
        self.watcher = ChatWatcher(self.api, self.container_map(), self.self_id)
        primed = await run_blocking(self.watcher.prime)
        print(
            f"serve: self={self.self_id} discovery={source} watching "
            f"{len(self.watcher.containers)} containers in "
            f"{len(self.communities)} communities, primed {primed} messages",
            flush=True,
        )
        for cid, comm in self.communities.items():
            print(f"serve: community {comm.get('name')} ({cid})", flush=True)
            for ch in comm["channels"]:
                print(
                    f"serve: watch container {ch['id']} ({ch.get('name')}) [{comm.get('name')}]",
                    flush=True,
                )
        self.last_discover = time.time()
        await self.setup_dashboard()
        while True:
            try:
                fresh = await run_blocking(self.watcher.poll)
                for msg in fresh:
                    await self.handle(msg)
            except Exception as e:
                print("serve: poll error:", repr(e), flush=True)
            await self.refresh_dashboard()
            if time.time() - self.last_discover >= RESCAN_SECONDS:
                await self.rescan()
            await asyncio.sleep(2)


async def main():
    token = os.environ["ROOT_TOKEN"]
    cfg = load_cfg()
    api = RootApi(token)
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
