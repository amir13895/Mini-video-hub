#!/usr/bin/env bash
# ------------------------------------------------------------------
# Mini Video Hub — Ubuntu 22.04/24.04 (Oracle Cloud Free Tier ARM)
# Run ONCE on a fresh server, as root:
#   bash install.sh
# It installs ffmpeg, copies the app, sets up systemd + nginx.
# Prerequisite: upload the backend/ folder to /opt/mvh/backend first:
#   scp -r backend/ ubuntu@SERVER_IP:/opt/mvh/
# ------------------------------------------------------------------
set -euo pipefail

APP_DIR=/opt/mvh/backend
VENV=/opt/mvh/venv
PORT=8000

echo "==> Installing system packages (python, ffmpeg, nginx)…"
apt-get update -y
apt-get install -y python3-venv python3-pip ffmpeg nginx ufw

echo "==> Firewall: allow SSH + HTTP(S) only"
ufw allow OpenSSH
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable

echo "==> Python venv + requirements"
python3 -m venv "$VENV"
"$VENV/bin/pip" install --upgrade pip
"$VENV/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "==> .env check"
if [ ! -f "$APP_DIR/.env" ]; then
  echo "  No .env found — creating one. EDIT THE PASSWORD!"
  cat > "$APP_DIR/.env" <<EOF
ADMIN_PASSWORD=CHANGE_ME_NOW
ALLOWED_ORIGINS=*
EOF
fi
chown -R www-data:www-data /opt/mvh

echo "==> systemd service"
cp /opt/mvh/deploy/mvh.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now mvh

echo "==> nginx"
cp /opt/mvh/deploy/nginx.conf /etc/nginx/sites-available/mvh
ln -sf /etc/nginx/sites-available/mvh /etc/nginx/sites-enabled/mvh
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx

echo "==> Upload limit for nginx (client_max_body_size handled in nginx.conf)"
echo ""
echo "✅ Done.  Check:  curl http://localhost:8000/api/health"
echo "   Site:         http://SERVER_IP/"
echo "   Admin panel:  http://SERVER_IP/admin   (edit $APP_DIR/.env password!)"
echo "   Logs:         journalctl -u mvh -f"
