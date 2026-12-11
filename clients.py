"""Clients for Skylight (rewards) and Google Wifi (device pausing).

Both services have no public API. The real clients below use the same private
endpoints as the official apps, via community-maintained code:
  - Skylight: pyskylight (https://github.com/dknowles2/pyskylight)
  - Google Wifi: the "foyer" API used by the Google Home app, as in the
    googlewifi package. Auth goes through gpsoauth.
Either can break without notice if the vendor changes its API.

The Demo* clients fake both services so the whole app can be tried without
any accounts.
"""
from __future__ import annotations

import asyncio
import secrets
import time
from datetime import date, datetime, timezone
from typing import Any

import aiohttp
import gpsoauth
from pyskylight import PasswordAuth, Skylight

# --------------------------------------------------------------------- Skylight


class SkylightClient:
    def __init__(self, email: str, password: str) -> None:
        self._client = Skylight(PasswordAuth(email, password))

    async def close(self) -> None:
        await self._client.close()

    async def frames(self) -> list[dict[str, Any]]:
        return [
            {"id": f.id, "name": f.name or f.household_name or f.id, "plus": f.plus, "access": f.access}
            for f in await self._client.get_frames()
        ]

    async def profiles(self, frame_id: str) -> list[dict[str, Any]]:
        """Everyone who takes part in rewards: on the chore chart, has rewards, or has ever earned stars."""
        cats = await self._client.get_categories(frame_id)
        points = {str(p.category_id): p for p in await self._client.get_reward_points(frame_id)}
        with_rewards = {str(r.category_id) for r in await self._client.get_rewards(frame_id)}
        out = []
        for c in cats:
            pt = points.get(str(c.id))
            if c.selected_for_chore_chart or str(c.id) in with_rewards or (pt and (pt.lifetime_points_earned or pt.current_point_balance)):
                out.append({"id": c.id, "name": c.label or "?", "color": c.color or "#888", "balance": (pt.current_point_balance or 0) if pt else 0})
        return out

    async def rewards(self, frame_id: str) -> list[dict[str, Any]]:
        """Rewards that are currently available (not yet redeemed)."""
        return [_reward(r) for r in await self._client.get_rewards(frame_id) if r.redeemed_at is None]

    async def redeemed_since(self, frame_id: str, since: datetime) -> list[dict[str, Any]]:
        rs = await self._client.get_rewards(frame_id, redeemed_at_min=since)
        return [_reward(r) for r in rs if r.redeemed_at is not None]

    async def redeem(self, frame_id: str, reward_id: str) -> None:
        await self._client.redeem_reward(frame_id, reward_id)

    async def unredeem(self, frame_id: str, reward_id: str) -> None:
        await self._client.unredeem_reward(frame_id, reward_id)

    async def chores(self, frame_id: str, day: date) -> list[dict[str, Any]]:
        """That day's chores for every profile (Skylight awards the stars when one is ticked)."""
        cs = await self._client.get_chores(frame_id, after=day, before=day, include_late=False)
        return [_chore(c, day) for c in cs if c.category_id is not None]

    async def set_chore(self, frame_id: str, chore: dict[str, Any], done: bool) -> None:
        kw: dict[str, Any] = {}
        if chore["recurring"]:
            kw["instance_date"] = chore["date"]
        if chore["time"]:
            kw["instance_time"] = chore["time"]
        fn = self._client.complete_chore if done else self._client.uncomplete_chore
        await fn(frame_id, chore["chore_id"], **kw)


def _chore(c: Any, day: date) -> dict[str, Any]:
    return {
        "id": c.id,
        "chore_id": c.chore_id,
        "name": c.summary or "",
        "emoji": c.emoji_icon or "",
        "points": c.reward_points or 0,
        "category_id": c.category_id,
        "done": c.completed,
        "recurring": bool(c.recurring),
        "date": (c.start or day).isoformat(),
        "time": c.start_time,
    }


def _reward(r: Any) -> dict[str, Any]:
    return {
        "id": r.id,
        "name": r.name or "",
        "points": r.point_value or 0,
        "emoji": r.emoji_icon or "",
        "category_id": r.category_id,
        "redeemed_at": r.redeemed_at.isoformat() if r.redeemed_at else None,
    }


class DemoSkylight:
    """In-memory stand-in for Skylight."""

    def __init__(self) -> None:
        self._profiles = [
            {"id": "c1", "name": "Max", "color": "#e76f51", "balance": 20},
            {"id": "c2", "name": "Zoe", "color": "#2a9d8f", "balance": 10},
        ]
        self._rewards: list[dict[str, Any]] = []
        n = 0
        for p in self._profiles:
            for name, pts, emoji in [("TV", 5, "📺"), ("Audiobook", 4, "🎧"), ("Ice cream", 8, "🍦"), ("Stay up late", 15, "🌙")]:
                n += 1
                self._rewards.append({"id": f"r{n}", "name": name, "points": pts, "emoji": emoji, "category_id": p["id"], "redeemed_at": None})

    async def close(self) -> None:
        pass

    async def frames(self) -> list[dict[str, Any]]:
        return [{"id": "demo-frame", "name": "Demo family", "plus": True, "access": "owner"}]

    async def profiles(self, frame_id: str) -> list[dict[str, Any]]:
        return [dict(p) for p in self._profiles]

    async def rewards(self, frame_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._rewards if r["redeemed_at"] is None]

    async def redeemed_since(self, frame_id: str, since: datetime) -> list[dict[str, Any]]:
        return [dict(r) for r in self._rewards if r["redeemed_at"] and datetime.fromisoformat(r["redeemed_at"]) >= since]

    def _find(self, reward_id: str) -> dict[str, Any]:
        for r in self._rewards:
            if r["id"] == reward_id:
                return r
        raise KeyError(reward_id)

    def _profile(self, cid: str) -> dict[str, Any]:
        return next(p for p in self._profiles if p["id"] == cid)

    async def redeem(self, frame_id: str, reward_id: str) -> None:
        r, p = self._find(reward_id), None
        p = self._profile(r["category_id"])
        if p["balance"] < r["points"]:
            raise ValueError("not enough stars")
        p["balance"] -= r["points"]
        r["redeemed_at"] = datetime.now(timezone.utc).isoformat()
        # Skylight respawns repeatable rewards; mimic that.
        self._rewards.append({**r, "id": f"{r['id']}-{secrets.token_hex(2)}", "redeemed_at": None})

    async def unredeem(self, frame_id: str, reward_id: str) -> None:
        r = self._find(reward_id)
        self._profile(r["category_id"])["balance"] += r["points"]
        r["redeemed_at"] = None

    def _demo_chores(self) -> None:
        if getattr(self, "_chores", None) is not None:
            return
        self._chores = []
        for p in self._profiles:
            for i, (name, emoji, t) in enumerate([("Make Bed", "🛏️", "06:00"), ("Pack Homework", "🎒", "06:00"), ("Finish Homework", "📚", "14:00"),
                                                  ("Backpack and shoes in Closet", "👟", "14:00"), ("Brush Teeth", "🪥", "20:00"), ("Shower", "🚿", "20:00")]):
                self._chores.append({"id": f"{p['id']}-{i}", "chore_id": f"{p['id']}-{i}", "name": name, "emoji": emoji, "points": 1,
                                     "category_id": p["id"], "done": i < 2, "recurring": True, "date": date.today().isoformat(), "time": t})

    async def chores(self, frame_id: str, day: date) -> list[dict[str, Any]]:
        self._demo_chores()
        return [dict(c) for c in self._chores]

    async def set_chore(self, frame_id: str, chore: dict[str, Any], done: bool) -> None:
        c = next(c for c in self._chores if c["id"] == chore["id"])
        if c["done"] != done:
            c["done"] = done
            self._profile(c["category_id"])["balance"] += c["points"] if done else -c["points"]

    def simulate_frame_redeem(self, name: str, profile_name: str) -> None:
        """Demo helper: pretend someone redeemed on the Skylight frame itself."""
        p = next(p for p in self._profiles if p["name"] == profile_name)
        r = next(r for r in self._rewards if r["category_id"] == p["id"] and r["name"] == name and not r["redeemed_at"])
        p["balance"] = max(0, p["balance"] - r["points"])
        r["redeemed_at"] = datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ Google Wifi

FOYER = "https://googlehomefoyer-pa.googleapis.com/v2"
OAUTH_SERVICE = "oauth2:https://www.googleapis.com/auth/accesspoints"
GOOGLE_HOME_APP = "com.google.android.apps.chromecast.app"
GOOGLE_HOME_CLIENT_SIG = "24bb24c05e47e0aefa68a58a766179d9b613a600"


class WifiError(Exception):
    pass


def new_android_id() -> str:
    return secrets.token_hex(8)


async def exchange_oauth_token(email: str, oauth_token: str, android_id: str) -> str:
    """Turn the one-time oauth_token cookie from accounts.google.com/EmbeddedSetup
    into a long-lived master token."""
    resp = await asyncio.to_thread(gpsoauth.exchange_token, email, oauth_token, android_id)
    token = resp.get("Token") if isinstance(resp, dict) else None
    if not token:
        raise WifiError(f"Google did not return a master token: {resp.get('Error') if isinstance(resp, dict) else resp}")
    return token


class GoogleWifiClient:
    def __init__(self, email: str, master_token: str, android_id: str) -> None:
        self._email, self._master, self._android_id = email, master_token, android_id
        self._token: str | None = None
        self._expiry = 0.0
        self._session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self._session:
            await self._session.close()

    async def _access_token(self, force: bool = False) -> str:
        if self._token and not force and self._expiry - 300 > time.time():
            return self._token
        resp = await asyncio.to_thread(
            gpsoauth.perform_oauth, self._email, self._master, self._android_id,
            service=OAUTH_SERVICE, app=GOOGLE_HOME_APP, client_sig=GOOGLE_HOME_CLIENT_SIG,
        )
        if not resp.get("Auth"):
            raise WifiError(f"Google auth failed: {resp.get('Error', 'unknown error')}")
        self._token = resp["Auth"]
        self._expiry = time.time() + int(resp.get("ExpiresInDurationSec", 3600))
        return self._token

    async def _call(self, method: str, path: str, body: Any = None, retry: bool = True) -> Any:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        headers = {"Authorization": f"Bearer {await self._access_token()}", "Content-Type": "application/json; charset=utf-8"}
        async with self._session.request(method, f"{FOYER}{path}?prettyPrint=false", headers=headers, json=body) as r:
            if r.status == 401 and retry:
                await self._access_token(force=True)
                return await self._call(method, path, body, retry=False)
            if r.status >= 400:
                raise WifiError(f"Google Wifi API {method} {path} returned HTTP {r.status}")
            return await r.json(content_type=None) or {}

    async def systems(self) -> list[dict[str, Any]]:
        groups = (await self._call("GET", "/groups")).get("groups", [])
        return [{"id": g["id"], "name": g.get("groupSettings", {}).get("lanSettings", {}).get("ssid") or g["id"]} for g in groups]

    async def devices(self, system_id: str) -> list[dict[str, Any]]:
        groups = (await self._call("GET", "/groups")).get("groups", [])
        group = next((g for g in groups if g["id"] == system_id), None)
        if group is None:
            raise WifiError("Wifi system not found")
        paused = set()
        now = datetime.now(timezone.utc)
        for pol in (group.get("groupSettings", {}).get("familyHubSettings") or {}).get("stationPolicies", []):
            exp = pol.get("blockingPolicy", {}).get("expiryTimestamp")
            if exp:
                t = datetime.fromisoformat(exp.replace("Z", "+00:00"))
                if t.timestamp() == 0 or t > now:
                    paused.add(pol["stationId"])
        stations = (await self._call("GET", f"/groups/{system_id}/stations")).get("stations", [])
        return sorted(
            [{"id": s["id"], "name": s.get("friendlyName") or s.get("id"), "connected": bool(s.get("connected")), "paused": s["id"] in paused} for s in stations],
            key=lambda d: d["name"].lower(),
        )

    async def set_paused(self, system_id: str, device_id: str, paused: bool) -> None:
        resp = await self._call("PUT", f"/groups/{system_id}/stationBlocking", {"blocked": "true" if paused else "false", "stationId": device_id})
        state = (resp.get("operation") or {}).get("operationState")
        if state not in ("CREATED", "DONE", None):
            raise WifiError(f"Google Wifi did not accept the change ({state})")


class DemoWifi:
    def __init__(self) -> None:
        self._devices = {
            "d1": {"id": "d1", "name": "Living room TV", "connected": True, "paused": True},
            "d2": {"id": "d2", "name": "Bedroom Roku", "connected": True, "paused": True},
            "d3": {"id": "d3", "name": "Max's iPad", "connected": True, "paused": False},
            "d4": {"id": "d4", "name": "Parent's MacBook", "connected": True, "paused": False},
        }
        self.fail_next = False  # demo helper to test the rollback path

    async def close(self) -> None:
        pass

    async def systems(self) -> list[dict[str, Any]]:
        return [{"id": "demo-system", "name": "Demo Wifi"}]

    async def devices(self, system_id: str) -> list[dict[str, Any]]:
        return [dict(d) for d in self._devices.values()]

    async def set_paused(self, system_id: str, device_id: str, paused: bool) -> None:
        if self.fail_next:
            self.fail_next = False
            raise WifiError("simulated Google Wifi failure")
        self._devices[device_id]["paused"] = paused


# ------------------------------------------------------------------------ Sonos
# Sonos is controlled on the local network (UPnP) via SoCo; no cloud login.
# Easiest way to play a Spotify playlist: add it to Sonos Favorites in the
# Sonos app, then pick that favorite here. A Spotify share link also works
# (SoCo's ShareLink plugin) as long as Spotify is linked in the Sonos app.
# Libby / Audible books work the same way: in the Sonos app, open the book
# under Libby and add it to Sonos Favorites.


class SonosError(Exception):
    pass


_ZONES: tuple[float, list[Any]] = (0.0, [])


def _all_zones() -> list[Any]:
    """Every speaker on the network, in every Sonos household. Multicast discovery only
    answers for one household (and some networks drop it), so also scan the subnet.
    Cached for a minute; the scan takes a few seconds."""
    import time
    import soco
    from soco.discovery import scan_network
    global _ZONES
    if _ZONES[1] and time.monotonic() - _ZONES[0] < 60:
        return _ZONES[1]
    zones = {z.uid: z for z in (soco.discover(timeout=3) or [])}
    try:
        zones.update({z.uid: z for z in (scan_network(multi_household=True) or [])})
    except Exception:
        pass
    found = list(zones.values())
    if found:
        _ZONES = (time.monotonic(), found)
    return found


def _zone(name: str) -> Any:
    """Find a speaker by name, in any household."""
    z = next((x for x in _all_zones() if x.player_name == name), None)
    if z is None:  # renamed or just joined: look again rather than trusting the cache
        global _ZONES
        _ZONES = (0.0, [])
        z = next((x for x in _all_zones() if x.player_name == name), None)
    return z


def _main_household_zone() -> Any:
    """A speaker from the biggest household (that's where the family's favorites live)."""
    zones = _all_zones()
    if not zones:
        return None
    groups: dict[str, list[Any]] = {}
    for z in zones:
        groups.setdefault(z.household_id, []).append(z)
    return max(groups.values(), key=len)[0]


class SonosClient:
    async def speakers(self) -> list[dict[str, Any]]:
        def _find():
            import soco
            zones = _all_zones()
            return sorted([{"name": z.player_name, "ip": z.ip_address} for z in zones], key=lambda s: s["name"].lower())
        return await asyncio.to_thread(_find)

    async def announce(self, speakers: list[str], url: str, volume: int | None) -> None:
        """Play a short clip over whatever is playing; the music dips and comes back."""
        results = await asyncio.gather(*(_announce_one(n, url, volume) for n in speakers), return_exceptions=True)
        errors = [str(e) for e in results if isinstance(e, Exception)]
        if errors:
            raise SonosError("; ".join(errors))

    async def favorites(self) -> list[str]:
        def _favs():
            import soco
            z = _main_household_zone()
            if z is None:
                raise SonosError("No Sonos speakers found on the network")
            # Only favorites that point at something playable (a book, playlist,
            # album or station). Shortcuts like "Your Library" or a podcast's
            # show page have no link and can't be started remotely.
            return [f.title for f in z.music_library.get_sonos_favorites() if f.resources]
        return await asyncio.to_thread(_favs)

    async def play(self, speaker: str, favorite: str | None, spotify_link: str | None, volume: int | None,
                   start_at: dict[str, Any] | None = None) -> None:
        """Play a favorite or Spotify link. `start_at` ({"track", "position"},
        from pause()) continues from that spot instead of the beginning."""
        track = int((start_at or {}).get("track") or 1)
        def _seek(z) -> None:
            pos = (start_at or {}).get("position")
            if not pos or pos in ("0:00:00", "NOT_IMPLEMENTED"):
                return
            for _ in range(10):  # the speaker needs a moment before it accepts a seek
                try:
                    z.seek(pos)
                    return
                except Exception:
                    time.sleep(0.5)

        def _play():
            import soco
            from soco.data_structures import DidlContainer
            from soco.plugins.sharelink import ShareLinkPlugin
            z = _zone(speaker)
            if z is None:
                raise SonosError(f"Sonos speaker '{speaker}' not found")
            z = z.group.coordinator
            if volume is not None:
                z.volume = volume
            if favorite:
                fav = next((f for f in z.music_library.get_sonos_favorites() if f.title == favorite), None)
                if fav is None:
                    raise SonosError(f"Sonos favorite '{favorite}' not found")
                if not fav.resources:
                    raise SonosError(f"'{favorite}' is a shortcut, not something playable. In the Sonos app, open it and add a specific book or playlist to Favorites")
                ref = getattr(fav, "reference", None)
                if isinstance(ref, DidlContainer) or fav.get_uri().startswith("x-rincon-cpcontainer"):
                    z.clear_queue()
                    z.add_to_queue(ref)
                    z.play_from_queue(max(0, min(track, z.queue_size) - 1))
                else:
                    z.play_uri(fav.get_uri(), fav.resource_meta_data)
                _seek(z)
            elif spotify_link:
                z.clear_queue()
                ShareLinkPlugin(z).add_share_link_to_queue(spotify_link)
                z.play_from_queue(max(0, min(track, z.queue_size) - 1))
                _seek(z)
            else:
                raise SonosError("Nothing to play: pick a Sonos favorite or paste a Spotify link")
        await asyncio.to_thread(_play)

    async def pause(self, speaker: str) -> dict[str, Any] | None:
        """Pause, and return where it was ({"track", "position"}) so play() can
        pick up there later, even if something else plays in between."""
        def _pause():
            import soco
            z = _zone(speaker)
            if z is None:
                return None
            z = z.group.coordinator
            spot = None
            try:
                info = z.get_current_track_info()
                spot = {"track": int(info.get("playlist_position") or 1), "position": info.get("position")}
            except Exception:
                pass
            z.pause()
            return spot
        return await asyncio.to_thread(_pause)

    async def resume(self, speaker: str) -> None:
        def _resume():
            import soco
            z = _zone(speaker)
            if z is None:
                raise SonosError(f"Sonos speaker '{speaker}' not found")
            z.group.coordinator.play()  # continues the paused track where it left off
        await asyncio.to_thread(_resume)

    async def stop(self, speaker: str) -> None:
        def _stop():
            import soco
            z = _zone(speaker)
            if z is not None:
                z.group.coordinator.stop()
        await asyncio.to_thread(_stop)


async def _announce_one(name: str, url: str, volume: int | None) -> None:
    from sonos_websocket import SonosWebsocket
    z = await asyncio.to_thread(_zone, name)
    if z is None:
        raise SonosError(f"'{name}' not found")
    ws = SonosWebsocket(z.ip_address)
    try:
        resp, data = await ws.play_clip(url, volume=volume)
        if not resp.get("success", False):
            raise SonosError(f"'{name}' refused the announcement: {data}")
    finally:
        await ws.close()


class DemoSonos:
    def __init__(self) -> None:
        self.now_playing: dict[str, str] = {}
        self.announced: list[dict[str, Any]] = []

    async def announce(self, speakers: list[str], url: str, volume: int | None) -> None:
        self.announced.append({"speakers": speakers, "url": url, "volume": volume})

    async def speakers(self) -> list[dict[str, Any]]:
        return [{"name": "Kids Room", "ip": "demo"}, {"name": "Living Room", "ip": "demo"}]

    async def favorites(self) -> list[str]:
        return ["Audiobook (Spotify)", "Bedtime Calm", "Kids Pop Hits", "Library Book (Libby)"]

    async def play(self, speaker: str, favorite: str | None, spotify_link: str | None, volume: int | None,
                   start_at: dict[str, Any] | None = None) -> None:
        self.now_playing[speaker] = (favorite or spotify_link or "?") + (f" @ track {start_at['track']} {start_at['position']}" if start_at else "")

    async def pause(self, speaker: str) -> dict[str, Any] | None:
        if speaker in self.now_playing and "(paused)" not in self.now_playing[speaker]:
            self.now_playing[speaker] += " (paused)"
            return {"track": 2, "position": "0:12:34"}
        return None

    async def resume(self, speaker: str) -> None:
        self.now_playing[speaker] = self.now_playing.get(speaker, "?").replace(" (paused)", "")

    async def stop(self, speaker: str) -> None:
        self.now_playing.pop(speaker, None)
