# Dialo STT adapter (hosted transcription, DEMO ONLY)

> **Demo only.** With `STT_PROVIDER=deepgram` or `elevenlabs`, the audio of every speaker turn (windows of 2 to
> 30 s, re-sent repeatedly while the engine confirms words) **leaves this machine** and goes to a US cloud
> provider. **Never join customer calls (for anyone whose contract forbids a cloud STT sub-processor) with a
> notetaker that is pointed at this adapter.** Hosted transcription is **off by default**: there is no default
> provider, the service refuses to start without an explicit `STT_PROVIDER` and, for a hosted one, a non-empty key,
> and the compose overlay only starts it under the `hosted-stt` profile.

A small, stateless FastAPI service that implements the meeting engine's "bring your own STT" contract
(`POST /v1/audio/transcriptions`, OpenAI-shaped multipart in, `verbose_json` out) on top of Deepgram, ElevenLabs
Scribe, or a deterministic offline fake. The engine and Dialo are not modified; the engine just points
`TRANSCRIPTION_SERVICE_URL` at it. Background and the options considered:
`dialo-docs/deploy/hosted-transcription-options.md` (Option A).

```
engine notetaker (bot)  --POST wav, Bearer-->  stt-adapter  --HTTPS-->  Deepgram | ElevenLabs
   re-sends a growing 2 s window                 stateless               (fake: no network at all)
   <-- {text, language, duration, segments[{start,end,text,words}]} --
```

## Engine side (the exact settings)

In the engine's environment (on the server: the same root-only `/opt/dialo/.env` the compose project reads):

```bash
TRANSCRIPTION_SERVICE_URL=http://stt-adapter:8000     # base URL: the engine appends /v1/audio/transcriptions
TRANSCRIPTION_SERVICE_TOKEN=${STT_ADAPTER_TOKEN}      # the same value the adapter checks
TRANSCRIPTION_MODEL=                                  # leave empty: the adapter ignores the model field
```

Adapter side (same file):

```bash
STT_PROVIDER=deepgram            # or elevenlabs (or fake for a dry run); no default
STT_ADAPTER_TOKEN=<at least 16 random characters, e.g. the output of: openssl rand -hex 24>
DEEPGRAM_API_KEY=                # set with the command below, never typed into a shell line
ELEVENLABS_API_KEY=              # only if STT_PROVIDER=elevenlabs
```

Start it (the overlay is `compose.stt-adapter.yml`; it has no published ports and sits on the engine's `vexa`
network, where the notetaker containers can resolve `stt-adapter`):

```bash
docker compose --project-directory <repo>/deploy/compose \
  -f <repo>/deploy/compose/docker-compose.yml -f <repo>/dialo/deploy/hetzner/docker-compose.prod.yml \
  -f <repo>/dialo/stt-adapter/compose.stt-adapter.yml --profile hosted-stt up -d --build stt-adapter
```

To switch it off again: unset the three `TRANSCRIPTION_*` variables (or point them back at the previous STT),
and `docker compose ... stop stt-adapter`.

### Set the API key without it reaching shell history or logs

One command on the server (it prompts with no echo, takes the value from the terminal, not from an argument, so it
is not in history or `ps`; it replaces any old line, keeps the other lines, keeps the file's owner and mode, and
creates a new file as `600`):

```bash
sudo bash <repo>/dialo/stt-adapter/scripts/set-secret.sh DEEPGRAM_API_KEY      # file defaults to /opt/dialo/.env
```

Use `ELEVENLABS_API_KEY` or `STT_ADAPTER_TOKEN` as the name for the other secrets. Do not pipe the value in
(`echo KEY | ...`): that is typed in your shell and lands in history. Docker passes the value to the container as an
environment variable; the adapter never logs it (see Privacy).

## What the adapter does

| Request | Behaviour |
|---|---|
| `POST /v1/audio/transcriptions` | Bearer-token auth; multipart `file` (16 kHz mono 16-bit PCM WAV, what the bot sends), `model` (ignored), `language`, `prompt` (ignored, never forwarded), `response_format` `verbose_json` / `json` (default) / `text`, `timestamp_granularities` and the other fields are tolerated and ignored. |
| `GET /health` | No auth, no provider call. Reports provider, mode (`hosted-demo` or `local-fake`), usage counters (requests, audio seconds, errors). |

Response (`verbose_json`): `{text, language, duration, segments:[{id,start,end,text,words:[{word,start,end,probability}]}]}`,
times in seconds relative to the start of the submitted window, segment text with a leading space. No
`avg_logprob`/`no_speech_prob`/`compression_ratio`, so the engine's own hallucination filter does not act on it
(its phrase-list filter still does). `language` is the pinned request language, else the provider's detection, else
`unknown`.

### Providers

- **deepgram**: `POST https://api.deepgram.com/v1/listen`, raw WAV body, `Authorization: Token <key>`,
  `model=nova-3`, `utterances=true`, `smart_format=true`, **`mip_opt_out=true` on every call (not configurable)**,
  `language=<request>` or `detect_language=true`.
- **elevenlabs**: `POST https://api.elevenlabs.io/v1/speech-to-text`, multipart, `model_id=scribe_v2`,
  `timestamps_granularity=word`, `diarize=false`, `tag_audio_events=false`, **`enable_logging=false` on every
  call (not configurable)**. ElevenLabs offers zero retention to enterprise accounts only; with another account the
  provider refuses and the adapter fails loudly with the provider's status, it never retries with logging on.
- **fake**: no network. Words are derived from a hash of each 0.4 s audio frame, so the same audio gives the same
  words at any window offset and a longer window extends a shorter one. For tests and dry runs.

### Segmentation (what the engine's confirm loop needs)

The engine confirms the common word prefix of two consecutive results and then confirms only whole segments inside
it, so one big segment per window would never confirm early. The adapter builds its own segments from the provider's
words (not the provider's utterances, whose cut points can shift between windows). The rule is causal: a boundary
falls after sentence-ending punctuation (abbreviations such as `Dr.` and initials excluded), before a word after a
pause over 0.8 s, and before a word that would make the segment longer than 15 s. Boundary decisions depend only on
words up to that point, so a longer window never re-cuts a segment a shorter window closed
(`tests/test_segmenter.py::test_prefix_stability_for_every_growing_window`, `tests/test_replay.py`).
`STT_TEXT_STYLE=plain` lower-cases and strips punctuation from the returned words if confirmation turns out to stall
on formatting differences between windows (the engine compares words exactly).

### Limits, retries, errors

| Setting | Default | Meaning |
|---|---|---|
| `STT_MAX_AUDIO_BYTES` | 2000000 | Audio part size; request body capped at this plus 16 kB, also when chunked |
| `STT_MAX_AUDIO_SECONDS` | 35 | The engine's buffer cap is 30 s |
| `STT_MAX_CONCURRENCY` / `STT_QUEUE_WAIT_S` | 8 / 5 | Provider calls in flight; a request that waits longer gets 429 `adapter_busy` + `Retry-After: 1` |
| `STT_PROVIDER_TIMEOUT_S` / `STT_TOTAL_TIMEOUT_S` | 20 / 25 | One attempt / all attempts (the engine gives up at 30 s) |
| `STT_MAX_RETRIES` / `STT_RETRY_BACKOFF_S` | 2 / 0.3 | Retries only on provider 429 and 5xx, exponential backoff with jitter, `Retry-After` honoured up to 2 s |
| `STT_DEEPGRAM_MODEL`, `STT_ELEVENLABS_MODEL` | `nova-3`, `scribe_v2` | |
| `STT_LANGUAGE_MODE` | `pinned` | `detect` ignores the language the bot pins |
| `STT_HOST`, `STT_PORT` | `127.0.0.1` (image: `0.0.0.0`), 8000 | |
| `STT_KEYTERMS` | empty | Product, company and customer names, separated by commas or new lines. Sent to Deepgram Nova-3 (and Flux) as one repeated `keyterm` parameter per term; other models get none. The list is kept under about 450 tokens, and a request Deepgram refuses with the terms is sent again without them, so they can never stop transcription; a list refused that way is left out until it changes |
| `STT_KEYTERMS_FILE` | empty | An absolute path to a file with one term per line (`#` starts a comment), read again whenever it changes. Dialo's Company context page writes this file when `DIALO_KEYTERMS_FILE` points at the same place |

Key terms are trimmed to at most 100 terms and a conservative estimate of 450 tokens (Deepgram refuses more than
500 tokens per request), and they are never logged. `mip_opt_out` stays on whatever the list holds.

Errors are JSON `{"error": {"message", "type", "code", ...}}` so the engine's client can classify them:

| Situation | Status | `code` |
|---|---|---|
| Missing/wrong adapter token | 401 | `unauthorized` |
| Body too large / audio too long | 413 | `payload_too_large` / `audio_too_long` |
| Not multipart, no file, bad language, not 16 kHz mono PCM16 WAV, bad `response_format` | 415 / 400 | `unsupported_media_type`, `missing_file`, `invalid_language`, `unsupported_audio`, `unsupported_response_format` |
| Adapter at its concurrency limit | 429 | `adapter_busy` |
| Provider 402 (out of credit) | 402 | `provider_payment_required` |
| Provider 429 after retries | 429 + `Retry-After` | `provider_rate_limited` |
| Provider 5xx after retries | 502 | `provider_unavailable` |
| Provider 401/403 (the adapter's own key is bad) | 502 | `provider_auth_failed` (never 401: that status means the engine's token is wrong) |
| Other provider 4xx | 400 | `provider_rejected_request` |
| Provider timeout / unreachable / unreadable reply | 504 / 502 / 502 | `provider_timeout`, `provider_unreachable`, `provider_bad_response` |

Error bodies carry only attribution (`provider`, `provider_status`, a short `provider_code` when the provider sent
an identifier-like one), never the provider's message text.

## Privacy

- **Never logged:** audio, transcript text, prompts, keys, tokens. Logging goes only through `log_event`
  (`src/stt_adapter/logsafe.py`), which accepts a fixed set of field names and writes only numbers, booleans and
  short identifier-like strings; anything else becomes `?`. Logged: provider name, status codes, audio byte and
  second counts, timings, segment and word counts, exception class names. Unexpected exceptions are caught and
  logged by class only, so no traceback quoting content reaches a log. `httpx`/`httpcore` are held at WARNING.
  `tests/test_logging_privacy.py` captures every log line and the process output across success and failure paths
  and asserts none of a set of marker strings appears.
- **Never on disk:** uploads are parsed in memory (Starlette's disk spooling is disabled), and the container runs
  read-only in the overlay.
- **Startup line** with a hosted provider, at WARNING level:
  `hosted transcription (demo): audio leaves this machine provider=deepgram model=nova-3`.
- The engine's own preflight posts a 1 s tone every 15 minutes (and at boot); with a hosted provider that tone is
  sent to the provider too.
- Keys are environment variables only (`DEEPGRAM_API_KEY`, `ELEVENLABS_API_KEY`); none is in the code, image or repo.

## Develop and test

```bash
cd dialo/stt-adapter
uv sync
uv run pytest -p no:warnings -o addopts="" -q
STT_PROVIDER=fake STT_ADAPTER_TOKEN=0123456789abcdef0123 uv run python -m stt_adapter   # local dry run on :8000
```

Tests use pytest and `httpx.MockTransport`; nothing calls a provider. `tests/engine_replay.py` is a port of the
engine's per-speaker confirm loop (`speaker-streams.ts`, `local-agreement.ts`) driven over HTTP with growing
windows and `prompt`; `tests/test_live_server.py` runs a real uvicorn socket.

## Not verified (needs a real key and a real meeting)

- That Deepgram's and ElevenLabs's real responses match the documented shapes parsed here (ElevenLabs's top-level
  fields and `language_code` form were not read from the docs; parsing is defensive and covered by mocks only).
- Whether `detect_language=true` is accepted with `nova-3` on pre-recorded audio, and the accuracy of detection on
  2 s windows. Pin the language in Dialo where you can.
- Whether provider formatting (smart_format, Scribe punctuation) is stable enough across overlapping windows for
  exact-word confirmation: the replay test proves the adapter adds no instability, not that the providers add none.
  If confirmation lags, try `STT_TEXT_STYLE=plain`.
- The billed-audio multiplier of the engine's re-sending loop (read `GET /health` counters after a meeting).
- That a non-enterprise ElevenLabs account is refused at `enable_logging=false`, and how.
- That the notetaker containers resolve `stt-adapter` on the `vexa` network in the server's actual compose project
  (the engine attaches bots to `${COMPOSE_PROJECT_NAME}_vexa`; the overlay puts the adapter on that same network).
- The Docker image and compose overlay were never built or started in this change (no Docker was run).

## Licences

Runtime dependencies are MIT, BSD or Apache-2.0 (fastapi, starlette, uvicorn, httpx and httpcore, anyio, h11,
python-multipart, pydantic, ...; `typing_extensions` is PSF-2.0, also permissive), with one exception: `certifi` (MPL-2.0, weak copyleft, unmodified, a mandatory
dependency of `httpx`). If the repo's licence gate needs it, it requires an entry in `license-exceptions.json`
(ADR-0004). This folder is Apache-2.0.
