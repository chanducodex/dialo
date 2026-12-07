"""Settings from environment variables (and CLI flags), with safe local defaults."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass(frozen=True)
class Settings:
    engine_url: str = "http://localhost:18056"
    engine_key_file: Path = Path.home() / ".dialo" / "engine-api-key"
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

    @classmethod
    def from_env(cls) -> "Settings":
        base = cls()
        return cls(
            engine_url=_env("DIALO_ENGINE_URL", base.engine_url),
            engine_key_file=Path(_env("DIALO_ENGINE_KEY_FILE", str(base.engine_key_file))),
            data_dir=Path(_env("DIALO_DATA_DIR", str(base.data_dir))),
            claude_model=_env("DIALO_CLAUDE_MODEL", base.claude_model),
            docker_bin=_env("DIALO_DOCKER_BIN", base.docker_bin),
            hubspot_token=_env("HUBSPOT_TOKEN"),
            bot_name=_env("DIALO_BOT_NAME", base.bot_name),
            port=int(_env("DIALO_PORT", str(base.port))),
            auto_analyze=_env("DIALO_AUTO_ANALYZE", "true").lower() in {"1", "true", "yes"},
            auto_analyze_lookback_h=int(_env("DIALO_AUTO_ANALYZE_LOOKBACK_H", str(base.auto_analyze_lookback_h))),
        )

    def engine_api_key(self) -> str:
        key = _env("DIALO_ENGINE_KEY")
        if key:
            return key
        try:
            return self.engine_key_file.read_text(encoding="utf-8").strip()
        except OSError as error:
            raise RuntimeError(f"No Dialo engine key: set DIALO_ENGINE_KEY or create {self.engine_key_file}") from error
