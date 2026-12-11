"""Settings from environment variables (and CLI flags), with safe local defaults."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


class ConfigError(ValueError):
    """A DIALO_* setting has a value Dialo can't use; the message names it and what it should be (never the value)."""


TRUE, FALSE = frozenset({"1", "true", "yes", "on"}), frozenset({"0", "false", "no", "off", ""})


def _flag(name: str, default: bool) -> bool:
    raw = _env(name, "true" if default else "false").lower()
    if raw not in TRUE | FALSE:
        raise ConfigError(f"{name} must be true or false.")
    return raw in TRUE


def _int(name: str, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number.") from None
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}.")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} must be at most {maximum}.")
    return value


def _domains(raw: str) -> tuple[str, ...]:
    return tuple(sorted({d.strip().lower().lstrip("@") for d in raw.split(",") if d.strip()}))


# (Dialo's own name, the name after DIALO_MS_ENV_PREFIX + "_" in another app's env file)
MS_NAMES = {"tenant": ("DIALO_MS_TENANT_ID", "TENANT_ID"),
            "client": ("DIALO_MS_CLIENT_ID", "CLIENT_ID"),
            "secret": ("DIALO_MS_CLIENT_SECRET", "CLIENT_SECRET")}
GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
COOKIE_NAME = re.compile(r"^[A-Za-z0-9_]{1,40}$")


def _env_file(path: str) -> dict[str, str]:
    """KEY=VALUE lines of a .env file (comments and blanks skipped). Never logged."""
    if not path:
        return {}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    pairs = (line.split("=", 1) for line in lines if "=" in line and not line.lstrip().startswith("#"))
    return {k.strip(): v.strip().strip('"').strip("'") for k, v in pairs}


def _microsoft() -> tuple[str, str, str]:
    """(tenant id, client id, secret) from DIALO_MS_* variables, else from the DIALO_MS_ENV_FILE file, which
    may name them another app's way: DIALO_MS_ENV_PREFIX=OTHER reads OTHER_TENANT_ID and so on (no default)."""
    from_file = _env_file(_env("DIALO_MS_ENV_FILE"))
    prefix = _env("DIALO_MS_ENV_PREFIX").rstrip("_")

    def pick(kind: str) -> str:
        own, suffix = MS_NAMES[kind]
        borrowed = from_file.get(f"{prefix}_{suffix}", "") if prefix else ""
        return _env(own) or from_file.get(own, "") or borrowed

    return pick("tenant"), pick("client"), pick("secret")


def _cookie_name(raw: str) -> str:
    return raw if COOKIE_NAME.fullmatch(raw) else "dialo_session"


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
    ffmpeg_bin: str = "ffmpeg"                    # cuts clip links' recordings; a name on PATH or a full path
    hubspot_token: str = field(default="", repr=False)   # empty -> preview only
    bot_name: str = "Dialo Notetaker"
    host: str = "127.0.0.1"
    port: int = 3220
    auto_analyze: bool = True
    auto_analyze_every_s: int = 60
    auto_analyze_lookback_h: int = 24
    plan_recordings: bool = True                  # Dialo decides which notetaker joins each calendar meeting
    plan_every_s: int = 60
    max_live_notetakers: int = 4                  # notetakers in meetings at once across everyone; 0 -> no limit
    exit_when_stalled: bool = False               # stop Dialo (so its container restarts) when a background loop stalls
    session_days: int = 7
    session_idle_hours: int = 24                  # a session unused this long ends (sign in again)
    allow_registrations: bool = False             # invite-only unless switched on
    allowed_email_domains: tuple[str, ...] = ()   # empty -> any domain
    secure_cookies: bool = False                  # set when Dialo is served over https
    behind_proxy: bool = False                    # Caddy in front: trust X-Forwarded-* (Dialo's port is never published)
    forwarded_allow_ips: str = "127.0.0.1"        # behind the proxy: X-Forwarded-* only from these addresses/networks
    public_mcp_url: str = ""                      # the engine's MCP address as people's apps reach it; empty: ask an admin
    captions: bool = True                        # Teams captions via `docker cp` on the engine host; off on a server
    captions_dir: str = ""                       # or saved caption files, <dir>/<meeting id>/*.captions.jsonl (a server)
    public_url: str = "http://dialo.localhost:3220"     # where people open Dialo (Microsoft sign-in returns here)
    session_cookie: str = "dialo_session"          # one name per instance, so live and staging never mix
    ms_tenant_id: str = ""                         # Microsoft Entra sign-in; all three empty -> not offered
    ms_client_id: str = ""
    ms_client_secret: str = field(default="", repr=False)
    keyterms_file: str = ""                        # the Company context page writes transcription key terms here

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
            ffmpeg_bin=_env("DIALO_FFMPEG") or base.ffmpeg_bin,
            hubspot_token=_env("HUBSPOT_TOKEN"),
            bot_name=_env("DIALO_BOT_NAME", base.bot_name),
            port=_int("DIALO_PORT", base.port, minimum=1, maximum=65535),
            auto_analyze=_flag("DIALO_AUTO_ANALYZE", True),
            auto_analyze_every_s=_int("DIALO_AUTO_ANALYZE_EVERY_S", base.auto_analyze_every_s, minimum=10),
            auto_analyze_lookback_h=_int("DIALO_AUTO_ANALYZE_LOOKBACK_H", base.auto_analyze_lookback_h, minimum=1),
            plan_recordings=_flag("DIALO_PLAN_RECORDINGS", base.plan_recordings),
            max_live_notetakers=_int("DIALO_MAX_LIVE_NOTETAKERS", base.max_live_notetakers, minimum=0),
            exit_when_stalled=_flag("DIALO_EXIT_WHEN_STALLED", base.exit_when_stalled),
            session_days=max(1, _int("DIALO_SESSION_DAYS", base.session_days)),
            session_idle_hours=_int("DIALO_SESSION_IDLE_HOURS", base.session_idle_hours, minimum=1, maximum=24 * 90),
            allow_registrations=_flag("DIALO_ALLOW_REGISTRATIONS", base.allow_registrations),
            allowed_email_domains=_domains(_env("DIALO_ALLOWED_EMAIL_DOMAINS")),
            secure_cookies=_flag("DIALO_SECURE_COOKIES", base.secure_cookies),
            host=_env("DIALO_HOST", base.host),
            behind_proxy=_flag("DIALO_BEHIND_PROXY", base.behind_proxy),
            forwarded_allow_ips=_env("DIALO_FORWARDED_ALLOW_IPS") or base.forwarded_allow_ips,
            public_mcp_url=_env("DIALO_PUBLIC_MCP_URL").rstrip("/"),
            captions=_flag("DIALO_CAPTIONS", base.captions),
            captions_dir=_env("DIALO_CAPTIONS_DIR", base.captions_dir),
            public_url=_env("DIALO_PUBLIC_URL", base.public_url).rstrip("/"),
            session_cookie=_cookie_name(_env("DIALO_SESSION_COOKIE", base.session_cookie)),
            **dict(zip(("ms_tenant_id", "ms_client_id", "ms_client_secret"), _microsoft())),
            keyterms_file=_env("DIALO_KEYTERMS_FILE"),
        )

    @property
    def microsoft_configured(self) -> bool:
        return bool(GUID.fullmatch(self.ms_tenant_id) and GUID.fullmatch(self.ms_client_id) and self.ms_client_secret)

    @property
    def cookie_secure(self) -> bool:
        """Secure cookies whenever people reach Dialo over https (or when switched on)."""
        return self.secure_cookies or self.public_url.lower().startswith("https://")

    @property
    def public_host(self) -> str:
        return (urlparse(self.public_url).hostname or "").lower()

    @property
    def public_origin(self) -> str:
        """host[:port] of the public URL, as browsers send it in Origin headers."""
        return urlparse(self.public_url).netloc.lower()

    def engine_api_key(self) -> str:
        """The operator's engine key (command line and the meetings recorded before sign-in)."""
        return _read_secret("DIALO_ENGINE_KEY", self.engine_key_file, "Dialo engine key")

    def engine_admin_key(self) -> str:
        """The engine's admin key: lets Dialo create accounts and issue each person a key."""
        return _read_secret("DIALO_ENGINE_ADMIN_KEY", self.engine_admin_key_file, "Dialo engine admin key")
