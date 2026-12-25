#!/usr/bin/env bash
# Highcast installer for Linux (Raspberry Pi OS, Ubuntu, Debian).
# Installs Python, Git and PostgreSQL if needed, downloads the app to /opt/highcast and registers
# the worker and the dashboard as services that start on boot. Run it again any time to update.
#
#   curl -fsSL https://raw.githubusercontent.com/cosmin483/highcast/main/scripts/install-linux.sh | sudo bash
set -euo pipefail

REPO=https://github.com/cosmin483/highcast.git
DIR=/opt/highcast
PORT=3001
step() { printf '\n\033[36m==> %s\033[0m\n' "$1"; }
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo."; exit 1; }

step "Installing system packages"
apt-get update -qq
apt-get install -y -qq git python3 python3-venv python3-pip postgresql

step "Getting the app into $DIR"
id highcast >/dev/null 2>&1 || useradd --system --home "$DIR" --shell /usr/sbin/nologin highcast
systemctl stop highcast-worker highcast-dashboard 2>/dev/null || true
if [ -d "$DIR/.git" ]; then git -C "$DIR" pull --ff-only; else git clone "$REPO" "$DIR"; fi
cd "$DIR"

if [ ! -f .env ]; then
  step "Setting up the database"
  systemctl enable --now postgresql
  PGPASS=$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24)
  sudo -u postgres psql -qc "DO \$\$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='highcast') THEN CREATE ROLE highcast LOGIN; END IF; END \$\$;"
  sudo -u postgres psql -qc "ALTER ROLE highcast PASSWORD '$PGPASS';"
  sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='highcast'" | grep -q 1 || sudo -u postgres createdb -O highcast highcast
  read -r -p "Dashboard password (leave empty for none): " PW </dev/tty
  { echo "DATABASE_URL=postgresql://highcast:$PGPASS@localhost:5432/highcast"; echo "PORT=$PORT"
    [ -n "$PW" ] && echo "DASHBOARD_PASSWORD=$PW"; } > .env
  chmod 600 .env
fi

step "Installing Python packages (slow on a Pi, be patient)"
chown -R highcast:highcast "$DIR"
sudo -u highcast python3 -m venv "$DIR/.venv"
sudo -u highcast "$DIR/.venv/bin/pip" install --quiet --upgrade pip
sudo -u highcast "$DIR/.venv/bin/pip" install --quiet -r requirements.txt

step "Registering services"
for svc in worker dashboard; do
  cmd=$([ "$svc" = worker ] && echo worker || echo serve)
  cat > /etc/systemd/system/highcast-$svc.service <<EOF
[Unit]
Description=Highcast $svc
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
User=highcast
WorkingDirectory=$DIR
Environment=PYTHONUNBUFFERED=1
ExecStart=$DIR/.venv/bin/python -m highcast $cmd
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
EOF
done
systemctl daemon-reload
systemctl enable --now highcast-worker highcast-dashboard

step "Checking"
sleep 20
journalctl -u highcast-worker -n 8 --no-pager || true
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
printf '\n\033[32mDone.\033[0m\n'
echo "  Dashboard:   http://${IP:-localhost}:$PORT"
echo "  Worker logs: journalctl -u highcast-worker -f"
echo "  The first start downloads about two years of history and trains the model: allow 20-40 minutes."
