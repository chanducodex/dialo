# Dialo by Atlas Systems

Dialo is Atlas Systems' meeting recorder and revenue-intelligence product. It is built on
[Vexa](https://github.com/Vexa-ai/vexa) v0.12.28 (Apache-2.0). This `dialo/` folder holds everything Atlas added. The
rest of the tree is Vexa as released, apart from one fix to the transcription Dockerfile.

## What's here

| Path | What it is |
|---|---|
| `brand/` | Logo kit: "Voice D" emblem (voice bars that form a D, woven like the Atlas emblem), lockups, wordmark drawn as geometric outlines (no font licence), dark and one-colour versions, small-size icon, app and web icons, loading animation, 3D hero render (`3d/dialo-hero.blend`, Blender 5.2), usage guide (`brand-guide.html`). `build_kit.py` regenerates every SVG. |
| `deploy/bot-fakecam.Dockerfile` | Teams fix: gives the bot's Chromium a fake camera. Without it, Teams' combined mic+camera check fails, the bot joins with audio off and records silence. It also turns on Teams live captions in the bot (`VEXA_TEAMS_ENABLE_CAPTIONS=1`). Build: `docker build -f deploy/bot-fakecam.Dockerfile -t vexaai/vexa-bot:v0.12.29-fakecam .`, then set `BROWSER_IMAGE` to that tag. |
| `deploy/dashboard.override.yml` | Turns on the optional Dashboard (port 13001) with email-only sign-in for single-machine use, and sets the default bot name. Use it with `docker compose -f docker-compose.yml -f dashboard.override.yml --profile dashboard up -d`. **Replace direct login with Microsoft sign-in before exposing the Dashboard on a network.** |
| `tools/vexa.ps1` | Windows helper: `join <meeting link>`, `transcript [-Watch] [-Save]`, `stop`, `status`, `recordings`, `up`, `down`, `open`, `watcher`. |
| `tools/auto_leave_watcher.py` | Removes a Teams bot 60 s after every other participant has left (Vexa's own rule is silence-based). |
| `tools/teams_captions.py` | Streams the Teams live captions the bot records, one final line per sentence, to `transcripts/*_captions.md`. |

## Changed in the Vexa tree

- `core/meetings/services/transcription/Dockerfile` now uses CUDA 12.8 and CTranslate2 >= 4.9.1, so the GPU transcription
  unit runs on Blackwell GPUs (RTX 50xx). On CUDA 12.3 with CTranslate2 4.8 it fails with
  `CUBLAS_STATUS_NOT_SUPPORTED`. This was verified on an RTX 5070 Laptop GPU: a 30 s clip transcribed in 1.6 s with `large-v3-turbo` in float16.

## Settings used with this branch (`deploy/compose/.env`, no secrets)

```
IMAGE_TAG=v0.12.28
BROWSER_IMAGE=vexaai/vexa-bot:v0.12.29-fakecam
TRANSCRIPTION_SERVICE_URL=http://host.docker.internal:8083   # GPU unit from deploy/transcription
RECORDING_ENABLED=true
BOT_ALONE_SILENCE_WINDOW_MS=120000                            # leave after 2 min of silence
```
In `deploy/transcription/.env`, set `COMPUTE_TYPE=float16`.

## Known limits

- Vexa records audio only. There is no video recording path.
- Teams audio for an anonymous bot is occasionally silent on some joins. The Teams captions feed covers those gaps.
- The name "Dialo" still needs a professional trademark search before external launch.

Licence: Apache-2.0, as upstream (`LICENSE`, `NOTICE`). "Vexa" is the upstream project's name. Dialo is not affiliated with or endorsed by Vexa.
