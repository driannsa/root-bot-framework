import json
import os
from dataclasses import dataclass, field
from typing import Any

from rootbot.errors import ConfigError, TokenMissingError

__all__ = ["BotConfig", "load_config", "load_token"]

TOKEN_HINT = (
    "ROOT_TOKEN is not set: put it in the environment or in a .env file "
    "(see .env.example), or pass token= to Bot"
)


@dataclass
class BotConfig:
    token: str | None = None
    prefix: str = "!"
    community_id: str | None = None
    container_id: str | None = None
    communities: list[Any] = field(default_factory=list)
    error_reply: str | None = None
    poll_seconds: float = 2.0
    rescan_seconds: float = 60.0
    owner_id: str | None = None
    auto_help: bool = True
    message_limit: int = 2000
    cooldown_reply: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        if not isinstance(self.prefix, str) or not self.prefix:
            raise ConfigError("prefix must be a non-empty string")
        if self.poll_seconds <= 0:
            raise ConfigError("poll_seconds must be positive")
        if self.rescan_seconds < 0:
            raise ConfigError("rescan_seconds must not be negative")
        if self.message_limit < 100:
            raise ConfigError("message_limit must be at least 100")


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
    cfg.token = load_token(env_file)
    if os.environ.get("ROOTBOT_OWNER_ID"):
        cfg.owner_id = os.environ["ROOTBOT_OWNER_ID"]
    data = {}
    if json_file:
        if not os.path.exists(json_file):
            raise ConfigError(f"config file not found: {json_file}")
        with open(json_file) as fh:
            data = json.load(fh)
    known = {
        "prefix",
        "community_id",
        "container_id",
        "communities",
        "error_reply",
        "poll_seconds",
        "rescan_seconds",
        "owner_id",
        "auto_help",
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
