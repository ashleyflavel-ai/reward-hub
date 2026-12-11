"""Reward Hub: redeem Skylight rewards and have them do things.

  "TV"               -> unpause chosen Google Wifi devices for N minutes
  "Audiobook" -> play a Sonos favorite (playlist, book, station) on a chosen speaker

Run:  ./run.sh            (real accounts, configured on the admin page)
      ./run.sh --demo     (fake Skylight / Wifi / Sonos, nothing real touched)
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import segno
from aiohttp import web

import clients

ROOT = Path(__file__).parent
STATIC = ROOT / "static"
KEYCHAIN_SERVICE = "skylight-rewards"
POLL_SECONDS = 60
TICK_SECONDS = 10
WARN_SECONDS = 300  # spoken warning this long before time runs out
RELOGIN_SECONDS = 300  # after a failed Skylight sign-in, try again this often
NIGHT_RETRY_SECONDS = 300  # if the midnight lock fails, try again this often

log = logging.getLogger("rewardhub")


# ------------------------------------------------------------------- storage


class Store:
    """Config + runtime state in JSON files; an append-only event log."""

    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = data_dir / "config.json"
        self.state_path = data_dir / "state.json"
        self.log_path = data_dir / "events.jsonl"
        self.text_log_path = data_dir / "redemption-log.txt"
        self.config: dict[str, Any] = self._load(self.config_path, {"skylight": {}, "wifi": {}, "rules": [], "admin_pin": None})
        self.state: dict[str, Any] = self._load(self.state_path, {"sessions": {}, "own_redeems": {}, "last_poll": None})

    @staticmethod
    def _load(path: Path, default: dict[str, Any]) -> dict[str, Any]:
        if path.exists():
            return {**default, **json.loads(path.read_text())}
        return default

    def save(self) -> None:
        for path, obj in ((self.config_path, self.config), (self.state_path, self.state)):
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(obj, indent=2))
            tmp.replace(path)

    def event(self, kind: str, **fields: Any) -> None:
        rec = {"at": datetime.now().isoformat(timespec="seconds"), "kind": kind, **fields}
        with self.log_path.open("a") as f:
            f.write(json.dumps(rec) + "\n")
        line = written_line(kind, fields)
        if line:
            with self.text_log_path.open("a") as f:
                f.write(f"{datetime.now():%a %d %b %Y %H:%M:%S}  {line}\n")
        log.info("%s %s", kind, fields)

    def written(self, who: str | None = None, n: int = 500) -> list[str]:
        if not self.text_log_path.exists():
            return []
        lines = self.text_log_path.read_text().splitlines()
        if who:
            lines = [x for x in lines if who.casefold() in x.casefold()]
        return list(reversed(lines[-n:]))

    def events(self, n: int = 100) -> list[dict[str, Any]]:
        if not self.log_path.exists():
            return []
        lines = self.log_path.read_text().splitlines()[-n:]
        return [json.loads(x) for x in reversed(lines)]


class Secrets:
    """macOS Keychain (via `security`); elsewhere (the Pi) a private file, data/secrets.json
    (owner read/write only). Memory only in demo mode."""

    def __init__(self, demo: bool, path: Path | None = None) -> None:
        self.demo = demo
        self._mem: dict[str, str] = {}
        self.path = path
        self.keychain = not demo and shutil.which("security") is not None and path is None

    def _load(self) -> dict[str, str]:
        try:
            return json.loads(self.path.read_text()) if self.path and self.path.exists() else {}
        except (OSError, ValueError):
            return {}

    def get(self, name: str) -> str | None:
        if self.demo:
            return self._mem.get(name)
        if self.keychain:
            r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", name, "-w"], capture_output=True, text=True)
            return r.stdout.strip() if r.returncode == 0 else None
        return self._load().get(name)

    def set(self, name: str, value: str) -> None:
        if self.demo:
            self._mem[name] = value
            return
        if self.keychain:
            subprocess.run(["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", name, "-w", value], check=True, capture_output=True)
            return
        data = self._load()
        data[name] = value
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)


def _mins(m: Any) -> str:
    m = float(m or 0)
    return f"{m:.0f} min" if m >= 1 else f"{m * 60:.0f} sec"


def written_line(kind: str, f: dict[str, Any]) -> str | None:
    """The plain-English line for the written log. None = not a log-worthy event."""
    who, reward = f.get("who", "?"), f.get("reward") or f.get("rule", "?")
    src = {"website": "on the Reward Hub", "skylight frame": "on the Skylight calendar"}.get(f.get("source", ""), f.get("source", ""))
    if kind == "redeemed":
        bal = f" ({f['balance_before']} → {f['balance_before'] - f['points']} stars)" if f.get("balance_before") is not None else ""
        what = f" → {f['detail']}" if f.get("detail") else ""
        return f"REDEEMED   {who} redeemed \"{reward}\" for {f.get('points', '?')} stars{bal} {src}{what}"
    if kind == "redeem_failed":
        return f"NOT REDEEMED  {who} tried \"{reward}\": {f.get('error')}. No stars spent."
    if kind == "paused":
        by = f" (paused by {f['by']})" if f.get("by") else ""
        return f"PAUSED     \"{reward}\" for {who}: {_mins(f.get('saved_minutes'))} saved for later, {_mins(f.get('total_saved_minutes'))} saved in total{by}"
    if kind == "resumed":
        return f"RESUMED    {who} used {_mins(f.get('minutes'))} of saved \"{reward}\" time"
    if kind == "ended":
        return f"ENDED      \"{reward}\" for {who}: {f.get('reason')}"
    if kind == "night_lock":
        kept = f" Left on for a running reward: {', '.join(f['kept'])}." if f.get("kept") else ""
        did = f"paused {', '.join(f['paused'])}" if f.get("paused") else "everything was already paused"
        return f"MIDNIGHT   Night lock: {did}.{kept}"
    if kind == "night_lock_failed":
        return f"PROBLEM    Night lock could not pause devices: {f.get('error')} (will try again)"
    if kind == "action_failed":
        return f"PROBLEM    {who} redeemed \"{reward}\" {src} but it could not be switched on: {f.get('error')}"
    if kind == "chore_done":
        return f"JOB DONE   {who} ticked off \"{f.get('chore')}\" {src} (+{_stars(f.get('points'))})"
    if kind == "chore_undone":
        return f"JOB UNDONE {who} un-ticked \"{f.get('chore')}\" {src} (-{_stars(f.get('points'))})"
    if kind == "changed":
        return f"CHANGED    {who} switched \"{reward}\" to {f.get('favorite')} on {f.get('speaker')} (no stars spent)"
    if kind == "announced":
        return f"SPOKE      \"{f.get('text')}\" on {' & '.join(f.get('speakers') or [])}"
    if kind == "announce_failed":
        return f"PROBLEM    could not say \"{f.get('text')}\" on {' & '.join(f.get('speakers') or [])}: {f.get('error')}"
    if kind == "wrong_password":
        return f"WRONG PASSWORD  for {who} ({f.get('attempts')} in a row)"
    if kind == "locked_out":
        return f"LOCKED     {who} locked for 1 minute after too many wrong passwords"
    if kind == "child_password_set":
        return f"SETTINGS   password {'set' if f.get('set') else 'removed'} for {who} by a grown-up"
    return None


def _stars(n: Any) -> str:
    return f"{n} star" if n == 1 else f"{n} stars"


def _dur(mins: int) -> str:
    """75 -> '1 hour and 15 minutes', for the speech voice."""
    h, m = divmod(int(mins), 60)
    hp = f"{h} hour{'s' if h != 1 else ''}" if h else ""
    mp = f"{m} minute{'s' if m != 1 else ''}" if m else ""
    return " and ".join(x for x in (hp, mp) if x) or "0 minutes"


def _spoken(who: str | None) -> str:
    """'Alex & Sam' -> 'Alex and Sam' for the speech voice."""
    return (who or "Hey").replace(" & ", " and ")


def _shares(session: dict[str, Any]) -> list[list[Any]]:
    """Who contributed how many seconds to a running session, in order."""
    if "shares" not in session:  # sessions saved before shares existed
        session["shares"] = [[session.get("who") or "?", max(0.0, session["expires_at"] - session.get("started_at", time.time()))]]
    return session["shares"]


def _names(session: dict[str, Any]) -> str:
    return " & ".join(dict.fromkeys(w for w, _ in _shares(session)))


def hash_pin(pin: str) -> str:
    salt = secrets.token_hex(8)
    return salt + "$" + hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 200_000).hex()


def check_pin(pin: str, stored: str) -> bool:
    salt, h = stored.split("$")
    return secrets.compare_digest(hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 200_000).hex(), h)


def speak_to_file(text: str, path: Path) -> None:
    """Turn text into a WAV file the Sonos speakers can play."""
    model = os.environ.get("PIPER_MODEL")
    piper = os.environ.get("PIPER_BIN") or shutil.which("piper")
    if piper and model:  # natural voice, used on the Raspberry Pi
        cmd, inp = [piper, "--model", model, "--output_file", str(path)], text
    elif shutil.which("say"):  # macOS
        cmd, inp = ["say", "-o", str(path), "--data-format=LEI16@22050", text], None
    elif shutil.which("espeak-ng"):
        cmd, inp = ["espeak-ng", "-w", str(path), text], None
    else:
        raise RuntimeError("No text-to-speech program installed")
    subprocess.run(cmd, input=inp, text=True, check=True, capture_output=True, timeout=60)


# -------------------------------------------------------------------- engine


class Hub:
    def __init__(self, store: Store, secrets_: Secrets, demo: bool) -> None:
        self.store, self.secrets, self.demo = store, secrets_, demo
        self.skylight: Any = None
        self.wifi: Any = None
        self.sonos: Any = clients.DemoSonos() if demo else clients.SonosClient()
        self.lock = asyncio.Lock()
        self.errors: dict[str, str] = {}
        self._favs: list[str] = []  # Sonos Favorites, refreshed at most once a minute
        self._favs_at = 0.0
        self.admin_tokens: set[str] = set()
        self.child_tokens: dict[str, dict[str, Any]] = {}  # token -> {id, name, exp}
        self.child_fails: dict[str, list[float]] = {}  # profile id -> [count, locked_until]
        self.base_url: str | None = None  # how the speakers reach this hub, set at startup
        self.announce_dir = store.config_path.parent / "announce"
        self._tasks: set[asyncio.Task[Any]] = set()

    # ---- spoken announcements on Sonos speakers

    def announce(self, who: str | None, text: str, kind: str, speakers: list[str] | None = None) -> None:
        """Say `text` on the speakers set up for the child(ren) in `who`, without waiting."""
        a = self.store.config.get("announce") or {}
        if speakers is None:
            if not a.get("enabled") or not (a.get("events") or {}).get(kind, True):
                return
            names = [n for n in (who or "").split(" & ") if n]
            speakers = list(dict.fromkeys(sp for n in names for sp in (a.get("speakers") or {}).get(n, [])))
        if not speakers or not self.base_url:
            return
        t = asyncio.create_task(self._announce(speakers, text, a.get("volume") or 30))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _announce(self, speakers: list[str], text: str, volume: int) -> None:
        try:
            self.announce_dir.mkdir(exist_ok=True)
            for old in self.announce_dir.glob("*.wav"):
                if old.stat().st_mtime < time.time() - 600:
                    old.unlink(missing_ok=True)
            name = secrets.token_urlsafe(12) + ".wav"
            await asyncio.to_thread(speak_to_file, text, self.announce_dir / name)
            await self.sonos.announce(speakers, f"{self.base_url}/announce/{name}", volume)
            self.store.event("announced", text=text, speakers=speakers)
        except Exception as e:
            self.store.event("announce_failed", text=text, speakers=speakers, error=str(e))

    # ---- connections

    async def connect(self) -> None:
        cfg = self.store.config
        if self.demo:
            self.skylight, self.wifi = clients.DemoSkylight(), clients.DemoWifi()
            cfg["skylight"].setdefault("frame_id", "demo-frame")
            cfg["wifi"].setdefault("system_id", "demo-system")
            if not cfg["rules"]:
                cfg["rules"] = [
                    {"id": "tv", "reward_name": "TV", "action": "wifi", "minutes": 60, "device_ids": ["d1", "d2"], "device_names": ["Living room TV", "Bedroom Roku"]},
                    {"id": "gs", "reward_name": "Audiobook", "action": "sonos", "minutes": 0, "speaker": "Kids Room", "favorite": "Audiobook (Spotify)", "volume": 25},
                ]
                self.store.save()
            return
        sk, wf = cfg["skylight"], cfg["wifi"]
        if sk.get("email") and (pw := self.secrets.get("skylight-password")):
            # A failed login must not stop the hub (timers still need to end, and the
            # admin page shows the error); background() tries again every few minutes.
            self._last_login = time.time()
            try:
                await self._try("skylight", self._connect_skylight(sk["email"], pw))
            except Exception:
                pass
        if wf.get("email") and (mt := self.secrets.get("google-master-token")):
            self.wifi = clients.GoogleWifiClient(wf["email"], mt, wf["android_id"])

    async def _connect_skylight(self, email: str, password: str) -> None:
        client = clients.SkylightClient(email, password)
        frames = await client.frames()  # proves the login works
        if self.skylight:
            await self.skylight.close()
        self.skylight = client
        if not self.store.config["skylight"].get("frame_id") and frames:
            self.store.config["skylight"]["frame_id"] = frames[0]["id"]
            self.store.save()

    async def _try(self, what: str, coro: Any) -> Any:
        try:
            result = await coro
            self.errors.pop(what, None)
            return result
        except Exception as e:  # surfaced on the admin page
            self.errors[what] = f"{type(e).__name__}: {e}"
            log.warning("%s failed: %s", what, e)
            raise

    @property
    def frame_id(self) -> str | None:
        return self.store.config["skylight"].get("frame_id")

    @property
    def system_id(self) -> str | None:
        return self.store.config["wifi"].get("system_id")

    @staticmethod
    def describe(rule: dict[str, Any] | None, minutes: float | None = None) -> str:
        if not rule:
            return ""
        m = float(rule.get("minutes") or 0) if minutes is None else minutes
        if rule["action"] == "wifi":
            names = rule.get("device_names") or [f"{len(rule.get('device_ids', []))} device(s)"]
            return f"internet on for {_mins(m)}: {', '.join(names)}"
        what = rule.get("favorite") or rule.get("spotify_link") or "music"
        return f"playing \"{what}\" on {rule.get('speaker')}" + (f" for {_mins(m)}" if m else "")

    async def sonos_favorites(self) -> list[str]:
        """Playable Sonos Favorites. Cached for a minute; on a Sonos hiccup the
        last good list is used."""
        if time.time() - self._favs_at > 60:
            try:
                self._favs = await self.sonos.favorites()
                self._favs_at = time.time()
                self.errors.pop("sonos", None)
            except Exception as e:
                self.errors["sonos"] = str(e)
        return self._favs

    def allowed_favorites(self, rule: dict[str, Any]) -> list[str]:
        """What a "choose" rule offers: every Sonos Favorite, or the ticked ones."""
        return list(self._favs) if rule.get("favorites_all") else list(rule.get("favorites") or [])

    def effective(self, rule: dict[str, Any], choice: dict[str, Any] | None = None) -> dict[str, Any]:
        """The rule with the child's pick (speaker + playlist) filled in. Without
        a pick (e.g. redeemed on the Skylight frame) a "choose" rule uses its
        default speaker/playlist, or the first allowed one."""
        if rule["action"] != "sonos":
            return rule
        r = dict(rule)
        if choice:
            r["speaker"] = choice.get("speaker") or r.get("speaker")
            if choice.get("favorite"):
                r.update(favorite=choice["favorite"], spotify_link=None)
        elif rule.get("choose"):
            r["speaker"] = r.get("speaker") or (r.get("speakers") or [None])[0]
            if not r.get("favorite") and not r.get("spotify_link"):
                r["favorite"] = (self.allowed_favorites(rule) or [None])[0]
        return r

    def check_choice(self, rule: dict[str, Any] | None, speaker: Any, favorite: Any) -> dict[str, Any] | None:
        if not rule or rule["action"] != "sonos" or not rule.get("choose"):
            return None
        if speaker not in (rule.get("speakers") or []):
            raise RuntimeError("Pick a speaker first. If you don't see the speaker choices, reload the page.")
        if favorite not in self.allowed_favorites(rule):
            raise RuntimeError("Pick something to play")
        return {"speaker": speaker, "favorite": favorite}

    def rule_for(self, reward_name: str) -> dict[str, Any] | None:
        key = reward_name.strip().casefold()
        return next((r for r in self.store.config["rules"] if r["reward_name"].strip().casefold() == key), None)

    # ---- actions

    async def start_action(self, rule: dict[str, Any], who: str, source: str, minutes: float | None = None, resume: bool = False,
                           choice: dict[str, Any] | None = None) -> Any:
        """Run a rule's action. Returns an async undo callable (used if the
        Skylight redemption then fails). `minutes` overrides the rule (used when
        resuming saved time); `resume` continues Sonos where it was paused."""
        sessions = self.store.state["sessions"]
        minutes = float(rule.get("minutes") or 0) if minutes is None else minutes
        now = time.time()
        active = sessions.get(rule["id"])

        if active and active["expires_at"] > now and minutes and rule["action"] == "sonos" and rule.get("choose") and choice:
            cur = self.effective(rule, active.get("choice"))
            if (choice.get("speaker"), choice.get("favorite")) != (cur.get("speaker"), cur.get("favorite")):
                # Someone picked something else: save what's playing for whoever
                # was listening (like "Save for later"), then start the new pick.
                await self._pause(rule["id"], by=who)
                active = None

        if active and active["expires_at"] > now and minutes:
            active["expires_at"] += minutes * 60
            _shares(active).append([who, minutes * 60])
            active["who"] = _names(active)
            self.store.save()
            self.store.event("extended", rule=rule["reward_name"], who=who, source=source, minutes=minutes)

            async def undo_extend() -> None:
                active["expires_at"] -= minutes * 60
                _shares(active).pop()
                active["who"] = _names(active)
                self.store.save()
            return undo_extend

        if rule["action"] == "wifi":
            if not self.wifi or not self.system_id:
                raise RuntimeError("Google Wifi is not connected")
            done: list[str] = []
            try:
                for d in rule.get("device_ids", []):
                    await self.wifi.set_paused(self.system_id, d, False)
                    done.append(d)
            except Exception:
                for d in done:  # put back anything we already opened
                    try:
                        await self.wifi.set_paused(self.system_id, d, True)
                    except Exception:
                        pass
                raise
        elif rule["action"] == "sonos":
            eff = self.effective(rule, choice)
            if not eff.get("speaker"):
                raise RuntimeError("No Sonos speaker set for this reward")
            bookmark = (choice or {}).get("bookmark") if resume else None
            if resume and not bookmark:
                await self.sonos.resume(eff["speaker"])
            else:  # a bookmark restarts the right book/playlist at the right spot, even if something else played since
                await self.sonos.play(eff["speaker"], eff.get("favorite") or None, eff.get("spotify_link") or None, eff.get("volume"), start_at=bookmark)
        else:
            raise RuntimeError(f"unknown action {rule['action']}")

        if minutes:
            sessions[rule["id"]] = {"expires_at": now + minutes * 60, "who": who, "started_at": now, "shares": [[who, minutes * 60]]}
            pick = {k: choice[k] for k in ("speaker", "favorite") if choice and choice.get(k)}
            if pick:
                sessions[rule["id"]]["choice"] = pick
        self.store.save()
        self.store.event("started", rule=rule["reward_name"], action=rule["action"], who=who, source=source, minutes=minutes)

        async def undo_start() -> None:
            sessions.pop(rule["id"], None)
            self.store.save()
            await self.end_action(self.effective(rule, choice), reason="rolled back")
        return undo_start

    async def end_action(self, rule: dict[str, Any], reason: str, log_it: bool = True, who: str | None = None) -> None:
        if rule["action"] == "wifi":
            for d in rule.get("device_ids", []):
                await self.wifi.set_paused(self.system_id, d, True)
        elif rule["action"] == "sonos" and reason == "paused":
            await self.sonos.pause(rule["speaker"])
        elif rule["action"] == "sonos":
            await self.sonos.stop(rule["speaker"])
        if log_it:
            self.store.event("ended", rule=rule["reward_name"], reason=reason, who=who or "?")

    async def change_session(self, rule_id: str, who: str, speaker: Any, favorite: Any) -> dict[str, Any]:
        """Switch a running Sonos reward to another pick. Free: the time left stays the same."""
        async with self.lock:
            s = self.store.state["sessions"].get(rule_id)
            if not s or s["expires_at"] <= time.time():
                raise RuntimeError("That isn't playing any more")
            rule = self._rule(rule_id)
            if rule["action"] != "sonos" or not rule.get("choose"):
                raise RuntimeError("This reward can't be changed")
            if who not in {w for w, _ in _shares(s)}:
                raise RuntimeError(f"Only {_names(s)} can change this")
            await self.sonos_favorites()
            choice = self.check_choice(rule, speaker, favorite)
            old, new = self.effective(rule, s.get("choice")), self.effective(rule, choice)
            if (old["speaker"], old.get("favorite")) != (new["speaker"], new.get("favorite")):
                # Start the new pick first, so a failure leaves the old one playing.
                await self.sonos.play(new["speaker"], new.get("favorite") or None, None, new.get("volume"))
                if old["speaker"] != new["speaker"]:
                    try:
                        await self.sonos.stop(old["speaker"])
                    except Exception as e:
                        log.warning("could not stop %s: %s", old["speaker"], e)
                s["choice"] = choice
                self.store.save()
                self.store.event("changed", rule=rule["reward_name"], who=who, favorite=new.get("favorite"), speaker=new["speaker"])
            return {"reward": rule["reward_name"], "speaker": new["speaker"], "favorite": new.get("favorite")}

    # ---- save for later

    def _rule(self, rule_id: str) -> dict[str, Any]:
        rule = next((r for r in self.store.config["rules"] if r["id"] == rule_id), None)
        if rule is None:
            raise RuntimeError("That reward rule no longer exists")
        return rule

    async def pause_session(self, rule_id: str, by: str | None = None, child: str | None = None) -> dict[str, Any]:
        """Stop a running reward now and bank the time left for the same child."""
        async with self.lock:
            return await self._pause(rule_id, by, child)

    async def _pause(self, rule_id: str, by: str | None = None, child: str | None = None) -> dict[str, Any]:
        """pause_session without the lock (for callers that already hold it)."""
        st = self.store.state
        s = st["sessions"].get(rule_id)
        if not s:
            raise RuntimeError("That reward is not running")
        rule = self._rule(rule_id)
        if child and child not in {w for w, _ in _shares(s)}:
            raise RuntimeError(f"Only {_names(s)} can pause this")
        left = max(0.0, s["expires_at"] - time.time())
        eff = self.effective(rule, s.get("choice"))
        resume_info: dict[str, Any] | None = None
        if rule["action"] == "sonos":
            # Remember the track + position so "Use now" restarts the right thing.
            resume_info = {**(s.get("choice") or {}), "bookmark": await self.sonos.pause(eff["speaker"])}
        else:
            await self.end_action(eff, reason="paused", log_it=False)
        st["sessions"].pop(rule_id, None)
        # Time is used up in the order it was added; give each child back
        # whatever is left of their own share.
        shares = _shares(s)
        used = max(0.0, sum(sec for _, sec in shares) - left)
        bank = st.setdefault("banked", {})
        saved: dict[str, float] = {}
        for who, sec in shares:
            take = min(sec, used)
            used -= take
            if sec - take >= 1:
                saved[who] = saved.get(who, 0) + sec - take
        for who, sec in saved.items():
            key = f"{rule_id}|{who}"
            bank[key] = bank.get(key, 0) + sec
            if resume_info:
                st.setdefault("banked_choice", {})[key] = resume_info
            self.store.event("paused", rule=rule["reward_name"], who=who, saved_minutes=round(sec / 60, 2), total_saved_minutes=round(bank[key] / 60, 2), by=by)
        self.store.save()
        mins = round(left / 60)
        kept = f"{mins} minute{'s' if mins != 1 else ''}" if mins else "Less than a minute"
        self.announce(s.get("who"), f"{_spoken(s.get('who'))}, {rule['reward_name']} is paused. {kept} saved for later.", "paused")
        return {"who": " & ".join(saved) or s.get("who"), "reward": rule["reward_name"], "saved_seconds": left, "per_child": saved}

    async def resume_banked(self, rule_id: str, who: str) -> dict[str, Any]:
        """Use saved time: restart the reward for exactly the banked time."""
        async with self.lock:
            bank = self.store.state.setdefault("banked", {})
            key = f"{rule_id}|{who}"
            secs = bank.get(key, 0)
            if secs < 1:
                raise RuntimeError("No saved time for that reward")
            rule = self._rule(rule_id)
            choice = self.store.state.get("banked_choice", {}).get(key)
            await self.start_action(rule, who, "saved time", minutes=secs / 60, resume=True, choice=choice)
            bank.pop(key, None)  # only spent once the action really started
            self.store.state.get("banked_choice", {}).pop(key, None)
            self.store.save()
            self.store.event("resumed", rule=rule["reward_name"], who=who, minutes=round(secs / 60, 2))
            self.announce(who, self.resume_text(who, rule, secs), "resumed")
            return {"who": who, "reward": rule["reward_name"], "seconds": secs}

    # ---- redemption from the website

    async def redeem(self, reward_id: str, child: dict[str, Any], speaker: Any = None, favorite: Any = None) -> dict[str, Any]:
        async with self.lock:
            if not self.skylight or not self.frame_id:
                raise RuntimeError("Skylight is not connected")
            rewards = {r["id"]: r for r in await self.skylight.rewards(self.frame_id)}
            reward = rewards.get(reward_id)
            if reward is None:
                raise RuntimeError("That reward is no longer available")
            if str(reward["category_id"]) != str(child["id"]):
                self.store.event("redeem_failed", reward=reward["name"], who=child["name"], error="that reward belongs to another child")
                raise RuntimeError("That reward belongs to someone else")
            profiles = {str(p["id"]): p for p in await self.skylight.profiles(self.frame_id)}
            who = profiles.get(str(reward["category_id"]), {}).get("name", "?")
            balance = profiles.get(str(reward["category_id"]), {}).get("balance", 0)
            rule = self.rule_for(reward["name"])
            try:
                if balance < reward["points"]:
                    raise RuntimeError(f"{who} needs {reward['points']} stars and has {balance}")
                if rule and rule.get("choose"):
                    await self.sonos_favorites()
                choice = self.check_choice(rule, speaker, favorite)
                undo = await self.start_action(rule, who, "website", choice=choice) if rule else None
                try:
                    await self.skylight.redeem(self.frame_id, reward_id)
                except Exception:
                    if undo:
                        await undo()
                    raise
            except Exception as e:
                self.store.event("redeem_failed", reward=reward["name"], who=who, error=str(e))
                raise
            self.store.state["own_redeems"][reward_id] = time.time()
            self.store.save()
            self.store.event("redeemed", reward=reward["name"], who=who, source="website", points=reward["points"], balance_before=balance, detail=self.describe(self.effective(rule, choice) if rule else None))
            self.announce(who, self.redeem_text(who, reward["name"], rule), "redeemed")
            return {"reward": reward["name"], "who": who, "action": rule["action"] if rule else None}

    async def set_chore(self, chore_id: str, child: dict[str, Any], done: bool) -> dict[str, Any]:
        """Tick or un-tick one of today's chores in Skylight, which adds or takes back its stars."""
        async with self.lock:
            if not self.skylight or not self.frame_id:
                raise RuntimeError("Skylight is not connected")
            chores = {c["id"]: c for c in await self.skylight.chores(self.frame_id, date.today())}
            chore = chores.get(chore_id)
            if chore is None:
                raise RuntimeError("That job isn't on today's list any more")
            if str(chore["category_id"]) != str(child["id"]):
                raise RuntimeError("That job belongs to someone else")
            if chore["done"] != done:
                await self.skylight.set_chore(self.frame_id, chore, done)
                self.store.event("chore_done" if done else "chore_undone", who=child["name"], chore=chore["name"], points=chore["points"], source="website")
            return {"chore": chore["name"], "done": done, "points": chore["points"]}

    # ---- background: expiry + watching for redemptions made on the frame

    async def tick(self) -> None:
        async with self.lock:
            await self._tick()
            if not self.demo:
                await self._night_lock()

    async def _night_lock(self, force: bool = False) -> None:
        """Once a night, just after midnight, pause every Wifi device the rewards control,
        except devices a reward is switching on right now (those end on their own timer)."""
        if (self.store.config.get("night_lock") or {}).get("enabled", True) is False and not force:
            return
        st = self.store.state
        today = date.today().isoformat()
        if not st.get("night_lock_date"):  # first run: start counting from tonight
            st["night_lock_date"] = today
            self.store.save()
            if not force:
                return
        if (st["night_lock_date"] == today and not force) or time.time() < getattr(self, "_night_retry_at", 0):
            return
        rules = [r for r in self.store.config["rules"] if r.get("action") == "wifi"]
        live = {rid for rid, s in st["sessions"].items() if s["expires_at"] > time.time()}
        keep = {d for r in rules if r["id"] in live for d in r.get("device_ids", [])}
        names = {d: n for r in rules for d, n in zip(r.get("device_ids", []), r.get("device_names", []))}
        targets = [d for r in rules for d in r.get("device_ids", []) if d not in keep]
        try:
            if not self.wifi or not self.system_id:
                raise RuntimeError("Google Wifi isn't connected")
            state = {d["id"]: d for d in await self.wifi.devices(self.system_id)}
            paused = []
            for d in dict.fromkeys(targets):
                if d in state and not state[d].get("paused"):
                    await self.wifi.set_paused(self.system_id, d, True)
                    paused.append(names.get(d) or state[d].get("name") or d)
        except Exception as e:
            self._night_retry_at = time.time() + NIGHT_RETRY_SECONDS
            self.store.event("night_lock_failed", error=str(e))
            return
        st["night_lock_date"] = today
        self.store.save()
        self.store.event("night_lock", paused=paused,
                         kept=sorted({names.get(d) or (state.get(d) or {}).get("name") or d for d in keep}))

    async def _tick(self) -> None:
        now = time.time()
        rules = {r["id"]: r for r in self.store.config["rules"]}
        for rid, s in list(self.store.state["sessions"].items()):
            rule = rules.get(rid)
            name = rule["reward_name"] if rule else rid
            if s["expires_at"] > now:
                left = s["expires_at"] - now
                if left > WARN_SECONDS + 30 and s.get("warned"):  # extended: warn again later
                    s["warned"] = False
                    self.store.save()
                elif 60 < left <= WARN_SECONDS + 5 and not s.get("warned"):
                    s["warned"] = True
                    self.store.save()
                    self.announce(s.get("who"), f"{_spoken(s.get('who'))}, {round(left / 60)} minutes of {name} left.", "warning")
                continue
            try:
                reason = s.get("end_reason", "time up")
                if rule:
                    await self.end_action(self.effective(rule, s.get("choice")), reason=reason, who=s.get("who"))
                self.store.state["sessions"].pop(rid, None)
                self.store.save()
                off = " The internet is off now." if rule and rule["action"] == "wifi" else ""
                if reason == "time up":
                    self.announce(s.get("who"), f"{_spoken(s.get('who'))}, time's up for {name}.{off}", "ended")
                elif "grown-up" in reason:
                    self.announce(s.get("who"), f"{_spoken(s.get('who'))}, a grown-up turned off {name}.{off}", "ended")
            except Exception as e:  # retry next tick; never forget an open session
                self.errors["expiry"] = f"Could not end {rid}: {e}"

    def resume_text(self, who: str, rule: dict[str, Any], secs: float) -> str:
        """e.g. 'Alex is using 23 saved minutes of TV.' Called after the reward has restarted."""
        s = self.store.state["sessions"].get(rule["id"]) or {}
        what = rule["reward_name"]
        if rule["action"] == "sonos":
            eff = self.effective(rule, s.get("choice"))
            if eff.get("favorite") and eff["favorite"] != what:
                what = f"{what}, playing {eff['favorite']} on {eff.get('speaker')}"
        mins = max(1, round(secs / 60))
        saved = "1 saved minute" if mins == 1 else f"{_dur(mins).replace('minutes', 'saved minutes')}" if mins < 60 else f"{_dur(mins)} of saved time"
        text = f"{who} is using {saved} of {what}." if mins < 60 else f"{who} is using {saved} on {what}."
        total = round((s.get("expires_at", 0) - time.time()) / 60)
        if total > mins + 1:  # joined time that was already running
            text += f" That's {_dur(total)} in total."
        return text

    def redeem_text(self, who: str, reward: str, rule: dict[str, Any] | None) -> str:
        """e.g. 'Alex redeemed TV. It's on for 1 hour.' Called after the reward has started."""
        if not rule:
            return f"{who} redeemed {reward}. Enjoy!"
        s = self.store.state["sessions"].get(rule["id"]) or {}
        what = reward
        if rule["action"] == "sonos":
            eff = self.effective(rule, s.get("choice"))
            if eff.get("favorite") and eff["favorite"] != reward:
                what = f"{reward}, playing {eff['favorite']} on {eff.get('speaker')}"
        mins = rule.get("minutes")
        if not mins or not s:
            return f"{who} redeemed {what}. Enjoy!"
        total = round((s["expires_at"] - time.time()) / 60)
        if total > mins + 1:  # added to time that was already running
            return f"{who} redeemed {what}. That's {_dur(mins)} more, {_dur(total)} in total."
        return f"{who} redeemed {what}. It's on for {_dur(mins)}."

    async def poll_frame_redemptions(self) -> None:
        if not self.skylight or not self.frame_id:
            return
        st = self.store.state
        now = datetime.now(timezone.utc)
        since = datetime.fromisoformat(st["last_poll"]) - timedelta(minutes=10) if st["last_poll"] else now
        redeemed = await self._try("skylight", self.skylight.redeemed_since(self.frame_id, since))
        seen = st.setdefault("seen_frame_redeems", {})
        for r in redeemed:
            key = f"{r['id']}@{r['redeemed_at']}"
            if key in seen or r["id"] in st["own_redeems"]:
                continue
            rule = self.rule_for(r["name"])
            if not rule:
                seen[key] = time.time()
                continue
            profiles = {p["id"]: p["name"] for p in await self.skylight.profiles(self.frame_id)}
            who = profiles.get(str(r["category_id"]), "?")
            tries = st.setdefault("frame_retries", {})
            try:
                async with self.lock:
                    await self._try("action", self.start_action(rule, who, "skylight frame"))
                self.store.event("redeemed", reward=r["name"], who=who, source="skylight frame", points=r["points"],
                                 detail=self.describe(self.effective(rule, (self.store.state["sessions"].get(rule["id"]) or {}).get("choice"))))
                seen[key] = time.time()
                tries.pop(key, None)
                self.announce(who, self.redeem_text(who, r["name"], rule), "redeemed")
            except Exception as e:
                # Not marked seen, so the next poll retries. Give up after 5 tries
                # and leave a visible record so a grown-up can sort it out.
                tries[key] = tries.get(key, 0) + 1
                if tries[key] >= 5:
                    seen[key] = time.time()
                    tries.pop(key, None)
                    self.store.event("action_failed", reward=r["name"], who=who, source="skylight frame", error=str(e))
        cutoff = time.time() - 86400  # forget bookkeeping older than a day
        st["own_redeems"] = {k: v for k, v in st["own_redeems"].items() if v > cutoff}
        st["seen_frame_redeems"] = {k: v for k, v in seen.items() if v > cutoff}
        st["last_poll"] = now.isoformat()
        self.store.save()

    async def background(self) -> None:
        last_poll = 0.0
        while True:
            try:
                sk = self.store.config["skylight"]
                if (not self.demo and not self.skylight and sk.get("email")
                        and time.time() - getattr(self, "_last_login", 0) >= RELOGIN_SECONDS
                        and (pw := self.secrets.get("skylight-password"))):
                    self._last_login = time.time()
                    try:
                        await self._try("skylight", self._connect_skylight(sk["email"], pw))
                        log.info("skylight: signed in")
                    except Exception:
                        pass
                await self.tick()
                if time.time() - last_poll >= (10 if self.demo else POLL_SECONDS):
                    last_poll = time.time()
                    await self.poll_frame_redemptions()
            except Exception as e:
                log.warning("background: %s", e)
            await asyncio.sleep(TICK_SECONDS if not self.demo else 2)


# ----------------------------------------------------------------------- web


def lan_ip() -> str | None:
    """This computer's address on the home network (no packets are sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.0.1", 9))
            ip = s.getsockname()[0]
        return None if ip.startswith("127.") else ip
    except OSError:
        return None


def jerr(msg: str, status: int = 400) -> web.Response:
    return web.json_response({"error": msg}, status=status)


def routes(hub: Hub) -> web.RouteTableDef:
    r = web.RouteTableDef()
    cfg, st = hub.store.config, hub.store.state

    def admin(handler: Any) -> Any:
        async def wrapped(request: web.Request) -> web.StreamResponse:
            if request.cookies.get("rh_admin") not in hub.admin_tokens:
                return jerr("admin login required", 401)
            return await handler(request)
        return wrapped

    CHILD_IDLE = 180  # a child is signed out after 3 minutes of not using the page

    def is_admin(request: web.Request) -> bool:
        return request.cookies.get("rh_admin") in hub.admin_tokens

    def child_of(request: web.Request) -> dict[str, Any] | None:
        c = hub.child_tokens.get(request.headers.get("X-Child-Token", ""))
        if not c or c["exp"] < time.time():
            return None
        c["exp"] = time.time() + CHILD_IDLE
        return c

    async def profile_list() -> list[dict[str, Any]]:
        if not hub.skylight or not hub.frame_id:
            raise RuntimeError("Skylight is not connected")
        return await hub._try("skylight", hub.skylight.profiles(hub.frame_id))

    @r.post("/api/child/login")
    async def child_login(request: web.Request) -> web.Response:
        b = await request.json()
        pid, pin = str(b.get("profile_id", "")), str(b.get("pin", ""))
        try:
            prof = next((p for p in await profile_list() if str(p["id"]) == pid), None)
        except Exception as e:
            return jerr(str(e))
        if prof is None:
            return jerr("Unknown child")
        stored = cfg.setdefault("child_pins", {}).get(pid)
        if not stored:
            return jerr(f"{prof['name']} doesn't have a password yet. Ask a grown-up to set one.")
        fails = hub.child_fails.setdefault(pid, [0, 0.0])
        if fails[1] > time.time():
            return jerr(f"Too many wrong passwords. Try again in {int(fails[1] - time.time()) + 1} seconds.", 429)
        if not check_pin(pin, stored):
            fails[0] += 1
            hub.store.event("wrong_password", who=prof["name"], attempts=int(fails[0]))
            if fails[0] >= 5:
                fails[:] = [0, time.time() + 60]
                hub.store.event("locked_out", who=prof["name"])
                return jerr("Too many wrong passwords. Locked for 1 minute.", 429)
            await asyncio.sleep(0.5)
            return jerr("That's not the right password", 403)
        fails[:] = [0, 0.0]
        tok = secrets.token_urlsafe(24)
        hub.child_tokens = {k: v for k, v in hub.child_tokens.items() if v["exp"] > time.time()}
        hub.child_tokens[tok] = {"id": pid, "name": prof["name"], "exp": time.time() + CHILD_IDLE}
        return web.json_response({"token": tok, "name": prof["name"], "id": pid, "idle_seconds": CHILD_IDLE})

    @r.post("/api/child/logout")
    async def child_logout(request: web.Request) -> web.Response:
        hub.child_tokens.pop(request.headers.get("X-Child-Token", ""), None)
        return web.json_response({"ok": True})

    async def sessions_view() -> list[dict[str, Any]]:
        rules = {x["id"]: x for x in cfg["rules"]}
        out = []
        for k, v in st["sessions"].items():
            rule = rules.get(k, {})
            item = {"rule_id": k, "reward_name": rule.get("reward_name", k), "action": rule.get("action"), "who": v.get("who"), "expires_at": v["expires_at"]}
            if rule.get("action") == "sonos":
                if rule.get("choose") and rule.get("favorites_all"):
                    await hub.sonos_favorites()
                eff = hub.effective(rule, v.get("choice"))
                item.update(speaker=eff.get("speaker"), favorite=eff.get("favorite"))
                if rule.get("choose"):
                    item.update(choose=True, speakers=rule.get("speakers") or [], playlists=hub.allowed_favorites(rule))
            out.append(item)
        return out

    def banked_view() -> list[dict[str, Any]]:
        rules = {x["id"]: x for x in cfg["rules"]}
        out = []
        for key, secs in st.get("banked", {}).items():
            rid, who = key.split("|", 1)
            if rid in rules and secs >= 1:
                pick = st.get("banked_choice", {}).get(key) or {}
                out.append({"rule_id": rid, "who": who, "seconds": secs, "reward_name": rules[rid]["reward_name"], "action": rules[rid]["action"],
                            "pick": pick.get("favorite"), "speaker": pick.get("speaker")})
        return out

    @r.post("/api/session/pause")
    async def pause(request: web.Request) -> web.Response:
        child = child_of(request)
        if not child and not is_admin(request):
            return jerr("Sign in first", 401)
        try:
            rid = str((await request.json())["rule_id"])
            if child:
                return web.json_response(await hub.pause_session(rid, by=child["name"], child=child["name"]))
            return web.json_response(await hub.pause_session(rid, by="a grown-up"))
        except Exception as e:
            return jerr(str(e))

    @r.post("/api/session/change")
    async def change(request: web.Request) -> web.Response:
        child = child_of(request)
        if not child:
            return jerr("Pick your name and enter your password first", 401)
        b = await request.json()
        try:
            return web.json_response(await hub.change_session(str(b["rule_id"]), child["name"], b.get("speaker"), b.get("favorite")))
        except Exception as e:
            return jerr(str(e))

    @r.post("/api/saved/resume")
    async def resume(request: web.Request) -> web.Response:
        b = await request.json()
        child = child_of(request)
        if not child and not is_admin(request):
            return jerr("Sign in first", 401)
        who = str(b["who"])
        if child and child["name"] != who:
            return jerr("You can only use your own saved time", 403)
        try:
            return web.json_response(await hub.resume_banked(str(b["rule_id"]), who))
        except Exception as e:
            return jerr(str(e))

    @r.get("/")
    async def index(_: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC / "index.html")

    @r.get("/admin")
    async def admin_page(_: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC / "admin.html")

    @r.get("/api/kids")
    async def kids(_: web.Request) -> web.Response:
        out: dict[str, Any] = {"demo": hub.demo, "sessions": await sessions_view(), "saved": banked_view(), "now": time.time(), "profiles": []}
        if not hub.skylight or not hub.frame_id:
            out["error"] = "Skylight is not connected yet. A grown-up needs to set it up on the admin page."
            return web.json_response(out)
        try:
            profiles = await hub._try("skylight", hub.skylight.profiles(hub.frame_id))
            rewards = await hub._try("skylight", hub.skylight.rewards(hub.frame_id))
        except Exception as e:
            out["error"] = f"Could not reach Skylight: {e}"
            return web.json_response(out)
        try:
            chores = await hub.skylight.chores(hub.frame_id, date.today())
        except Exception as e:  # jobs are a bonus; rewards still work without them
            log.warning("could not read chores: %s", e)
            chores = None
        for p in profiles:
            mine = []
            for rw in rewards:
                if str(rw["category_id"]) != str(p["id"]):
                    continue
                rule = hub.rule_for(rw["name"])
                item = {**rw, "action": rule["action"] if rule else None, "minutes": rule.get("minutes") if rule else None}
                if rule and rule["action"] == "sonos" and rule.get("choose"):
                    if rule.get("favorites_all"):
                        await hub.sonos_favorites()
                    d = hub.effective(rule)
                    item.update(choose=True, speakers=rule.get("speakers") or [], playlists=hub.allowed_favorites(rule),
                                default_speaker=d.get("speaker"), default_playlist=d.get("favorite"))
                mine.append(item)
            p["rewards"] = sorted(mine, key=lambda x: x["points"])
            if chores is not None:
                p["chores"] = sorted(
                    [{k: c[k] for k in ("id", "name", "emoji", "points", "done", "time")} for c in chores if str(c["category_id"]) == str(p["id"])],
                    key=lambda c: c["time"] or "99")
            p["has_password"] = str(p["id"]) in cfg.get("child_pins", {})
            out["profiles"].append(p)
        return web.json_response(out)

    @r.post("/api/redeem")
    async def redeem(request: web.Request) -> web.Response:
        body = await request.json()
        child = child_of(request)
        if not child:
            return jerr("Pick your name and enter your password first", 401)
        try:
            return web.json_response(await hub.redeem(str(body["reward_id"]), child, body.get("speaker"), body.get("favorite")))
        except Exception as e:
            return jerr(str(e))

    @r.post("/api/chore")
    async def chore(request: web.Request) -> web.Response:
        body = await request.json()
        child = child_of(request)
        if not child:
            return jerr("Pick your name and enter your password first", 401)
        try:
            return web.json_response(await hub.set_chore(str(body["chore_id"]), child, bool(body.get("done", True))))
        except Exception as e:
            return jerr(str(e))

    # ---- open on a phone (QR code)

    def phone_url(request: web.Request, path: str) -> dict[str, Any]:
        port = request.app["port"]
        listening_lan = request.app["host"] not in ("127.0.0.1", "localhost")
        ip = lan_ip()
        path = path if path in ("/", "/admin") else "/"
        if (named := os.environ.get("REWARDHUB_URL")) and listening_lan:  # e.g. http://rewards.example.com
            return {"url": named.rstrip("/") + path, "reachable": True}
        where = f"{ip}" if port == 80 else f"{ip}:{port}"
        return {"url": f"http://{where}{path}" if ip else None, "reachable": bool(ip) and listening_lan}

    @r.get("/api/phone")
    async def phone(request: web.Request) -> web.Response:
        return web.json_response(phone_url(request, request.query.get("path", "/")))

    @r.get("/api/phone/qr.svg")
    async def phone_qr(request: web.Request) -> web.Response:
        info = phone_url(request, request.query.get("path", "/"))
        if not info["url"]:
            return jerr("This computer isn't on a network", 404)
        buf = io.BytesIO()
        segno.make(info["url"], error="m").save(buf, kind="svg", scale=8, border=2, dark="#1f2430", light="#ffffff")
        svg = buf.getvalue().decode()
        return web.Response(text=svg, content_type="image/svg+xml", headers={"Cache-Control": "no-store"})

    # ---- admin auth

    @r.get("/api/admin/whoami")
    async def whoami(request: web.Request) -> web.Response:
        return web.json_response({"pin_set": bool(cfg.get("admin_pin")), "logged_in": request.cookies.get("rh_admin") in hub.admin_tokens, "demo": hub.demo})

    @r.post("/api/admin/login")
    async def login(request: web.Request) -> web.Response:
        pin = str((await request.json()).get("pin", ""))
        if len(pin) < 4:
            return jerr("PIN must be at least 4 digits")
        if not cfg.get("admin_pin"):
            cfg["admin_pin"] = hash_pin(pin)
            hub.store.save()
        elif not check_pin(pin, cfg["admin_pin"]):
            await asyncio.sleep(1)
            return jerr("Wrong PIN", 403)
        tok = secrets.token_urlsafe(24)
        hub.admin_tokens.add(tok)
        resp = web.json_response({"ok": True})
        resp.set_cookie("rh_admin", tok, httponly=True, samesite="Strict", max_age=12 * 3600)
        return resp

    # ---- admin: status + connections

    async def skylight_report() -> dict[str, Any]:
        """Live check: list frames, then read profiles/stars/rewards on the chosen one."""
        out: dict[str, Any] = {"ok": False, "email": cfg["skylight"].get("email"), "frames": [], "selected_frame": hub.frame_id}
        if not hub.skylight:
            out["error"] = "Not signed in to Skylight yet."
            return out
        try:
            out["frames"] = await hub._try("skylight", hub.skylight.frames())
        except Exception as e:
            out["error"] = f"Sign-in failed or expired: {e}"
            return out
        if not out["frames"]:
            out["error"] = "Signed in, but this account has no Skylight frames."
            return out
        if hub.frame_id not in {f["id"] for f in out["frames"]}:
            cfg["skylight"]["frame_id"] = out["frames"][0]["id"]
            hub.store.save()
            out["selected_frame"] = hub.frame_id
        try:
            out["profiles"] = await hub._try("skylight", hub.skylight.profiles(hub.frame_id))
            rewards = await hub._try("skylight", hub.skylight.rewards(hub.frame_id))
            out["rewards"] = sorted({r["name"] for r in rewards})
            out["reward_count"] = len(rewards)
        except Exception as e:
            out["error"] = f"Signed in, but could not read profiles or rewards on this frame: {e}"
            return out
        out["ok"] = True
        out["checked_at"] = datetime.now().strftime("%H:%M:%S")
        return out

    @r.get("/api/admin/skylight/test")
    @admin
    async def skylight_test(_: web.Request) -> web.Response:
        return web.json_response(await skylight_report())

    @r.get("/api/admin/status")
    @admin
    async def status(_: web.Request) -> web.Response:
        return web.json_response({
            "demo": hub.demo,
            "skylight": {"connected": hub.skylight is not None, "email": cfg["skylight"].get("email"), "frame_id": hub.frame_id},
            "wifi": {"connected": hub.wifi is not None, "email": cfg["wifi"].get("email"), "system_id": hub.system_id},
            "rules": cfg["rules"],
            "sessions": await sessions_view(),
            "saved": banked_view(),
            "errors": hub.errors,
            "now": time.time(),
        })

    @r.post("/api/admin/skylight")
    @admin
    async def skylight_login(request: web.Request) -> web.Response:
        b = await request.json()
        if not hub.demo:
            try:
                await hub._try("skylight", hub._connect_skylight(b["email"].strip(), b["password"]))
            except Exception as e:
                return jerr(f"Skylight sign-in failed: {e}")
            cfg["skylight"]["email"] = b["email"].strip()
            hub.secrets.set("skylight-password", b["password"])
            hub.store.save()
        rep = await skylight_report()
        if hub.demo:
            rep["note"] = "Demo mode: your login was not sent to Skylight. These are fake frames. Restart with ./run.sh (no --demo) to use your account."
        return web.json_response(rep)

    @r.get("/api/admin/skylight/frames")
    @admin
    async def frames(_: web.Request) -> web.Response:
        if not hub.skylight:
            return jerr("Skylight is not connected")
        return web.json_response(await hub.skylight.frames())

    @r.post("/api/admin/skylight/frame")
    @admin
    async def set_frame(request: web.Request) -> web.Response:
        cfg["skylight"]["frame_id"] = (await request.json())["frame_id"]
        hub.store.save()
        return web.json_response(await skylight_report())

    @r.post("/api/admin/wifi")
    @admin
    async def wifi_connect(request: web.Request) -> web.Response:
        b = await request.json()
        if hub.demo:
            return web.json_response({"ok": True})
        android_id = cfg["wifi"].get("android_id") or clients.new_android_id()
        try:
            master = await clients.exchange_oauth_token(b["email"].strip(), b["oauth_token"].strip(), android_id)
            client = clients.GoogleWifiClient(b["email"].strip(), master, android_id)
            systems = await client.systems()
        except Exception as e:
            hub.errors["wifi"] = str(e)
            return jerr(f"Google Wifi connection failed: {e}")
        hub.errors.pop("wifi", None)
        hub.secrets.set("google-master-token", master)
        cfg["wifi"].update(email=b["email"].strip(), android_id=android_id)
        if systems and not cfg["wifi"].get("system_id"):
            cfg["wifi"]["system_id"] = systems[0]["id"]
        hub.wifi = client
        hub.store.save()
        return web.json_response({"ok": True, "systems": systems})

    @r.get("/api/admin/wifi/devices")
    @admin
    async def wifi_devices(_: web.Request) -> web.Response:
        if not hub.wifi or not hub.system_id:
            return jerr("Google Wifi is not connected")
        try:
            return web.json_response(await hub._try("wifi", hub.wifi.devices(hub.system_id)))
        except Exception as e:
            return jerr(str(e))

    @r.post("/api/admin/wifi/pause")
    @admin
    async def wifi_pause(request: web.Request) -> web.Response:
        b = await request.json()
        try:
            await hub.wifi.set_paused(hub.system_id, b["device_id"], bool(b["paused"]))
        except Exception as e:
            return jerr(str(e))
        hub.store.event("manual_pause" if b["paused"] else "manual_unpause", device=b["device_id"])
        return web.json_response({"ok": True})

    @r.get("/api/admin/sonos")
    @admin
    async def sonos_info(_: web.Request) -> web.Response:
        try:
            hub._favs_at = 0  # "Search again" also refreshes what the kids page offers
            return web.json_response({"speakers": await hub.sonos.speakers(), "favorites": await hub.sonos_favorites()})
        except Exception as e:
            return jerr(f"Sonos: {e}")

    @r.post("/api/admin/sonos/test")
    @admin
    async def sonos_test(request: web.Request) -> web.Response:
        b = await request.json()
        try:
            await hub.sonos.play(b["speaker"], b.get("favorite") or None, b.get("spotify_link") or None, b.get("volume"))
        except Exception as e:
            return jerr(f"Sonos: {e}")
        return web.json_response({"ok": True})

    # ---- admin: rules, sessions, log

    @r.post("/api/admin/rules")
    @admin
    async def save_rules(request: web.Request) -> web.Response:
        rules = (await request.json())["rules"]
        for x in rules:
            x.setdefault("id", uuid.uuid4().hex[:8])
            if not x.get("reward_name") or x.get("action") not in ("wifi", "sonos"):
                return jerr("Each rule needs a reward name and an action")
            if x["action"] == "sonos" and x.get("choose"):
                if not x.get("speakers") or not (x.get("favorites") or x.get("favorites_all")):
                    return jerr(f"'{x['reward_name']}': tick at least one speaker and one playlist the children can choose from")
            elif x["action"] == "sonos" and not x.get("speaker"):
                return jerr(f"Pick a Sonos speaker for '{x['reward_name']}'")
        cfg["rules"] = rules
        hub.store.save()
        hub.store.event("rules_saved", count=len(rules))
        return web.json_response({"ok": True, "rules": rules})

    @r.get("/announce/{name}")
    async def announce_file(request: web.Request) -> web.StreamResponse:
        # Fetched by the Sonos speakers. Names are random and files are deleted after 10 minutes.
        name = request.match_info["name"]
        path = hub.announce_dir / name
        if "/" in name or not name.endswith(".wav") or not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Content-Type": "audio/wav"})

    @r.get("/api/admin/announce")
    @admin
    async def get_announce(_: web.Request) -> web.Response:
        a = cfg.get("announce") or {}
        return web.json_response({"enabled": bool(a.get("enabled")), "volume": a.get("volume") or 30, "speakers": a.get("speakers") or {},
                                  "events": {"redeemed": True, "resumed": True, "paused": True, "warning": True, "ended": True, **(a.get("events") or {})},
                                  "reachable": bool(hub.base_url)})

    @r.post("/api/admin/announce")
    @admin
    async def set_announce(request: web.Request) -> web.Response:
        b = await request.json()
        try:
            vol = max(5, min(100, int(b.get("volume") or 30)))
        except (TypeError, ValueError):
            return jerr("Volume must be a number")
        cfg["announce"] = {"enabled": bool(b.get("enabled")), "volume": vol,
                           "speakers": {str(k): [str(x) for x in v] for k, v in (b.get("speakers") or {}).items() if v},
                           "events": {k: bool((b.get("events") or {}).get(k, True)) for k in ("redeemed", "resumed", "paused", "warning", "ended")}}
        hub.store.save()
        hub.store.event("announce_saved")
        return web.json_response({"ok": True})

    @r.post("/api/admin/announce/test")
    @admin
    async def test_announce(request: web.Request) -> web.Response:
        b = await request.json()
        who, speakers = str(b.get("who") or ""), [str(x) for x in b.get("speakers") or []]
        if not speakers:
            return jerr("Tick at least one speaker first")
        if not hub.base_url:
            return jerr("The speakers can't reach the hub. Start it without --host 127.0.0.1.")
        hub.announce(who, f"Hi {who}! This is a test from the Reward Hub." if who else "This is a test from the Reward Hub.", "test", speakers=speakers)
        return web.json_response({"ok": True})

    @r.post("/api/admin/session/end")
    @admin
    async def end_session(request: web.Request) -> web.Response:
        rid = (await request.json())["rule_id"]
        if rid in st["sessions"]:
            st["sessions"][rid].update(expires_at=0, end_reason="ended early by a grown-up")  # tick ends it, with retries
            hub.store.save()
        await hub.tick()
        return web.json_response({"ok": True})

    @r.get("/api/admin/children")
    @admin
    async def children(_: web.Request) -> web.Response:
        try:
            profs = await profile_list()
        except Exception as e:
            return jerr(str(e))
        pins = cfg.get("child_pins", {})
        return web.json_response([{"id": str(p["id"]), "name": p["name"], "color": p["color"], "has_password": str(p["id"]) in pins} for p in profs])

    @r.post("/api/admin/child-password")
    @admin
    async def child_password(request: web.Request) -> web.Response:
        b = await request.json()
        pid, pin = str(b["profile_id"]), str(b.get("password") or "")
        name = next((p["name"] for p in await profile_list() if str(p["id"]) == pid), None)
        if name is None:
            return jerr("Unknown child")
        pins = cfg.setdefault("child_pins", {})
        if pin:
            if len(pin) < 4:
                return jerr("Passwords need at least 4 characters")
            pins[pid] = hash_pin(pin)
        else:
            pins.pop(pid, None)
        hub.child_tokens = {k: v for k, v in hub.child_tokens.items() if v["id"] != pid}  # sign them out
        hub.store.save()
        hub.store.event("child_password_set", who=name, set=bool(pin))
        return web.json_response({"ok": True})

    @r.get("/api/admin/written-log")
    @admin
    async def written_log(request: web.Request) -> web.Response:
        return web.json_response(hub.store.written(request.query.get("who") or None))

    @r.get("/api/admin/written-log.txt")
    @admin
    async def written_log_txt(_: web.Request) -> web.Response:
        text = hub.store.text_log_path.read_text() if hub.store.text_log_path.exists() else ""
        return web.Response(text=text, content_type="text/plain", headers={"Content-Disposition": 'attachment; filename="redemption-log.txt"'})

    @r.get("/api/admin/log")
    @admin
    async def events(_: web.Request) -> web.Response:
        return web.json_response(hub.store.events())

    # ---- demo helpers

    @r.post("/api/demo/frame-redeem")
    async def demo_frame(request: web.Request) -> web.Response:
        if not hub.demo:
            return jerr("demo mode only", 404)
        b = await request.json()
        hub.skylight.simulate_frame_redeem(b["reward"], b["who"])
        return web.json_response({"ok": True})

    @r.get("/api/demo/state")
    async def demo_state(_: web.Request) -> web.Response:
        if not hub.demo:
            return jerr("demo mode only", 404)
        return web.json_response({"wifi": await hub.wifi.devices("demo-system"), "sonos": hub.sonos.now_playing})

    @r.post("/api/demo/wifi-fail-next")
    async def demo_fail(_: web.Request) -> web.Response:
        if not hub.demo:
            return jerr("demo mode only", 404)
        hub.wifi.fail_next = True
        return web.json_response({"ok": True})

    return r


async def make_app(demo: bool, host: str, port: int) -> web.Application:
    data_dir = ROOT / ("data-demo" if demo else "data")
    use_file = os.environ.get("REWARDHUB_SECRETS") == "file" or not shutil.which("security")
    hub = Hub(Store(data_dir), Secrets(demo, data_dir / "secrets.json" if use_file else None), demo)
    await hub.connect()
    @web.middleware
    async def no_stale_pages(request: web.Request, handler: Any) -> web.StreamResponse:
        # Phones (iOS Safari especially) keep old copies of pages; always check for a newer one.
        resp = await handler(request)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    app = web.Application(middlewares=[no_stale_pages])
    app.add_routes(routes(hub))
    app.router.add_static("/static", STATIC)

    async def start_bg(app: web.Application) -> Any:
        task = asyncio.create_task(hub.background())
        yield
        task.cancel()
    app.cleanup_ctx.append(start_bg)
    app["hub"] = hub
    app["host"], app["port"] = host, port
    ip = "127.0.0.1" if demo else (lan_ip() if host not in ("127.0.0.1", "localhost") else None)
    hub.base_url = (f"http://{ip}" if port == 80 else f"http://{ip}:{port}") if ip else None
    return app


def _can_bind(host: str, port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, port))
        return True
    except OSError:
        return False


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="fake Skylight, Google Wifi and Sonos")
    ap.add_argument("--host", default="0.0.0.0", help="0.0.0.0 (default) lets phones on your Wifi open it; 127.0.0.1 keeps it on this computer only")
    ap.add_argument("--port", type=int, default=None, help="default 80, so no port is needed in the address")
    a = ap.parse_args()
    if a.port is None:
        a.port = int(os.environ.get("REWARDHUB_PORT", 80))
        if a.port == 80 and not _can_bind(a.host, 80):
            print("  Port 80 isn't allowed here, so using 8080 (on a Pi, the service file allows 80).", flush=True)
            a.port = 8080
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    ip = lan_ip()
    if a.host not in ("127.0.0.1", "localhost") and ip:
        lan = os.environ.get("REWARDHUB_URL") or (f"http://{ip}" if a.port == 80 else f"http://{ip}:{a.port}")
        here = "http://127.0.0.1" if a.port == 80 else f"http://127.0.0.1:{a.port}"
        print(f"\n  Reward Hub on this computer: {here}\n  On phones/tablets on your Wifi: {lan}\n", flush=True)
    web.run_app(make_app(a.demo, a.host, a.port), host=a.host, port=a.port, print=None)


if __name__ == "__main__":
    main()
