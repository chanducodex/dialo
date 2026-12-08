#!/usr/bin/env bash
# Prepare a fresh Ubuntu 24.04 server for Dialo. Run once as root; safe to run again.
#
#   curl -fsSL https://raw.githubusercontent.com/chanducodex/dialo/dialo/dialo/deploy/hetzner/scripts/bootstrap.sh -o bootstrap.sh
#   sudo bash bootstrap.sh
#
# It installs Docker (official repository), a firewall (SSH, HTTP, HTTPS only), fail2ban, automatic
# security updates, 4 GB of swap and earlyoom, creates the `dialo` user, clones the Dialo repository
# into /opt/dialo/repo and turns on the nightly backup timer. It never touches data that exists.
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/chanducodex/dialo.git}"
BRANCH="${BRANCH:-dialo}"
DIALO_USER="dialo"
DIALO_HOME="/opt/dialo"

log() { printf '[bootstrap] %s\n' "$*"; }
[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo bash $0" >&2; exit 1; }
. /etc/os-release
[ "${ID:-}" = "ubuntu" ] || { echo "this script is for Ubuntu (found ${ID:-unknown})" >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive

log "system packages"
apt-get update -qq
apt-get upgrade -y -qq
apt-get install -y -qq ca-certificates curl git ufw fail2ban unattended-upgrades sqlite3 rsync openssl jq earlyoom

log "Docker from Docker's official repository"
if ! command -v docker >/dev/null 2>&1; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -qq
  apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
# Rotate every container's logs, including the notetakers the engine starts on demand.
if [ ! -f /etc/docker/daemon.json ]; then
  printf '{\n  "log-driver": "json-file",\n  "log-opts": {"max-size": "10m", "max-file": "5"}\n}\n' > /etc/docker/daemon.json
  systemctl restart docker
fi
systemctl enable --now docker

log "4 GB swap and earlyoom (a runaway notetaker is stopped before the server freezes)"
if ! grep -q '/swapfile' <<< "$(swapon --show)"; then
  [ -f /swapfile ] || { fallocate -l 4G /swapfile; chmod 600 /swapfile; mkswap /swapfile >/dev/null; }
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
echo 'vm.swappiness=10' > /etc/sysctl.d/90-dialo.conf
sysctl -q --system
systemctl enable --now earlyoom

log "firewall: SSH, HTTP and HTTPS only (engine ports are bound to 127.0.0.1 and never published)"
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow OpenSSH >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
ufw allow 443/udp >/dev/null
ufw --force enable >/dev/null

log "fail2ban and automatic security updates"
systemctl enable --now fail2ban
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' \
  > /etc/apt/apt.conf.d/20auto-upgrades
systemctl enable --now unattended-upgrades

log "the dialo user (SSH key login only)"
if ! id "$DIALO_USER" >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash "$DIALO_USER"
fi
usermod -aG docker "$DIALO_USER"
if [ -f /root/.ssh/authorized_keys ] && [ ! -f "/home/$DIALO_USER/.ssh/authorized_keys" ]; then
  install -d -m 700 -o "$DIALO_USER" -g "$DIALO_USER" "/home/$DIALO_USER/.ssh"
  install -m 600 -o "$DIALO_USER" -g "$DIALO_USER" /root/.ssh/authorized_keys "/home/$DIALO_USER/.ssh/authorized_keys"
fi
# sshd keeps the first value it reads for each setting, and cloud images ship 50-cloud-init.conf with
# PasswordAuthentication yes, so this file is named to be read before every other one.
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' \
  > /etc/ssh/sshd_config.d/00-dialo.conf
sshd -t
systemctl reload ssh || systemctl reload sshd || true
[ "$(sshd -T | awk 'tolower($1) == "passwordauthentication" {print $2}')" = "no" ] \
  || { echo "SSH still accepts passwords: check /etc/ssh/sshd_config.d" >&2; exit 1; }

log "the Dialo repository in $DIALO_HOME/repo"
install -d -m 750 -o "$DIALO_USER" -g "$DIALO_USER" "$DIALO_HOME" "$DIALO_HOME/backups" "$DIALO_HOME/state"
if [ ! -d "$DIALO_HOME/repo/.git" ]; then
  sudo -u "$DIALO_USER" git clone --quiet --filter=blob:none --sparse --branch "$BRANCH" "$REPO_URL" "$DIALO_HOME/repo"
  sudo -u "$DIALO_USER" git -C "$DIALO_HOME/repo" sparse-checkout set deploy/compose dialo
fi

log "nightly backups (02:30, kept 14 days + 8 weeks)"
install -m 644 "$DIALO_HOME/repo/dialo/deploy/hetzner/systemd/dialo-backup.service" /etc/systemd/system/
install -m 644 "$DIALO_HOME/repo/dialo/deploy/hetzner/systemd/dialo-backup.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now dialo-backup.timer

log "done. Next, as the dialo user:"
log "  sudo -iu dialo"
log "  $DIALO_HOME/repo/dialo/deploy/hetzner/scripts/prepare-env.sh"
