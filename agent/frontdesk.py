"""Front desk: admission enquiries, school-visit requests and parent appointments (teacher / principal).

Anyone can send one from the public website; logged-in parents book from the portal. The office
(principal, correspondent, super admin, admin) sees them in the portal, calls or WhatsApps back, and marks
them confirmed / done. Parents with phone alerts turned on are told when their appointment is confirmed.
"""
import os
import re
import time
from datetime import date, timedelta

import store

KINDS = {"admission": "Admission enquiry", "visit": "School visit", "teacher": "Meet class teacher",
         "principal": "Meet principal", "feedback": "Safety & care feedback", "other": "Other"}
SLOTS = ("Morning 9–11", "Midday 11–1", "Afternoon 2–4")
STATUSES = ("new", "confirmed", "done", "declined")
MAX_ITEMS = 2000


def _clean(s, n):
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


def create(f: dict, ip: str = "", parent_phone: str | None = None) -> dict:
    from auth import norm_phone, valid_mobile
    if f.get("website"):  # honeypot field: bots fill it, people never see it
        raise ValueError("Please try again")
    kind = f.get("kind") if f.get("kind") in KINDS else "other"
    name = _clean(f.get("name"), 60)
    phone = parent_phone or norm_phone(str(f.get("phone", "")))
    if len(name) < 2:
        raise ValueError("Please enter your name")
    if not valid_mobile(phone):
        raise ValueError("Please enter a valid 10-digit mobile number")
    day = str(f.get("date") or "").strip()
    if day:
        try:
            d = date.fromisoformat(day)
        except ValueError:
            raise ValueError("Choose a date")
        import school
        t0 = date.fromisoformat(school.today())  # India date, not the server's UTC date
        if not t0 <= d <= t0 + timedelta(days=60):
            raise ValueError("Choose a date within the next 2 months")
        if d.weekday() == 6:
            raise ValueError("The school is closed on Sundays. Please choose another day.")
    if kind in ("visit", "teacher", "principal") and not day:
        raise ValueError("Choose a preferred date")
    # abuse limits (atomic): per network and per phone per day, and a daily ceiling for the whole website
    import school
    today = school.today()
    limits = [(f"fd:ph:{phone}:{today}", 5), (f"fd:ip:{ip or 'none'}:{today}", 5 if ip else 20)]
    if not parent_phone:
        limits.append((f"fd:all:{today}", int(os.getenv("FRONTDESK_DAILY_MAX", "150"))))
    for key, cap in limits:
        if store.incr(key, 2 * 86400) > cap:
            raise ValueError("Too many requests today. Please call the school office.")
    item = {"id": f"fd{int(time.time() * 1000)}", "at": int(time.time()), "kind": kind, "name": name, "phone": phone,
            "child": _clean(f.get("child"), 60), "cls": _clean(f.get("cls"), 30), "date": day,
            "slot": f.get("slot") if f.get("slot") in SLOTS else "", "msg": _clean(f.get("msg"), 500),
            "status": "new", "from": "parent portal" if parent_phone else "website"}
    def add(cur):  # when full, drop the oldest CLOSED items first, never unanswered ones
        out = [item] + cur
        if len(out) > MAX_ITEMS:
            closed = [x["id"] for x in reversed(out) if x["status"] != "new"][:len(out) - MAX_ITEMS]
            out = [x for x in out if x["id"] not in set(closed)][:MAX_ITEMS]
        return out
    store.update("frontdesk", add, [])
    return {"ok": True, "id": item["id"], "kind": KINDS[kind]}


def items(status: str | None = None) -> list[dict]:
    out = store.get("frontdesk", []) or []
    return [x for x in out if not status or x["status"] == status]


def mine(phone: str) -> list[dict]:
    return [x for x in items() if x["phone"] == phone][:10]


def decide(fid: str, status: str, note: str, by: str) -> dict:
    if status not in STATUSES:
        raise ValueError("Unknown status")
    got = {}

    def change(all_):
        it = next((x for x in all_ if x["id"] == fid), None)
        if not it:
            raise ValueError("Not found")
        it.update(status=status, note=_clean(note, 300), by=by, decided=int(time.time()))
        got["it"] = it
        return all_
    store.update("frontdesk", change, [])
    it = got["it"]
    if status in ("confirmed", "declined") and it["kind"] in ("visit", "teacher", "principal"):
        import notify
        when = f" on {it['date']}" + (f" ({it['slot']})" if it.get("slot") else "") if it.get("date") else ""
        msg = (f"Dear {it['name']}, your {KINDS[it['kind']].lower()} request{when} is CONFIRMED."
               if status == "confirmed" else
               f"Dear {it['name']}, sorry, we cannot meet{when}. Please call the school office for another time.")
        if it.get("note"):
            msg += f" Note: {it['note']}"
        notify.send(it["phone"], msg + "\n- Sri Pragathi Vidyaniketan, Kota", "appointment", {"id": fid})
    return it


def counts() -> dict:
    out = {s: 0 for s in STATUSES}
    for x in items():
        out[x["status"]] = out.get(x["status"], 0) + 1
    return out
