"""School van GPS: receives locations from the Traccar Client phone app and serves them to the portal.

Traccar Client  ->  POST https://<site>/api/van/loc/<VAN_KEY>   (OsmAnd format: query, form or JSON)
Portal map      ->  GET  /api/portal/routes  (logged-in users; parents see only their child's route)

Settings (Vercel -> Project -> Settings -> Environment Variables):
  VAN_KEY   secret part of the URL the phone sends to (required; anything else is rejected)
Which phone belongs to which route: set the Traccar "Device identifier" on each route in the portal
(Principal -> Bus routes). A phone with the right URL but an unknown identifier appears as
"Unassigned phone" (max 10) until it is linked. Every attempt (also rejected ones) is listed in Bus routes.
Positions are stored (encrypted) in the Vercel Neon Postgres database via store.py.
"""
import hmac
import json
import os
import re
import time
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request

import store

router = APIRouter(prefix="/api/van")
TRAIL = 120            # points of route history kept per van
FRESH = 3 * 60         # updated within 3 min: shown as moving / stopped right now
STALE_AFTER = 30 * 60  # 3-30 min: van parked or phone idle; older: offline
BAD_ACCURACY = 100     # metres: worse than this = Wi-Fi / tower position, not GPS
GOOD_KEEP = 10 * 60    # keep showing a real GPS fix this long rather than replace it with a rough one


# ---------------------------------------------------------------- parsing (old and new Traccar Client formats)
def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _ts(x) -> float:
    if x in (None, ""):
        return time.time()
    n = _num(x)
    if n is not None:
        return n / 1000 if n > 1e11 else n  # milliseconds or seconds
    try:
        return datetime.fromisoformat(str(x).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


def parse(fields: dict, body: dict | None) -> dict:
    """OsmAnd query/form fields (id, lat, lon, timestamp, speed, bearing, batt) or the JSON body of the
    newer client ({device_id, location: {timestamp, coords, battery}})."""
    f = dict(fields)
    b = body or {}
    loc = b.get("location") or {}
    if isinstance(loc, list):
        loc = loc[-1] if loc else {}
    coords = loc.get("coords") or {}
    dev = f.get("id") or f.get("deviceid") or b.get("device_id") or b.get("id") or b.get("deviceId")
    lat = _num(f.get("lat")) if "lat" in f else _num(coords.get("latitude", b.get("lat")))
    lon = _num(f.get("lon")) if "lon" in f else _num(coords.get("longitude", b.get("lon")))
    if not dev or lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("need device id, lat and lon")
    speed = _num(f.get("speed")) if "speed" in f else _num(coords.get("speed"))
    knots = "speed" in f  # OsmAnd query speed is in knots; JSON coords speed is m/s
    kmh = None if speed is None or speed < 0 else round(speed * (1.852 if knots else 3.6), 1)
    batt = _num(f.get("batt") or (loc.get("battery") or {}).get("level"))
    if batt is not None and batt <= 1:
        batt *= 100
    import school
    return {"id": school.devkey(dev), "lat": round(lat, 6), "lon": round(lon, 6),
            "ts": _ts(f.get("timestamp") or loc.get("timestamp")), "kmh": kmh,
            "heading": _num(f.get("bearing") or coords.get("heading")),
            "battery": None if batt is None else round(batt), "received": time.time(),
            "acc": _num(f.get("accuracy") or coords.get("accuracy"))}


OLD_POINT = 6 * 3600  # Traccar Client uploads its offline backlog (oldest first); skip points older than this


MAX_KMH = 140  # a school van can't move faster: a jump like this is a fake or broken point


def save_point(p: dict) -> str:
    """Keep only the newest position as 'latest'. Old buffered points are accepted (so the phone
    deletes them) but never shown as the van's current place. The shared 'latest' record is changed
    under a lock, so three vans reporting at the same moment never overwrite each other."""
    now = time.time()
    if p["ts"] > now + 300:      # phone clock ahead: trust the server time
        p["ts"] = now
    if now - p["ts"] > OLD_POINT:
        return "old point from the phone's backlog - skipped"
    out = {"r": "ok"}

    def change(latest):
        cur = latest.get(p["id"])
        if cur and cur.get("ts", 0) > p["ts"]:
            out["r"] = "older than the last position - skipped"
            return latest
        if cur and (p.get("acc") or 0) > BAD_ACCURACY and (cur.get("acc") or 0) <= BAD_ACCURACY \
                and p["ts"] - cur.get("fix_ts", cur["ts"]) < GOOD_KEEP:
            cur["ts"] = p["ts"]  # phone is alive; keep the good GPS point as the position
            cur["battery"] = p.get("battery", cur.get("battery"))
            out["r"] = "rough location (no GPS lock) - kept last GPS point"
            return latest
        if cur and cur.get("fix_ts") and (p.get("acc") or 0) <= BAD_ACCURACY:
            dt = p["ts"] - cur["fix_ts"]
            if 0 < dt < 600 and _km(cur, p) > 0.3 and _km(cur, p) / (dt / 3600) > MAX_KMH:
                out["r"] = "impossible jump (faster than a van) - ignored"
                return latest
        if (p.get("acc") or 0) <= BAD_ACCURACY:
            p["fix_ts"] = p["ts"]
        elif cur and cur.get("fix_ts"):
            p["fix_ts"] = cur["fix_ts"]
        if p.get("kmh") is None and cur:  # some phones send no speed: work it out from the last point
            dt = p["ts"] - cur.get("fix_ts", cur["ts"])  # time since the point we actually measured
            if 0 < dt < 600:
                p["kmh"] = round(_km(cur, p) / (dt / 3600), 1)
        latest[p["id"]] = p
        return latest
    store.update("van:latest", change, {})
    if out["r"] != "ok":
        return out["r"]
    trail = [t for t in (store.get(f"van:trail:{p['id']}", []) or []) if now - t[2] < OLD_POINT]
    trail.insert(0, [p["lat"], p["lon"], p["ts"]])
    store.set(f"van:trail:{p['id']}", trail[:TRAIL])
    return "ok"


def vans(route_list: list[dict], only_routes: set | None = None) -> list[dict]:
    """Routes with their live van position. only_routes limits what a parent can see."""
    latest = store.get("van:latest", {}) or {}
    assigned = {r.get("device_id") for r in route_list if r.get("device_id")}
    store.get_many([f"van:trail:{d}" for d in latest])  # one round trip; _pos below reads from the cache
    now = time.time()
    out = []
    for r in route_list:
        if only_routes is not None and r["id"] not in only_routes:
            continue
        p = latest.get(r.get("device_id") or "")
        if p and now - p["ts"] > OLD_POINT:
            p = None  # weeks-old position: don't show it as where the van is
        pos = _pos(p, now, r.get("device_id"))
        hb = (store.get("van:alive", {}) or {}).get(r.get("device_id") or "")
        if hb and now - hb["ts"] < STALE_AFTER and (not p or hb["ts"] > p["ts"] + 120):
            r = dict(r, phone_on={"age_s": int(now - hb["ts"]), "battery": hb.get("battery"),
                                  "charging": hb.get("charging")})
        if pos:
            pos["place"] = place_name(pos["lat"], pos["lon"], r.get("device_id"), lookup=False)
            pos["near_stop"] = nearest_stop(pos, r.get("stops"))
        trip = trip_get(r["id"])
        if trip:
            r = dict(r, trip={"since_s": int(now - trip["started"]), "by": trip.get("name"),
                              "silent": (not p) or now - p["ts"] > 120})
        out.append(dict(r, live=_live(p, now), position=pos))
    if only_routes is None:  # unassigned test phones (management view only)
        for dev, p in latest.items():
            if dev not in assigned and dev == dev.lower() and now - p["ts"] < 86400:
                out.append({"id": f"dev-{dev}", "name": f"Unassigned phone {dev[-4:]}", "stops": [],
                            "device_id": dev, "live": _live(p, now), "position": _pos(p, now, dev)})
    return out


# ---------------------------------------------------------------- place names
# Google Maps (GOOGLE_MAPS_API_KEY set) knows Indian street names best ("NCR Nagar Rd"); without a key the
# free OpenStreetMap lookup is used. Both are cached per ~11 m square for 30 days. A van that moved less
# than REUSE_M keeps its last name, and Google lookups are capped per day (GEO_DAILY_MAX) so the school
# stays inside Google's free monthly allowance.
GEO_URL = "https://nominatim.openstreetmap.org/reverse"
GOOGLE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
OLA_URL = "https://api.olamaps.io/places/v1/reverse-geocode"  # Ola Maps (India): 100k free lookups/month
GEO_TTL = 30 * 86400
LANDMARK_KINDS = {"amenity", "shop", "tourism", "office", "leisure", "building", "place_of_worship",
                  "school", "hospital", "bank"}


def _provider() -> str:
    if os.getenv("GOOGLE_MAPS_API_KEY"):
        return "google"
    if os.getenv("OLA_MAPS_API_KEY"):
        return "ola"
    return "osm"


def _geo_key(lat, lon):
    return f"geo5:{_provider()}:{round(lat, 4)}:{round(lon, 4)}"


def _join(*xs) -> str:
    out = []
    for x in xs:
        if x and x not in out and not any(x in o for o in out):
            out.append(x)
    return ", ".join(out[:3])


def _format_place(a: dict, name: str = "", kind: str = "") -> str:
    """OpenStreetMap address -> 'near Extra Mart, NCR Nagar Rd, Kota'."""
    road = a.get("road") or a.get("pedestrian") or a.get("residential") or a.get("footway")
    area = a.get("neighbourhood") or a.get("suburb") or a.get("quarter") or a.get("hamlet")
    town = a.get("village") or a.get("town") or a.get("city") or a.get("county")
    place = _join(road, area, town)
    if name and kind in LANDMARK_KINDS and name != road:
        return f"near {name}, {place}" if place else f"near {name}"
    return place


_STREET = re.compile(r"\b(\d+(st|nd|rd|th)|street|st|road|rd|lane|ln|cross|main|marg|veedhi|vidhi|avenue|line)\b", re.I)
_SKIP = re.compile(r"^(\d{6}|[A-Z0-9]{4}\+[A-Z0-9]{2,3}.*|india|andhra pradesh)$", re.I)


def _street_from(results: list) -> str | None:
    """A lane / street name such as '3rd Street' from any part of the reply: a street-type component,
    a result's name, or the first part of a full address line. Earlier (closer) results win."""
    for r in results:
        cands = [c["long_name"] for c in r.get("address_components", [])
                 if set(c.get("types", [])) & {"route", "street_address", "street", "sublocality_level_3",
                                               "sublocality_level_4", "neighborhood", "premise"}]
        cands.append(r.get("name") or "")
        cands.extend(x.strip() for x in (r.get("formatted_address") or "").split(",")[:2])
        for x in cands:
            if x and not _SKIP.match(x) and x.lower() not in ("unnamed road", "unnamed") and _STREET.search(x):
                return x
    return None


def _format_google(results: list) -> str:
    """Google / Ola reverse-geocode results -> 'near SBI ATM, NCR Nagar Rd, Kota'.
    The road, its area and town come from the SAME result; the nearest named place (first result that is
    not a road or an area) is added as a landmark. Results are in distance order."""
    def comps(r):
        d = {}
        for c in r.get("address_components", []):
            for t in c.get("types", []):
                d.setdefault(t, c["long_name"])
        return d

    def first_part(r):
        return (r.get("formatted_address") or "").split(",")[0].strip()

    street_r, road = None, None
    for r in results:  # nearest result that names a street
        for x in [c["long_name"] for c in r.get("address_components", [])
                  if set(c.get("types", [])) & {"route", "street_address", "street"}] + [r.get("name") or "", first_part(r)]:
            if x and not _SKIP.match(x) and x.lower() not in ("unnamed road", "unnamed") and _STREET.search(x):
                street_r, road = r, x
                break
        if road:
            break
    base = street_r or (results[0] if results else {})
    c = comps(base)
    town = c.get("locality") or c.get("administrative_area_level_3")
    area = c.get("sublocality_level_2") or c.get("sublocality_level_1") or c.get("sublocality") or c.get("neighborhood")
    upper = c.get("administrative_area_level_3") or c.get("administrative_area_level_2")
    if (not area or area == town) and upper and upper != town:  # colony given as the locality
        area, town = town, upper
    if not area and not town and base:  # no parts given: take them from the address line
        rest = [x.strip() for x in (base.get("formatted_address") or "").split(",")
                if x.strip() and not _SKIP.match(x.strip()) and x.strip() != road]
        area, town = (rest + [None, None])[:2]
        if town and re.search(r"\d{6}", town):
            town = None
    areas = {v for r in results for k, v in comps(r).items() if k.startswith(("locality", "sublocality", "administrative", "neighborhood", "country"))}
    landmark = ""
    for r in results:  # nearest named place that is not a road or an area
        poi = next((c["long_name"] for c in r.get("address_components", [])
                    if set(c.get("types", [])) & {"point_of_interest", "establishment"}), "")
        nm = (r.get("name") or poi or first_part(r)).strip()
        if nm and nm != road and nm not in areas and not _STREET.search(nm) and not _SKIP.match(nm) \
                and (r is not street_r):
            landmark = nm
            break
    place = _join(road, area, town)
    if not place and results:
        place = ", ".join([x.strip() for x in (results[0].get("formatted_address") or "").split(",")
                           if x.strip() and not _SKIP.match(x.strip())][:3])
    return f"near {landmark}, {place}" if landmark and landmark not in place else place


def _log_reply(provider: str, results: list):
    """One short line per NEW place (lookups are cached), to see what the provider really sends."""
    parts = []
    for r in results[:3]:
        comps = ";".join(f"{'/'.join(c.get('types', [])[:2])}={c.get('long_name')}" for c in r.get("address_components", [])[:6])
        parts.append(f"[{r.get('name', '')}|{(r.get('formatted_address') or '')[:90]}|{comps}]")
    print(f"[van] {provider} reply: " + " ".join(parts)[:900])


def _lookup(lat: float, lon: float) -> str:
    import urllib.parse
    import urllib.request
    if _provider() == "google":
        q = urllib.parse.urlencode({"latlng": f"{lat},{lon}", "key": os.getenv("GOOGLE_MAPS_API_KEY"),
                                    "language": "en", "region": "in"})
        with urllib.request.urlopen(f"{GOOGLE_URL}?{q}", timeout=4) as r:
            data = json.loads(r.read())
        if data.get("status") not in ("OK", "ZERO_RESULTS"):
            raise RuntimeError(f"google {data.get('status')}")
        return _format_google(data.get("results", []))
    if _provider() == "ola":
        q = urllib.parse.urlencode({"latlng": f"{lat},{lon}", "api_key": os.getenv("OLA_MAPS_API_KEY")})
        req = urllib.request.Request(f"{OLA_URL}?{q}", headers={"X-Request-Id": f"spv-{int(time.time() * 1000)}"})
        with urllib.request.urlopen(req, timeout=4) as r:
            data = json.loads(r.read())
        if str(data.get("status", "ok")).lower() not in ("ok", "zero_results"):
            raise RuntimeError(f"ola {data.get('status')} {data.get('error_message', '')}")
        _log_reply("ola", data.get("results", []))
        return _format_google(data.get("results", []))  # same result shape as Google
    q = urllib.parse.urlencode({"format": "jsonv2", "lat": lat, "lon": lon, "zoom": 18,
                                "addressdetails": 1, "accept-language": "en"})
    req = urllib.request.Request(f"{GEO_URL}?{q}", headers={
        "User-Agent": "SPV-School-Portal/1.0 (https://spvn.vercel.app; school van tracking)"})
    with urllib.request.urlopen(req, timeout=4) as r:
        d = json.loads(r.read())
    return _format_place(d.get("address") or {}, d.get("name") or "", d.get("category") or d.get("type") or "")


def place_name(lat: float, lon: float, dev: str | None = None, lookup: bool = True) -> str | None:
    """Street / area name for a van position. None while not known yet (next refresh fills it in).
    Screens call it with lookup=False (saved names only, never waits on the map service); the lookup
    itself happens when the van's phone sends its position."""
    if os.getenv("GEOCODE", "on").lower() in ("off", "0", "false"):
        return None
    google = _provider() in ("google", "ola")  # paid-tier providers: daily cap, no 1-per-second rule
    if dev:  # van hardly moved: keep its last name, no new lookup
        last = store.get(f"geo5:last:{dev}")
        if last and _km(last, {"lat": lat, "lon": lon}) * 1000 < (60 if google else 25):
            return last["name"] or None
    key = _geo_key(lat, lon)
    hit = store.get(key)
    if hit is None and not lookup:
        return (store.get(f"geo5:last:{dev}") or {}).get("name") if dev else None
    if hit is None:
        if not google and store.get("geo:busy"):  # OpenStreetMap: max one lookup per second
            return (store.get(f"geo5:last:{dev}") or {}).get("name") if dev else None
        day = f"geo:count:{time.strftime('%Y-%m-%d')}"
        used = store.get(day) or 0
        cap = int(os.getenv("GEO_DAILY_MAX", "2500" if _provider() == "ola" else "300"))
        if google and used >= cap:
            return (store.get(f"geo5:last:{dev}") or {}).get("name") if dev else None
        if not google:
            store.set("geo:busy", 1, ttl=2)
        try:
            hit = _lookup(lat, lon)
            store.set(key, hit, ttl=GEO_TTL)
            store.set(day, used + 1, ttl=2 * 86400)
        except Exception as e:
            print(f"[van] place lookup failed ({_provider()}): {type(e).__name__}: {str(e)[:120]}")
            store.set(key, "", ttl=600)
            hit = ""
    if dev:
        store.set(f"geo5:last:{dev}", {"lat": lat, "lon": lon, "name": hit}, ttl=86400)
    return hit or None


def _km(a, b):
    from math import asin, cos, radians, sin, sqrt
    la1, lo1, la2, lo2 = map(radians, (a["lat"], a["lon"], b["lat"], b["lon"]))
    return 2 * 6371 * asin(sqrt(sin((la2 - la1) / 2) ** 2 + cos(la1) * cos(la2) * sin((lo2 - lo1) / 2) ** 2))


def nearest_stop(pos: dict, stops: list[dict]) -> dict | None:
    best = min(((_km(pos, x), x) for x in stops or [] if x.get("lat") is not None), default=None, key=lambda t: t[0])
    if not best or best[0] > 2:
        return None
    return {"name": best[1]["name"], "m": int(best[0] * 1000)}


def _live(p, now):
    return bool(p) and now - p["ts"] < STALE_AFTER


def _state(p, now) -> tuple[str, str]:
    age = now - p["ts"]
    mins = int(age // 60)
    when = "just now" if mins < 1 else f"{mins} min ago"
    if age < FRESH:
        return ("moving", f"Moving · {round(p['kmh'])} km/h") if (p.get("kmh") or 0) > 3 else ("stopped", "Stopped")
    if age < STALE_AFTER:
        return "idle", f"Parked or phone idle · last update {when}"
    return "offline", f"Offline · phone not sending since {when}" if mins < 600 else "Offline · phone not sending"


def _pos(p, now, dev):
    if not p:
        return None
    trail = store.get(f"van:trail:{dev}", []) or []
    state, text = _state(p, now)
    return {"lat": p["lat"], "lon": p["lon"], "kmh": p.get("kmh"), "battery": p.get("battery"),
            "age_s": int(now - p["ts"]), "trail": trail[:60], "state": state, "state_text": text,
            "acc": None if p.get("acc") is None else int(p["acc"]),
            "rough": (p.get("acc") or 0) > BAD_ACCURACY}


def eta_to_stop(position: dict | None, stop: dict | None, live: bool) -> dict | None:
    """Rough distance and time from the van to a bus stop: straight line x 1.3 for roads, 20 km/h average."""
    if not position or not stop or stop.get("lat") is None:
        return None
    from math import asin, cos, radians, sin, sqrt
    la1, lo1, la2, lo2 = map(radians, (position["lat"], position["lon"], stop["lat"], stop["lon"]))
    km = 2 * 6371 * asin(sqrt(sin((la2 - la1) / 2) ** 2 + cos(la1) * cos(la2) * sin((lo2 - lo1) / 2) ** 2)) * 1.3
    return {"km": round(km, 1), "minutes": max(1, round(km / 20 * 60)) if live else None, "near": km < 0.4}


# ---------------------------------------------------------------- driver trip mode (portal page sends GPS)
TRIP_MAX = 4 * 3600   # a trip switches itself off after 4 hours


def trip_get(rid: str) -> dict | None:
    t = store.get(f"van:trip:{rid}")
    if t and time.time() - t["started"] > TRIP_MAX:
        store.delete(f"van:trip:{rid}")
        return None
    return t


def trip_start(rid: str, by: str, name: str) -> dict:
    t = {"started": time.time(), "by": by, "name": name}
    store.set(f"van:trip:{rid}", t, ttl=TRIP_MAX)
    return t


def trip_stop(rid: str):
    store.delete(f"van:trip:{rid}")


def driver_point(route: dict, f: dict) -> str:
    """A position from the driver's phone in trip mode, saved exactly like a Traccar point."""
    import school
    dev = route.get("device_id") or school.devkey(f"trip {route['id']}")
    if not route.get("device_id"):
        school.save_route(route["id"], device_id=dev)
    lat, lon = _num(f.get("lat")), _num(f.get("lon"))
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("no location")
    spd = _num(f.get("speed"))  # browser gives m/s
    batt = _num(f.get("battery"))
    p = {"id": dev, "lat": round(lat, 6), "lon": round(lon, 6), "ts": time.time(),
         "kmh": None if spd is None or spd < 0 else round(spd * 3.6, 1), "heading": _num(f.get("heading")),
         "battery": None if batt is None else round(batt), "received": time.time(), "acc": _num(f.get("acc")),
         "via": "trip"}
    res = save_point(p)
    if res == "ok":
        place_name(p["lat"], p["lon"], dev)  # name the street now, so screens never wait for it
    note_attempt(dev, True, "driver trip mode - live" if res == "ok" else f"driver trip mode - {res}")
    return res


def status_text(items: list[dict]) -> str:
    if not items:
        return "No bus route is linked to your child."
    out = []
    for v in items:
        p = v.get("position")
        if not p:
            out.append(f"{v['name']}: no GPS yet (van phone not set up or switched off).")
            continue
        state = p.get("state_text", "")
        when = "just now" if p["age_s"] < 60 else f"{p['age_s'] // 60} min ago"
        where = f" near {p['place']}" if p.get("place") else ""
        stop = f" ({p['near_stop']['m']} m from {p['near_stop']['name']} stop)" if p.get("near_stop") else ""
        out.append(f"{v['name']}: {state}{where}{stop}, last update {when}. "
                   f"Map: https://www.google.com/maps?q={p['lat']},{p['lon']}")
    return "\n".join(out)


# ---------------------------------------------------------------- receiver
def note_attempt(dev: str, ok: bool, reason: str):
    """Last attempts per phone, so the principal can see in Bus routes whether a phone is reaching us."""
    rec = {"id": dev[:40], "ok": ok, "reason": reason, "at": time.time()}
    store.update("van:attempts", lambda items: ([rec] + [x for x in items if x["id"] != dev])[:15], [])
    print(f"[van] {'ok' if ok else 'rejected'} device={dev[:40]} {reason}")


def attempts() -> list[dict]:
    now = time.time()
    return [x | {"age_s": int(now - x["at"])} for x in (store.get("van:attempts", []) or []) if now - x["at"] < 86400]


MAX_UNASSIGNED = 10


@router.api_route("/loc/{key}", methods=["GET", "POST"])
async def receive(key: str, request: Request):
    fields = dict(request.query_params)
    body = None
    raw = await request.body()
    if raw:
        try:
            if "json" in request.headers.get("content-type", "") or raw.lstrip()[:1] in (b"{", b"["):
                body = json.loads(raw)
                if isinstance(body, list):
                    body = body[-1] if body else {}
            else:  # OsmAnd form body (id=..&lat=..&lon=..)
                from urllib.parse import parse_qsl
                fields.update(parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=False))
        except Exception:
            pass
    dev_hint = str(fields.get("id") or (body or {}).get("device_id") or (body or {}).get("id") or "unknown")
    expected = os.getenv("VAN_KEY", "")
    if not expected:
        raise HTTPException(503, "VAN_KEY is not set on the server")
    if not hmac.compare_digest(key.encode(), expected.encode()):
        # Rate-limit guessing; log only the first few per network so a flood can't fill the panel or the DB.
        ip = (request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for", "").split(",")[0]).strip()
        n = store.incr(f"vanbad:{ip or 'none'}", 3600)
        if n <= 3:
            note_attempt(dev_hint, False, "wrong server URL (key)")
        raise HTTPException(429 if n > 30 else 403, "wrong key")
    if "notificationToken" in fields and "lat" not in fields:  # Traccar start-up message, no location yet
        import school
        note_attempt(school.devkey(dev_hint), True, "phone started - waiting for its first GPS location")
        return {"ok": True}
    try:
        p = parse(fields, body)
    except ValueError:
        # Heartbeat with no location (phone on, no GPS fix) or a message we can't read. Always answer 200:
        # an error makes Traccar resend the SAME message forever, and every newer location waits behind it.
        import school
        dev = school.devkey(dev_hint)
        hb_ts = _ts(fields.get("timestamp"))
        if dev and dev != "unknown" and time.time() - hb_ts < OLD_POINT:
            batt = _num(fields.get("batt"))
            rec = {"ts": hb_ts, "battery": None if batt is None else round(batt),
                   "charging": str(fields.get("charge", "")).lower() == "true"}
            store.update("van:alive", lambda alive: dict(alive, **{dev: rec}), {})
            note_attempt(dev, True, f"phone on - waiting for GPS signal (battery {fields.get('batt', '?')}%)")
        else:
            note_attempt(dev or "unknown", True, "old saved message without location - cleared")
            if not fields.get("id"):
                print(f"[van] unreadable: type={request.headers.get('content-type', '')[:60]} "
                      f"query={sorted(request.query_params.keys())} body={raw[:200]!r}")
        return {"ok": True}
    import school
    known = {r.get("device_id") for r in school.routes() if r.get("device_id")}
    latest = store.get("van:latest", {}) or {}
    if p["id"] not in known and p["id"] not in latest and sum(d not in known for d in latest) >= MAX_UNASSIGNED:
        note_attempt(p["id"], False, "too many unlinked phones - link or remove some")
        raise HTTPException(403, "too many unassigned devices")
    if not store.get(f"van:fields:{p['id']}"):
        store.set(f"van:fields:{p['id']}", 1, ttl=3600)
        print(f"[van] {p['id']} sends: {sorted(set(fields) | set((body or {}).keys()))} acc={p.get('acc')}")
    res = save_point(p)  # unknown phones are kept as "Unassigned phone" until linked to a route
    link = "linked" if p["id"] in known else "not linked to a route yet"
    if res == "ok":
        place_name(p["lat"], p["lon"], p["id"])  # name the street now, so screens never wait for it
        note_attempt(p["id"], True, link)
    elif not res.startswith("older") and not res.startswith("old point"):
        note_attempt(p["id"], True, f"{link} - {res}")
    else:
        age_h = int((time.time() - p["ts"]) // 3600)
        note_attempt(p["id"], False if age_h >= 6 else True,
                     f"{link} - stuck sending OLD saved locations ({age_h} h old): on the phone turn Offline "
                     f"buffering OFF and clear Traccar's storage" if age_h >= 6 else
                     f"{link} - sending saved old locations ({age_h} h old), please wait")
        print(f"[van] {p['id']}: {res} ({age_h} h old)")
    return {"ok": True}
