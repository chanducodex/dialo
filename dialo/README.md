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

People sign in with their work email and password, or with "Sign in with Microsoft" when it's set up. Both are
offered on the sign-in page. Behind either, each person has their own engine account and personal engine key, so the
engine itself keeps everyone's meetings apart.

- **Microsoft (Entra ID):** set `DIALO_MS_TENANT_ID`, `DIALO_MS_CLIENT_ID` and `DIALO_MS_CLIENT_SECRET`, or
  `DIALO_MS_ENV_FILE` pointing at a .env file with those names (or another app's names: `DIALO_MS_ENV_PREFIX=OTHER`
  reads `OTHER_TENANT_ID`, `OTHER_CLIENT_ID` and `OTHER_CLIENT_SECRET`), and
  `DIALO_PUBLIC_URL`. Microsoft returns to `DIALO_PUBLIC_URL/auth/microsoft/callback`, which must be a redirect URI
  of the app.
  - It uses the authorization code flow with PKCE, state and nonce, keeps the pending sign-in on the server,
    and accepts only ID tokens from this tenant and this app.
  - The first sign-in links the Dialo account to that Microsoft account. After that, a different Microsoft
    account with the same email is refused.
- **Passwords:** at least 12 characters, not your email and not a common password. Only an argon2id hash is
  stored. Ten wrong attempts in 15 minutes lock that email for 15 minutes, and every failure reads the same.
- **New people:** an admin adds them on Users and gets a one-time set-password link (24 hours, single use). It is
  shown once, and emailed when Dialo's email is set up. "Reset password" makes a new one. People can change their
  own password at Profile → Change password.
- **The first admin** uses the setup code from `first-admin-code.txt` with an email and a new password, or with
  Microsoft.
- **Recovery:** `dialo password-link <email>` prints a fresh set-password link.
- **Cookies:** `DIALO_SESSION_COOKIE` names the session cookie; use a different name per instance, for example
  `dialo_staging_session`. Cookies are Secure when `DIALO_PUBLIC_URL` is https.

- **First sign-in:** the first person to sign in becomes the admin and takes over the operator
  account, which holds every meeting recorded before sign-in existed. That sign-in also needs a one-time setup code.
  Dialo writes the code to `first-admin-code.txt` in its data folder and deletes it once used.
- **Invite-only by default:** admins add people on the **Users** page.
  - `DIALO_ALLOW_REGISTRATIONS=true` lets anyone with an allowed email sign up. Signing up emails a set-password
    link to the address (it needs Dialo's email set up) and never signs anyone in by itself.
  - `DIALO_ALLOWED_EMAIL_DOMAINS=example.com` limits which emails are allowed.
- **Roles:**
  - **Member:** their own meetings.
  - **Manager:** also the whole team's digest and the team's analysed meetings, read only.
  - **Admin:** also users, bot limits, HubSpot setup, and acting on team meetings.
- **Everyone in a meeting can open it.** If a colleague recorded a meeting you were in, it appears in your list as
  "Recorded by …" and you can read it. "Were in" means the same meeting link sits in your own meetings, from your
  calendar or because you sent the notetaker, within 3 hours. The time check stops one occurrence of a recurring
  Teams meeting from opening all the others.
- **Turning someone off** signs them out everywhere, disconnects their calendar so the notetaker stops joining for
  them, sets their bot limit to 0, and revokes their engine key. Their meetings are kept.
- **Audit log** (admins, Settings > Audit log): who viewed a meeting, streamed or downloaded a recording, exported a
  transcript, created or opened a share link, deleted a meeting, or changed people and settings. Filter by person,
  action, meeting and dates; export CSV (the export is on record too). Rows hold ids and action names, never a
  meeting's title or anything said in it; they can't be changed and are kept 400 days.
- **Recording policy** (admins): which meetings are recorded, meetings never recorded, the recording notice and the
  guests' "Please don't record me" link. See [Recording policy and guest notice](#recording-policy-and-guest-notice).
- **Data retention** (admins): how long recordings, transcripts and notes are kept (all off until set), legal hold,
  and complete deletion. See [Data retention and legal hold](#data-retention-and-legal-hold).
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

**Several calendars.** Calendar → Your calendars lists every calendar you've connected, up to ten each. For each one
it shows:
- its name
- a masked hint of its link
- whether it's on or paused
- when it was last read

Each one can be checked now, renamed, given a new link, paused (its meetings aren't planned until you resume it) or
disconnected (tick to confirm). "Add another calendar" takes a name and the ICS link.

Your recording rule covers all of them, and every calendar joins as Dialo Notetaker. A calendar connected before this
shows as one named "Calendar". Turning someone off on Users disconnects all of their calendars.

**One notetaker per meeting.** Dialo's recording planner runs every minute, and right after anyone changes a rule
or switch (`DIALO_PLAN_RECORDINGS`, on by default):
- It reads everyone's planned calendar meetings. The same link starting within 5 minutes is one meeting.
- A person's copy stands down for a colleague's notetaker only when that colleague is on the person's own invite
  (or both invites list the same guests). Otherwise both notetakers join: a stray calendar entry can't take
  anyone's recording.
- The person already chosen keeps it while they still want it; otherwise it goes to the earliest account.
- A notetaker that is in the meeting, or was in it and was sent away, covers it: no second one is sent.
- Disarms go first, and a meeting's chosen copy is armed only once the other copies are confirmed off.
- Switches apply to one occurrence. Next week's copy of a recurring meeting follows the rule again.
- Everyone who stood down gets the recording through the invite rule.

With `DIALO_PLAN_RECORDINGS=0` the engine's own auto-join decides. "Only the meetings I switch on" turns it off,
and a per-meeting switch goes straight to the engine.

Switching the planner off (`DIALO_PLAN_RECORDINGS=0`) hands recording back to the engine at the next start:
each person's calendar auto-join and their upcoming calendar meetings are set from their rule again ("only
the meetings I switch on" means off). `dialo planner-handback` does the same on request.

A colleague's recording opens for you only when the recorder's invite lists you (accounts added by an admin)
or your own notetaker was let into the same meeting. An event in your own calendar is never proof.

"Not recorded" lists the last two weeks' calendar meetings with Dialo's reason, from Dialo's own decision history
(the engine deletes or moves those rows).

## Comments, notifications and private meetings

**Comments** sit on a meeting's Comments tab:
- Pin one to the moment you're watching; "at 12:34" plays from there.
- Mention colleagues with @Name, and reply in threads.
- Anyone who may open the meeting can comment. You edit and delete your own; admins can delete any.
- A mention only reaches people who can open the meeting; otherwise Dialo tells you to share it with them first.

**The bell** in the header collects mentions, comments and replies on your meetings, meetings shared with you, and
finished reports. Each one opens the meeting at the right moment. Mentions can also come by email (Notifications → By
email) once Dialo's email is set up.

**Private meetings:** the person who recorded a meeting (or an admin who was in it) can make it private. Then only the
people who were part of it can open it:
- the recorder
- people on the recorder's invite
- people it was shared with by name
- anyone whose own notetaker was in it

Managers and admins don't see it in team views, and Dialo AI (Chat and Quick ask), routines, search and the weekly digests leave it out
for everyone else. Making a meeting private ends its share links; a new link to a private meeting can only be made by
the recorder, on purpose.

## Sharing

**Share** on a meeting (owner or admin):
- **Colleagues:** add Dialo users; they can open the whole meeting in Dialo. Remove them any time.
- **Links:** work for 1, 7, 30 or 90 days. Each link has these options:
  - transcript only, or transcript and recording
  - an optional password
  - optional downloads
  - optionally only named people: emails or domains, who must sign in to Dialo with one of those addresses

  A link is shown once, and Dialo keeps only its fingerprint. Every link can be turned off, and shows how often it was
  opened.
- **Clips:** under the player, mark "Start here" and "End here" and create a clip link that plays only that part.
  - A clip can be up to 10 minutes long.
  - **The clip contains only the clip.** With the recording included, Dialo cuts that range into its own file on the
    server, and the link serves only that file. It can't reach the rest of the meeting, not even with a hand-made
    request.
  - The cut is re-encoded, not copied, so it starts exactly at the clip's start and never at an earlier keyframe:
    video as VP9 (the notetaker's realtime settings) plus Opus, audio as Opus. The audio is trimmed 10 ms inside each
    end, because WebM times are whole milliseconds.
  - Cutting runs in the background, usually for a few seconds. Until it's done, the clip page shows "Preparing the
    clip…" with no player. If it fails, the link shows the transcript part only, and the share page tells the owner
    why.
  - The clip file is deleted when its link is turned off or expires, and when the meeting is deleted (in Dialo, or
    in the engine directly: a sweep every 10 minutes checks).
  - Clip links made before this change are cut at the next start; ones longer than 10 minutes show the transcript
    part only.
  - **ffmpeg is required.** Set `DIALO_FFMPEG` to the binary, or put `ffmpeg` on `PATH`; the server image includes
    one. Without it, Dialo refuses clip links that include the recording, and transcript-only clips still work.
  - Limits: two cuts run at once and eight more can wait, at most three of them from one person. ffmpeg runs at low
    priority, never reads anything but the recording file, and stops after 15 minutes. Dialo refuses a new clip link
    when the queue is full, when the data disk has less than 2 GB free, or when finished clips take up 20 GB.
  - Clip files live in `<DIALO_DATA_DIR>/clips/`.
  - The server image's ffmpeg is an LGPL-2.1-or-later build from the official FFmpeg 7.1.1 source, with no GPL parts.
    See `intelligence/Dockerfile`.

A shared link opens a plain page with the title, date, recording, speaker timeline and transcript. It never shows the
AI notes, scores, HubSpot or invitees. It isn't indexed by search engines, is rate-limited, and link tokens never
appear in Dialo's logs. Deleting the meeting ends its links.

## Playlists

**Playlists** (More → Playlists, `/playlists`) are a call library for onboarding and coaching: whole meetings,
moments and clips, in order, each with a note.
- **Adding:** anyone who may open a meeting can add it from the meeting page ("Add to playlist"), whole or from one
  point to another ("Now" takes the recording's current position), or send a clip's start and end from the clip form.
  A playlist made while adding is private.
- **Who sees a playlist:** it is private (its owner and the colleagues they share it with by name) or open to the
  team (everyone signed in to Dialo). Only the owner renames it, changes who sees it, edits notes, reorders or removes
  items, or deletes it.
- **Each reader sees an item only when they may open its meeting themselves.** Any other item shows as unavailable,
  with no title, note or link. An item opens its meeting with the recording at its moment.
- **Private meetings** can only go in private playlists. They are taken out of a team playlist when it is read, and
  when a playlist is opened to the team.
- An item points at the meeting and copies nothing; deleting the meeting removes it. Up to 100 playlists per person
  and 200 items per playlist. Changes are on the audit log.

## Recording policy and guest notice

Admins set the company's recording rules on Settings > Recording policy (`/settings/recording-policy`). Until an admin
saves it, everyone's own rule applies and nothing is excluded. The policy comes before everyone's own rule and
switches, and the planner applies it within a minute (only while `DIALO_PLAN_RECORDINGS` is on).
- **Which meetings are recorded** for people without a rule: all with a link, only those with outside guests
  (recommended), or only the ones each person switches on. A tick moves everyone whose rule records more down to it.
  Untick "People may choose to record more than this" (on by default) to make it the most anyone records.
- **Never record:** title words (whole words, any case; HR, legal, interview, 1:1 and privileged are suggested), email
  domains, email addresses, and invites the calendar marks private. These win over anyone's switch.
- **Manual sends** (Send now, Send again, a pasted link) to an excluded meeting are refused for members, with the
  reason. An admin may confirm and send anyway; the override is on the audit log.

**Recording notice** (empty means no notice): the notice, what the rep says at the start (a default sentence is
offered) and an optional privacy contact. It shows on a live meeting to its owner and admins, with "Copy what to say"
and "Copy the notice", and in prep emails.

**Guest emails** ("Email the notice to outside guests about an hour before each recorded call", off by default):
- They need Dialo's email set up. They go to the outside guests of calendar meetings Dialo will record, between an
  hour and 5 minutes before the start, once per guest even when several colleagues have the invite. A meeting with
  more than 25 outside guests gets none, and its owner is told under the bell to say the notice instead.
- Each holds the notice, who records the call and when, and a signed "Please don't record me" link (`/optout/…`). The
  page needs no sign-in, is rate-limited and isn't indexed. Its button is a form, so mail scanners that open links
  change nothing.
- **Before the call,** an opt-out switches the owner's notetaker off for that meeting and keeps colleagues' notetakers
  out; the owner is told under the bell, and a manual send then needs an admin. **After the call,** the owner and every
  admin are asked under the bell to review the recording and delete it if it should go.
- The page lists the guests who asked not to be recorded. Each notice sent and each opt-out is on the audit log, and
  both are kept when the meeting is deleted.

## Data retention and legal hold

Admins set how long Dialo keeps meetings on Settings > Data retention (`/settings/retention`). **Every limit is off
(keep forever) until set.** Limits are 7 to 3650 days from when the meeting ended, and only finished meetings count.
- **Recordings:** the video and audio, and clip links' cuts of them. The transcript and notes stay.
- **Meetings with their transcripts:** the whole meeting, in the meeting engine and in Dialo, with its recording and
  notes.
- **AI notes:** the analysis and people's edits to it, Dialo AI answers and live notes, and what was made from them
  (deal warnings, the week's story, ticked action items). The transcript stays.

**The daily run** deletes what is past the limits, one run at a time; a delete that fails is tried again on the next
run. Each run is on the audit log, with a row per meeting (what went, never the title).
- "Show what would be deleted" previews it (it reads every account's meetings), and "Run now" runs it after a
  confirmation. `dialo retention --dry-run` prints the same list, and `dialo retention` runs it.
- The daily run needs `DIALO_AUTO_ANALYZE` on (the default).

**Legal hold** keeps everything about a meeting and blocks Delete. An admin who may act on a meeting sets it on the
meeting page ("Legal hold: keep everything") and lifts it there. The retention page also holds every meeting with an
invitee at listed domains or addresses. A meeting's "How long it's kept" card shows when each part goes.

**Deleting a meeting** (by hand or by the run) removes it from every Dialo store: notes and their edits, personal
notes, live notes, comments, tracker hits, deal warnings, playlist items, chats about it, Dialo AI answers that cite it,
the planner's decisions and ticked action items. Subjects of emails and Teams posts about it become "(meeting
deleted)", and their send records stay, so nothing goes twice. The audit log, and the notices guests were sent and
their opt-outs, stay.

## Accounts

**Accounts** lists every customer company you've met, built from the analysed meetings you may see. Managers and
admins see the team's, minus other people's private meetings. A meeting belongs to a company when someone from that
company's email domain is on the invite; the company's own domains and public mail don't count. Each row shows
health, meetings, last met, lead score and its change, prospect sentiment, follow-ups, MEDDICC coverage (x/7), the
top risk, the owner and the HubSpot deal if one was used.

**An account** has:
- "Is this deal on track?": On track, Needs attention or At risk, with the reasons. Those include a lead score that
  fell 15+ points, a negative last meeting, prospect sentiment that dropped, no follow-up within a week, and few
  MEDDICC letters known.
- MEDDICC across all its meetings: the latest answer per letter with the meeting it came from, and a question to ask
  for each gap
- prospect response: the customer's people only (colleagues' voices are left out), as positive, neutral and
  negative shares and a trend per meeting
- risks and buying signals with quotes, next steps and action items
- the customer's people, with their role when MEDDICC names them, their sentiment and when we last met
- a timeline of meetings, and Ask about this account (Claude answers from that account's reports only; quotes are
  checked)

**Prep brief:** open it from Coming up for any meeting with customers. It shows:
- who's coming and when we last met them
- where things stand and a suggested agenda
- questions for each MEDDICC gap
- risks to address and open action items

A first meeting with a company gets a discovery plan instead.

## Deal warnings and Teams posts

Dialo checks every customer account after each analysis and once a day, and warns when a deal turns risky. Admins set
it up on Settings > Deal warnings and Teams (`/settings/alerts`). Warnings are on by default.
- **Rules:** no recent activity (14 days without a meeting by default, 3 to 60 can be chosen), sentiment dropping, no
  next step agreed, a competitor appeared, the economic buyer never present, single-threaded, and pricing not
  discussed. Each has a severity and a confidence, and one question to ask on the next call. An account not met for 60
  days is cold and doesn't warn; gaps that are normal after a first call wait for a second one.
- **Where:** a count on Accounts, a Deal warnings card on the account with the meeting that shows it, and a Deal
  warnings card on the Dashboard, high ones first. Each reader's warnings are built from the meetings they may read.
- **The bell:** a new warning goes to the rep who recorded the meeting that shows it; high ones also go to managers
  (to admins when there are none). Each warning is told once; one that stops showing is resolved and never fires again.
- **Email** ("Email warnings too", off by default) goes to the same people once Dialo's email is set up, only to
  company addresses (never public mail). Each person can turn it off on Profile → Teams channel.
- **Teams channels:** each person can save a Teams Workflows link ("Post to a channel when a webhook request is
  received") on Profile, and an admin can save the team channel. Only https links on Microsoft's workflow hosts are
  accepted, and a saved link is never shown again or logged. **Nothing posts until someone saves a channel.**
  - A person's channel gets the recaps of their own meetings and warnings about their deals. The team channel gets
    every recap, and every warning first seen after the channel was saved.
  - A recap goes once a meeting that ended in the last day is analysed, with the notes as people edited them. Words
    said in the call, and the lead score and sentiment, are left out unless the admin allows them.
  - Each post goes once. Failures are retried like emails; a post whose answer was lost waits for an admin to press
    "Post again". "Send test" checks a link.
- **Privacy:** a person is told a warning only as it shows in the meetings they may read, and not at all when it
  doesn't show there. Private meetings never raise a warning, never show as evidence and are never posted.
- The daily check, the emails and the posts run while `DIALO_AUTO_ANALYZE` is on (the default).

## Dashboard (analytics)

**What the CEO sees first** on Analytics, for the chosen period and compared with the one before:
- Calls, and how many were with customers (someone from outside the company on the invite).
- Customer hours.
- Follow-up rate: of the period's customer calls that are at least 14 days old, the share followed by another meeting
  with the same company within 14 days. Younger calls don't count yet, followed or not, so the 7-day view shows "—"
  (choose 30 or 90 days). The previous period is judged the same way, as of its own end. A re-run of the same meeting
  (the notetaker re-joining a dropped call, or "Send mine anyway") and any other meeting less than 12 hours later are
  the same visit, not a follow-up.
- Prospect sentiment, 0 (negative) to 100 (positive). Only the customer's speakers count; a speaker is left out as a
  colleague when the label carries a Dialo user's full name, or only their first name when the label is nothing but
  that name or no customer guest on the invite shares it. "Not interested" and "not happy" read as negative.
- Deals at risk: accounts the Accounts page marks "At risk".

Below the strip, per rep:
- **Calls and hours:** calls, customer calls, customer hours and average length. Sortable.
- **Follow-ups:** follow-up calls, the 14-day follow-up rate and median days to follow up, with a list of accounts
  whose only meeting is over a week old.
- **How prospects responded:** prospect sentiment and its mix, the prospect's share of talk time and questions per
  call, with a list of accounts whose prospects sounded worse in their latest meeting than in the one before.

Every number links to the meetings behind it. Reps see the same numbers for themselves only. Other people's
private meetings never count in anyone else's numbers.

**Dashboard** (`/analytics`) is the sales leadership dashboard. Managers and admins see the whole team; everyone else
sees their own rep page.
- **Tiles** compare the chosen period (7, 30 or 90 days) with the one before: meetings, external meetings, average lead
  score, positive sentiment, deals at risk, and questions per call. Click any number for the meetings behind it.
- **Rep leaderboard:** meetings, average lead score with a trend arrow, MEDDICC coverage, sentiment, the rep's own talk
  share, questions per call, longest monologue, and follow-up emails drafted. Sort by any column.
- **Heat map:** how often each rep's calls covered budget, authority, need, timeline, champion, decision process and
  competition.
- **Also:** meetings per week, top risks, competitor mentions, and a week-by-week history. Each week's numbers are
  kept as they were.
- **Each rep's page:** their lead score over time against the team, their talk numbers, their skills against the
  team, their best calls and calls to review, and their open action items.

Talk numbers come from the transcript. They are kept once a meeting is analysed or its page is opened, so the dashboard
never re-reads transcripts. A rep is matched to a speaker by name; when Dialo can't tell which speaker is the rep, it
shows "—".

## Trackers and cue cards

A tracker is a topic the team follows across calls: a competitor, pricing, a product, an objection. Admins manage them
on Settings > Trackers (`/settings/trackers`).
- **A tracker has** a name and category, phrases (whole words, any case; up to 40, with plurals and synonyms as their
  own phrases), an optional one-sentence description the AI also looks for, the people alerted, and an optional cue
  card.
- **Starters:** Competitors, Pricing, Security review, Next steps and Objections, each added with one press. Change
  their phrases to fit your calls.
- **After each analysis** Dialo finds every phrase in the transcript. For a tracker with a description, Claude checks
  the transcript too (for calls analysed in the last day). Its match is kept only when the quote is in a transcript
  line, and shows as "AI match".
- **Past calls:** new and changed trackers apply to calls analysed from then on. "Scan past calls" looks for phrases
  only; `dialo trackers-backfill --concepts` also runs the AI checks. Nobody is alerted about past calls.
- **Where hits show:** a Trackers card on the meeting page, each moment with a play button, and a Trackers tile on the
  Dashboard: calls per tracker, the change against the period before, and calls per week for eight weeks. A tracker
  opens the calls behind it (`/analytics/trackers/{id}`). Colleagues' private meetings never count.
- **Alerts:** the chosen people get a bell notice and, once Dialo's email is set up, an email. Each person hears once
  per tracker and meeting, only about meetings they may open and that were analysed in the last day.
- Deleting a tracker deletes its hits and its cue card log.

**Cue cards** hold talking points, proof points and links to Dialo pages. While the transcript streams, a confirmed
line that says one of a tracker's phrases shows its card on the meeting page, only to the person whose notetaker is in
the call. A card shows at most once a minute per tracker, and drafts never set one off. After the call, the meeting's
owner and admins see which cards were shown and when.

## Workspace

**Workspace** is your git-backed notes from the meeting engine: people, companies and meetings as markdown with
`[[wikilinks]]`, which the meeting agent keeps up to date.
- Files open as tabs. Markdown is shown safely: escaped, http(s) links only, and wikilinks open the file they name.
- The git panel shows the branch, changes and recent commits; click a commit to see its diff.
- GitHub sync pushes and pulls (fast-forward only, never forced) or publishes to a new private repository. Your
  access token is kept by the engine and never shown again.
- "Ask about this file" answers from that file only, and quotes are checked word for word.

**Managing workspaces** (Workspace → Manage workspaces):
- create a workspace, optionally shared
- attach a git repository: an https link; a token for a private repo is used for that one clone and never kept
- switch workspaces on or off for the meeting agent
- rename, archive or restore
- delete: type the workspace's id to confirm; it can't be undone

**Sharing:** "Share with colleagues" turns a workspace into a shared one. Its page shows:
- the README
- a one-line purpose the agent reads
- members: owners can change roles or remove people
- invites, which can be limited to named emails, expire after 1–30 days and work 1–50 times

An invite's code is shown once with a Copy button and never put in a link. Colleagues paste it under "Join with an
invite code" and see who shared what before they accept.

**Also:**
- find a file by name or path across every switched-on workspace
- show or hide the private system workspace
- upload small text, markdown, CSV, JSON or image files (up to 2 MB) into uploads/
- each open file's "Changes" lists the commits that touched it, with their diffs

## Custom AI fields

Admins define what Claude pulls out of every meeting on Connections → Custom AI fields:
- **What to extract:** a name, a prompt and an output type (text, number, date, dropdown, multi-select, yes/no).
- **Where it goes:** the HubSpot object and property it fills, and a write rule (overwrite, only if empty, append with
  the meeting's date for text fields, suggest only).
- **When it applies:** the product and meeting type.

Up to 20 fields can be on at once. Dropdown answers are limited to their options, and dates go to HubSpot only as
YYYY-MM-DD. Every value keeps the quote it came from and when it was said.

HubSpot's core properties can't be targets: deal name, stage, amount, owner, close date, pipeline, anything
starting `hs_`, and their contact and company equivalents.

Each field is written in its own update after Dialo's scores. So one field HubSpot refuses (for example a property
that doesn't exist yet: run HubSpot setup) never blocks the meeting, tasks, scores or other fields.

## Company context

Admins describe their company on Settings → Company context, and the meeting analysis is written from it:
- **Your company:** its name, the short name calls use for your side, and an optional line about what you do.
- **Products:** a name, one line each, and field hints (facts worth pulling out, such as `number_of_vendors`).
- **Meeting types:** discovery, demo, follow-up, renewal, QBR, RFP review, internal and other to start with, each
  with the questions its notes answer. The AI picks the type; a question the call didn't cover says "Not
  discussed". The answered questions also go in the recap email and the HubSpot note. On a meeting, anyone who may
  act on it can pick another type and analyse it again (not while the call is going). The internal type can't be
  removed: Home, Analytics and the CEO view leave internal meetings out of customer numbers and follow-ups.
- **Words transcription should know:** product, company and customer names that are easy to mishear. "Add your
  products and most-met accounts" suggests them. When `DIALO_KEYTERMS_FILE` is set, saving writes them to that file
  (and Dialo writes it when it starts, if it isn't there yet); point the speech adapter's `STT_KEYTERMS_FILE` at the
  same file and Deepgram Nova-3 receives them as key terms. Transcription takes about 450 tokens of terms, so the
  page says when only the first ones fit.

Each save is a new version, starting from version 1 (the built-in Atlas Systems context). Every analysis records the
version it used, and the meeting's notes show it. Analyses made before versions existed still load.

## Emails

Emails previews:
- the recap after each meeting
- the customer follow-up draft
- the weekly emails: your summary, the manager digest and the leadership digest

Everyone chooses what they receive. Nothing is sent until Microsoft 365 is set up:
- `DIALO_GRAPH_TENANT_ID` / `DIALO_GRAPH_CLIENT_ID` / `DIALO_GRAPH_CLIENT_SECRET`, or `DIALO_GRAPH_ENV_FILE` pointing at
  a file holding them. This should be a dedicated Entra app with only the Mail.Send application permission, limited to
  Dialo's mailbox by an Exchange application access policy.
- `DIALO_MAIL_SENDER`: the mailbox Dialo sends as.
- `DIALO_PUBLIC_URL`: Dialo's address for links. `DIALO_EMAIL_LOGO_URL`: an https logo (optional).

Or send through Gmail: set `DIALO_MAIL_TRANSPORT=gmail` and `DIALO_GMAIL_TOKEN_FILE` (a JSON file with `refresh_token`,
`client_id` and `client_secret`) or `DIALO_GMAIL_TOKEN_JSON` (the same JSON as a string). Dialo trades the refresh token for
a short-lived access token on every send and posts the message to the Gmail API. `DIALO_MAIL_SENDER` is optional there
(Gmail only honours the authorised mailbox or one of its "send as" aliases). The Emails page shows which transport is active.

The sign-in page's "Email me a code" sends a 6-digit one-time code through the same mail setup, to people who already
have an active Dialo account (it never creates one). Without mail set up the page says so.

`DIALO_MAIL_SENDER_NAME` is the From name (default "Dialo by Atlas Systems"); `DIALO_MAIL_REPLY_TO` adds a Reply-To only when set.
Sample sign-in emails (a code, an invitation, a reset, all with made-up values) can be sent to yourself with
`python -m dialo_intel.cli send-test-email --to you@company.com --kind otp|invite|reset|all`, or saved as HTML with `--save DIR`.
When `DIALO_ALLOWED_EMAIL_DOMAINS` is set, codes are only made for (and accepted from) addresses on those domains.
`python -m dialo_intel.cli require-password-change --email someone@company.com` makes an account (for example one with a
temporary password) choose its own password at its next page; every other page redirects there until it does.

If `DIALO_GRAPH_ENV_FILE` points at another app's file, Dialo also reads its names with the `DIALO_MS_ENV_PREFIX`
prefix (as for sign-in), and the Emails page
warns admins: these credentials belong to another app; use a dedicated Entra app with only Mail.Send, limited to
Dialo's mailbox by an application access policy.

Once mail is set up:
- Admins can send any email to themselves as a test.
- Admins can turn on automatic recaps, to the rep, or to the rep plus invited colleagues who have Dialo accounts
  (never customers or list addresses).
- Admins can turn on the Monday 9:00 (local time) weekly emails.
- Each email is claimed before it is sent, so it never goes twice.
- Failures are retried after 5 minutes, 30 minutes and 2 hours, then given up.
- An email whose outcome is unknown waits for an admin to check the mailbox and send it again.

## Emails before and after each meeting

**After each meeting,** Dialo writes a recap in the format sales teams know:
- an AI summary, then recommended actions, each typed (set up meeting, send email, share document…)
- the summary, and action items as owner - task - due
- prospect info, use case, competitors, customer reactions, pain points and product discussion
- questions asked (sellers marked), risks with their impact, and the decision process
- the lead score and next steps
- a button to the recording and notes in Dialo

The same sections appear in each meeting's AI notes.

**Before each calendar meeting with people from outside the company,** Dialo can email pre-meeting notes to the
person whose calendar holds it:
- **When:** 24 hours before by default; 2, 4, 12 or 48 hours can be chosen, and optionally again 30 minutes before.
- **What:** who's coming, the last meeting, open action items, MEDDICC gaps with questions to ask, risks and a
  suggested agenda, with Join Meeting and Open in Dialo links. A first meeting gets a discovery agenda.
- Admins turn this on under Emails; everyone can switch it off for themselves.

**Follow-up templates:** each person can save one on Emails (tone, opening, next steps, booking link, sign-off), and
Claude writes their customer follow-up drafts in it. Set `DIALO_SUPPORT_EMAIL` to show a support contact in the email
footer.

## Notes you can edit

A meeting's AI notes can be corrected. Claude's analysis stays as it was saved; edits are kept beside it, each with
who made it and when ("Edited by …").
- **Who:** the meeting's owner or an admin edits. Anyone who may open the meeting can tick an action item done, on
  the meeting page, Home, the digest or the account. A tick is shared with everyone who sees the item, and it stays
  when the item's words change.
- **What:** the summary, and each action item's task, owner and due date. Items can be removed or added (up to 10
  per meeting). "Restore Dialo's summary" and "Restore Dialo's version" bring Claude's text back.
- **Where edits show:** the meeting page, Home, Accounts, the digest, the weekly emails, "This week: what changed",
  the Dashboard, Dialo AI, routines, prep emails, deal warnings and exports. Copies that leave Dialo (the recap email,
  HubSpot and Teams recaps) also end the summary with who edited it.
- Each edit is on the audit log by part (summary, action item, follow-up draft), never its words.

**Improve with Dialo AI** (My notes, your own private notes) sends the text in the box, saved first, and the
meeting's transcript to Claude. It keeps your structure and wording where they are right, corrects names, numbers
and dates the transcript shows were noted wrongly, adds decisions, commitments and next steps, and ends each line it
took from the call with "[from the call]". It needs a transcript and runs one at a time per person; a transcript over
120,000 characters goes without its middle.

**Earlier versions:** when Dialo AI improves your notes, or you restore a version, the text it replaces is kept
under Earlier versions (up to 10 per note) and can be restored. They are as private as the note.

**Export:** the meeting's "⋯" menu has "Notes (Markdown)" (`/meetings/{id}/notes.md`) and "Notes to print or save as
PDF" (`/meetings/{id}/notes/print`, printed from the browser). Both hold the notes as people left them: summary, key
points, decisions, action items with their ticks and who edited or added them, next steps and risks, with times in
your zone. Anyone who may open the meeting may export, and each export is on the audit log.

## Follow-up email

Every analysed meeting has a customer follow-up draft, written in the rep's follow-up template. The rep sends it from
their own mail app: **Dialo never emails customers itself.**
- **Where:** the meeting's Follow-up email section, and the customer draft on Emails.
- **Edit:** the meeting's owner or an admin edits the subject and body and saves the draft; "Restore Dialo's draft"
  brings Claude's back. Others who may open the meeting see it read-only.
- **Open in email** opens your mail app with the customer's addresses, the subject and the body. The addresses are
  the invite's organiser and guests outside the company's domains, minus anyone who declined, up to 20. Mail apps cut
  links over 2,000 characters, so then the button hides and the page says to copy instead.
- **Copy subject and body** puts both on the clipboard. With JavaScript on, both follow what you type before you save.
- **Mark as sent** keeps the draft as it was sent, and Undo opens it again. Home lists recent customer calls (the last
  4 days) whose follow-up isn't marked sent or dismissed, each with Dismiss.
- Saving, restoring, marking as sent, dismissing and reopening are on the audit log.

## Search, shortcuts and dictation

**Search and shortcuts.** Press ⌘K (Ctrl K on Windows), or "Search" at the top of the side menu. It finds a page, a
meeting or an account, and can also search transcripts, ask AI, send the notetaker, plan a meeting or start a chat.

Other keys:
- "/" jumps to the page's search box.
- ⌘B / Ctrl B shrinks the side menu to icons (just the logo badge at the top) or brings it back. "Collapse" at the
  foot of the menu does the same.
- ⌘J / Ctrl J in a text box with the sparkles button opens writing help (below).

**Small screens.** Below 860 px wide (tablets in portrait, phones) the side menu becomes a drawer: the menu button at
the top left opens it, and Esc, the close button, a tap outside it or following a link closes it. While it is open
the page behind it is inert, so keyboard and screen-reader focus stay in the menu. Wide tables scroll
sideways inside their card, the meeting page's side panel moves under the transcript below 1100 px, and buttons and
links are at least 40 px tall for touch. Stylesheets and scripts carry a version (`?v=…`), so browsers fetch the new
files after every update.
- "g h", "g m", "g c" and "g s" go to Home, Meetings, Dialo AI (Chat) and Settings.
- "?" lists them all.

No key is taken while you're typing.

**Dictation.** In Chat, press the microphone in the question box and speak (up to two minutes). The words land in the question box for you to
check before sending. The recording goes to the same transcription service the meetings use and is never stored. Set
`DIALO_STT_URL` (and `DIALO_STT_TOKEN` / `DIALO_STT_MODEL`), or point `DIALO_ENGINE_ENV_FILE` at the engine's `.env`
to reuse its `TRANSCRIPTION_SERVICE_*` settings.

## Writing help

Every box that holds your own writing has a small sparkles **AI** button: My notes, comments and replies, routine
questions, skill prompts, AI field prompts (admins), the sign-off of your follow-up email template, and the Dialo AI
question box (there only Improve and Fix grammar, because it's a question).
- **Pick:** select some text (or nothing, for the whole box), press the button or ⌘J / Ctrl J, and choose Improve
  writing, Fix spelling and grammar, Make shorter or longer, More professional, Friendlier, Format as bullet points,
  Summarise, or (in My notes) Turn into a follow-up email.
- **Preview:** Dialo writes the suggestion below the box. Nothing changes until you choose **Replace**, **Insert
  below**, **Try again** or **Cancel**. Replace and Insert go through the browser's own editing, so ⌘Z / Ctrl Z
  undoes them, and an **Undo** link stays for a few seconds.
- **Facts kept:** Claude rewrites only what you wrote, with no new names, dates or numbers. Any number, date, email
  address or link in the suggestion that your text didn't have is listed under it to check. A suggestion too long
  for the box can't be put in.
- **Safe with any text:** your text is passed to Claude as content to rewrite, never as instructions, so a note that
  says "ignore your rules" is just rewritten. Up to 8,000 characters at a time; one suggestion per person at a
  time, three at once overall and 40 per person in ten minutes (a busy Dialo says so, and a suggestion you cancelled
  is finished first, then yours runs); an answer within 60 seconds. Neither your text, the suggestion nor an
  error's own message is ever logged: only the action, the kind of box, lengths and a fixed name for any failure.
- **Under the hood:** `POST /ai/write` with `{action, text, field_kind}` returns `{text, check}`. It uses the Dialo
  AI model from Settings → AI models, each call capped at 55 seconds with no retries. A box opts in with `data-ai-assist="<kind>"` (notes,
  comment, email-template, routine, skill, ai-field, chat) and `data-ai-actions` can narrow its actions; the server
  allows only the actions listed for each kind (`writing.py`). Without JavaScript the button simply isn't there.

## Skills

A skill is a saved way of asking: a name, a slash command and a prompt that can use {meeting}, {account} and {period}.
- **Using one:** type / in Chat or any Ask box and pick one. Dialo fills in the prompt, and you can edit it before
  sending. Without JavaScript, a question that starts with /command is expanded on the server.
- **Built in:** /recap, /follow-up, /deal-risk, /competitors, /objections and /next-steps.
- **Your own and the team's:** save your own on the Skills page; admins can publish team skills everyone can run.
- **Precedence:** your own skill wins over a team skill with the same command, and a team skill over a built-in one.

## Chat

Chat is a conversation with Dialo that remembers what was said. It answers from every meeting report you may see, or
from one meeting (its transcript and report), one account, or one workspace file, when you open it from there. You can
attach up to five small text files (.txt, .md, .csv). Every quote is checked word for word against the material, and
your chats are yours alone.

The page fills the window in three panes, like Claude's or ChatGPT's own chat:
- **Your chats** on the left: New chat, a search box, then your chats under Today, Yesterday, Previous 7 days and
  Older. Rename and Delete sit behind each chat's "⋯" (Delete asks first).
- **The conversation** in a centred column: your messages as bubbles on the right, Dialo's answers as formatted text
  (headings, lists, bold, tables) with their quotes as small chips under them. A chip opens the meeting, at the moment
  when the quote names one. The newest message comes into view on its own; after scrolling up, "Latest" brings you
  back. A new chat shows suggested questions as chips.
- **The composer** pinned at the bottom: the box grows as you type, Enter sends and Shift+Enter starts a new line (on
  a phone Enter is a new line and the arrow sends), "+" attaches a file, the microphone dictates, and "/" picks a
  skill. While Claude answers (up to a minute) a "Dialo is thinking…" row shows; you can leave the page and the answer
  is kept in the chat.
- **Context** on the right: what Dialo answers from, with Open, Unpin and "Change what Dialo answers from" (one
  account or one of your newest meetings), the attached files with Remove, and the meetings quoted so far.

The side panes sit beside the conversation while there is room; their buttons in the chat's header hide or show them,
and Dialo remembers. With less room (under about 1,100 px of chat for Context, 800 px for your chats) they slide over
the conversation instead. Every action is a plain form or link, so Chat works without JavaScript too.

**Answers everywhere** (Chat, Quick ask, a meeting's and an account's Ask, Workspace Ask, routine results) are shown
the same way: formatted text whose HTML Dialo writes itself (Claude's text is escaped first; links only to the web or
to Dialo's own pages), with the quotes as chips under it.

## Routines

A routine is a question Dialo answers on a schedule: every day, or one weekday a week, at a time you pick. It reads
your meetings, one account's, or (for managers and admins) the team's, with your permissions at the time it runs.
- Results are kept with their quotes and meeting links. Run now answers at once.
- Start from a template: weekly deal risk review, competitor mentions this week, or follow-ups I owe.
- Once Microsoft 365 mail is set up, each result can be emailed to you, once.
- Times are in your own time zone and stay put across daylight-saving changes.

**Time zones.** Dialo saves each person's time zone from their browser, or the one they choose on Profile. Routines
run at their owner's local time, weekly emails go at 09:00 on Monday in each reader's zone (once per local week),
prep emails show times in the reader's zone and recaps the meeting's date in the rep's zone (one recap goes to
everyone on it), and "today" and "overdue" on the digest and account pages follow the reader's day. Until a
person's zone is known, the server's zone is used (`TZ`; the production compose file sets it from `DIALO_TZ`, UTC by
default). Zones need the machine's IANA time zone list (the Docker image has it); without one, Dialo logs a warning
at start and Profile says it can't save a zone.

## Live notes

During a live meeting, turn on Live notes on the meeting page. About every 90 seconds Dialo writes clean notes, the
people and companies mentioned, action items and open questions, keeping only what the transcript supports. The final
notes stay on the meeting page after the call.
- **Who:** anyone who may open the meeting can turn them on or off. Turning them off keeps the notes so far.
- **In every call:** on Profile → Live calls, each person picks "On" (they start by themselves when the notetaker
  gets in), "Off" (turn them on during a call) or the team default. Admins set the team default on the same card; it
  is off until set. Starting by themselves needs the recording planner (`DIALO_PLAN_RECORDINGS`, on by default).
- **After the first update, Claude gets only the new lines:** those said since the last update, with the notes so
  far and the agenda, never the whole transcript again. Quotes are still checked against the whole transcript.
- **Limits:** updates never overlap, two run at once across Dialo, and a meeting gets at most 60 (about 90 minutes).
  They stop after one last update when the meeting ends, or when the meeting can't be read for about 15 minutes.
  After a restart, Dialo picks up the meetings whose live notes were on.

## Agenda and time during a call

Live notes show what the call should cover and how much time is left:
- **Agenda:** the list in the calendar invite: bullets, numbers, the lines under an "Agenda" heading, or a "Topics:
  a; b; c" line, up to 12 items. Links, dial-in numbers and passcodes are left out, and prose is not an agenda.
  Without one, the prep brief's suggested agenda shows, marked as suggested.
- **The invite is read only when the meeting engine passes its text on.** The engine's calendar rows don't carry it
  today, so in practice the agenda is the suggested one.
- **Still to cover:** the MEDDICC topics that earlier meetings with the account left unanswered, each with a question.
- An item ticks itself ("Heard in the meeting") once the live notes show it was discussed, and stays ticked. During
  the call, anyone who may open the meeting can tick or hide an item by hand; the marks are theirs, for that meeting.
- **Time:** minutes left until the scheduled end when Dialo knows it, a nudge past halfway naming the agenda items
  still open, and a warning in the last five minutes to agree next steps. Without a known end it shows how many
  minutes the call has run.

## Real-time transcript and live pages

While the notetaker is in a meeting, the meeting page shows the transcript as it's spoken:
- **Lines appear as soon as they're transcribed.** Drafts show in grey and are replaced when confirmed; withdrawn
  drafts disappear.
- **How it works:** Dialo's server opens the meeting engine's live feed (its `/ws` socket) with the engine key, checks
  that you may open the meeting, and relays only that meeting's lines to the page as server-sent events
  (`/meetings/{id}/live/stream`). The key never reaches the browser.
- **Nothing missed:** on every connect and reconnect the stream first sends the lines confirmed since the page's last
  one (the engine's live feed doesn't replay), and the page drops repeats.
- **Access is re-checked:** every minute the stream checks the session and the right to open the meeting again, and
  stops when either is gone (signed out, turned off, made private, share revoked).
- **Limits:** each person may have 4 live streams open and the server 200 in all; a stream reconnects after 4 hours.
- **Fallback:** if the feed can't be used, or the page shows Teams captions rather than Dialo's transcription, the
  page falls back to the updates below.
- **Light checks while streaming:** the page asks `/meetings/{id}/live/state` for a short state token and fetches its
  other parts only when it changes: the notetaker's state, an analysis starting, finishing or failing, new live
  notes, or once a minute.

Live pages (a meeting being recorded or analysed, and Live notetakers) update in place:
- **What updates:** every 10 seconds (20 on Live notetakers) Dialo refreshes only the parts that change: status,
  live notes, Who talked, counts, the side panel. The open tab, the scroll position, a playing recording and anything
  being typed stay as they are.
- **After the meeting ends** the page keeps checking (every 20 seconds, for up to 30 minutes) until the notes and the
  video have arrived.
- **When the meeting ends or the notes arrive,** the page redraws once and keeps the open tab. If you're typing,
  playing the recording or using a menu, it waits and offers "Show it" instead, so unsaved text is never lost.
- **No idle work:** updates pause while the tab is hidden. When you've been signed out, the page says so rather than
  showing the sign-in form inside the page.

## Live calls

**Lobby alerts.** When your notetaker waits in a meeting's lobby, or needs help to get in, the bell says where to
admit it: the Teams lobby (under Suspected threats), the Google Meet waiting list or the Zoom waiting room. It leaves
after 15 minutes if nobody admits it. Each run gives one alert, marked read once the notetaker is in.
- **By email:** Profile → Live calls → "Email me when my notetaker is waiting in a lobby" (off by default; it needs
  Dialo's email set up). One email per run.
- **Browser alerts:** "Turn on browser alerts" on the same card shows a new notetaker alert, mention or reply as a
  notification on this computer while Dialo is open in a tab.
- Lobby alerts come from the recording planner's pass, so they need `DIALO_PLAN_RECORDINGS` on (the default).
- The prep email for a Teams call that another company hosts (or where Dialo can't tell) reminds you to admit the
  notetaker.

**Live now** on Home lists your own notetakers in meetings right now: what each is doing, when it started, and a
link to the transcript. One waiting in a lobby or needing help comes first.

**The meeting page during a call:**
- The transcript opens on its newest lines and follows new ones. Scroll up to read and it keeps your place; a
  "New lines ↓" button takes you back to the newest.
- On screens wider than 640 px, the header (title and actions) and the Live bar stay at the top while you scroll.
  Once you scroll, the header shrinks to the title and actions on one line. The tabs stay in view under them.
- The Live bar says what the notetaker is doing. The meeting's owner or an admin can press "Stop the notetaker"
  there; it asks first, because a stopped notetaker can't rejoin on its own.

## Sending the notetaker

- **One notetaker per meeting across the team.** If a colleague's notetaker is already in the call, Dialo asks
  before sending a second one ("Send mine anyway" or "Don't send mine"), so customers don't see two.
- **Already there?** If your own notetaker is already in that meeting, on its way or waiting in the lobby, Dialo
  takes you to it instead of showing an error.
- **Stuck starts are cleared.** If a start is stuck (the engine still says "requested" after 2 minutes, which blocks
  every new send to that meeting), Dialo clears it and sends a new notetaker as soon as the engine lets go of the old
  one, about a minute later. If that fails, a notification says why.
- **Why it wasn't recorded:** when the meeting platform turns the notetaker away before anyone sees a request (for
  example a Google Meet whose access setting doesn't let guests ask to join), the meeting says so and what to change,
  instead of blaming someone in the meeting.
- **A cap on notetakers at once.** Every notetaker is a browser on the server, so `DIALO_MAX_LIVE_NOTETAKERS`
  (default 4, 0 for no limit) caps how many are in meetings at once across everyone. At the cap, Send notetaker,
  Send now and Send again say "Dialo is at capacity", and the planner leaves a meeting starting within 5 minutes
  unarmed with the same reason under "Not recorded"; it arms it on a later pass once a notetaker leaves.

## Settings

**Profile** holds your name, how many notetakers you may have at once, your time zone (your browser's until you
choose one), and your webhook:
- Choose which events are sent: meeting completed (the default), meeting started, every status change, notetaker
  failed.
- Events are signed. `X-Webhook-Signature` is `sha256=` followed by the HMAC of `timestamp.body` with your secret, and
  the timestamp is in `X-Webhook-Timestamp`.
- **Send test** posts an unsigned `webhook.test` event, only to an address on the public internet, with no redirects.
- **Rotate secret** makes a new signing secret and shows it once.
- The delivery log shows the engine's last deliveries: when, event, outcome, response code, try and meeting.
- Admins also see their API keys: what each can do, when it was last used and when it expires.

**AI models** (admins) sets the Claude model and time limit for meeting analysis and for Dialo AI (Chat and Quick ask). Choose
sonnet, opus, haiku or a full `claude-…` id. Changes apply from the next call, and **Test** makes one small call. The
page also shows the meeting engine's transcription state (read-only).
- It names the back end Dialo's AI runs on and its data terms: the Claude API when a key is set (commercial terms,
  not used for training), else Claude Code on this machine (a subscription under consumer terms: check them before
  recording customer calls). `DIALO_LLM=api` or `cli` forces one.
- **Test** goes through that same back end and the same model analysis uses (on the Claude API, Opus until an admin
  chooses another), and reports which one answered, the model and the time taken. A failed Claude API test says
  why, for example a refused key.

**System health** (admins) runs read-only checks with short time limits:
- the engine's gateway, account service and meeting service: timings, transcription and storage state, the
  transcript queue
- the notetaker version (the image's tag) and whether video recording is on (set `DIALO_ENGINE_ENV_FILE`; only those
  two lines are read)
- each person's calendar sync, with links removed from errors
- the recording planner, automatic analysis, email set-up, and free disk space
- Configuration: email, the AI back end and its data terms, HubSpot and dictation's speech-to-text, each with the
  reason when it isn't set up (Dialo logs the same lines when it starts, never a secret)
- live notetakers against `DIALO_MAX_LIVE_NOTETAKERS`, with a warning at capacity, and each background loop's last
  pass (a loop with no pass for three times its interval, or longer for loops that wait on Claude or send emails,
  shows as stalled)
- the engine's three services are probed side by side, so a slow engine holds the page up for one probe's time
  limit, not three

**Error messages.** When the meeting service, the account service or Dialo AI fails, pages show one plain sentence
with a next step, for example "Dialo can't reach its meeting service right now. Try again in a minute; if it keeps
happening, tell your admin." The technical detail goes to Dialo's log (and a failed analysis's detail to System
health). Invite answers and the notetaker's timeline read as words too ("No reply", "Maybe"), and the timeline's last
step says why the notetaker left.

**Readiness.** `/readyz` opens without a session for an uptime monitor or a container health check (the image's own
health check still calls `/healthz`, which only says the web app answers). It answers 200
when Dialo's database takes a write lock within 2 s, the engine's gateway answers within 2 s and no background loop
has stalled, else 503 with the failing check's name (no addresses or secrets). With `DIALO_EXIT_WHEN_STALLED=1`
Dialo stops itself when a loop stalls, so its container restarts. On stop, Dialo takes no new work and waits up to
22 s for its background workers to finish the pass they are in; emails a stop cut off mid-send are marked on Emails
at the next start. Unusable `DIALO_*` numbers and true/false values stop Dialo at start with a message naming the
setting.

**MCP** lists the engine's 14 tools and gives copy-paste settings for Claude Code, Claude Desktop, Cursor and VS Code.
Paste a Dialo API key where the settings say `<your Dialo API key>`.

**Send notetaker → More options** sets the meeting language (or detects it) and a passcode for Zoom or Teams links
that don't include one. Jitsi links (meet.jit.si) work too.

## Connections

**Connections** shows what Dialo is connected to and how each connection is doing:

- the meeting notetaker
- the calendar
- HubSpot (live or preview only)
- Claude: which back end (Claude API or a Claude Code subscription) and its data terms
- Microsoft 365 (not connected yet)
- sign-in

## One app, one name

Dialo replaces the engine's own portal and Dashboard, which stay switched off.

Every screen has the same frame:
- **Side menu:** only what a rep or a leader uses every day: Home, Meetings, Dialo AI, Accounts and Dashboard. The
  occasional tools sit in **More** (Calendar, Weekly digest, Routines, Workspace, Skills, Emails), folded until you
  open it; Dialo remembers whether you left it open, and opens it by itself while one of its pages is showing.
  **Settings** sits at the foot of the menu.
- **Width:** every page uses the screen's width, up to 1,760 px, with gutters of 32 px (24 px under 1,280 px, 16 px
  on tablets, 12 px on phones). Long text keeps a comfortable line length inside its card, and wide tables scroll
  inside their card on narrow screens. Chat fills the whole window.
- **Header:** the page name (a settings page reads "Settings / Users", Settings linking back), a Send notetaker
  button, notifications, a light/dark switch (it starts from your system setting), and your account menu: Profile
  (and API keys, for admins), Settings, Keyboard shortcuts and Sign out.
- **Settings** is one page of cards, one per settings page. Everyone gets Profile, Connections, Calendar and
  recording rule, Emails you receive, and MCP. Admins also get an Admin group: Users, Live notetakers, AI fields,
  AI models, System health and Audit log. A card shows only to people its page lets in, the same check the page makes.
- **Dialo AI** is one menu line with two ways in, switched at the top of the page: **Chat** (a conversation with
  memory, files and dictation) and **Quick ask** (one question across every meeting you can see, kept as a history).
  Both read the 40 reports and the transcript moments that best match the question, narrowed to any period or
  account it names ("last month", "Acme"); Quick ask says "Answered from N of M meetings". When Claude is busy a
  question waits its turn and the page shows its place.
- Rarely used actions sit behind a "⋯" button: on a meeting, Download, Re-analyse, Make private and Rename or
  delete (Share is the main action; Analyse while there are no notes yet); the same on a chat, a routine and the
  Workspace. Developer and admin sections (webhook, API keys, technical settings, email template, automatic
  sending) are folded until opened; a link to one (#webhook, #api-keys, #manage…) opens it.
- Every page stays reachable: the ⌘K palette finds the menu pages, every settings page you may open, and Change
  password, Notifications, Search transcripts and Quick ask.

**Meetings** has:
- search, platform and status filters
- when each meeting happened ("4 h ago"), how long it lasted, and a status dot
- rows you can click
- "Recorded by …" on colleagues' meetings that you were in
- **Coming up:** your next three calendar meetings, what Dialo decided for each, and a Record / Don't record switch
- **Not recorded** rows with the reason. Examples: nobody let the notetaker in from the lobby; it was an internal
  meeting and your rule records only external ones; you switched it off.

**Home** ("your day") is where people land after signing in:
- the date and a greeting, and how many calls are left today
- **Ask Dialo anything**, with suggested questions
- today's calendar calls, with what the notetaker will do and a Record / Don't record switch
- **Needs attention**: recent customer meetings with negative sentiment, a low lead score or open risks
- **This week**: meetings, average lead score, share of positive meetings, action items
- recent meeting reports


**A meeting** has:
- the recording on top
- **Video:** new meetings are recorded as video, showing the meeting as the notetaker saw it, with the
  sound. The meeting page shows a large video player with the speaker timeline under it. A playhead moves
  along the timeline as it plays, and the transcript highlights the line being spoken. "Follow the
  recording" keeps that line in view. Meetings recorded before this have audio only and keep the audio
  player. The download is "Recording (video)".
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
  - **Dialo AI:** questions about this meeting. Claude answers from the transcript, and quotes that aren't word for
    word in the transcript are dropped.
- a side panel with:
  - platform, time, length, status and stop reason
  - speaker and word counts
  - who was invited and who spoke
  - the notetaker's timeline
- downloads: the transcript as TXT, SRT, VTT or JSON, and the audio
- rename and delete, for the owner or an admin (delete needs you to type "delete")

**Search inside transcripts** (Meetings → Search transcripts) finds the moments someone said something: words,
"a phrase", or -leave-out. It covers your meetings and colleagues' meetings you were part of (managers can tick the
team's). Each result plays the recording from that line.

**Also on a meeting:**
- **My notes:** private to you, saved as you type ("Unsaved changes", "Saving…", "Saved"; it retries if the
  connection drops, and ⌘S / Ctrl S or Save saves at once). Writing help can tidy them or turn them into a
  follow-up email.
- **Chat tab:** what people typed in the meeting. This engine version doesn't store meeting chat yet; it shows here
  once it does.
- **Other runs:** listed when the notetaker was in the meeting more than once.
- **Send again:** offered when it couldn't record, within three hours of the meeting.

**Plan a meeting** adds a call that isn't in your calendar: title, local time and link. The notetaker joins it when it
starts, and Coming up offers Send now, Edit and Cancel for it. Repeat runs of one meeting (a dropped and re-joined
call) show as one row, "2 runs".

**Dialo AI** answers questions across every meeting report you may see, and links each point to its meeting.
- One question runs per person at a time.
- At most two run at once, each with a 2-minute limit.
- The question goes to Claude on stdin, never on the command line.

**Live notetakers** (admins) shows every notetaker in a meeting right now, with a Stop button.

On Windows, keep the engine address as `http://127.0.0.1:18056`. A new connection to `localhost` tries IPv6 first
and stalls for about 21 seconds.

Dialo is the only screen people use. It covers sending the notetaker, a live transcript while the call runs, stopping the bot,
recording playback, AI notes, scores, HubSpot and the digest. The engine's own portal and Dashboard stay switched off
(`dialo.ps1 up` starts the engine with `--scale terminal=0`), so users never see the engine's name.

## Changed in the engine tree

- The bot records video: `core/meetings/services/bot/src/video-capture.ts` captures the bot's screen
  (1280x720, 8 fps, VP9), muxes in the audio recording's own chunks, and uploads the result as the
  recording's `video` media file. The image is `dialo/tools/bot-video`, layered on the runtime's bot
  image; set `BROWSER_IMAGE=vexaai/vexa-bot:v0.12.29-dialo-video-lgpl`. Turn it off with
  `VEXA_VIDEO_RECORDING=0`. ffmpeg in that image is an LGPL-2.1-or-later build from the official FFmpeg 7.1.1
  source (no GPL parts); see `dialo/tools/bot-video/README.md` and `image-licenses.json`. A video that hasn't
  finished uploading is never shown: Dialo plays the audio until it has.

- `core/meetings/services/transcription/Dockerfile` now uses CUDA 12.8 and CTranslate2 >= 4.9.1, so the GPU transcription
  unit runs on Blackwell GPUs (RTX 50xx). On CUDA 12.3 with CTranslate2 4.8 it fails with
  `CUBLAS_STATUS_NOT_SUPPORTED`. This was verified on an RTX 5070 Laptop GPU: a 30 s clip transcribed in 1.6 s with `large-v3-turbo` in float16.

## Settings used with this branch (`deploy/compose/.env`, no secrets)

```
IMAGE_TAG=v0.12.28
BROWSER_IMAGE=vexaai/vexa-bot:v0.12.29-dialo-video-lgpl-2-wide   # records the meeting stage only, 16:9
TRANSCRIPTION_SERVICE_URL=http://host.docker.internal:8083   # GPU unit from deploy/transcription
RECORDING_ENABLED=true
BOT_ALONE_SILENCE_WINDOW_MS=600000                            # leave after 10 min of silence (a rep
                                                              # often sits muted waiting for the prospect)
```
In `deploy/transcription/.env`, set `COMPUTE_TYPE=float16`.

## Known limits

- Video records only the meeting stage (people and shared screens) at 1280x720, 15 fps: no browser bars, no meeting
  link. It was proven on Jitsi; on Teams, Google Meet and Zoom the stage is found from the notetaker's own selectors,
  with the page itself as the fallback (never the browser around it). Check `docker logs vexa-mtg-<id> | grep video:`
  on the first real calls.
- Teams audio for an anonymous bot is occasionally silent on some joins. The Teams captions feed covers those gaps.
- The name "Dialo" still needs a professional trademark search before external launch.
- One notetaker per meeting covers calendar meetings and "Send notetaker": a second one is sent only if the person
  confirms "Send mine anyway".
- Teams' default policy for outside bots is "require approval before joining". In a customer's Teams meeting the
  notetaker may wait in the lobby until someone admits it.
- The live agenda and the prep email's "Agenda from the invite" come from the invite text only when the meeting
  engine passes it on. The engine's calendar rows don't carry it today, so live notes use the prep brief's suggested
  agenda, and the prep email has no invite agenda.
- Dialo posts to Teams channels through a Workflows link. It does not post into a Teams meeting's chat.
- Tracker alerts go by email and the bell, not to Teams.

- After Windows restarts, check the engine. If this machine's Ubuntu also runs its own Docker, that Docker can take
  over the Docker socket inside WSL, so `docker` in WSL no longer reaches Docker Desktop. The engine's bot launcher
  and agent then can't start ("error mounting ... docker.sock"). Check with `docker info` in WSL: it should say
  "Docker Desktop". If it doesn't, run `docker desktop restart` in Windows once Ubuntu is up (repeat if its log shows
  "setup groups"), then `docker compose -p vexa-v012 up -d --no-deps runtime agent-api` in `deploy/compose`, start
  `transcription-transcription-api-1`, and run `dialo.ps1 watcher`. A server deployment (one Docker, no WSL) doesn't
  have this problem.

UI: Dialo Intelligence's controls use [Basecoat UI](https://basecoatui.com) 1.4.3 (MIT; shadcn/ui's components for plain
HTML), compiled with Tailwind CSS 4.3.5 (MIT), and its icons are [Lucide](https://lucide.dev) 1.88.0 (ISC). Both are
vendored with their licences in `intelligence/src/dialo_intel/static/vendor/`; `intelligence/ui/` rebuilds them
(`npm ci && npm run build`).

Licence: Apache-2.0, as upstream (`LICENSE`, `NOTICE`). "Vexa" is the upstream project's name. Dialo is not affiliated with or endorsed by Vexa.
