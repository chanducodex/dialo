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
| `tools/dialo.ps1` | Windows helper: `join <meeting link>`, `transcript [-Watch] [-Save]`, `stop`, `status`, `recordings`, `up`, `down`, `open`, `watcher`. |
| `tools/auto_leave_watcher.py` | Removes a Teams bot 60 s after every other participant has left (the engine's own rule is silence-based). |
| `tools/teams_captions.py` | Streams the Teams live captions the bot records, one final line per sentence, to `transcripts/*_captions.md`. |

## Dialo Intelligence (`intelligence/`): Phase 1 of Proshort parity

This is a local web app at http://127.0.0.1:3220. It takes each finished meeting's transcript (Whisper, or the Teams captions the bot
recorded, whichever captured more) and Claude writes:

- a summary, key points and decisions
- action items with owners, each with a supporting quote
- next steps
- **BANT and MEDDICC**
- a **lead score (0–100)**, **sentiment**, **risk flags** and **buying signals**, each backed by a quote
- product custom fields
- a **follow-up email**

The **HubSpot sync** is a preview by default. It shows the exact CRM v3 calls: log the meeting on the deal, one task per action
item, and the `dialo_*` deal properties. It writes to HubSpot only when `HUBSPOT_TOKEN` is set and you press Send. Run
`dialo hubspot-setup` once to create the properties. A **weekly digest** page lists the hottest deals, top risks and
open action items.

```
cd dialo/intelligence
uv sync
uv run dialo --engine-key-file <operator engine key> --engine-admin-key-file <engine admin key> serve
#   then open http://dialo.localhost:3220 (or http://127.0.0.1:3220)
uv run dialo analyze <meeting id>                                   # one meeting, in the terminal
uv run pytest --cov=dialo_intel                                     # 217 tests
```

- **Model:** the Claude Code CLI signed in on this machine (`claude -p` with a JSON schema, no tools, an empty working
  directory, no Dialo secrets in its environment). A Claude subscription is a personal licence, so switch to an Atlas
  Anthropic API key before other people use Dialo.
- **Security:**
  - The app only listens on 127.0.0.1.
  - Host-header checks block DNS rebinding.
  - Origin checks block cross-site posts.
  - `X-Frame-Options` and the CSP block framing; the CSP also refuses inline scripts.
  - Banner messages are signed, so a link can't make Dialo display text it didn't write.
  - Sessions live on the server, and only a hash of the cookie is stored.
  - Sign-in is rate-limited per address and per email.
  - Meeting links are checked against Teams, Meet and Zoom.
  - Transcripts are treated as untrusted input, so what they can push into HubSpot is capped and escaped.

## Sign-in, people and access

Dialo uses the meeting engine's own sign-in: an email resolves to one engine account, and each
person gets a personal engine key, so the engine itself keeps everyone's meetings apart.

- **First sign-in:** the first person to sign in becomes the admin and takes over the operator
  account, which holds every meeting recorded before sign-in existed. That sign-in also needs a one-time setup code.
  Dialo writes the code to `first-admin-code.txt` in its data folder and deletes it once used.
- **Invite-only by default:** admins add people on the **Users** page.
  - `DIALO_ALLOW_REGISTRATIONS=true` lets anyone with an allowed email sign up.
  - `DIALO_ALLOWED_EMAIL_DOMAINS=atlassystems.com` limits which emails are allowed.
- **Roles:**
  - **Member:** their own meetings.
  - **Manager:** also the whole team's digest and the team's analysed meetings, read only.
  - **Admin:** also users, bot limits, HubSpot setup, and acting on team meetings.
- **Everyone in a meeting can open it.** If a colleague recorded a meeting you were in, it appears in your list as
  "Recorded by …" and you can read it. "Were in" means the same meeting link sits in your own meetings, from your
  calendar or because you sent the notetaker, within 3 hours. The time check stops one occurrence of a recurring
  Teams meeting from opening all the others.
- **Turning someone off** signs them out everywhere, disconnects their calendar so the notetaker stops joining for
  them, sets their bot limit to 0, and revokes their engine key. Their meetings are kept. The Users page keeps an
  audit log.
- **Email sign-in proves nothing about who is typing.** So Dialo only listens on this machine, and the setup code
  guards the admin claim. Use Microsoft single sign-on before Dialo goes on a network. Open it as
  `http://dialo.localhost:3220`, so its session cookie isn't shared with other apps on `127.0.0.1`.

## Calendar auto-join

On **Calendar**, each person pastes their Outlook calendar's private ICS link:

1. In Outlook on the web, go to Settings → Calendar → Shared calendars → Publish a calendar.
2. Choose "Can view all details", then publish.
3. Copy the ICS link.

The engine reads the feed every few minutes and lists upcoming Teams, Meet and Zoom meetings with their titles.
Google Calendar's secret iCal address works too. The link is a secret: the engine stores it, and Dialo never shows it
back or puts it in a URL.

**Which meetings get recorded** is each person's choice on Calendar:
- all their meetings that have a link
- only meetings with people from outside the company
- only the meetings they switch on

"Outside the company" means an invitee whose email domain isn't in `DIALO_ALLOWED_EMAIL_DOMAINS` or in any Dialo
account's email. This needs the calendar published with all details, so Dialo can see who's invited.

Any single upcoming meeting can be switched on or off, on Calendar or under **Coming up** on Meetings.

**One notetaker per meeting.** Dialo's recording planner runs every minute (`DIALO_PLAN_RECORDINGS`, on by default):
- It reads everyone's planned meetings and groups them: the same link within 30 minutes is one meeting.
- It arms exactly one notetaker per meeting. The person already chosen keeps it while they still want it; otherwise
  it goes to the earliest account.
- Everyone else who was invited gets the recording too, through the same-meeting access rule.
- Each upcoming meeting shows what Dialo decided and why, for example "Asha's notetaker records it".

Under the hood:
- Dialo turns the engine's own per-calendar auto-join off and arms each meeting with a per-meeting switch, which
  calendar sync keeps.
- If a person's meetings can't be read, nobody else's notetaker is sent to a meeting that person was chosen for.
- If Dialo isn't running, calendar meetings aren't recorded. They show as "Not recorded" afterwards.

## Connections

**Connections** shows what Dialo is connected to and how each connection is doing:

- the meeting notetaker
- the calendar
- HubSpot (live or preview only)
- Claude
- Microsoft 365 (not connected yet)
- sign-in

## One app, one name

Dialo replaces the engine's own portal and Dashboard, which stay switched off.

Every screen has the same frame:
- **Side menu:** Meetings, Ask AI, Calendar, Weekly digest and Connections. Admins also get Users and Live notetakers.
- **Header:** a Send notetaker button, a light/dark switch (it starts from your system setting), and your profile
  menu with Profile and Sign out.

**Meetings** has:
- search, platform and status filters
- when each meeting happened ("4 h ago"), how long it lasted, and a status dot
- rows you can click
- "Recorded by …" on colleagues' meetings that you were in
- **Coming up:** your next three calendar meetings, what Dialo decided for each, and a Record / Don't record switch
- **Not recorded** rows with the reason. Examples: nobody let the notetaker in from the lobby; it was an internal
  meeting and your rule records only external ones; you switched it off.

**A meeting** has:
- the recording on top
- **Who talked**, worked out from the transcript (no AI cost):
  - each speaker's share of the talk time
  - a timeline per speaker; click a bar to play that moment
  - the longest monologue (it ends at a pause of more than 3 seconds)
  - questions asked and speaker changes
  - Line lengths are estimated from the words, so treat the times as close, not exact.
- three tabs:
  - **AI notes:** summary, scores, BANT/MEDDICC, risks, signals, the follow-up email and HubSpot.
  - **Transcript:** grouped by speaker in colours, with search, a speaker filter, and a play button on every line
    that jumps the recording there.
  - **Ask AI:** questions about this meeting. Claude answers from the transcript, and quotes that aren't word for
    word in the transcript are dropped.
- a side panel with:
  - platform, time, length, status and stop reason
  - speaker and word counts
  - who was invited and who spoke
  - the notetaker's timeline
- downloads: the transcript as TXT, SRT, VTT or JSON, and the audio
- rename and delete, for the owner or an admin (delete needs you to type "delete")

**Ask AI** answers questions across every meeting report you may see, and links each point to its meeting.
- One question runs per person at a time.
- At most two run at once, each with a 2-minute limit.
- The question goes to Claude on stdin, never on the command line.

**Live notetakers** (admins) shows every notetaker in a meeting right now, with a Stop button.

**Profile** holds your name and your webhook. The webhook must be an https link to a public host. Admins also get
personal API keys there, which expire after a year and are shown once.

On Windows, keep the engine address as `http://127.0.0.1:18056`. A new connection to `localhost` tries IPv6 first
and stalls for about 21 seconds.

Dialo is the only screen people use. It covers sending the notetaker, a live transcript while the call runs, stopping the bot,
recording playback, AI notes, scores, HubSpot and the digest. The engine's own portal and Dashboard stay switched off
(`dialo.ps1 up` starts the engine with `--scale terminal=0`), so users never see the engine's name.

## Changed in the engine tree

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
- One notetaker per meeting covers calendar meetings. If two people paste the same link into "Send notetaker", two
  notetakers can still join.
- Teams' default policy for outside bots is "require approval before joining". In a customer's Teams meeting the
  notetaker may wait in the lobby until someone admits it.

Licence: Apache-2.0, as upstream (`LICENSE`, `NOTICE`). "Vexa" is the upstream project's name. Dialo is not affiliated with or endorsed by Vexa.
