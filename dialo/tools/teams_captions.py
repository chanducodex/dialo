"""Stream Teams live-caption lines out of the running Vexa bot.

The bot (image vexaai/vexa-bot:v0.12.29-fakecam, VEXA_TEAMS_ENABLE_CAPTIONS=1) turns captions on
in its own Teams session and records each settled caption inside the container:
/tmp/captured-signal/*.captions.jsonl, records of type "caption". Teams rewrites a caption a few
times while it refines it ("1st" -> "first", punctuation), so this script keeps only the last
version of each utterance: it prints "[HH:MM:SS] Speaker: text" once the speaker starts a new
utterance (or after IDLE_FLUSH_SECONDS of quiet) and appends the same lines to
transcripts/<date>_teams_<meeting>_captions.md.

Runs inside WSL (needs the docker CLI). Standard library only.
    python3 teams_captions.py            # follows the first running bot
"""
import json
import re
import select
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BOT_NAME_PREFIX = "vexa-mtg-"
TAPE_GLOB = "/tmp/captured-signal/*.captions.jsonl"
OUT_DIR = Path(__file__).with_name("transcripts")
WAIT_FOR_BOT_SECONDS = 120
IDLE_FLUSH_SECONDS = 5
SAME_UTTERANCE_WORDS = 3  # refinements of one caption keep their first words


def opening_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())[:SAME_UTTERANCE_WORDS]


def is_refinement(previous: dict, record: dict) -> bool:
    return previous.get("name") == record.get("name") and \
        opening_words(previous.get("text", "")) == opening_words(record.get("text", ""))


def find_bot() -> str | None:
    deadline = time.time() + WAIT_FOR_BOT_SECONDS
    while time.time() < deadline:
        result = subprocess.run(["docker", "ps", "--filter", f"name=^{BOT_NAME_PREFIX}", "--format", "{{.Names}}"],
                                capture_output=True, text=True, timeout=30)
        names = [n for n in result.stdout.split() if n.startswith(BOT_NAME_PREFIX)]
        if names:
            return names[0]
        time.sleep(2)
    return None


def meeting_id_of(container: str) -> str:
    env = subprocess.run(["docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", container],
                         capture_output=True, text=True, timeout=30).stdout.splitlines()
    raw = next((line.split("=", 1)[1] for line in env if line.startswith("BOT_CONFIG=")), "{}")
    return str(json.loads(raw).get("nativeMeetingId", "meeting"))


def format_caption(record: dict) -> str:
    stamp = datetime.fromtimestamp(float(record.get("t", time.time() * 1000)) / 1000).strftime("%H:%M:%S")
    return f"[{stamp}] {record.get('name') or '?'}: {(record.get('text') or '').strip()}"


def follow(container: str) -> None:
    OUT_DIR.mkdir(exist_ok=True)
    out_file = OUT_DIR / f"{datetime.now():%Y-%m-%d_%H%M}_teams_{meeting_id_of(container)}_captions.md"
    out_file.write_text(f"# Teams captions ({container})\n\n", encoding="utf-8")
    print(f"following captions from {container} -> {out_file}", flush=True)
    # Wait for the captions file to exist, then follow it (tail -F re-opens it if it is recreated).
    command = f"until ls {TAPE_GLOB} >/dev/null 2>&1; do sleep 1; done; tail -n +1 -F {TAPE_GLOB} 2>/dev/null"
    tail = subprocess.Popen(["docker", "exec", container, "sh", "-c", command], stdout=subprocess.PIPE, text=True)
    pending: dict | None = None
    last_record_at = time.time()
    with out_file.open("a", encoding="utf-8") as sink:
        def emit(record: dict) -> None:
            text = format_caption(record)
            print(text, flush=True)
            sink.write(f"- {text}\n")
            sink.flush()

        while True:
            ready, _, _ = select.select([tail.stdout], [], [], 1.0)
            if not ready:
                if pending and time.time() - last_record_at >= IDLE_FLUSH_SECONDS:
                    emit(pending)
                    pending = None
                if tail.poll() is not None:
                    break
                continue
            line = tail.stdout.readline()
            if not line:
                break
            try:
                record = json.loads(line.strip())
            except json.JSONDecodeError:
                continue
            if record.get("type") != "caption" or not (record.get("text") or "").strip():
                continue
            last_record_at = time.time()
            if pending and not is_refinement(pending, record):
                emit(pending)
            pending = record
        if pending:
            emit(pending)
    print("bot left - caption stream ended", flush=True)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    bot = find_bot()
    if bot is None:
        print("no bot started within the wait window", flush=True)
        sys.exit(1)
    follow(bot)
