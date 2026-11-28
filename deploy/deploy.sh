#!/bin/bash
set -eu

HOST=${1:?usage: deploy.sh user@host [remote_dir] [lavalink_dir]}
REMOTE_DIR=${2:-/opt/rootbot}
LAVALINK_DIR=${3:-/opt/lavalink}
SSH=${ROOTBOT_SSH:-ssh}
HERE=$(cd "$(dirname "$0")/.." && pwd)
LAVALINK_VERSION=4.2.2

echo "==> shipping framework to $HOST:$REMOTE_DIR"
tar czf - -C "$HERE" \
    --exclude=.venv --exclude=__pycache__ --exclude=.env \
    --exclude=config.json --exclude=serve.log --exclude=.git \
    . | $SSH "$HOST" "mkdir -p '$REMOTE_DIR' && tar xzf - -C '$REMOTE_DIR'"

echo "==> remote setup"
$SSH "$HOST" "REMOTE_DIR='$REMOTE_DIR' LAVALINK_DIR='$LAVALINK_DIR' LAVALINK_VERSION='$LAVALINK_VERSION' bash -s" <<'REMOTE'
set -eu
cd "$REMOTE_DIR"

for pkg in python3 ffmpeg curl; do
    command -v $pkg >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y -qq $pkg python3-venv; break; }
done
command -v java >/dev/null 2>&1 || { apt-get update -qq && apt-get install -y -qq openjdk-17-jre-headless; }

[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt

ENV_READY=1
if [ ! -f .env ]; then
    cp .env.example .env
    chmod 600 .env
    ENV_READY=0
    echo "!! created .env from template - fill in ROOT_TOKEN (see deploy/capture/README.md)"
fi
if [ ! -f examples/musicbot/config.json ]; then
    cp config.example.json examples/musicbot/config.json
    echo "!! created examples/musicbot/config.json from template - set your community/container ids (or leave: discovery finds them)"
fi

mkdir -p "$LAVALINK_DIR/plugins"
if [ ! -f "$LAVALINK_DIR/Lavalink.jar" ]; then
    curl -sL -o "$LAVALINK_DIR/Lavalink.jar" \
        "https://github.com/lavalink-devs/Lavalink/releases/download/$LAVALINK_VERSION/Lavalink.jar"
    echo "downloaded Lavalink $LAVALINK_VERSION"
fi
if [ ! -f "$LAVALINK_DIR/application.yml" ]; then
    cp deploy/lavalink/application.yml.template "$LAVALINK_DIR/application.yml"
    echo "!! installed application.yml template - set the password and OAuth refresh token (see deploy/lavalink/README.md)"
fi
ls "$LAVALINK_DIR/plugins/"*.jar >/dev/null 2>&1 || \
    echo "!! youtube-source plugin jar missing in $LAVALINK_DIR/plugins - build it per deploy/lavalink/README.md"

sed "s|/opt/rootbot|$REMOTE_DIR|g; s|/opt/lavalink|$LAVALINK_DIR|g" \
    deploy/systemd/rootbot-musicbot.service > /etc/systemd/system/rootbot-musicbot.service
sed "s|/opt/rootbot|$REMOTE_DIR|g; s|/opt/lavalink|$LAVALINK_DIR|g" \
    deploy/systemd/lavalink.service > /etc/systemd/system/lavalink.service
systemctl daemon-reload
systemctl enable rootbot-musicbot.service lavalink.service >/dev/null 2>&1 || true

if systemctl is-active --quiet lavalink.service; then
    echo "lavalink unit already active"
elif ss -ltn 2>/dev/null | grep -q ':2333 '; then
    echo "note: port 2333 already in use (lavalink started outside systemd?) - unit will manage it after that process stops"
else
    systemctl start lavalink.service && echo "lavalink started" || echo "!! lavalink failed to start - check $LAVALINK_DIR/lavalink.log"
fi

if [ "$ENV_READY" = "1" ]; then
    systemctl restart rootbot-musicbot.service
    echo "music bot restarted; log: $REMOTE_DIR/serve.log"
else
    echo "music bot NOT started: fill in $REMOTE_DIR/.env first, then: systemctl start rootbot-musicbot"
fi
REMOTE

echo "==> done"
