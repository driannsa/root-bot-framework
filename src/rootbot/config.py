import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

from rootbot.deprecation import next_minor_version, resolve_aliased_keys
from rootbot.errors import ConfigError, TokenMissingError

__all__ = [
    "CONFIG_KEY_ALIASES",
    "BotConfig",
    "SecretStr",
    "load_config",
    "load_token",
]

TOKEN_HINT = (
    "ROOT_TOKEN is not set: put it in the environment or in a .env file "
    "(see .env.example), or pass token= to Bot"
)


class SecretStr:
    """A secret string whose repr/str are always masked (plan T2.2).

    The raw value is only available through :meth:`reveal`. Equality
    against a plain string (or another SecretStr) compares the raw
    values, so existing checks like ``cfg.token == "abc"`` keep working
    without ever printing the secret.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "SecretStr('***')"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        if isinstance(other, SecretStr):
            return self._value == other._value
        if isinstance(other, str):
            return self._value == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._value)


def _type_name(value: object) -> str:
    return type(value).__name__


# A dotted module name as it may appear in a plugin config entry:
# identifier segments joined by single dots ("sibhelper",
# "myplugins.dice"). Used to validate the modules a reload is
# allowed to purge; anything else is refused before it can name a
# sys.modules entry.
MODULE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")

# Config-key aliases (Std section 28): old name -> current name
# for keys renamed in a release. An alias keeps the old key
# working for ONE release: load_config renames it and emits a
# RootBotDeprecationWarning naming the removal version (the
# next minor bump), where the alias is deleted again. The
# stability policy in the guide lists the live aliases;
# currently there are none.
CONFIG_KEY_ALIASES: dict[str, str] = {}


@dataclass
class BotConfig:
    token: SecretStr | None = None
    prefix: str = "!"
    community_id: str | None = None
    container_id: str | None = None
    communities: list[Any] = field(default_factory=list)
    # Plugins to load at startup (Std §4): dotted module paths
    # (strings), plugin objects, or dicts of the form
    # {"module": "myplugins.dice", "purge_modules": ["sibhelper"]}
    # naming extra modules a reload of that plugin also purges,
    # each with its submodules (see Bot._purge_plugin_modules for
    # the exact scope).
    # Loaded in dependency order by Bot.load_config_plugins. Empty
    # means no plugins, as before.
    plugins: list[Any] = field(default_factory=list)
    error_reply: str | None = None
    poll_seconds: float = 2.0
    rescan_seconds: float = 60.0
    request_timeout: float = 30.0
    shutdown_timeout: float = 5.0
    send_queue_size: int = 100
    max_inflight_dispatches: int = 32
    max_pending_asks_per_user: int = 1
    # Plugin lifecycle bounds (Std §4): a plugin's setup must finish
    # within plugin_setup_timeout seconds and its teardown within
    # plugin_teardown_timeout, or the load/unload fails with
    # PluginTimeoutError instead of hanging the bot. Real time, not
    # the bot Clock: these bound hung operator code, the same reason
    # shutdown_timeout is a real-time bound.
    plugin_setup_timeout: float = 30.0
    plugin_teardown_timeout: float = 10.0
    # How long unload/reload waits for a plugin's context-spawned
    # tasks to die after cancelling them (Std §4). A task that
    # swallows CancelledError cannot hang the unload past this
    # bound; it is warned about by name and abandoned. Real time,
    # like the other plugin timeouts.
    plugin_task_cancel_timeout: float = 5.0
    # The bound on plugin voice operations (Std §4): joining,
    # starting playback, seeking and leaving through a plugin's
    # voice connection must complete within this many seconds or
    # raise PluginTimeoutError. wait_finished is deliberately NOT
    # bounded by it: a track is as long as it is. Real time, like
    # the other plugin timeouts.
    plugin_voice_timeout: float = 15.0
    # SSRF policy for plugin voice URLs (Std §4): play_url never
    # hands a URL to ffmpeg; the framework fetches it through the
    # validating fetcher (rootbot.voice.fetch) and pipes the bytes.
    # allow_private_hosts lists hostnames exempt from the
    # public-address rule (their addresses are still resolved and
    # pinned, never re-resolved); empty means no exemptions.
    # voice_url_ports lists the ports a playback URL may use.
    # voice_url_max_bytes caps a fetched body; a stream with no
    # declared length is bounded by the idle timeout and the
    # playback lifecycle instead. The two timeouts bound the
    # connect and the gap between reads, never a whole track.
    # voice_url_dns_timeout bounds name resolution on every
    # fetch hop (the initial URL and every redirect), and the
    # fetcher additionally runs at most 4 resolutions at once
    # process-wide, so a hanging or slow resolver stalls neither
    # one fetch nor a burst of them. Note allow_private_hosts
    # never exempts the fetcher's hard-deny list (the link-local
    # ranges and the well-known cloud metadata addresses): those
    # stay blocked for allowlisted hosts too.
    allow_private_hosts: list[str] = field(default_factory=list)
    voice_url_ports: list[int] = field(default_factory=lambda: [80, 443])
    voice_url_max_bytes: int = 512 * 1024 * 1024
    voice_url_connect_timeout: float = 10.0
    voice_url_idle_timeout: float = 15.0
    voice_url_dns_timeout: float = 5.0
    payload_dir: str | None = None
    owner_id: str | None = None
    auto_help: bool = True
    allow_mass_mentions: bool = False
    settings_file: str | None = None
    message_limit: int = 2000
    cooldown_reply: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Accept a plain string for convenience; store only the wrapper.
        raw: object = self.token
        if isinstance(raw, str):
            self.token = SecretStr(raw)

    def validate(self) -> None:
        token_value: object = self.token
        if token_value is not None and not isinstance(token_value, SecretStr):
            raise ConfigError(f"token must be a string, got {_type_name(token_value)}")
        if not isinstance(self.prefix, str) or not self.prefix:
            raise ConfigError("prefix must be a non-empty string")
        for key in (
            "community_id",
            "container_id",
            "owner_id",
            "error_reply",
            "cooldown_reply",
        ):
            value = getattr(self, key)
            if value is not None and not isinstance(value, str):
                raise ConfigError(
                    f"{key} must be a string or None, got {_type_name(value)}"
                )
        if not isinstance(self.communities, list):
            raise ConfigError(
                f"communities must be a list, got {_type_name(self.communities)}"
            )
        if not isinstance(self.plugins, list):
            raise ConfigError(f"plugins must be a list, got {_type_name(self.plugins)}")
        for entry in self.plugins:
            if isinstance(entry, dict):
                self._validate_plugin_entry(entry)
        for key in (
            "poll_seconds",
            "rescan_seconds",
            "request_timeout",
            "shutdown_timeout",
            "plugin_setup_timeout",
            "plugin_teardown_timeout",
            "plugin_task_cancel_timeout",
            "plugin_voice_timeout",
        ):
            value = getattr(self, key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(f"{key} must be a number, got {_type_name(value)}")
        if self.poll_seconds <= 0:
            raise ConfigError("poll_seconds must be positive")
        if self.plugin_voice_timeout <= 0:
            raise ConfigError("plugin_voice_timeout must be positive")
        if not isinstance(self.allow_private_hosts, list) or not all(
            isinstance(host, str) and host for host in self.allow_private_hosts
        ):
            raise ConfigError(
                "allow_private_hosts must be a list of hostnames, "
                f"got {self.allow_private_hosts!r}"
            )
        if (
            not isinstance(self.voice_url_ports, list)
            or not self.voice_url_ports
            or any(
                isinstance(port, bool)
                or not isinstance(port, int)
                or not 1 <= port <= 65535
                for port in self.voice_url_ports
            )
        ):
            raise ConfigError(
                "voice_url_ports must be a non-empty list of port "
                f"numbers, got {self.voice_url_ports!r}"
            )
        if (
            isinstance(self.voice_url_max_bytes, bool)
            or not isinstance(self.voice_url_max_bytes, int)
            or self.voice_url_max_bytes < 1
        ):
            raise ConfigError(
                "voice_url_max_bytes must be a positive integer, "
                f"got {self.voice_url_max_bytes!r}"
            )
        for key in (
            "voice_url_connect_timeout",
            "voice_url_idle_timeout",
            "voice_url_dns_timeout",
        ):
            value = getattr(self, key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(f"{key} must be a number, got {_type_name(value)}")
            if value <= 0:
                raise ConfigError(f"{key} must be positive")
        if self.plugin_setup_timeout <= 0:
            raise ConfigError("plugin_setup_timeout must be positive")
        if self.plugin_teardown_timeout <= 0:
            raise ConfigError("plugin_teardown_timeout must be positive")
        if self.plugin_task_cancel_timeout <= 0:
            raise ConfigError("plugin_task_cancel_timeout must be positive")
        if self.rescan_seconds < 0:
            raise ConfigError("rescan_seconds must not be negative")
        if self.request_timeout <= 0:
            raise ConfigError("request_timeout must be positive")
        if self.shutdown_timeout < 0:
            raise ConfigError("shutdown_timeout must not be negative")
        if isinstance(self.send_queue_size, bool) or not isinstance(
            self.send_queue_size, int
        ):
            raise ConfigError(
                f"send_queue_size must be an integer, "
                f"got {_type_name(self.send_queue_size)}"
            )
        if self.send_queue_size < 1:
            raise ConfigError("send_queue_size must be at least 1")
        for key in ("max_inflight_dispatches", "max_pending_asks_per_user"):
            value = getattr(self, key)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ConfigError(f"{key} must be an integer, got {_type_name(value)}")
            if value < 1:
                raise ConfigError(f"{key} must be at least 1")
        if self.payload_dir is not None and not isinstance(self.payload_dir, str):
            raise ConfigError(
                f"payload_dir must be a string or None, "
                f"got {_type_name(self.payload_dir)}"
            )
        if isinstance(self.message_limit, bool) or not isinstance(
            self.message_limit, int
        ):
            raise ConfigError(
                f"message_limit must be an integer, "
                f"got {_type_name(self.message_limit)}"
            )
        if self.message_limit < 100:
            raise ConfigError("message_limit must be at least 100")
        if not isinstance(self.auto_help, bool):
            raise ConfigError(
                f"auto_help must be a boolean, got {_type_name(self.auto_help)}"
            )
        if not isinstance(self.allow_mass_mentions, bool):
            raise ConfigError(
                f"allow_mass_mentions must be a boolean, "
                f"got {_type_name(self.allow_mass_mentions)}"
            )
        if self.settings_file is not None and not isinstance(self.settings_file, str):
            raise ConfigError(
                f"settings_file must be a string or None, "
                f"got {_type_name(self.settings_file)}"
            )

    @staticmethod
    def _validate_plugin_entry(entry: dict[Any, Any]) -> None:
        """Validate one dict-form plugin entry (Std §4).

        The dict form exists to declare ``purge_modules``: extra
        modules a reload of this plugin purges from sys.modules,
        each with its submodules. Only the keys "module" and
        "purge_modules"
        are defined, and every module named must be module-shaped
        (see MODULE_NAME_RE): a purge list that could name anything
        else would let config delete arbitrary sys.modules entries.
        """
        unknown = sorted(set(entry) - {"module", "purge_modules"})
        if unknown:
            raise ConfigError(f"plugin entry has unknown keys: {unknown}")
        module = entry.get("module")
        if not isinstance(module, str) or not MODULE_NAME_RE.match(module):
            raise ConfigError(
                f"plugin entry module must be a dotted module name, got {module!r}"
            )
        purge = entry.get("purge_modules", [])
        if not isinstance(purge, list) or not all(
            isinstance(name, str) and MODULE_NAME_RE.match(name) for name in purge
        ):
            raise ConfigError(
                f"plugin entry purge_modules must be a list of dotted "
                f"module names, got {purge!r}"
            )


def parse_dotenv(path: str | None) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path or not os.path.exists(path):
        return values
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def dotenv_candidates() -> list[str]:
    out = []
    if os.environ.get("ROOTBOT_ENV"):
        out.append(os.environ["ROOTBOT_ENV"])
    out.append(".env")
    out.append(os.path.join(os.path.dirname(__file__), "..", ".env"))
    return out


def load_token(env_file: str | None = None) -> str:
    token = os.environ.get("ROOT_TOKEN", "").strip()
    if token:
        return token
    candidates = [env_file] if env_file else dotenv_candidates()
    for path in candidates:
        token = parse_dotenv(path).get("ROOT_TOKEN", "").strip()
        if token:
            return token
    raise TokenMissingError(TOKEN_HINT)


def load_config(env_file: str | None = None, json_file: str | None = None) -> BotConfig:
    cfg = BotConfig()
    cfg.token = SecretStr(load_token(env_file))
    if os.environ.get("ROOTBOT_OWNER_ID"):
        cfg.owner_id = os.environ["ROOTBOT_OWNER_ID"]
    data: dict[str, Any] = {}
    if json_file:
        if not os.path.exists(json_file):
            raise ConfigError(f"config file not found: {json_file}")
        with open(json_file) as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ConfigError(
                f"config file {json_file} must contain a JSON object, "
                f"got {_type_name(data)}"
            )
    if data:
        # Config-key aliases (Std section 28): rename old keys
        # (with a deprecation warning) before the known/extra
        # split, so an aliased key lands on its field instead of
        # in extra. The version import is lazy because
        # rootbot/__init__ imports this module.
        from rootbot import __version__

        data = resolve_aliased_keys(
            data, CONFIG_KEY_ALIASES, removal=next_minor_version(__version__)
        )
    known = {
        "prefix",
        "community_id",
        "container_id",
        "communities",
        "plugins",
        "error_reply",
        "poll_seconds",
        "rescan_seconds",
        "request_timeout",
        "shutdown_timeout",
        "send_queue_size",
        "plugin_setup_timeout",
        "plugin_teardown_timeout",
        "plugin_task_cancel_timeout",
        "plugin_voice_timeout",
        "allow_private_hosts",
        "voice_url_ports",
        "voice_url_max_bytes",
        "voice_url_connect_timeout",
        "voice_url_idle_timeout",
        "voice_url_dns_timeout",
        "payload_dir",
        "owner_id",
        "auto_help",
        "allow_mass_mentions",
        "settings_file",
        "message_limit",
        "cooldown_reply",
    }
    for key, value in data.items():
        if key in known:
            setattr(cfg, key, value)
        else:
            cfg.extra[key] = value
    cfg.validate()
    return cfg
