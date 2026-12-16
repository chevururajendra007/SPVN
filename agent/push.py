"""Free automatic alerts: Web Push notifications to the SPV Portal app on parents' phones.

No WhatsApp Business account or SMS cost: when a parent taps "Turn on alerts" in the portal, the phone
gives us a private push address. Homework, absent alerts, parent updates and reminders then arrive as phone
notifications automatically (Android Chrome; iPhone when the portal is added to the Home Screen).

The signing keys (VAPID) are made once by the server and kept encrypted in the database, so there is
nothing to configure. Dead subscriptions (phone changed, app removed) are dropped automatically.
"""
import base64
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import store

TITLES = {"homework": "📚 Homework", "absent": "🔔 Attendance", "fee": "💰 Fee reminder", "fee_note": "💰 Fee reminder",
          "update": "📢 School update", "circular": "📄 Circular", "appointment": "📅 Appointment"}
MAX_PER_PHONE = 6


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def keys() -> dict:
    """{'public': applicationServerKey (base64url), 'pem': private key PEM} - created once."""
    k = store.get("push:vapid")
    if k:
        return k
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()
    k = {"public": _b64u(pub), "pem": pem}
    store.set("push:vapid", k)
    return keys()  # re-read: if two servers raced, both use the stored one


def public_key() -> str:
    return keys()["public"]


# Real browser push services only: the server POSTs to this address, so it must never be an internal one (SSRF).
PUSH_HOSTS = ("fcm.googleapis.com", "android.googleapis.com", "updates.push.services.mozilla.com",
              "web.push.apple.com", ".notify.windows.com", ".push.samsungbrowser.com")


def _push_host_ok(endpoint: str) -> bool:
    from urllib.parse import urlparse
    u = urlparse(endpoint)
    h = (u.hostname or "").lower()
    return u.scheme == "https" and u.port in (None, 443) and not u.username and \
        any(h == x or (x.startswith(".") and h.endswith(x)) for x in PUSH_HOSTS)


def subscribe(phone: str, sub: dict, label: str = "") -> int:
    if not isinstance(sub, dict) or not _push_host_ok(str(sub.get("endpoint", ""))[:1000]) \
            or not (sub.get("keys") or {}).get("p256dh") or not (sub.get("keys") or {}).get("auth") \
            or len(str(sub["keys"]["p256dh"])) > 200 or len(str(sub["keys"]["auth"])) > 100:
        raise ValueError("Invalid notification subscription")
    subs = [s for s in (store.get(f"push:subs:{phone}", []) or []) if s["endpoint"] != sub["endpoint"]]
    subs.insert(0, {"endpoint": sub["endpoint"], "keys": {"p256dh": sub["keys"]["p256dh"], "auth": sub["keys"]["auth"]},
                    "label": label[:60], "at": int(time.time())})
    store.set(f"push:subs:{phone}", subs[:MAX_PER_PHONE])
    return len(subs[:MAX_PER_PHONE])


def unsubscribe(phone: str, endpoint: str | None = None):
    subs = store.get(f"push:subs:{phone}", []) or []
    store.set(f"push:subs:{phone}", [s for s in subs if endpoint and s["endpoint"] != endpoint])


def count(phone: str) -> int:
    return len(store.get(f"push:subs:{phone}", []) or [])


_VAPID = {}


def _vapid(pem: str):
    from py_vapid import Vapid
    if pem not in _VAPID:
        _VAPID.clear()
        _VAPID[pem] = Vapid.from_pem(pem.encode())
    return _VAPID[pem]


def _one(sub: dict, data: str, pem: str) -> str:
    from pywebpush import WebPushException, webpush
    try:
        webpush(subscription_info=sub, data=data, vapid_private_key=_vapid(pem), ttl=24 * 3600,
                vapid_claims={"sub": os.getenv("PUSH_CONTACT", "mailto:office@spvn.vercel.app")}, timeout=6)
        return "sent"
    except WebPushException as e:
        code = getattr(getattr(e, "response", None), "status_code", 0)
        return "gone" if code in (404, 410) else f"failed {code}"
    except Exception as e:
        return f"failed {type(e).__name__}"


def send_many(items: list[tuple[str, str, str]]) -> dict:
    """items: (phone, kind, text). Sends in parallel; returns counts. Never raises."""
    if os.getenv("PUSH", "on").lower() in ("off", "0", "false") or not items:
        return {"sent": 0}
    try:
        pem = keys()["pem"]
    except Exception as e:
        print(f"[push] keys unavailable: {type(e).__name__}")
        return {"sent": 0}
    jobs = []
    for phone, kind, text in items:
        for sub in store.get(f"push:subs:{phone}", []) or []:
            data = json.dumps({"title": TITLES.get(kind, "SPV School"), "body": text[:300], "kind": kind,
                               "url": "/app/"}, ensure_ascii=False)
            jobs.append((phone, sub, data))
    if not jobs:
        return {"sent": 0}
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda j: _one(j[1], j[2], pem), jobs))
    gone = {}
    for (phone, sub, _), res in zip(jobs, results):
        if res == "gone":
            gone.setdefault(phone, []).append(sub["endpoint"])
    for phone, eps in gone.items():
        store.set(f"push:subs:{phone}", [s for s in store.get(f"push:subs:{phone}", []) or [] if s["endpoint"] not in eps])
    out = {"sent": results.count("sent"), "gone": sum(len(v) for v in gone.values()),
           "failed": len([r for r in results if r.startswith("failed")])}
    if out["failed"]:
        print(f"[push] {out}")
    return out


# ---------------------------------------------------------------- batching per web request
# notify.send() is called once per parent (e.g. 40 homework messages). Pushes are collected during the
# request and sent together, in parallel, just before the answer goes back (portal_api middleware).
import contextvars

_PENDING: contextvars.ContextVar = contextvars.ContextVar("spv_push_pending", default=None)


def begin():
    return _PENDING.set([])


def queue(phone: str, kind: str, text: str):
    pend = _PENDING.get()
    if pend is None:  # outside a web request (cron, scripts): send now
        send_many([(phone, kind, text)])
    elif store.get(f"push:subs:{phone}"):
        pend.append((phone, kind, text))


def flush(token) -> dict:
    pend = _PENDING.get() or []
    _PENDING.reset(token)
    return send_many(pend) if pend else {"sent": 0}
