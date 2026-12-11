# Dialo in production: the runbook

This guide puts Dialo and its meeting engine on one Hetzner Cloud server and keeps it running.
Every step is a copy-paste. You need no Linux experience, only the accounts in "Before you start".

## What you get, and what it costs

One server runs everything:
- the meeting engine: it sends the notetaker into Teams, Zoom and Meet calls, records them, and sends
  the audio to Groq for transcription
- Dialo: the web app your sales team uses
- Caddy: the HTTPS front door. It is the only thing reachable from the internet.

Nightly backups are kept on the server, and optionally copied to a Hetzner Storage Box.

| Item | About per month |
|---|---|
| Hetzner Cloud CX32 (4 vCPU, 8 GB RAM, 80 GB disk) | €6.80 + €0.50 for the IPv4 address (≈ $8) |
| Hetzner server backups (optional, a second safety net) | 20% of the server price (≈ €1.40) |
| Hetzner Storage Box BX11 for off-site backups (optional) | ≈ €3.80 |
| Groq transcription (whisper-large-v3-turbo) | about $0.04 per hour of meeting audio at list price: 100 meeting hours ≈ $4. The engine sends audio in short pieces and Groq bills at least 10 seconds per piece, so check the real figure on Groq's usage page after the first week. |
| Claude for AI notes and Dialo AI (Anthropic API) | per meeting report, roughly: Opus 5.5 (the default) $0.15–0.30, Sonnet 5.5 $0.08–0.15, Haiku 5.5 under $0.01. You choose on Dialo's AI models page. |

So the fixed cost is about $8–13 a month. The rest grows with how many meetings you record.

Capacity: a CX32 runs 2–3 notetakers in meetings at the same time. Set each person's notetaker limit to 1
(Dialo → Users). If you need more at once, resize the server to a CX42 (16 GB) in the Hetzner console. It
takes a minute and keeps everything.

## Before you start

You need:
1. **A Hetzner account**: https://accounts.hetzner.com/signUp
2. **A web address** for Dialo, such as `dialo.example.com`, and access to its DNS settings (your IT
   team or domain registrar).
3. **A Groq API key**: https://console.groq.com → API Keys → Create.
4. **An Anthropic API key** for Atlas: https://console.anthropic.com → API keys → Create key.
5. **The Microsoft sign-in app values** (optional; people can also sign in with email and password): your
   Entra app's tenant ID, client ID and a client secret. Use a dedicated sign-in-only app (see "Security
   notes").
6. **An SSH key** on your Windows PC. In PowerShell:
   ```powershell
   ssh-keygen -t ed25519 -C "dialo-server"
   ```
   Press Enter to accept the defaults. Your public key is in `C:\Users\<you>\.ssh\id_ed25519.pub`.

## 1. Create the server (Hetzner Cloud Console)

1. Go to https://console.hetzner.cloud, then **New project**, named `Dialo`. Open it.
2. Click **Add Server**.
3. **Location:** pick a European location (Falkenstein, Nuremberg or Helsinki), where the CX plans are
   offered. The notetaker joins Microsoft's, Zoom's and Google's servers, so the location barely affects
   meetings. If you want a location where CX32 isn't offered, pick that location's plan with 4 vCPU and
   8 GB RAM instead; it costs more.
4. **Image:** Ubuntu 24.04.
5. **Type:** Shared vCPU → x86 (Intel/AMD) → **CX32**.
6. **Networking:** keep Public IPv4 and IPv6 on.
7. **SSH keys:** Add SSH key, and paste the contents of `id_ed25519.pub`.
8. **Backups:** optional. Hetzner's own nightly server images, worth the 20%.
9. **Name:** `dialo-prod`. Click **Create & Buy now**.
10. Copy the server's **IPv4 address** from the server page.

## 2. Point your web address at the server

At your DNS provider, create:
- an **A record**: `dialo` (or the name you chose) → the server's IPv4 address
- an **AAAA record**: the same name → the server's IPv6 address (optional)

Check it from PowerShell. It should print the server's address, which can take a few minutes:
```powershell
Resolve-DnsName dialo.example.com
```

No domain you can use? Skip this step and use the server's IPv4 address as the web address in step 4.
People then open `https://<server-ip>` and see a normal padlock: Let's Encrypt issues certificates for IP
addresses. Free names such as sslip.io or DuckDNS are often blocked by company web filters; the bare IP
usually is not.

## 3. Prepare the server

From PowerShell, connect to the server and run the setup script, which takes about 3 minutes:
```powershell
ssh root@<server-ip>
```
```bash
curl -fsSL https://raw.githubusercontent.com/chanducodex/dialo/dialo/dialo/deploy/hetzner/scripts/bootstrap.sh -o bootstrap.sh
sudo bash bootstrap.sh
```
It does the following:
- installs Docker
- turns on the firewall, allowing only SSH, HTTP and HTTPS
- turns on automatic security updates and fail2ban
- adds 4 GB of swap
- creates a `dialo` user that signs in with your SSH key
- downloads Dialo into `/opt/dialo/repo`
- schedules the nightly backup

## 4. Fill in the settings

Switch to the `dialo` user and create the settings file. This also creates every internal password,
including the engine's admin key:
```bash
sudo -iu dialo
/opt/dialo/repo/dialo/deploy/hetzner/scripts/prepare-env.sh
nano /opt/dialo/.env
```
In the editor, use Ctrl+W to search for each name, type the value after the `=`, then press Ctrl+O and
Enter to save and Ctrl+X to exit.

| Setting | What to put |
|---|---|
| `DIALO_DOMAIN` | your web address, without https://, e.g. `dialo.example.com`, or the server's IPv4 address |
| `ACME_EMAIL` | an email address for certificate notices |
| `TRANSCRIPTION_SERVICE_TOKEN` | the Groq API key |
| `ANTHROPIC_API_KEY` | the Anthropic API key |
| `DIALO_ALLOWED_EMAIL_DOMAINS` | your company's email domain, e.g. `example.com` (comma-separate several) |
| `DIALO_MS_TENANT_ID`, `DIALO_MS_CLIENT_ID`, `DIALO_MS_CLIENT_SECRET` | your Entra sign-in app's tenant ID, client ID and secret (optional) |
| `HUBSPOT_TOKEN` | a HubSpot private-app token (optional; without it HubSpot is a preview) |
| `DIALO_GRAPH_*`, `DIALO_MAIL_SENDER` | Microsoft 365 email sending (optional; without it emails are previews) |
| `DIALO_MAIL_TRANSPORT=gmail`, `DIALO_GMAIL_TOKEN_FILE` or `DIALO_GMAIL_TOKEN_JSON` | send through Gmail instead (a JSON with `refresh_token`, `client_id`, `client_secret`; the file must be inside the container, e.g. `/data/gmail-token.json`). `DIALO_MAIL_SENDER` is then optional. The same mail setup sends the "Email me a code" sign-in codes |

Run `prepare-env.sh` again: it says "settings complete" when nothing required is missing. Never paste this
file into email or chat. It holds every secret, and it is readable only by the `dialo` user.

## 5. Start Dialo

```bash
/opt/dialo/repo/dialo/deploy/hetzner/scripts/deploy.sh
```
The first run takes 20–30 minutes: it downloads about 5 GB and builds the notetaker, including FFmpeg.
Later updates take a few minutes. It ends with `Dialo <version> is up: https://<your address>`.

## 6. Allow Microsoft sign-in to return to the new address

Microsoft only sends people back to addresses the app lists. On your Windows PC (Azure CLI signed in as
`az login`), add the server's address and keep the ones already there:
```powershell
$id = "<the app's client ID>"
$uris = @(az ad app show --id $id --query "web.redirectUris" -o tsv)
az ad app update --id $id --web-redirect-uris @($uris + "https://dialo.example.com/auth/microsoft/callback")
az ad app show --id $id --query "web.redirectUris"
```

## 7. First sign-in

1. Get the one-time setup code on the server:
   ```bash
   /opt/dialo/repo/dialo/deploy/hetzner/scripts/dc.sh exec dialo cat /data/first-admin-code.txt
   ```
2. Open `https://<your address>`. Enter your email, the setup code and a new password. You are now the admin.
3. Go to **Users**, add your colleagues, and set each person's notetaker limit to 1.
4. Go to **AI models**, pick the Claude model and press **Test**.
5. Each person connects their Outlook calendar under **Calendar**.

## Day to day

**Updating Dialo** (also the way to apply a changed setting):
```bash
sudo -iu dialo
/opt/dialo/repo/dialo/deploy/hetzner/scripts/deploy.sh
```
It backs up first. If the new version doesn't start healthy, it goes back to the previous one by itself.
To install a specific version, add it: `deploy.sh <commit>`.

**Server updates:** security updates install by themselves. Restart the server about once a month, out of
hours, with `sudo reboot`. Everything starts again on its own.

**Backups:**
- **Every night at about 02:30:**
  - the engine's database
  - Dialo's databases
  - the recordings
  - the workspaces
  - the settings file
- **Where:** `/opt/dialo/backups` keeps 14 days and 8 Sundays.
- **Check the last runs:**
  ```bash
  systemctl list-timers dialo-backup.timer
  journalctl -u dialo-backup --since "2 days ago"
  ```
- **Back up now:** `/opt/dialo/repo/dialo/deploy/hetzner/scripts/backup.sh`

**Off-site backups (recommended):**
1. In the Hetzner console, order a Storage Box (BX11) and turn on SSH access in its settings.
2. As the `dialo` user, create a key and install it on the box (it asks for the box password once):
   ```bash
   ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519
   cat ~/.ssh/id_ed25519.pub | ssh -p 23 u123456@u123456.your-storagebox.de install-ssh-key
   ssh -p 23 u123456@u123456.your-storagebox.de mkdir dialo-backups
   ```
3. Set `BACKUP_REMOTE=u123456@u123456.your-storagebox.de` and `BACKUP_REMOTE_DIR=dialo-backups` in
   `/opt/dialo/.env`. The next backup copies everything there too.

**Restoring:**
```bash
/opt/dialo/repo/dialo/deploy/hetzner/scripts/restore.sh /opt/dialo/backups/daily/<time>
```
It asks you to type RESTORE, saves what's there now, then puts the backup back.

To move to a new server:
1. Run step 3 on the new server.
2. Copy a backup folder into `/opt/dialo/backups/`.
3. Run `restore.sh <folder> --with-settings`, then `deploy.sh`.
4. Point the DNS at the new server.

**Logs and status:**
```bash
/opt/dialo/repo/dialo/deploy/hetzner/scripts/dc.sh ps
/opt/dialo/repo/dialo/deploy/hetzner/scripts/dc.sh logs -f --tail 100 dialo
/opt/dialo/repo/dialo/deploy/hetzner/scripts/dc.sh logs --tail 100 meeting-api
```
Dialo's **System health** page (admins) shows the same at a glance.

**Adding and removing people:**
- **Add:** Dialo → Users → Add. The new person gets a set-password link, or signs in with Microsoft.
- **Remove:** turning someone off signs them out, stops their notetaker and calendar, and revokes their
  keys. Their meetings stay.

**Changing keys:**
- **Groq, Anthropic, HubSpot or Microsoft:** change the value in `/opt/dialo/.env`, then run `deploy.sh`.
  Revoke the old key in that service's console afterwards.
- **The engine's internal secrets (`ADMIN_TOKEN` and the others prepare-env minted):** change them only out
  of hours. Clear the value, run `prepare-env.sh` (it mints a new one), then run `deploy.sh`. Notetakers in
  a meeting at that moment lose their connection.

**Checking costs, once a month:**
- **Hetzner:** console → Billing.
- **Groq:** console → Usage.
- **Anthropic:** console → Usage and cost.
- **If Claude costs more than expected:** pick Sonnet or Haiku on Dialo's AI models page.

## Troubleshooting

| Problem | What to do |
|---|---|
| The address doesn't open, or shows a certificate warning | Check DNS (step 2). Then look at Caddy's log: `dc.sh logs --tail 50 caddy`. Certificates need ports 80 and 443 open, which bootstrap does. |
| `deploy.sh` says it rolled back | `dc.sh logs --tail 200 dialo` and `dc.sh ps`: the unhealthy service is named. Fix the setting it complains about, then run `deploy.sh` again. |
| The notetaker doesn't join | It waits in the meeting lobby until someone admits it. In customers' Teams meetings their policy may hold outside bots for approval. Dialo's meeting list shows the reason when it gives up. |
| No transcript after a meeting | Usually the Groq key: `dc.sh logs --tail 200 meeting-api \| grep -i transcri`. Check Groq's usage page for errors or the free-tier limit. |
| No AI notes | Dialo → AI models → Test. A refused key or an empty balance shows there. |
| Slow, or notetakers stop by themselves | Too many at once for 8 GB. Check with `free -h` and `journalctl -u earlyoom`. Lower the per-person limits, or resize to CX42. |
| Disk filling up | `df -h` and `docker system df`. Old images: `docker image prune -a` (keeps what's running). Recordings live in the `storage-data` volume and in the backups. |

## Security notes

- Only SSH (keys only, no passwords), HTTP and HTTPS are open. The engine's ports are bound to the server
  itself and are never published. Dialo reaches the engine over a private Docker network.
- Every secret lives in `/opt/dialo/.env`, readable only by the `dialo` user, and in each backup's
  `settings.env`. Treat backups and the Storage Box as secret.
- Teams live captions are off on the server (`DIALO_CAPTIONS=0`). Reading them needs access to Docker
  itself, which would make a break-in to the web app a break-in to the whole server. Transcripts come from
  Groq instead.
- Use two Entra apps, each with only what it needs, so a leaked secret from this server can do little:
  - **Sign-in:** a dedicated app with only the `openid` and `profile` delegated permissions (no Microsoft
    Graph application permissions) and the `/auth/microsoft/callback` redirect address. Its values are the
    three `DIALO_MS_*` settings. If you start with an existing app that holds broader permissions, swap to a
    dedicated one later by changing those three values and running `deploy.sh`.
  - **Email (optional):** a separate app with only the `Mail.Send` application permission, its values in the
    `DIALO_GRAPH_*` settings. `Mail.Send` as an application can send as any mailbox in your tenant, so have
    an Exchange admin limit it to Dialo's sending mailbox with an Application Access Policy
    (`New-ApplicationAccessPolicy -AccessRight RestrictAccess -AppId <the email app's client ID>
    -PolicyScopeGroupId <a mail-enabled security group holding only that mailbox>`), then check it with
    `Test-ApplicationAccessPolicy`.
- Caddy's access log hides share-link tokens (`/s/...`), set-password tokens, `next=` addresses and the
  Microsoft sign-in `code` and `state` (in the request, the `Referer` and redirect `Location`), so the log can
  be read without handing anyone a working link.
