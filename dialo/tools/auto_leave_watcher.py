"""Remove the Dialo Teams notetaker about a minute after every other participant has left.

The engine's own auto-leave is silence-based (BOT_ALONE_SILENCE_WINDOW_MS). This watcher adds a
headcount rule for Teams: the bot logs how many participant tiles it sees every few seconds
("Scanned N participants"). Once only the bot's own tile is left for ALONE_SECONDS, the watcher
asks the Dialo engine to stop that bot.

Runs inside WSL (needs the docker CLI). Standard library only.
    python3 auto_leave_watcher.py            # run until stopped
"""
import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

API_BASE = os.environ.get("DIALO_ENGINE_URL", "http://localhost:18056")
KEY_FILE = Path(os.environ.get("DIALO_ENGINE_KEY_FILE", Path(__file__).with_name(".dialo-engine-key")))
ALONE_SECONDS = int(os.environ.get("DIALO_ALONE_SECONDS", "60"))
POLL_SECONDS = int(os.environ.get("DIALO_WATCH_POLL_SECONDS", "5"))
BOT_NAME_PREFIX = "vexa-mtg-"

SCANNED_RE = re.compile(r"Scanned (\d+) participants")
ADMITTED_RE = re.compile(r"Bot was admitted to the Teams meeting")

log = logging.getLogger("auto-leave")


@dataclass
class BotState:
    platform: str
    native_meeting_id: str
    admitted_at: float | None = None
    last_company_at: float | None = None
    stop_requested: bool = False
    log_cursor: str | None = None  # None = read the whole log on first look


WINDOWS_DOCKER = "/mnt/c/Program Files/Docker/Docker/resources/bin/docker.exe"


def pick_docker_binary() -> str:
    """Use WSL's docker when Docker Desktop's WSL integration works, else the Windows CLI.

    The Windows docker.exe talks to Docker Desktop over its named pipe, so the watcher keeps
    working even while the Ubuntu integration is broken.
    """
    for candidate in ("docker", WINDOWS_DOCKER):
        try:
            probe = subprocess.run([candidate, "ps", "-q", "--filter", "name=^vexa-v012-gateway"],
                                   capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0 and probe.stdout.strip():
            return candidate
    return "docker"


DOCKER_BIN = pick_docker_binary()


def run_docker(*args: str) -> str:
    result = subprocess.run([DOCKER_BIN, *args], capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:2])} failed: {result.stderr.strip()[:200]}")
    return result.stdout + result.stderr  # bot logs go to both streams


def running_bots() -> list[str]:
    names = run_docker("ps", "--filter", f"name=^{BOT_NAME_PREFIX}", "--format", "{{.Names}}").split()
    return [name for name in names if name.startswith(BOT_NAME_PREFIX)]


def read_bot_identity(container: str) -> BotState | None:
    env_lines = run_docker("inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", container).splitlines()
    raw = next((line.split("=", 1)[1] for line in env_lines if line.startswith("BOT_CONFIG=")), None)
    if raw is None:
        return None
    config = json.loads(raw)
    return BotState(platform=config.get("platform", ""), native_meeting_id=str(config.get("nativeMeetingId", "")))


def stop_bot(state: BotState) -> None:
    key = KEY_FILE.read_text(encoding="utf-8").strip()
    url = f"{API_BASE}/bots/{state.platform}/{urllib.request.quote(state.native_meeting_id, safe='')}"
    request = urllib.request.Request(url, method="DELETE", headers={"X-API-Key": key})
    with urllib.request.urlopen(request, timeout=15) as response:
        log.info("stop requested for %s %s -> HTTP %s", state.platform, state.native_meeting_id, response.status)


def update_from_logs(container: str, state: BotState, now: float) -> None:
    since_args = ["--since", state.log_cursor] if state.log_cursor else []
    state.log_cursor = f"{int(now)}"
    for line in run_docker("logs", *since_args, container).splitlines():
        if state.admitted_at is None and ADMITTED_RE.search(line):
            state.admitted_at = now
            state.last_company_at = now
            log.info("%s admitted to %s %s", container, state.platform, state.native_meeting_id)
        match = SCANNED_RE.search(line)
        if match and int(match.group(1)) > 1:
            state.last_company_at = now


def check_bot(container: str, state: BotState, now: float) -> None:
    update_from_logs(container, state, now)
    if state.stop_requested or state.admitted_at is None or state.last_company_at is None:
        return
    alone_for = now - state.last_company_at
    if alone_for >= ALONE_SECONDS:
        log.info("%s alone for %ds (only its own tile) - removing it", container, int(alone_for))
        state.stop_requested = True
        stop_bot(state)


def watch() -> None:
    log.info("watching Teams bots; leave after %ds alone (poll %ds; docker: %s)", ALONE_SECONDS, POLL_SECONDS, DOCKER_BIN)
    states: dict[str, BotState] = {}
    while True:
        now = time.time()
        try:
            live = running_bots()
            for container in live:
                if container not in states:
                    identity = read_bot_identity(container)
                    if identity is None or identity.platform != "teams":
                        continue
                    states[container] = identity
                    log.info("tracking %s (%s %s)", container, identity.platform, identity.native_meeting_id)
                check_bot(container, states[container], now)
            for gone in set(states) - set(live):
                states.pop(gone)
        except (RuntimeError, OSError, ValueError, urllib.error.URLError, subprocess.TimeoutExpired) as error:
            log.warning("watch cycle failed: %s", error)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    watch()
