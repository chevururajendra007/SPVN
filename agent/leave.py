"""Leave applications: a parent asks, the class teacher approves or declines, the parent is told.

Approved leave shows on the teacher's attendance sheet ("On leave") and those children get no
"your child is absent" alert, because the parent already told the school.
"""
import datetime as dt
import time

import store

REASONS = {
    "fever": "Fever / cold",
    "health": "Other illness / doctor visit",
    "family": "Family function / out of town",
    "emergency": "Family emergency",
    "other": "Other",
}
MAX_DAYS = 30


def _all() -> list[dict]:
    return store.get("leave", []) or []


def _d(s: str) -> dt.date:
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except ValueError:
        raise ValueError("Choose the dates")


def apply(parent_phone: str, sid: str, start: str, end: str, reason: str, note: str) -> dict:
    import notify
    import school
    kid = next((k for k in school.children(parent_phone) if k["id"] == sid), None)
    if not kid:
        raise ValueError("Choose your child")
    if reason not in REASONS:
        raise ValueError("Choose a reason")
    note = " ".join(str(note or "").split())[:300]
    if reason == "other" and len(note) < 3:
        raise ValueError("Please write a short reason")
    a, b = _d(start), _d(end or start)
    today = dt.date.fromisoformat(school.today())
    if b < a:
        raise ValueError("The 'to' date is before the 'from' date")
    if a < today - dt.timedelta(days=7):
        raise ValueError("Leave can be informed up to 7 days after it was taken")
    if b > today + dt.timedelta(days=60):
        raise ValueError("Leave can be applied up to 60 days ahead")
    days = (b - a).days + 1
    if days > MAX_DAYS:
        raise ValueError(f"At most {MAX_DAYS} days at a time. For longer leave please meet the principal.")
    if store.incr(f"leave:{parent_phone}:{school.today()}", 2 * 86400) > 6:
        raise ValueError("Too many requests today. Please call the class teacher.")
    item = {"id": f"lv{time.time_ns() // 1000}", "student": sid, "name": kid["name"], "class": int(kid["class"]),
            "section": kid.get("section") or "", "from": a.isoformat(), "to": b.isoformat(), "days": days,
            "reason": reason, "note": note, "parent": parent_phone, "at": int(time.time()), "status": "pending"}

    def add(cur):
        for x in cur:
            if x["student"] == sid and x["status"] in ("pending", "approved") and not (x["to"] < item["from"] or x["from"] > item["to"]):
                raise ValueError(f"Leave for {x['from']}" + (f" to {x['to']}" if x["to"] != x["from"] else "")
                                 + f" is already {x['status']}")
        return ([item] + cur)[:5000]
    store.update("leave", add, [])
    t = school.class_teacher(kid["class"])
    when = item["from"] if days == 1 else f"{item['from']} to {item['to']} ({days} days)"
    if t:
        notify.send(t["phone"], f"Leave request: {kid['name']} (Class {kid['class']}) - {when}. Reason: "
                    f"{REASONS[reason]}{(' - ' + note) if note else ''}. Open the SPV app (Attendance) to approve.", "leave",
                    {"student": sid})
    return item


def decide(lid: str, approve: bool, note: str, by_phone: str, by_name: str, cls_allowed: int | None) -> dict:
    """cls_allowed: the teacher's class (None = management, any class)."""
    import notify
    got = {}

    def change(cur):
        x = next((i for i in cur if i["id"] == lid), None)
        if not x:
            raise ValueError("Leave request not found")
        if cls_allowed is not None and int(x["class"]) != int(cls_allowed):
            raise PermissionError("This child is not in your class")
        if x["status"] != "pending":
            raise ValueError(f"Already {x['status']}")
        x.update(status="approved" if approve else "declined", by=by_name, by_phone=by_phone,
                 decided=int(time.time()), reply=" ".join(str(note or "").split())[:300])
        got["x"] = dict(x)
        return cur
    store.update("leave", change, [])
    x = got["x"]
    when = x["from"] if x["days"] == 1 else f"{x['from']} to {x['to']}"
    notify.send(x["parent"], f"Dear parent, leave for {x['name']} ({when}) is "
                f"{'APPROVED' if approve else 'NOT approved'} by {by_name}." + (f" Note: {x['reply']}" if x["reply"] else "")
                + "\n- Sri Pragathi Vidyaniketan, Kota", "leave", {"student": x["student"]})
    return x


def cancel(lid: str, parent_phone: str) -> dict:
    got = {}

    def change(cur):
        x = next((i for i in cur if i["id"] == lid and i["parent"] == parent_phone), None)
        if not x:
            raise ValueError("Leave request not found")
        if x["status"] != "pending":
            raise ValueError(f"Already {x['status']}; please call the class teacher")
        x.update(status="cancelled", decided=int(time.time()))
        got["x"] = dict(x)
        return cur
    store.update("leave", change, [])
    return got["x"]


def for_parent(phone: str, limit: int = 20) -> list[dict]:
    return [x for x in _all() if x["parent"] == phone][:limit]


def for_class(cls: int, limit: int = 60) -> list[dict]:
    return [x for x in _all() if int(x["class"]) == int(cls)][:limit]


def on_leave(cls: int, day: str) -> dict:
    """{student id: approved leave covering `day`} for one class."""
    return {x["student"]: x for x in _all()
            if int(x["class"]) == int(cls) and x["status"] == "approved" and x["from"] <= day <= x["to"]}
