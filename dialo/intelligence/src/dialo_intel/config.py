"""Settings from environment variables (and CLI flags), with safe local defaults."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _flag(name: str, default: bool) -> bool:
    return _env(name, "true" if default else "false").lower() in {"1", "true", "yes"}


def _domains(raw: str) -> tuple[str, ...]:
    return tuple(sorted({d.strip().lower().lstrip("@") for d in raw.split(",") if d.strip()}))


def _read_secret(env_name: str, path: Path, what: str) -> str:
    value = _env(env_name)
    if value:
        return value
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise RuntimeError(f"No {what}: set {env_name} or create {path}") from error


@dataclass(frozen=True)
class Settings:
    engine_url: str = "http://127.0.0.1:18056"     # not "localhost": Windows tries IPv6 first and stalls ~21 s per connection
    engine_key_file: Path = Path.home() / ".dialo" / "engine-api-key"
    engine_admin_url: str = "http://127.0.0.1:18057"
    engine_admin_key_file: Path = Path.home() / ".dialo" / "engine-admin-key"
    bot_container_prefix: str = "vexa-mtg-"           # how the engine names its bot containers
    data_dir: Path = Path.home() / ".dialo" / "data"
    claude_model: str = "sonnet"
    docker_bin: str = "docker"
    hubspot_token: str = field(default="", repr=False)   # empty -> preview only
    bot_name: str = "Dialo Notetaker"
    host: str = "127.0.0.1"
    port: int = 3220
    auto_analyze: bool = True
    auto_analyze_every_s: int = 60
    auto_analyze_lookback_h: int = 24
    plan_recordings: bool = True                  # Dialo decides which notetaker joins each calendar meeting
    plan_every_s: int = 60
    session_days: int = 7
    allow_registrations: bool = False             # invite-only unless switched on
    allowed_email_domains: tuple[str, ...] = ()   # empty -> any domain
    secure_cookies: bool = False                  # set when Dialo is served over https

    @classmethod
    def from_env(cls) -> "Settings":
        base = cls()
        return cls(
            engine_url=_env("DIALO_ENGINE_URL", base.engine_url),
            engine_key_file=Path(_env("DIALO_ENGINE_KEY_FILE", str(base.engine_key_file))),
            engine_admin_url=_env("DIALO_ENGINE_ADMIN_URL", base.engine_admin_url),
            engine_admin_key_file=Path(_env("DIALO_ENGINE_ADMIN_KEY_FILE", str(base.engine_admin_key_file))),
            bot_container_prefix=_env("DIALO_BOT_CONTAINER_PREFIX", base.bot_container_prefix),
            data_dir=Path(_env("DIALO_DATA_DIR", str(base.data_dir))),
            claude_model=_env("DIALO_CLAUDE_MODEL", base.claude_model),
            docker_bin=_env("DIALO_DOCKER_BIN", base.docker_bin),
            hubspot_token=_env("HUBSPOT_TOKEN"),
            bot_name=_env("DIALO_BOT_NAME", base.bot_name),
            port=int(_env("DIALO_PORT", str(base.port))),
            auto_analyze=_flag("DIALO_AUTO_ANALYZE", True),
            auto_analyze_lookback_h=int(_env("DIALO_AUTO_ANALYZE_LOOKBACK_H", str(base.auto_analyze_lookback_h))),
            plan_recordings=_flag("DIALO_PLAN_RECORDINGS", base.plan_recordings),
            session_days=max(1, int(_env("DIALO_SESSION_DAYS", str(base.session_days)))),
            allow_registrations=_flag("DIALO_ALLOW_REGISTRATIONS", base.allow_registrations),
            allowed_email_domains=_domains(_env("DIALO_ALLOWED_EMAIL_DOMAINS")),
            secure_cookies=_flag("DIALO_SECURE_COOKIES", base.secure_cookies),
        )

    def engine_api_key(self) -> str:
        """The operator's engine key (command line and the meetings recorded before sign-in)."""
        return _read_secret("DIALO_ENGINE_KEY", self.engine_key_file, "Dialo engine key")

    def engine_admin_key(self) -> str:
        """The engine's admin key: lets Dialo create accounts and issue each person a key."""
        return _read_secret("DIALO_ENGINE_ADMIN_KEY", self.engine_admin_key_file, "Dialo engine admin key")
