import asyncio
import os
import sys
import types

# The music example builds its Lavalink client from the
# environment at import time and refuses to start with no
# password configured (RB-E014); give this standalone suite a
# throwaway one before the import below.
os.environ.setdefault("LAVALINK_PASSWORD", "test-only-lavalink-password")

sys.modules.setdefault("livekit", types.ModuleType("livekit"))
sys.modules.setdefault("livekit.rtc", types.ModuleType("livekit.rtc"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from examples.musicbot import musicbot as bot_module
from examples.musicbot.musicbot import ServeBot, progress_bar, smart_shuffle
from rootbot.core import wire
from rootbot.core.chat import ChatWatcher
from rootbot.core.client import RootApi
from rootbot.testing import FakeVoiceBackend

CA = "aaaaaaaa-1111-4111-8111-111111111111"
CB = "bbbbbbbb-2222-4222-8222-222222222222"
VA = "aaaaaaaa-3333-4333-8333-333333333333"
VB = "bbbbbbbb-4444-4444-8444-444444444444"
TA = "aaaaaaaa-5555-4555-8555-555555555555"
TB = "bbbbbbbb-6666-4666-8666-666666666666"
USER = "cccccccc-7777-4777-8777-777777777777"
BOT = "dddddddd-8888-4888-8888-888888888888"

CFG = {
    "community_id": CA,
    "container_id": VA,
    "communities": [{"id": CA, "name": "Alpha"}],
}

passed = []


def check(name, cond):
    assert cond, name
    passed.append(name)


def test_list_communities_parse():
    def packet(cid, name):
        return wire.field_bytes(3, wire.guid_message(cid)) + wire.field_bytes(
            6, name.encode()
        )

    resp = b"".join(
        wire.field_bytes(10, wire.field_bytes(10, packet(cid, name)))
        for cid, name in [(CA, "Alpha"), (CB, "Beta")]
    )
    api = RootApi("x")
    api.call = lambda service, method, payload: resp
    comms = api.list_communities()
    check("list_communities ids", [c["id"] for c in comms] == [CA, CB])
    check("list_communities names", [c["name"] for c in comms] == ["Alpha", "Beta"])


class FakeChatApi:
    def __init__(self):
        self.store = {}
        self.sent = []

    def list_messages(self, container_id, community_id, limit=20):
        out = []
        for m in self.store.get(container_id, []):
            m = dict(m)
            m["container_id"] = container_id
            out.append(m)
        return out

    def send_message(self, container_id, community_id, text):
        self.sent.append((container_id, community_id, text))
        return None


def msg(mid, user, content):
    return {"id": mid, "user_id": user, "content": content, "container_id": None}


def test_watcher_multi_community():
    api = FakeChatApi()
    api.store[TA] = [msg("m1", USER, "hello")]
    api.store[TB] = [msg("m2", USER, "old")]
    w = ChatWatcher(api, {TA: CA, TB: CB}, BOT)
    primed = w.prime()
    check("watcher prime count", primed == 2)
    api.store[TA].append(msg("m3", USER, "!ping"))
    api.store[TB].append(msg("m4", USER, "!ping"))
    fresh = w.poll()
    by_container = {m["container_id"]: m for m in fresh}
    check("watcher poll both", set(by_container) == {TA, TB})
    check("watcher tags community A", by_container[TA]["community_id"] == CA)
    check("watcher tags community B", by_container[TB]["community_id"] == CB)
    w.send(TB, "pong")
    check("watcher send routes community", api.sent == [(TB, CB, "pong")])
    api.store[TA].append(msg("m5", USER, "!help"))
    w.add_container(TA, CA)
    check("watcher re-prime no replay", w.poll() == [])


class FakeServeApi:
    def __init__(self):
        self.presence = {}
        self.communities = []
        self.channels = {}

    def webrtc_members(self, community_id, container_id):
        return list(self.presence.get((community_id, container_id), []))

    def list_communities(self):
        return list(self.communities)

    def list_channels(self, community_id):
        return list(self.channels.get(community_id, []))


def make_bot(api):
    bot = ServeBot(api, dict(CFG), voice_backend=FakeVoiceBackend())
    bot.communities = {
        CA: {"name": "Alpha", "channels": [{"id": VA, "name": "va", "type": 4}]},
        CB: {"name": "Beta", "channels": [{"id": VB, "name": "vb", "type": 4}]},
    }
    return bot


def test_follow_me_per_community():
    api = FakeServeApi()
    api.presence[(CB, VB)] = [USER]
    bot = make_bot(api)
    check(
        "follow-me finds author in own community",
        asyncio.run(bot.find_author_voice(USER, CB)) == VB,
    )
    check(
        "follow-me ignores other community",
        asyncio.run(bot.find_author_voice(USER, CA)) is None,
    )


def test_discover_api_and_fallback():
    api = FakeServeApi()
    api.communities = [{"id": CA, "name": "Alpha"}, {"id": CB, "name": "Beta"}]
    api.channels = {
        CA: [{"id": TA, "name": "general", "type": 1}],
        CB: [{"id": TB, "name": "chat", "type": 1}],
    }
    bot = ServeBot(api, dict(CFG))
    comms, source = bot.discover()
    check("discover source api", source == "api")
    check("discover both communities", set(comms) == {CA, CB})
    check(
        "discover appends home voice container",
        VA in [c["id"] for c in comms[CA]["channels"]],
    )
    bot.communities = comms
    check(
        "container map spans communities",
        bot.container_map() == {TA: CA, VA: CA, TB: CB},
    )

    api2 = FakeServeApi()
    api2.communities = []
    api2.channels = {CA: [{"id": TA, "name": "general", "type": 1}]}
    bot2 = ServeBot(api2, dict(CFG))
    comms2, source2 = bot2.discover()
    check("discover fallback source", source2 == "config")
    check("discover fallback community", set(comms2) == {CA})


class StubWatcher:
    def __init__(self):
        self.sent = []

    def send(self, container_id, text):
        self.sent.append((container_id, text))


def test_gate_uses_voice_community():
    api = FakeServeApi()
    bot = make_bot(api)
    bot.watcher = StubWatcher()
    bot.preset_voice(object())
    bot.voice_container = VA
    bot.voice_community = CA
    api.presence[(CA, VA)] = [USER]
    inside = {"user_id": USER, "container_id": TA, "community_id": CA}
    outside = {
        "user_id": "eeeeeeee-9999-4999-8999-999999999999",
        "container_id": TB,
        "community_id": CB,
    }

    async def go():
        ok_in = await bot.gate(inside)
        ok_out = await bot.gate(outside)
        return ok_in, ok_out

    ok_in, ok_out = asyncio.run(go())
    check("gate admits voice member", ok_in is True)
    check("gate refuses other-community user while playing", ok_out is False)
    check(
        "gate refusal message sent",
        bot.watcher.sent and "voice channel" in bot.watcher.sent[0][1],
    )


def track(vid, title=None, author="X"):
    return {
        "title": title or vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "duration": 1000,
        "author": author,
    }


def test_smart_shuffle_spread():
    def item(author, n):
        return {
            "title": f"{author}{n}",
            "author": author,
            "url": "u",
            "duration": None,
            "container_id": TA,
        }

    queue = [
        item("A", 1),
        item("A", 2),
        item("A", 3),
        item("B", 1),
        item("B", 2),
        item("C", 1),
    ]
    out = smart_shuffle(queue, avoid_first="A")
    check(
        "smart shuffle keeps all tracks",
        sorted(t["title"] for t in out) == sorted(t["title"] for t in queue),
    )
    check("smart shuffle first avoids current author", out[0]["author"] != "A")
    check(
        "smart shuffle no adjacent same author",
        all(a["author"] != b["author"] for a, b in zip(out, out[1:])),
    )
    check("smart shuffle single track", len(smart_shuffle([item("A", 1)])) == 1)
    check(
        "smart shuffle same-author pair survives",
        len(smart_shuffle([item("A", 1), item("A", 2)])) == 2,
    )
    mixed = smart_shuffle([item("A", 1), item("B", 1), item("A", 2), item("B", 2)])
    check(
        "smart shuffle alternates pairs",
        all(a["author"] != b["author"] for a, b in zip(mixed, mixed[1:])),
    )


def test_cmd_shuffle_announces():
    api = FakeServeApi()
    bot = make_bot(api)
    bot.watcher = StubWatcher()
    bot.queue = [
        track("v1", "One", "A"),
        track("v2", "Two", "A"),
        track("v3", "Three", "B"),
    ]
    bot.queue = [bot.make_item(t, {"container_id": TA}) for t in bot.queue]
    asyncio.run(bot.cmd_shuffle({"container_id": TA}))
    check("shuffle announce", bot.watcher.sent[-1][1] == "Smart-shuffled the queue.")
    check(
        "shuffle spread applied",
        bot.queue[0]["author"] != bot.queue[1]["author"],
    )


def test_autoplay_command():
    api = FakeServeApi()
    bot = make_bot(api)
    bot.watcher = StubWatcher()
    msg = {"container_id": TA}
    asyncio.run(bot.cmd_autoplay(msg, ""))
    check("autoplay toggles on", bot.autoplay is True)
    asyncio.run(bot.cmd_autoplay(msg, "off"))
    check("autoplay off arg", bot.autoplay is False)
    asyncio.run(bot.cmd_autoplay(msg, "on"))
    check("autoplay on arg", bot.autoplay is True)
    check("autoplay in help", "!autoplay" in bot_module.HELP_TEXT)


def with_resolve(bot, fake):
    orig = bot_module.lavalink_resolve
    bot_module.lavalink_resolve = fake
    return orig


def test_autoplay_refill_filters():
    api = FakeServeApi()
    bot = make_bot(api)
    bot.watcher = StubWatcher()
    bot.autoplay = True
    bot.history = [bot.make_item(track("vLast"), {"container_id": TA})]
    mix = [track("vLast"), track("vNew1"), track("vNew2"), track("vNew1")]
    orig = with_resolve(bot, lambda q: ("playlist", mix))
    try:
        ok = asyncio.run(bot.autoplay_refill())
    finally:
        bot_module.lavalink_resolve = orig
    check("autoplay refill ok", ok is True)
    check(
        "autoplay filters just-played and dupes",
        [i["title"] for i in bot.queue] == ["vNew1", "vNew2"],
    )
    check(
        "autoplay announce",
        any("Autoplay: queued related tracks" in t for _c, t in bot.watcher.sent),
    )


def test_autoplay_recent_filter_and_cap():
    api = FakeServeApi()
    bot = make_bot(api)
    bot.watcher = StubWatcher()
    bot.autoplay = True
    bot.history = [
        bot.make_item(track(f"v{i}"), {"container_id": TA}) for i in range(10)
    ]
    mix = [track("v0")] + [track(f"w{i}") for i in range(8)]
    orig = with_resolve(bot, lambda q: ("playlist", mix))
    try:
        ok = asyncio.run(bot.autoplay_refill())
    finally:
        bot_module.lavalink_resolve = orig
    check("autoplay recent refill ok", ok is True)
    check(
        "autoplay drops recent and caps at 5",
        [i["title"] for i in bot.queue] == [f"w{i}" for i in range(5)],
    )


def test_autoplay_no_refill_cases():
    api = FakeServeApi()
    bot = make_bot(api)
    bot.watcher = StubWatcher()
    bot.history = [bot.make_item(track("vLast"), {"container_id": TA})]
    orig = with_resolve(bot, lambda q: ("playlist", [track("vLast")]))
    try:
        bot.autoplay = False
        check("autoplay off no refill", asyncio.run(bot.autoplay_refill()) is False)
        bot.autoplay = True
        bot.leave_now = True
        check(
            "autoplay suppressed after stop",
            asyncio.run(bot.autoplay_refill()) is False and not bot.queue,
        )
        bot.leave_now = False
        check(
            "autoplay empty mix no refill",
            asyncio.run(bot.autoplay_refill()) is False and not bot.queue,
        )
    finally:
        bot_module.lavalink_resolve = orig
    check(
        "autoplay nothing-found announced once",
        [t for _c, t in bot.watcher.sent].count("Autoplay: no related tracks found.")
        == 1,
    )
    bot2 = make_bot(api)
    bot2.watcher = StubWatcher()
    bot2.autoplay = True
    bot2.history = [
        bot2.make_item(
            {"title": "File", "url": "https://example.com/song.mp3", "duration": 1},
            {"container_id": TA},
        )
    ]
    check(
        "autoplay non-youtube last track",
        asyncio.run(bot2.autoplay_refill()) is False and not bot2.queue,
    )


class FakePlayer:
    def __init__(self):
        self.gain = 1.0
        self.paused = False
        self.played = []
        self.last_elapsed = 999.0

    def stream_url(self, url, seek=0):
        # Mirror ServePlayer.stream_url: the serve player opens a
        # track URL through the module's open_stream, which these
        # tests patch to script the stream (and record seeks).
        return bot_module.open_stream(self, url, seek=seek)

    def stream_feed(self, feed, seek=0):
        return feed

    def stream_ytdlp(self, url, seek=0):
        return url

    async def play_process(self, proc):
        self.played.append(proc)

    def stop_current(self):
        pass

    async def disconnect(self):
        pass


class ScriptedPlayer(FakePlayer):
    def __init__(self, elapsed_seq, bot=None, interrupt_on=None, stop_on=None):
        super().__init__()
        self.elapsed_seq = list(elapsed_seq)
        self.bot = bot
        self.interrupt_on = interrupt_on
        self.stop_on = stop_on

    async def play_process(self, proc):
        self.played.append(proc)
        self.last_elapsed = self.elapsed_seq.pop(0) if self.elapsed_seq else 0.0
        if self.interrupt_on is not None and len(self.played) == self.interrupt_on:
            self.bot.interrupted = True
        if self.stop_on is not None and len(self.played) == self.stop_on:
            self.bot.interrupted = True
            self.bot.leave_now = True


def test_playback_loop_autoplay():
    api = FakeServeApi()
    bot = make_bot(api)
    bot.watcher = StubWatcher()
    player = FakePlayer()
    bot.preset_voice(player)
    bot.schedule_idle_leave = lambda: None
    bot.autoplay = True
    calls = {"n": 0}

    def fake_resolve(q):
        calls["n"] += 1
        if calls["n"] == 1:
            return "playlist", [track("vMix1"), track("vMix2")]
        return "playlist", []

    orig = with_resolve(bot, fake_resolve)
    orig_open = bot_module.open_stream
    bot_module.open_stream = lambda player, url, seek=0: url
    try:
        bot.queue = [bot.make_item(track("vSeed"), {"container_id": TA})]
        asyncio.run(bot.playback_loop())
    finally:
        bot_module.lavalink_resolve = orig
        bot_module.open_stream = orig_open
    check(
        "loop played seed then mix",
        player.played
        == [
            "https://www.youtube.com/watch?v=vSeed",
            "https://www.youtube.com/watch?v=vMix1",
            "https://www.youtube.com/watch?v=vMix2",
        ],
    )
    check("loop drains and stops", bot.current is None and not bot.queue)


def test_playback_loop_stop_suppresses_autoplay():
    api = FakeServeApi()
    bot = make_bot(api)
    bot.watcher = StubWatcher()
    bot.autoplay = True
    calls = {"n": 0}

    def fake_resolve(q):
        calls["n"] += 1
        return "playlist", [track("vMix")]

    class StopPlayer(FakePlayer):
        async def play_process(self, proc):
            self.played.append(proc)
            bot.leave_now = True
            bot.queue.clear()

    bot.preset_voice(StopPlayer())
    orig = with_resolve(bot, fake_resolve)
    orig_open = bot_module.open_stream
    bot_module.open_stream = lambda player, url, seek=0: url
    try:
        bot.queue = [bot.make_item(track("vSeed"), {"container_id": TA})]
        asyncio.run(bot.playback_loop())
    finally:
        bot_module.lavalink_resolve = orig
        bot_module.open_stream = orig_open
    check("stop never triggers autoplay load", calls["n"] == 0)
    check("stop leaves voice", bot._conn is None)


def test_progress_bar():
    check("bar empty at zero", progress_bar(0, 200) == "-" * 10)
    check("bar half", progress_bar(100, 200) == "=" * 5 + "-" * 5)
    check("bar full", progress_bar(200, 200) == "=" * 10)
    check("bar clamps overrun", progress_bar(300, 200) == "=" * 10)
    check("bar unknown duration", progress_bar(30, None) == "-" * 10)
    check("bar zero duration", progress_bar(30, 0) == "-" * 10)


def test_fit_text():
    check("fit pads short", bot_module.fit_text("ab", 5) == "ab   ")
    check("fit exact", bot_module.fit_text("abcde", 5) == "abcde")
    check(
        "fit truncates with dots",
        bot_module.fit_text("abcdefghij", 8) == "abcde...",
    )


def test_cards():
    api = FakeServeApi()
    bot = make_bot(api)
    bot.watcher = StubWatcher()
    item = {
        "title": "Song",
        "url": "u",
        "duration": 215000,
        "author": "A",
        "container_id": TA,
    }
    card = bot.np_card(item, 84)
    lines = card.split("\n")
    check("np card fenced", lines[0] == "```" and lines[-1] == "```")
    check("np card header", lines[1].startswith("+- NOW PLAYING"))
    check("np card fixed width", all(len(line) == 34 for line in lines[1:-1]))
    check("np card title", lines[2].startswith("| Song"))
    check("np card bar and times", "> 1:24 ====------ 3:35" in card)
    check("np card vol and queue", "Vol 100" in card and "Queue: 0" in card)
    check("np card pure ascii", all(ord(c) < 128 for c in card))
    long_card = bot.np_card(dict(item, title="A" * 60), 0)
    check(
        "np card truncates long title",
        all(len(line) == 34 for line in long_card.split("\n")[1:-1])
        and "..." in long_card,
    )

    bot.queue = [dict(item, title=f"T{i}") for i in range(12)]
    asyncio.run(bot.cmd_queue({"container_id": TA}))
    qtext = bot.watcher.sent[-1][1]
    qlines = qtext.split("\n")
    check("queue card fenced", qlines[0] == "```" and qlines[-1] == "```")
    check("queue card header", "QUEUE - 12 TRACKS" in qlines[1])
    check("queue card numbered with duration", "1. T0 (3:35)" in qtext)
    check("queue card caps at 10", qtext.count("(3:35)") == 10)
    check("queue card overflow line", "...and 2 more" in qtext)
    check("queue card pure ascii", all(ord(c) < 128 for c in qtext))
    bot.current = item
    asyncio.run(bot.cmd_queue({"container_id": TA}))
    check("queue card shows current", "> Song" in bot.watcher.sent[-1][1])
    bot.current = None


def test_picker_card():
    api = FakeServeApi()
    bot = make_bot(api)
    bot.watcher = StubWatcher()
    orig = bot_module.lavalink_search
    bot_module.lavalink_search = lambda q, limit=5: [
        track("v1", "One"),
        track("v2", "Two"),
        track("v3", "Three"),
    ]
    try:
        msg = {"user_id": USER, "container_id": TA, "community_id": CA}
        asyncio.run(bot.cmd_play(msg, "something"))
    finally:
        bot_module.lavalink_search = orig
    text = bot.watcher.sent[-1][1]
    check(
        "picker card fenced",
        text.startswith("```") and text.rstrip().endswith("```"),
    )
    check("picker card header", "PICK A TRACK" in text.split("\n")[1])
    check("picker card lists results", "2. Two (0:01)" in text)
    check("picker card reply hint", "Reply 1-3 to pick" in text)
    check("picker card pure ascii", all(ord(c) < 128 for c in text))
    check("picker stores picks", (USER, TA) in bot.picks)


def test_client_edit_pin():
    api = RootApi("x")
    calls = []

    def packet(mid, content):
        return (
            wire.field_bytes(5, wire.guid_message(USER))
            + wire.field_bytes(6, wire.guid_message(mid))
            + wire.field_bytes(10, content.encode())
        )

    def fake_call(service, method, payload):
        calls.append((service, method, payload))
        if method == "Edit":
            return wire.field_bytes(10, packet(TB, "new"))
        if method == "PinList":
            return wire.field_bytes(5, wire.field_bytes(11, packet(TB, "pinned text")))
        return b""

    api.call = fake_call
    mid = api.edit_message(TA, CA, TB, "new text")
    check("edit returns message id", mid == TB)
    _svc, method, payload = calls[-1]
    fields = {}
    for num, v in wire.parse(payload):
        fields.setdefault(num, []).append(v)
    check("edit method name", method == "Edit")
    check("edit payload container", wire.parse_guid(fields[10][0]) == TA)
    check("edit payload community", wire.parse_guid(fields[11][0]) == CA)
    check("edit payload id", wire.parse_guid(fields[12][0]) == TB)
    check("edit payload content plain string", fields[13][0] == b"new text")
    check("edit payload omits context", 1 not in fields)
    ok = api.pin_message(TA, CA, TB)
    _svc, method, payload = calls[-1]
    fields = {}
    for num, v in wire.parse(payload):
        fields.setdefault(num, []).append(v)
    check("pin ok", ok is True and method == "PinCreate")
    check("pin payload message id", wire.parse_guid(fields[12][0]) == TB)
    check("pin payload omits context", 1 not in fields)
    pins = api.list_pins(TA, CA)
    check(
        "pinlist parses",
        len(pins) == 1 and pins[0]["id"] == TB and pins[0]["content"] == "pinned text",
    )


class DashWatcher:
    def __init__(self, containers):
        self.containers = dict(containers)
        self.store = {}
        self.sent = []
        self.edits = []
        self.pins = []
        self.pin_fail = False
        self.next_id = 0

    def fetch(self, container_id, limit=20):
        return [dict(m) for m in self.store.get(container_id, [])]

    def send(self, container_id, text):
        self.next_id += 1
        mid = f"dash-{self.next_id}"
        self.sent.append((container_id, text))
        self.store.setdefault(container_id, []).append(
            {"id": mid, "user_id": BOT, "content": text, "container_id": container_id}
        )
        return mid

    def edit(self, container_id, message_id, text):
        self.edits.append((container_id, message_id, text))
        for m in self.store.get(container_id, []):
            if m["id"] == message_id:
                m["content"] = text
        return message_id

    def pin(self, container_id, message_id):
        if self.pin_fail:
            raise RuntimeError("no pin permission")
        self.pins.append((container_id, message_id))
        return True


class DashPlayer:
    def __init__(self):
        self.paused = False
        self.elapsed = 84

    def played_seconds(self):
        return self.elapsed


def make_dash_bot(existing=None, pin_fail=False):
    api = FakeServeApi()
    cfg = dict(CFG, dashboard_container_id=TA)
    bot = ServeBot(api, cfg, voice_backend=FakeVoiceBackend())
    bot.communities = {
        CA: {
            "name": "Alpha",
            "channels": [
                {"id": TA, "name": "dash", "type": 1},
                {"id": VA, "name": "va", "type": 4},
            ],
        }
    }
    bot.self_id = BOT
    watcher = DashWatcher({TA: CA})
    if existing is not None:
        watcher.store[TA] = existing
    watcher.pin_fail = pin_fail
    bot.watcher = watcher
    return bot


def test_dashboard_render():
    bot = make_dash_bot()
    idle = bot.render_dashboard()
    lines = idle.split("\n")
    check("dash render fenced", lines[0] == "```" and lines[-1] == "```")
    check("dash render header", "MUSIC DASHBOARD" in lines[1])
    check("dash render fixed width", all(len(line) == 34 for line in lines[1:-1]))
    check("dash render idle", "Status: IDLE" in idle and "Nothing playing" in idle)
    check("dash render idle hint", "!play <song> to start" in idle)
    check(
        "dash render state line",
        "Vol 100" in idle and "Loop: off" in idle and "Autoplay: off" in idle,
    )
    check("dash render queue empty", "Queue: empty" in idle)
    check("dash render hint", "!help for all commands" in idle)
    check("dash render pure ascii", all(ord(c) < 128 for c in idle))
    item = {
        "title": "Song",
        "url": "u",
        "duration": 215000,
        "author": "A",
        "container_id": TA,
    }
    bot.current = item
    dash = DashPlayer()
    bot.preset_voice(dash)
    bot.queue = [dict(item, title=f"Q{i}") for i in range(7)]
    playing = bot.render_dashboard()
    check("dash render playing", "Status: PLAYING" in playing)
    check(
        "dash render np line",
        "Song" in playing and "> 1:24 ====------ 3:35" in playing,
    )
    check("dash render top5", "1. Q0 (3:35)" in playing and "5. Q4 (3:35)" in playing)
    check(
        "dash render queue count and overflow",
        "Up next (7)" in playing and "...and 2 more" in playing,
    )
    dash.paused = True
    paused = bot.render_dashboard()
    check(
        "dash render paused",
        "Status: PAUSED" in paused and "|| 1:24" in paused,
    )


def test_dashboard_create_and_pin():
    bot = make_dash_bot()
    asyncio.run(bot.setup_dashboard())
    w = bot.watcher
    check("dash created", bot.dashboard_id == "dash-1" and len(w.sent) == 1)
    check("dash created in target channel", w.sent[0][0] == TA)
    check("dash pinned after create", w.pins == [(TA, "dash-1")])
    check("dash pinned flag", bot.dashboard_pinned is True)
    check(
        "dash initial content recorded",
        bot.dashboard_last_content == w.sent[0][1],
    )


def test_dashboard_adopt():
    existing = [
        {
            "id": "old-1",
            "user_id": USER,
            "content": "🎛️ Music Dashboard\nforged",
            "container_id": TA,
        },
        {
            "id": "old-2",
            "user_id": BOT,
            "content": "🎛️ Music Dashboard\n💤 Idle\nstale",
            "container_id": TA,
        },
    ]
    bot = make_dash_bot(existing=existing)
    asyncio.run(bot.setup_dashboard())
    w = bot.watcher
    check("dash adopted own message", bot.dashboard_id == "old-2")
    check("dash adopt sends nothing", w.sent == [])
    check("dash adopt does not pin", w.pins == [])
    check(
        "dash adopt syncs via edit",
        len(w.edits) == 1 and w.edits[0][1] == "old-2",
    )
    check("dash adopt converts to tui", w.edits[0][2].startswith("```"))
    check(
        "dash adopt edit pure ascii",
        all(ord(c) < 128 for c in w.edits[0][2]),
    )


def test_dashboard_adopt_new_format():
    existing = [
        {
            "id": "new-1",
            "user_id": BOT,
            "content": "```\n+- MUSIC DASHBOARD ------+\n```",
            "container_id": TA,
        }
    ]
    bot = make_dash_bot(existing=existing)
    asyncio.run(bot.setup_dashboard())
    check("dash adopt new format", bot.dashboard_id == "new-1")
    check("dash adopt new sends nothing", bot.watcher.sent == [])


def test_dashboard_pin_failure():
    bot = make_dash_bot(pin_fail=True)
    asyncio.run(bot.setup_dashboard())
    check(
        "dash pin failure tolerated",
        bot.dashboard_id == "dash-1" and bot.dashboard_pinned is False,
    )


def test_dashboard_throttle():
    bot = make_dash_bot()
    asyncio.run(bot.setup_dashboard())
    w = bot.watcher
    check("dash throttle baseline", len(w.edits) == 0)
    asyncio.run(bot.refresh_dashboard())
    check("dash no edit when unchanged", len(w.edits) == 0)
    bot.volume = 55
    asyncio.run(bot.refresh_dashboard())
    check("dash edit throttled inside window", len(w.edits) == 0)
    check(
        "dash throttled keeps pending change",
        bot.dashboard_last_content != bot.render_dashboard(),
    )
    bot.dashboard_last_edit -= 11
    asyncio.run(bot.refresh_dashboard())
    check("dash edit lands after window", len(w.edits) == 1)
    check(
        "dash content synced after edit",
        bot.dashboard_last_content == bot.render_dashboard(),
    )
    asyncio.run(bot.refresh_dashboard())
    check("dash no repeat edit", len(w.edits) == 1)


def test_clean_query_root_links():
    from rootbot.music import Lavalink, clean_query, youtube_id

    wrapped = "[https://youtu.be/EvyCnYHYwXk?si=YWajey27H7EUC8p2](root://external/0)"
    check(
        "clean wrapped youtu.be",
        clean_query(wrapped) == "https://youtu.be/EvyCnYHYwXk?si=YWajey27H7EUC8p2",
    )
    check("clean wrapped video id", youtube_id(clean_query(wrapped)) == "EvyCnYHYwXk")
    bare = "https://youtu.be/YmHZl03a_Yo?si=ZpN5q6t5dqMoTUYc"
    check("clean bare youtu.be si", clean_query(bare) == bare)
    wrapped_watch = (
        "[https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=abc](root://external/0)"
    )
    check(
        "clean wrapped watch",
        clean_query(wrapped_watch)
        == "https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=abc",
    )
    check(
        "clean wrapped watch id",
        youtube_id(clean_query(wrapped_watch)) == "dQw4w9WgXcQ",
    )
    bracket_search = "never gonna [give] you up"
    check(
        "clean bracket search untouched", clean_query(bracket_search) == bracket_search
    )
    check("clean plain search untouched", clean_query("lofi beats") == "lofi beats")

    seen = []
    ll = Lavalink(password="x")

    def fake_fetch(identifier):
        seen.append(identifier)
        return {
            "loadType": "track",
            "data": {
                "encoded": "x",
                "info": {
                    "uri": "https://www.youtube.com/watch?v=EvyCnYHYwXk",
                    "title": "T",
                    "length": 1000,
                    "author": "A",
                },
            },
        }

    ll.fetch = fake_fetch
    kind, tracks = ll.resolve(wrapped)
    check(
        "resolve wrapped hits raw url",
        seen == ["https://youtu.be/EvyCnYHYwXk?si=YWajey27H7EUC8p2"],
    )
    check("resolve wrapped returns track", kind == "track" and len(tracks) == 1)
    seen.clear()
    ll.resolve(bracket_search)
    check("resolve bracket search stays search", seen == ["ytsearch:" + bracket_search])


def test_cmd_play_wrapped_url():
    api = FakeServeApi()
    bot = make_bot(api)
    bot.watcher = StubWatcher()
    bot.preset_voice(object())
    bot.kick_playback = lambda: None
    seen = []
    orig = bot_module.lavalink_resolve

    def fake_resolve(q):
        seen.append(q)
        return "track", [track("EvyCnYHYwXk", "Pipe")]

    bot_module.lavalink_resolve = fake_resolve
    try:
        msg = {"user_id": USER, "container_id": TA, "community_id": CA}
        asyncio.run(
            bot.cmd_play(
                msg,
                "[https://youtu.be/EvyCnYHYwXk?si=YWajey27H7EUC8p2](root://external/0)",
            )
        )
    finally:
        bot_module.lavalink_resolve = orig
    check(
        "cmd_play wrapped resolves clean url",
        seen == ["https://youtu.be/EvyCnYHYwXk?si=YWajey27H7EUC8p2"],
    )
    check(
        "cmd_play wrapped enqueues",
        len(bot.queue) == 1 and bot.queue[0]["title"] == "Pipe",
    )
    check(
        "cmd_play wrapped no error reply",
        all("Could not find" not in t for _c, t in bot.watcher.sent),
    )


def run_scripted(elapsed_seq, interrupt_on=None, stop_on=None, duration=200000):
    api = FakeServeApi()
    bot = make_bot(api)
    bot.watcher = StubWatcher()
    bot.schedule_idle_leave = lambda: None
    player = ScriptedPlayer(
        elapsed_seq, bot=bot, interrupt_on=interrupt_on, stop_on=stop_on
    )
    bot.preset_voice(player)
    seeks = []
    orig_open = bot_module.open_stream

    def fake_open(p, url, seek=0):
        seeks.append(seek)
        return url

    bot_module.open_stream = fake_open
    try:
        item = bot.make_item(
            {
                "title": "T",
                "url": "https://www.youtube.com/watch?v=vT",
                "duration": duration,
                "author": "A",
            },
            {"container_id": TA},
        )
        bot.queue = [item]
        asyncio.run(bot.playback_loop())
    finally:
        bot_module.open_stream = orig_open
    return bot, player, seeks


def test_early_eof_resume_completes():
    bot, player, seeks = run_scripted([80, 130])
    check("early eof resumes once with seek", seeks == [0, 80])
    check("early eof resumed track completes", len(player.played) == 2)
    check("early eof resume drains queue", bot.current is None and not bot.queue)


def test_early_eof_twice_advances():
    bot, player, seeks = run_scripted([80, 10])
    check("early eof twice seeks", seeks == [0, 80])
    check("early eof twice stops after resume", len(player.played) == 2)
    check("early eof twice advances", bot.current is None and not bot.queue)


def test_eof_near_end_is_natural():
    bot, player, seeks = run_scripted([190])
    check("eof at 95pct no resume", seeks == [0] and len(player.played) == 1)
    check("eof at 95pct advances", bot.current is None and not bot.queue)


def test_skip_never_resumes():
    bot, player, seeks = run_scripted([50], interrupt_on=1)
    check("skip no resume", seeks == [0] and len(player.played) == 1)
    check("skip advances", bot.current is None and not bot.queue)


def test_stop_never_resumes():
    bot, player, seeks = run_scripted([50], stop_on=1)
    check("stop no resume", seeks == [0] and len(player.played) == 1)
    check("stop leaves voice after early end", bot._conn is None)


def test_open_stream_passes_seek():
    from rootbot.music import Lavalink

    class SeekPlayer:
        def __init__(self):
            self.calls = []

        def stream_feed(self, feed, seek=0):
            self.calls.append(("feed", feed, seek))
            return "pcm-feed"

        def stream_ytdlp(self, url, seek=0):
            self.calls.append(("ytdlp", url, seek))
            return "pcm-ytdlp"

    orig = bot_module.lavalink
    ll = Lavalink(password="x")
    ll.open_stream = lambda vid: "feed-" + vid
    bot_module.lavalink = ll
    try:
        p = SeekPlayer()
        out = bot_module.open_stream(
            p, "https://www.youtube.com/watch?v=abc123", seek=42
        )
        check("open_stream feed seek", out == "pcm-feed")
        check(
            "open_stream feed seek args",
            p.calls == [("feed", "feed-abc123", 42)],
        )
        bot_module.lavalink = Lavalink(password="x")
        bot_module.lavalink.password_file = "/nonexistent"
        import os as _os

        _os.environ.pop("LAVALINK_PASSWORD", None)
        p2 = SeekPlayer()
        out2 = bot_module.open_stream(p2, "https://example.com/song.mp3", seek=7)
        check("open_stream ytdlp seek", out2 == "pcm-ytdlp")
        check(
            "open_stream ytdlp seek args",
            p2.calls == [("ytdlp", "https://example.com/song.mp3", 7)],
        )
    finally:
        bot_module.lavalink = orig


def main():
    test_list_communities_parse()
    test_watcher_multi_community()
    test_follow_me_per_community()
    test_discover_api_and_fallback()
    test_gate_uses_voice_community()
    test_smart_shuffle_spread()
    test_cmd_shuffle_announces()
    test_autoplay_command()
    test_autoplay_refill_filters()
    test_autoplay_recent_filter_and_cap()
    test_autoplay_no_refill_cases()
    test_playback_loop_autoplay()
    test_playback_loop_stop_suppresses_autoplay()
    test_progress_bar()
    test_fit_text()
    test_cards()
    test_picker_card()
    test_client_edit_pin()
    test_dashboard_render()
    test_dashboard_create_and_pin()
    test_dashboard_adopt()
    test_dashboard_adopt_new_format()
    test_dashboard_pin_failure()
    test_dashboard_throttle()
    test_clean_query_root_links()
    test_cmd_play_wrapped_url()
    test_early_eof_resume_completes()
    test_early_eof_twice_advances()
    test_eof_near_end_is_natural()
    test_skip_never_resumes()
    test_stop_never_resumes()
    test_open_stream_passes_seek()
    print(f"ALL {len(passed)} checks passed")


if __name__ == "__main__":
    main()
