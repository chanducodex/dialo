# The demo server's own files

The demo server runs the one-server kit in [`../hetzner`](../hetzner) (bootstrap, settings, backups, Caddy). On top of
it, the server has the files below, which live outside its git checkout. This folder keeps a copy of each so the
server can be rebuilt. The copies on the server are the ones in use; after changing one there, copy it back here.

| Here | On the server | What it does |
|------|---------------|--------------|
| `ops/build.sh` | `/opt/dialo/ops/` | Builds the images that are not published: the notetaker images below, the CPU transcription service, Dialo, and Dialo with the Claude CLI. |
| `ops/up.sh` | `/opt/dialo/ops/` | Starts everything from the built images. Run after changing `/opt/dialo/.env`. |
| `ops/update.sh` | `/opt/dialo/ops/` | Backs up, moves the checkout to the newest `dialo` commit (keeping the server's local changes), builds and starts. |
| `ops/engine-public-env.sh` | `/opt/dialo/ops/` | Copies the one non-secret engine setting System health shows (`BROWSER_IMAGE`) out of the secret `.env`. |
| `ops/set-anthropic-key.sh` | `/opt/dialo/ops/` | Puts an Anthropic API key into `.env` without showing it, then restarts Dialo. |
| `overlay/docker-compose.server.yml` | `/opt/dialo/overlay/` | The server's compose layer: CPU transcription, the speech-to-text adapter (`../../stt-adapter`), Gmail sending, the Claude CLI token, the captions folder and the time zone. |
| `overlay/Dockerfile.dialo-claude` | `/opt/dialo/overlay/` | Adds the Claude CLI to the Dialo image. |
| `overlay/Dockerfile.notetaker-nocam` | `/opt/dialo/overlay/` | The video notetaker without its fake camera. |
| `overlay/server-tracked-changes.patch` | `/opt/dialo/overlay/` | The server's changes to tracked files: the agent's workspace write endpoints, and backup/compose settings for this server (backup folder, 7 daily backups, project name, this compose layer). `update.sh` keeps them across updates. |
| `notetaker/cft/Dockerfile` | `/opt/dialo/state/cft/` | The notetaker on Google Chrome for Testing 141, which has H.264 (Teams drops the stock browser's notetaker). Put `chrome-linux64.zip` for version 141.0.7390.122 from Google's chrome-for-testing-public downloads next to it. |
| `notetaker/opus/` | `/opt/dialo/state/opus/` | Two page scripts added to the notetaker: `teams-codec-guard.js` keeps Teams on Opus audio, `self-view-unmirror.js` records the notetaker's own camera tile the right way round. |
| `captions/dialo-save-captions` | `/usr/local/sbin/` | Copies each notetaker's Teams captions into Dialo's data volume, where Dialo uses them as a fallback transcript. |
| `captions/dialo-save-captions.service`, `.timer` | `/etc/systemd/system/` | Runs it every minute (`systemctl enable --now dialo-save-captions.timer`). |

Secrets are never here: they are in `/opt/dialo/.env` (mode 600) and `/opt/dialo/state/gmail-token.json`.

## Restoring the server's files

As root, from a checkout of this branch:

```sh
install -d -o dialo -g dialo /opt/dialo/ops /opt/dialo/overlay /opt/dialo/state/cft /opt/dialo/state/opus
install -o dialo -g dialo -m 755 dialo/deploy/vultr/ops/*.sh /opt/dialo/ops/
install -o dialo -g dialo -m 644 dialo/deploy/vultr/overlay/* /opt/dialo/overlay/
install -o dialo -g dialo -m 644 dialo/deploy/vultr/notetaker/cft/Dockerfile /opt/dialo/state/cft/
install -o dialo -g dialo -m 644 dialo/deploy/vultr/notetaker/opus/* /opt/dialo/state/opus/
install -m 755 dialo/deploy/vultr/captions/dialo-save-captions /usr/local/sbin/
install -m 644 dialo/deploy/vultr/captions/dialo-save-captions.{service,timer} /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now dialo-save-captions.timer
git -C /opt/dialo/repo apply /opt/dialo/overlay/server-tracked-changes.patch
```

Then `sudo -u dialo /opt/dialo/ops/build.sh` and `sudo -u dialo /opt/dialo/ops/up.sh`.

## Code shipped by copying files

A quick fix can be shipped by copying changed files of `dialo/intelligence` into the server's checkout and running
`build.sh` and `up.sh`. Once those changes are committed to `dialo`, drop the copies just before the next
`update.sh`, or its step that restores the server's local changes stops on them (the running app is not touched
until `update.sh` builds the committed code):

```sh
sudo -u dialo git -C /opt/dialo/repo stash push --include-untracked -- dialo/intelligence   # only the copied files
sudo -u dialo git -C /opt/dialo/repo stash drop
sudo -u dialo /opt/dialo/ops/update.sh
```
