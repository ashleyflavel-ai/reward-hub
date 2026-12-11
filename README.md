# Reward Hub

A local website that redeems Skylight rewards and makes them do things around the house:

- **Screen time on Google Wifi**: redeeming a reward (say "TV") turns on the internet for
  chosen Google Wifi devices for a set time, then pauses them again when time is up.
  Every night at midnight it pauses them all, unless a reward is still running.
- **Sonos**: plays a Sonos favorite (a Spotify playlist, an audiobook, a station) on a
  speaker the child picks. They can switch what's playing, or save the rest for later.
- **Jobs**: children tick off today's Skylight chores and earn their stars.
- **Announcements**: the Sonos speakers say when a reward starts, has 5 minutes left, is
  paused or ends.

Children, stars, rewards and chores all come from Skylight, which stays the source of
truth. Redemptions work from this site and from the Skylight calendar itself: the hub
checks Skylight every minute and runs the matching action.

## Run

```sh
./run.sh --demo        # fake Skylight / Wifi / Sonos, safe to click around
./run.sh               # real accounts, set up on the Grown-ups page
```

- Kids page: http://localhost/
- Grown-ups page: http://localhost/admin (you choose a PIN the first time)

It uses port 80, so no port number is needed in the address. If the computer won't
allow port 80, it says so and uses 8080 instead (http://localhost:8080/).

## Setup (Grown-ups page)

1. **Skylight**: sign in with your Skylight email and password. Rewards need Calendar Plus.
2. **Google Wifi**: follow the steps on the page (one-time `oauth_token` cookie from
   accounts.google.com/EmbeddedSetup). Best done with a separate Google account added
   as a Wifi manager in the Google Home app.
3. **Sonos**: add the playlists or books you want to offer to Sonos Favorites in the
   Sonos app. The hub must be on the same network as the speakers.
4. **Rules**: map each reward name (exactly as in Skylight) to an action and save.
5. **Announcements**: choose which speakers talk for each child.

## Run it on a Raspberry Pi

On the Pi, clone this repo to `~/reward-hub` and run `sh deploy/setup-pi.sh`. It installs
Python, the Piper voice and a service that starts the hub at boot on port 80. Copy your
`data/` folder across (or set things up on the Grown-ups page), then
`sudo systemctl start rewardhub`.

To ship changes from your computer, say where the Pi is once (this file is not in git):

```sh
echo 'PI=you@your-pi-address' > deploy.local
./deploy.sh
```

Optional settings go in `data/env` on the Pi, for example
`REWARDHUB_URL=http://rewards.example.com` to show a friendly name in the QR code.

## How it behaves

- Order of operations: run the action first, then redeem in Skylight. If the action
  fails, the stars are not spent. If the Skylight redeem fails, the action is undone.
- Redeeming TV while TV time is running adds time instead of starting a second timer.
- Timers are saved to `data/state.json`, so a restart still re-pauses devices on time.
- Redemptions made on the frame are retried up to 5 times if the action fails, then
  logged as `action_failed`.
- Every redemption, start, extension and end is in `data/events.jsonl` and on the
  Grown-ups page.
- Secrets (Skylight password, Google token) are in the macOS Keychain on a Mac, or in
  `data/secrets.json` (readable only by the hub's user) on Linux. `data/` is never
  committed.

## Caveats

Neither Skylight nor Google Wifi has a public API. This uses the same private endpoints
as their apps (via pyskylight and the Google Home "foyer" API). Either vendor can change
them without notice, and Google may flag an account used this way.

## Phones and tablets

The hub listens on your home network. Tap "📱 Open on a phone" on the kids page (or see
the "Open on a phone" card on the Grown-ups page) and scan the QR code with a phone on
the same Wifi. Start it with `./run.sh --host 127.0.0.1` to keep it on this computer only.
If macOS asks whether Python may accept incoming connections, choose Allow.
