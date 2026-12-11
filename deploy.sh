#!/bin/sh
# Deploy the latest code to the Pi: ./deploy.sh
# Where the Pi is comes from deploy.local (not in git), e.g.:  PI=you@192.168.1.50
# or from the environment:  PI=you@raspberrypi.local ./deploy.sh
set -e
cd "$(dirname "$0")"
[ -z "$PI" ] && [ -f deploy.local ] && . ./deploy.local
if [ -z "$PI" ]; then echo "Say where the Pi is: echo 'PI=user@address' > deploy.local"; exit 1; fi
if [ -n "$(git status --porcelain)" ]; then echo "Commit your changes first."; exit 1; fi
git pull -q --ff-only   # bring in pull requests merged on GitHub
git push -q
ssh "$PI" 'set -e; cd ~/reward-hub; git pull -q --ff-only
  ~/.local/bin/uv pip install -q --python .venv/bin/python -r requirements.txt
  sed -e "s|@USER@|$(id -un)|g" -e "s|@APP@|$(pwd)|g" deploy/rewardhub.service > /tmp/rewardhub.service
  if ! cmp -s /tmp/rewardhub.service /etc/systemd/system/rewardhub.service; then
    sudo cp /tmp/rewardhub.service /etc/systemd/system/rewardhub.service; sudo systemctl daemon-reload; echo "service file updated"
  fi
  sudo systemctl restart rewardhub; sleep 4; systemctl is-active rewardhub; git log -1 --format="Running %h %s"'
