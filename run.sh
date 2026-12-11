#!/bin/sh
# Reward Hub. ./run.sh --demo to try it with fake services.
# Phones on your Wifi can open it (QR code on the page). --host 127.0.0.1 keeps it on this computer only.
cd "$(dirname "$0")" && exec .venv/bin/python app.py "$@"
