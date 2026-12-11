#!/bin/sh
# One-time setup, run ON the Pi from inside the cloned repo: sh deploy/setup-pi.sh
# Uses uv to get a modern Python just for the hub (the OS Python may be too old).
set -e
cd "$(dirname "$0")/.."
APP="$(pwd)"
sudo apt-get update -qq
sudo apt-get install -y -qq espeak-ng
command -v uv >/dev/null || [ -x "$HOME/.local/bin/uv" ] || curl -LsSf https://astral.sh/uv/install.sh | sh
UV="$(command -v uv || echo "$HOME/.local/bin/uv")"
"$UV" venv --python 3.14 .venv
"$UV" pip install -q --python .venv/bin/python -r requirements.txt
mkdir -p data && chmod 700 data
# Piper: a natural voice for announcements (32-bit or 64-bit ARM build to match the OS)
ARCH="$(dpkg --print-architecture)"; [ "$ARCH" = arm64 ] && PA=aarch64 || PA=armv7l
[ -x "$HOME/piper/piper" ] || (curl -sL "https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_linux_$PA.tar.gz" | tar xz -C "$HOME")
mkdir -p "$HOME/piper-voices"
for f in en_US-lessac-medium.onnx en_US-lessac-medium.onnx.json; do
  [ -s "$HOME/piper-voices/$f" ] || curl -sL -o "$HOME/piper-voices/$f" "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/lessac/medium/$f"
done
[ -f data/env ] || printf 'PIPER_BIN=%s\nPIPER_MODEL=%s\n' "$HOME/piper/piper" "$HOME/piper-voices/en_US-lessac-medium.onnx" > data/env
sed -e "s|@USER@|$(id -un)|g" -e "s|@APP@|$APP|g" deploy/rewardhub.service | sudo tee /etc/systemd/system/rewardhub.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable rewardhub
echo "Set up. Copy data/ from the Mac, then: sudo systemctl start rewardhub"
