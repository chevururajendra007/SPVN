"""School data and rules for the SPV portal: students, staff, attendance, fees, marks, homework,
circulars, parent updates, bus routes and Excel import. Pure rules live in small functions
(fee_flag, reminder_due, ...) so they are easy to test; everything else goes through store.py.
"""
import base64
import gzip
import io
import json
import os
import random
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import notify
import store

IST = timezone(timedelta(hours=5, minutes=30))
SUBJECTS = ["Telugu", "Hindi", "English", "Maths", "Science", "Social"]
FEE_REMINDER_PCT = 0.30      # remind when more than 30% of the annual fee is unpaid
FEE_REMINDER_DAYS = 21       # ... at most once every 3 weeks
SCHOOL = "Sri Pragathi Vidyaniketan"


def now() -> datetime:
    return datetime.now(IST)


def today() -> str:
    return now().date().isoformat()


def school_days(n: int, until: str | None = None) -> list[str]:
    """Last n school days (Mon-Sat), newest first."""
    d = date.fromisoformat(until or today())
    out = []
    while len(out) < n:
        if d.weekday() != 6:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return out


# ---------------------------------------------------------------- seed (test data never lives in the public repo)
def _seed_source():
    raw = os.getenv("SEED_DATA", "").strip()
    if raw:
        return json.loads(gzip.decompress(base64.b64decode(raw)))
    f = Path(__file__).parent / "data" / "seed.local.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None


def _ensure_seed():
    if store.get("students") is not None:
        return
    seed = _seed_source()
    if not seed:
        store.set("students", [])
        return
    load_data(seed, by="seed", history_days=20)


def load_data(seed: dict, by: str, history_days: int = 0):
    """Replace students/staff/routes with seed or imported data. An import keeps what the file can't carry:
    each student's payment history, the bus-stop map pins and the van details; a backup is saved first."""
    students_ = seed.get("students", [])
    if by != "seed":
        old_s = {x["id"]: x for x in (store.get("students") or [])}
        store.set(f"backup:import:{int(time.time())}", {"students": list(old_s.values()),
                  "routes": store.get("routes") or [], "staff_roles": store.get("staff_roles") or []}, ttl=90 * 86400)
        for x in students_:
            o = old_s.get(x["id"])
            if o and o.get("payments") and not x.get("payments"):
                x["payments"] = o["payments"]
                x["fee_paid"] = max(int(x.get("fee_paid") or 0), int(o.get("fee_paid") or 0))
    store.set("students", students_)
    team_ = [{"phone": str(t["phone"]), "name": t["name"], "role": t.get("role", "teacher"),
              "class": t.get("class")} for t in seed.get("staff", [])]
    keep = [t for t in (store.get("staff_roles") or []) if t["role"] != "teacher"]  # keep management
    store.set("staff_roles", keep + team_)
    if seed.get("routes"):
        old = {r["id"]: r for r in (store.get("routes") or [])}
        for r in seed["routes"]:  # keep what was set in the app: phone, van details, stop map pins
            o = old.get(r["id"]) or {}
            for k, v in o.items():
                if k not in ("id", "name", "stops") and v not in (None, "") and not r.get(k):
                    r[k] = v
            pins = {str(st.get("name", "")).strip().lower(): st for st in o.get("stops", []) if isinstance(st, dict)}
            for st in r.get("stops", []):
                if not isinstance(st, dict):
                    continue
                po = pins.get(str(st.get("name", "")).strip().lower())
                if po:
                    st["id"] = po.get("id", st.get("id"))
                    for k in ("lat", "lon"):
                        if po.get(k) is not None and st.get(k) is None:
                            st[k] = po[k]
        store.set("routes", seed["routes"])
    if seed.get("circulars") and not store.get("circulars"):
        store.set("circulars", seed["circulars"])
    if history_days:
        _seed_attendance_history(students_, history_days)
    store.set("meta", {"loaded_at": int(time.time()), "by": by, "students": len(students_)})


def _seed_attendance_history(students_, days):
    """TEST DATA: past attendance so dashboards have history. Today is left for teachers to mark."""
    rnd = random.Random(7)
    by_class = {}
    for s in students_:
        by_class.setdefault(s["class"], []).append(s)
    batch = {}
    for d in school_days(days + 1)[1:]:
        for cls, kids in by_class.items():
            marks = {k["id"]: ("A" if rnd.random() < 0.07 else "P") for k in kids}
            batch[f"att:{d}:{cls}"] = {"date": d, "class": cls, "marks": marks, "by": "seed",
                                       "by_name": "Test data", "at": 0, "notified": []}
    store.set_many(batch)  # one database round trip


# ---------------------------------------------------------------- people
def students() -> list[dict]:
    _ensure_seed()
    return store.get("students", []) or []


def student(sid: str) -> dict | None:
    return next((s for s in students() if s["id"] == sid), None)


def class_students(cls) -> list[dict]:
    return sorted([s for s in students() if int(s["class"]) == int(cls)], key=lambda s: s["sno"])


def children(phone: str) -> list[dict]:
    return [s for s in students() if s["phone"] == phone]


def team() -> list[dict]:
    _ensure_seed()
    return store.get("staff_roles", []) or []


def class_teacher(cls) -> dict | None:
    return next((t for t in team() if t["role"] == "teacher" and str(t.get("class")) == str(cls)), None)


def add_member(phone, name, role, cls=None, by=""):
    from auth import norm_phone, valid_mobile
    phone = norm_phone(phone)
    if not valid_mobile(phone):
        raise ValueError("Enter a valid 10-digit mobile number")
    if role not in ("teacher", "principal", "correspondent", "admin", "superadmin"):
        raise ValueError("Unknown role")
    if role == "teacher" and not cls:
        raise ValueError("Choose the class for a class teacher")
    t = [m for m in team() if not (m["phone"] == phone and m["role"] == role)]
    t.append({"phone": phone, "name": name.strip() or role.title(), "role": role,
              "class": int(cls) if role == "teacher" else None})
    store.update("staff_roles", lambda cur: [m for m in cur if not (m["phone"] == phone and m["role"] == role)]
                 + [t[-1]], [])


def remove_member(phone, role):
    store.update("staff_roles", lambda cur: [m for m in cur if not (m["phone"] == phone and m["role"] == role)], [])


# ---------------------------------------------------------------- fees (pure rules first)
def balance(s) -> int:
    return max(0, int(s["fee_total"]) - int(s["fee_paid"]))


def balance_pct(s) -> float:
    return balance(s) / s["fee_total"] if s["fee_total"] else 0.0


def fee_flag(s) -> bool:
    return balance_pct(s) > FEE_REMINDER_PCT


def reminder_due(s, last_sent: str | None, on: str) -> bool:
    if not fee_flag(s):
        return False
    if not last_sent:
        return True
    return (date.fromisoformat(on) - date.fromisoformat(last_sent)).days >= FEE_REMINDER_DAYS


def fee_message(s) -> str:
    return (f"Dear {s['parent']}, fee reminder for {s['name']} (Class {s['class']}): "
            f"Rs.{balance(s):,} is pending out of Rs.{s['fee_total']:,} ({round(balance_pct(s) * 100)}%). "
            f"Please pay at the school office. Ignore if already paid. - {SCHOOL}, Kota")


def run_fee_reminders(by="cron", on: str | None = None) -> dict:
    on = on or today()
    studs = students()
    last = store.get_many([f"feerem:{s['id']}" for s in studs])
    sent = []
    for s in studs:
        if reminder_due(s, last.get(f"feerem:{s['id']}"), on):
            m = notify.send(s["phone"], fee_message(s), "fee", {"student": s["id"]})
            store.set(f"feerem:{s['id']}", on)
            sent.append({"student": s["id"], "name": s["name"], "status": m["status"]})
    store.set("fee_reminder_run", {"at": int(time.time()), "by": by, "count": len(sent)})
    return {"date": on, "count": len(sent), "messages": sent}


PAY_MODES = ("Cash", "UPI", "Bank", "Cheque")


def record_payment(sid, amount, by, mode="Cash", ref="", entered_by=None, on=None) -> dict:
    """Apply an APPROVED payment to the student's fee record (only called after approval)."""
    amount = int(amount)
    if amount <= 0:
        raise ValueError("Amount must be more than 0")
    out = {}

    def change(studs):
        s = next((x for x in studs if x["id"] == sid), None)
        if not s:
            raise ValueError("Student not found")
        s["fee_paid"] = min(int(s["fee_total"]), int(s["fee_paid"]) + amount)
        s.setdefault("payments", []).append({"date": on or today(), "amount": amount, "mode": mode, "ref": ref,
                                             "entered_by": entered_by or by, "approved_by": by})
        out["s"] = s
        return studs
    store.update("students", change, [])
    return out["s"]


def fee_entries(status: str | None = None) -> list[dict]:
    items = store.get("fee_entries", []) or []
    return [e for e in items if not status or e["status"] == status]


def submit_fee_entry(sid, amount, mode, ref, by_phone, by_name, approve_now=False) -> dict:
    """Admin enters a fee payment -> PENDING until the principal approves. A principal's own entry is
    approved at once. Nothing reaches the fee records or dashboards before approval."""
    s = student(sid)
    if not s:
        raise ValueError("Student not found")
    amount = int(amount)
    if amount <= 0:
        raise ValueError("Amount must be more than 0")
    waiting = sum(int(e["amount"]) for e in fee_entries("pending") if e["student"] == sid)
    if amount > balance(s) - waiting:
        left = max(0, balance(s) - waiting)
        raise ValueError(f"Amount is more than the pending balance (Rs.{left:,}"
                         + (f" after Rs.{waiting:,} already waiting for approval)" if waiting else ")"))
    if mode not in PAY_MODES:
        raise ValueError("Choose Cash, UPI, Bank or Cheque")
    e = {"id": f"f{int(time.time() * 1000)}", "student": sid, "name": s["name"], "class": s["class"],
         "amount": amount, "mode": mode, "ref": (ref or "").strip()[:40], "date": today(),
         "by": by_phone, "by_name": by_name, "at": int(time.time()), "status": "pending"}
    store.push("fee_entries", e, cap=3000)
    if approve_now:
        return decide_fee_entry(e["id"], True, by_phone, by_name)
    return e


def decide_fee_entry(eid, approve: bool, by_phone, by_name, reason="") -> dict:
    """Claim the entry under a lock first, so two people approving at once can't both add the payment."""
    got = {}

    def claim(items):
        e = next((x for x in items if x["id"] == eid), None)
        if not e:
            raise ValueError("Entry not found")
        if e["status"] != "pending":
            raise ValueError(f"Already {e['status']}")
        e.update(status="approved" if approve else "rejected", decided_by=by_name, decided_phone=by_phone,
                 decided_at=int(time.time()), reason=(reason or "").strip()[:200])
        got["e"] = e
        return items
    store.update("fee_entries", claim, [])
    e = got["e"]
    if approve:
        try:
            record_payment(e["student"], e["amount"], by_phone, e["mode"], e["ref"], entered_by=e["by"], on=e["date"])
        except Exception:
            def undo(items):  # put it back to pending so it can be tried again
                for x in items:
                    if x["id"] == eid:
                        x["status"] = "pending"
                return items
            store.update("fee_entries", undo, [])
            raise
    return e


def daily_collection(days=7) -> dict:
    """Approved collections by payment date (last `days` days, newest last) and today's receipts."""
    ds = [(date.fromisoformat(today()) - timedelta(days=i)).isoformat() for i in range(days)][::-1]
    by_day = {d: {"date": d, "total": 0, "count": 0, "modes": {}} for d in ds}
    receipts = []
    for s in students():
        for p in s.get("payments", []):
            if p["date"] in by_day:
                d = by_day[p["date"]]
                d["total"] += p["amount"]
                d["count"] += 1
                d["modes"][p.get("mode", "Cash")] = d["modes"].get(p.get("mode", "Cash"), 0) + p["amount"]
                if p["date"] == today():
                    receipts.append({"name": s["name"], "class": s["class"], "amount": p["amount"],
                                     "mode": p.get("mode", "Cash"), "ref": p.get("ref", "")})
    return {"today": by_day[today()], "days": list(by_day.values()), "receipts": receipts}


def fee_note(s) -> str:
    """Reminder without any amount (sent by class teachers, who do not see fee amounts)."""
    return (f"Dear parent, school fee is pending for {s['name']} (Class {s['class']}). "
            f"Kindly pay at the school office. Ignore if already paid.\n- {SCHOOL}, Kota")


def teacher_fee_reminder(sid, cls, by_phone, by_name, with_amount=False) -> dict:
    """A class teacher (no amounts) or the office (with amounts) sends one fee reminder now. Once a day per child."""
    s = student(sid)
    if not s or (cls is not None and int(s["class"]) != int(cls)):
        raise ValueError("Student not found in your class")
    if balance(s) <= 0:
        raise ValueError("No fee is pending for this student")
    if store.get(f"feerem:{sid}") == today():
        raise ValueError("A fee reminder was already sent to this parent today")
    text, kind = (fee_message(s), "fee") if with_amount else (fee_note(s), "fee_note")
    m = notify.send(s["phone"], text, kind, {"student": sid, "by": by_name})
    store.set(f"feerem:{sid}", today())
    return {"student": sid, "name": s["name"], "status": m["status"], "link": m["link"], "id": m["id"]}


def fee_summary() -> dict:
    studs = students()
    tot = sum(s["fee_total"] for s in studs)
    paid = sum(min(s["fee_paid"], s["fee_total"]) for s in studs)
    classes = []
    for c in range(1, 11):
        cs = [s for s in studs if int(s["class"]) == c]
        if cs:
            ct, cp = sum(s["fee_total"] for s in cs), sum(min(s["fee_paid"], s["fee_total"]) for s in cs)
            classes.append({"class": c, "total": ct, "paid": cp, "balance": ct - cp,
                            "pct": round(cp / ct * 100) if ct else 0, "flagged": sum(fee_flag(s) for s in cs)})
    last = store.get_many([f"feerem:{s['id']}" for s in studs])
    flagged = sorted([{"id": s["id"], "name": s["name"], "class": s["class"], "parent": s["parent"],
                       "phone": s["phone"], "balance": balance(s), "pct": round(balance_pct(s) * 100),
                       "last_reminder": last.get(f"feerem:{s['id']}")} for s in studs if fee_flag(s)],
                     key=lambda x: -x["balance"])
    return {"total": tot, "paid": paid, "balance": tot - paid, "pct": round(paid / tot * 100) if tot else 0,
            "collection": daily_collection(7), "pending": len(fee_entries("pending")),
            "status": {"paid": sum(balance(x) <= 0 for x in studs),
                       "low": sum(balance(x) > 0 and not fee_flag(x) for x in studs),
                       "high": sum(bool(fee_flag(x)) for x in studs)},
            "classes": classes, "flagged": flagged, "rule": "Reminder when more than 30% is unpaid, every 3 weeks",
            "last_run": store.get("fee_reminder_run")}


# ---------------------------------------------------------------- attendance
def att_sheet(d: str, cls) -> dict | None:
    return store.get(f"att:{d}:{cls}")


def absent_message(s, d=None, teacher_name=None) -> str:
    return (f"Dear parent, your kid: Name: {s['name']} (Class {s['class']}) is absent today. "
            f"Kindly check and do the needful.\n- {SCHOOL}, Kota")


def save_attendance(cls, marks: dict, by_phone: str, by_name: str, d: str | None = None) -> dict:
    d = d or today()
    kids = {s["id"]: s for s in class_students(cls)}
    clean = {sid: ("A" if str(v).upper().startswith("A") else "P") for sid, v in marks.items() if sid in kids}
    if len(clean) != len(kids):
        raise ValueError(f"Mark all {len(kids)} students (P or A) before saving")
    sheet = att_sheet(d, cls) or {"notified": []}
    notified = set(sheet.get("notified", []))
    messages = []
    import leave
    on_leave = leave.on_leave(cls, d)  # approved leave: the parent already told us, so no absent alert
    for sid, v in clean.items():
        if v == "A" and sid not in notified and sid not in on_leave:  # one alert per child per day
            m = notify.send(kids[sid]["phone"], absent_message(kids[sid], d, by_name), "absent",
                            {"student": sid, "date": d})
            notified.add(sid)
            messages.append({"student": sid, "name": kids[sid]["name"], "status": m["status"], "link": m["link"],
                             "id": m["id"]})
    store.set(f"att:{d}:{cls}", {"date": d, "class": int(cls), "marks": clean, "by": by_phone, "by_name": by_name,
                                 "at": int(time.time()), "notified": sorted(notified)})
    return {"date": d, "class": int(cls), "present": sum(v == "P" for v in clean.values()),
            "absent": sum(v == "A" for v in clean.values()), "messages": messages,
            "on_leave": sum(1 for sid, v in clean.items() if v == "A" and sid in on_leave)}


def attendance_summary(d: str | None = None) -> dict:
    d = d or today()
    sheets = store.get_many([f"att:{d}:{c}" for c in range(1, 11)])
    rows, P, A = [], 0, 0
    for c in range(1, 11):
        kids = class_students(c)
        if not kids:
            continue
        sh = sheets.get(f"att:{d}:{c}")
        t = class_teacher(c)
        row = {"class": c, "teacher": t["name"] if t else "", "strength": len(kids), "marked": bool(sh)}
        if sh:
            ab = [k["name"] for k in kids if sh["marks"].get(k["id"]) == "A"]
            row.update(present=len(kids) - len(ab), absent=len(ab), absentees=ab,
                       pct=round((len(kids) - len(ab)) / len(kids) * 100))
            P, A = P + len(kids) - len(ab), A + len(ab)
        rows.append(row)
    return {"date": d, "classes": rows, "present": P, "absent": A,
            "pct": round(P / (P + A) * 100) if P + A else None,
            "marked": sum(r["marked"] for r in rows), "total_classes": len(rows)}


def attendance_trend(days=7) -> list[dict]:
    ds = school_days(days)
    sheets = store.get_many([f"att:{d}:{c}" for d in ds for c in range(1, 11)])
    out = []
    for d in reversed(ds):
        vals = [v for sh in (sheets.get(f"att:{d}:{c}") for c in range(1, 11)) if sh for v in sh["marks"].values()]
        out.append({"date": d, "pct": round(sum(v == "P" for v in vals) / len(vals) * 100) if vals else None})
    return out


def student_attendance(s, days=30) -> dict:
    ds = school_days(days)
    sheets = store.get_many([f"att:{d}:{s['class']}" for d in ds])
    rec = [{"date": d, "status": sheets[f"att:{d}:{s['class']}"]["marks"].get(s["id"])}
           for d in ds if f"att:{d}:{s['class']}" in sheets]
    rec = [r for r in rec if r["status"]]
    p = sum(r["status"] == "P" for r in rec)
    return {"days": len(rec), "present": p, "absent": len(rec) - p,
            "pct": round(p / len(rec) * 100) if rec else None, "recent": rec[:10],
            "today": next((r["status"] for r in rec if r["date"] == today()), None)}


# ---------------------------------------------------------------- homework, circulars, parent updates
def post_homework(cls, subject, text, by_phone, by_name) -> dict:
    text = (text or "").strip()
    if not text:
        raise ValueError("Write the homework")
    item = {"id": f"h{int(time.time() * 1000)}", "date": today(), "class": int(cls), "subject": subject.strip(),
            "text": text, "by": by_name, "at": int(time.time())}
    store.push(f"hw:{cls}", item, cap=120)
    msg = f"Homework - Class {cls} ({item['date']})\n{item['subject']}: {text}\n- {by_name}, {SCHOOL}"
    sent = [notify.send(s["phone"], msg, "homework", {"class": int(cls)}) for s in class_students(cls)]
    return {"item": item, "group_link": notify.wa_link(None, msg),
            "messages": {k: sum(m["status"] == k for m in sent) for k in ("sent", "queued", "skipped", "failed")}}


def homework(cls, limit=10) -> list[dict]:
    return (store.get(f"hw:{cls}", []) or [])[:limit]


def post_circular(text, by_phone, by_name) -> dict:
    text = (text or "").strip()
    if not text:
        raise ValueError("Write the circular")
    item = {"id": f"c{int(time.time() * 1000)}", "date": today(), "from": by_name, "to": "staff", "text": text}
    store.push("circulars", item, cap=200)
    seen = set()
    for t in team():
        if t["phone"] not in seen and t["phone"] != by_phone:
            seen.add(t["phone"])
            notify.send(t["phone"], f"Circular from {by_name}: {text}", "circular", {"circular": item["id"]})
    return item


def circulars(limit=20) -> list[dict]:
    return (store.get("circulars", []) or [])[:limit]


def post_update(text, audience, by_phone, by_name) -> dict:
    text = (text or "").strip()
    if not text:
        raise ValueError("Write the update")
    aud = "all" if str(audience) in ("", "all") else int(audience)
    item = {"id": f"u{int(time.time() * 1000)}", "date": today(), "audience": aud, "from": by_name, "text": text}
    store.push("updates", item, cap=200)
    targets = students() if aud == "all" else class_students(aud)
    phones = sorted({s["phone"] for s in targets})
    msg = f"{SCHOOL}: {text}"
    sent = [notify.send(p, msg, "update", {"update": item["id"]}) for p in phones]
    return {"item": item, "group_link": notify.wa_link(None, msg),
            "messages": {k: sum(m["status"] == k for m in sent) for k in ("sent", "queued", "skipped", "failed")}}


def updates_for(cls=None, limit=10) -> list[dict]:
    items = store.get("updates", []) or []
    return [u for u in items if u["audience"] == "all" or cls is None or u["audience"] == int(cls)][:limit]


# ---------------------------------------------------------------- search & routes
def search(q: str, scope: list[dict], fees: bool = True) -> list[dict]:
    q = (q or "").strip().lower()
    if not q:
        return []
    hits = [s for s in scope if q in s["name"].lower() or q in s["id"].lower() or q in s["phone"]
            or q in (s.get("parent") or "").lower() or q == f"class {s['class']}" or q == str(s["class"])]
    return [card(s, fees) for s in hits[:25]]


def card(s, fees: bool = True) -> dict:
    """Student card. fees=False (teachers, correspondent) hides every amount; only 'fee_due' (yes/no)
    remains so a class teacher can send a reminder without seeing money."""
    c = {"id": s["id"], "sno": s.get("sno"), "name": s["name"], "class": s["class"], "section": s.get("section", "A"),
         "gender": s.get("gender", ""), "parent": s["parent"], "phone": s["phone"], "route": s.get("route"),
         "area": s.get("area", ""), "stop": s.get("stop", ""), "stop_name": stop_name(s.get("route"), s.get("stop")),
         "marks": s.get("marks", {})}
    if fees:
        c |= {"fee_total": s["fee_total"], "fee_paid": s["fee_paid"], "balance": balance(s), "fee_flag": fee_flag(s)}
    else:
        c["fee_due"] = balance(s) > 0
    return c


def _norm_stops(stops) -> list[dict]:
    """Stops are {id, name, lat, lon}. Older data kept plain names: convert them."""
    out = []
    for i, x in enumerate(stops or [], 1):
        if isinstance(x, str):  # old plain-name data: stable ids by position
            x = {"name": x, "id": f"s{i}"}
        lat, lon = x.get("lat"), x.get("lon")
        try:
            lat, lon = (round(float(lat), 6), round(float(lon), 6)) if lat not in (None, "") and lon not in (None, "") else (None, None)
        except (TypeError, ValueError):
            lat, lon = None, None
        if lat is not None and not (-90 <= lat <= 90 and -180 <= lon <= 180):
            lat, lon = None, None
        out.append({"id": str(x.get("id") or f"new{i}"), "name": str(x.get("name", "")).strip()[:60], "lat": lat, "lon": lon})
    return out


def devkey(x) -> str:
    """Traccar device identifiers are compared without caring about capitals or extra spaces."""
    return " ".join(str(x or "").lower().split())[:40]


# Phones set by the school on 26 Nov 2026 (Route N -> Traccar identifier); applied once.
_VAN_FIX = ("fix:van-ids-2026-11-26", {"1": "kota route 1", "2": "tinnelapudi route 2", "3": "vakadu route 3"})


def routes() -> list[dict]:
    _ensure_seed()
    rs = store.get("routes", []) or []
    for r in rs:
        r["stops"] = _norm_stops(r.get("stops"))
        r["device_id"] = devkey(r.get("device_id"))
    flag, ids = _VAN_FIX
    if rs and not store.get(flag):
        import re as _re
        for r in rs:
            m = _re.match(r"\s*route\s*(\d+)", r.get("name", ""), _re.I)
            if m and m.group(1) in ids:
                r["device_id"] = ids[m.group(1)]
        store.set("routes", rs)
        store.set(flag, int(time.time()))
    return rs


_STOP_IDX = [0.0, {}]  # (time, {(route, stop): name}) - a list of 500 students must not read routes 500 times


def stop_name(route_id, stop_id) -> str:
    if not route_id or not stop_id or route_id == "Own":
        return ""
    import time as _t
    if _t.time() - _STOP_IDX[0] > 5:
        _STOP_IDX[1] = {(r["id"], x["id"]): x["name"] for r in routes() for x in r.get("stops", [])}
        _STOP_IDX[0] = _t.time()
    return _STOP_IDX[1].get((route_id, stop_id), "")


def save_stops(rid, stops: list[dict], by="") -> dict:
    """Replace a route's bus stops (in driving order). Keeps stop ids so students stay linked."""
    rs = routes()
    r = next((x for x in rs if x["id"] == rid), None)
    if not r:
        raise ValueError("Route not found")
    clean = _norm_stops(stops)
    if any(not x["name"] for x in clean):
        raise ValueError("Every stop needs a name")
    if len(clean) > 40:
        raise ValueError("Up to 40 stops per route")
    used = set()
    n = max([int(x["id"][1:]) for x in r["stops"] + clean if x["id"][1:].isdigit()] + [0])
    for x in clean:  # new stops get fresh ids; duplicates are renumbered
        if x["id"] in used or not x["id"].startswith("s"):
            n += 1
            x["id"] = f"s{n}"
        used.add(x["id"])
    r["stops"] = clean
    _STOP_IDX[0] = 0.0
    store.set("routes", rs)
    return r


def save_route(rid, device_id=None, driver=None, driver_phone=None):
    return save_van(rid, {"device_id": device_id, "driver": driver, "driver_phone": driver_phone})


# ---------------------------------------------------------------- vans & drivers (office records)
VAN_TEXT = {"name": 60, "van_no": 20, "van_model": 40, "driver": 60, "licence_no": 30, "attender": 60, "notes": 300}
VAN_PHONES = ("driver_phone", "attender_phone")
VAN_DATES = {"licence_expiry": "Driving licence", "insurance_expiry": "Insurance", "fitness_expiry": "Fitness certificate",
             "permit_expiry": "Permit", "puc_expiry": "Pollution (PUC)"}


def _clean_van(f: dict, r: dict) -> dict:
    import re as _re
    from datetime import date as _d
    from auth import norm_phone, valid_mobile
    for k, mx in VAN_TEXT.items():
        if k in f and f[k] is not None:
            r[k] = str(f[k]).strip()[:mx]
    if "name" in f and not r.get("name"):
        raise ValueError("Give the route / van a name, e.g. Route 4 · Gudur")
    if r.get("van_no"):
        r["van_no"] = _re.sub(r"\s+", " ", r["van_no"].upper())
    for k in VAN_PHONES:
        if k in f and f[k] is not None:
            v = norm_phone(str(f[k])) if str(f[k]).strip() else ""
            if v and not (valid_mobile(v) or v.startswith("5")):
                raise ValueError("Enter a valid 10-digit mobile number")
            r[k] = v
    if "seats" in f and f["seats"] not in (None, ""):
        n = int(f["seats"])
        if not 1 <= n <= 80:
            raise ValueError("Seats must be between 1 and 80")
        r["seats"] = n
    for k in VAN_DATES:
        if k in f and f[k] is not None:
            v = str(f[k]).strip()
            if v:
                try:
                    _d.fromisoformat(v)
                except ValueError:
                    raise ValueError("Dates must be like 2027-03-31")
            r[k] = v
    if "device_id" in f and f["device_id"] is not None:
        r["device_id"] = devkey(f["device_id"])
    return r


def save_van(rid: str, f: dict, by: str = "") -> dict:
    rs = routes()
    r = next((x for x in rs if x["id"] == rid), None)
    if not r:
        raise ValueError("Route not found")
    _clean_van(f, r)
    if r.get("device_id"):  # one phone belongs to one route only
        for x in rs:
            if x is not r and devkey(x.get("device_id")) == r["device_id"]:
                x["device_id"] = ""
    store.set("routes", rs)
    store.push("van_log", {"at": int(time.time()), "by": by, "act": "van_edit", "route": rid, "fields": sorted(k for k in f if f[k] is not None)}, cap=1000)
    return r


def add_van(f: dict, by: str = "") -> dict:
    rs = routes()
    nums = [int(x["id"][1:]) for x in rs if x["id"][1:].isdigit()]
    r = {"id": f"R{max(nums, default=0) + 1}", "name": "", "stops": [], "device_id": ""}
    if not str(f.get("name") or "").strip():
        raise ValueError("Give the route / van a name, e.g. Route 4 · Gudur")
    _clean_van(f, r)
    rs.append(r)
    store.set("routes", rs)
    store.push("van_log", {"at": int(time.time()), "by": by, "act": "van_add", "route": r["id"], "fields": []}, cap=1000)
    return r


def delete_van(rid: str, by: str = "") -> None:
    if any(s.get("route") == rid for s in students()):
        raise ValueError("Students still use this route. Move them to another route first (Students tab).")
    store.update("routes", lambda rs: [x for x in rs if x["id"] != rid], [])
    store.push("van_log", {"at": int(time.time()), "by": by, "act": "van_delete", "route": rid, "fields": []}, cap=1000)


def van_alerts(days: int = 30) -> list[dict]:
    """Documents that expired or expire within `days` (licence, insurance, fitness, permit, PUC)."""
    from datetime import date as _d
    today, out = _d.today(), []
    for r in routes():
        for k, label in VAN_DATES.items():
            if r.get(k):
                left = (_d.fromisoformat(r[k]) - today).days
                if left <= days:
                    out.append({"route": r["id"], "name": r["name"], "what": label, "date": r[k], "days_left": left})
    return sorted(out, key=lambda x: x["days_left"])


# ---------------------------------------------------------------- student database editing
EDIT_FIELDS = ("name", "class", "section", "gender", "parent", "phone", "area", "route", "stop")


def _clean_student(f: dict, base: dict, can_fees: bool) -> dict:
    from auth import norm_phone, valid_mobile
    out = dict(base)
    for k in EDIT_FIELDS:
        if k in f and f[k] is not None:
            out[k] = str(f[k]).strip() if k != "class" else f[k]
    try:
        out["class"] = int(out["class"])
        assert 1 <= out["class"] <= 10
    except Exception:
        raise ValueError("Class must be a number from 1 to 10")
    if not out.get("name"):
        raise ValueError("Student name is needed")
    out["phone"] = norm_phone(out.get("phone"))
    if not valid_mobile(out["phone"]) and not out["phone"].startswith("5"):  # 5xxxx = test numbers
        raise ValueError("Parent mobile must be a valid 10-digit number")
    out["name"], out["parent"] = out["name"][:80], (out.get("parent") or "Parent")[:80]
    out["area"], out["section"] = (out.get("area") or "")[:60], (out.get("section") or "A")[:4]
    rids = {r["id"]: r for r in routes()}
    if out.get("route") not in rids:
        out["route"], out["stop"] = "Own", ""
    elif out.get("stop") and out["stop"] not in {x["id"] for x in rids[out["route"]]["stops"]}:
        raise ValueError("Choose a bus stop from this route")
    if "fee_total" in f and f["fee_total"] not in (None, ""):
        if not can_fees:
            raise ValueError("Only the principal can change the annual fee")
        out["fee_total"] = max(int(f["fee_total"]), int(out.get("fee_paid", 0)))
    return out


def _log_change(sid, by, before, after):
    ch = {k: [before.get(k), after.get(k)] for k in set(EDIT_FIELDS) | {"fee_total"}
          if before.get(k) != after.get(k)}
    if ch:
        store.push("student_log", {"at": int(time.time()), "by": by, "student": sid, "changes": ch}, cap=3000)
    return ch


def update_student(sid, fields: dict, by: str, can_fees: bool) -> dict:
    out = {}

    def change(studs):
        i = next((n for n, x in enumerate(studs) if x["id"] == sid), None)
        if i is None:
            raise ValueError("Student not found")
        new = _clean_student(fields, studs[i], can_fees)
        out.update(old=studs[i], new=new)
        studs[i] = new
        return studs
    store.update("students", change, [])
    _log_change(sid, by, out["old"], out["new"])
    return out["new"]


def add_student(fields: dict, by: str, can_fees: bool) -> dict:
    sid = str(fields.get("id") or "").strip().upper()
    if not sid:
        raise ValueError("Admission number is needed")
    base = {"id": sid, "sno": 0, "name": "", "class": fields.get("class", 1), "section": "A", "gender": "",
            "parent": "", "phone": "", "route": "Own", "stop": "", "area": "", "marks": {},
            "fee_total": 0, "fee_paid": 0}
    new = _clean_student(fields | {"fee_total": fields.get("fee_total") if can_fees else None}, base, can_fees)

    def change(studs):
        if any(x["id"] == sid for x in studs):
            raise ValueError("This admission number already exists")
        new["sno"] = 1 + max([x.get("sno", 0) for x in studs if int(x["class"]) == new["class"]] + [0])
        return studs + [new]
    store.update("students", change, [])
    _log_change(sid, by, {}, new)
    return new


def delete_student(sid, by: str):
    def change(studs):
        if not any(x["id"] == sid for x in studs):
            raise ValueError("Student not found")
        return [x for x in studs if x["id"] != sid]
    store.update("students", change, [])
    store.push("student_log", {"at": int(time.time()), "by": by, "student": sid, "changes": {"deleted": [sid, None]}}, cap=3000)


# ---------------------------------------------------------------- Excel import (same format as the test workbook)
def import_excel(content: bytes, by: str) -> dict:
    import openpyxl
    from uploads import safe_xlsx
    safe_xlsx(content)
    wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    if "Students" not in wb.sheetnames:
        raise ValueError("The workbook needs a 'Students' sheet (download the template from the test file)")

    def rows(name):
        if name not in wb.sheetnames:
            return []
        it = wb[name].iter_rows(values_only=True)
        head = [str(h or "").strip().lower() for h in next(it)]
        return [dict(zip(head, r)) for r in it if r and any(c not in (None, "") for c in r)]

    from auth import norm_phone
    route_names = {}
    routes_ = []
    for r in rows("Routes"):
        rid = str(r.get("route id") or "").strip()
        if rid:
            routes_.append({"id": rid, "name": str(r.get("route name") or rid),
                            "stops": _norm_stops([x.strip() for x in str(r.get("stops") or "").split("→") if x.strip()]),
                            "device_id": str(r.get("gps device id (traccar)") or "").strip(),
                            "driver": str(r.get("driver") or ""), "driver_phone": norm_phone(r.get("driver mobile"))})
            route_names[routes_[-1]["name"].lower()] = rid
    marks = {}
    for m in rows("Marks"):
        sid = str(m.get("admission no") or "").strip()
        if sid:
            marks.setdefault(sid, {})[str(m.get("exam") or "Exam")] = {
                s: int(m.get(s.lower()) or 0) for s in SUBJECTS if m.get(s.lower()) is not None}
    studs, errors = [], []
    for i, r in enumerate(rows("Students"), 2):
        sid, name = str(r.get("admission no") or "").strip(), str(r.get("student name") or "").strip()
        try:
            cls = int(r.get("class"))
            assert sid and name and 1 <= cls <= 10
        except Exception:
            errors.append(f"Row {i}: needs Admission No, Student Name and Class")
            continue
        route = str(r.get("route") or "Own").strip()
        rid = route_names.get(route.lower(), route if route in {x["id"] for x in routes_} else "Own")
        stop_txt = str(r.get("bus stop") or "").strip().lower()
        rstops = next((x["stops"] for x in routes_ if x["id"] == rid), [])
        stop = next((x["id"] for x in rstops if x["name"].lower() == stop_txt), "")
        studs.append({"area": str(r.get("area") or "").strip()[:60], "stop": stop,"id": sid, "sno": int(r.get("s.no") or len(studs) + 1), "name": name, "class": cls,
                      "section": str(r.get("section") or "A"), "gender": str(r.get("gender") or ""),
                      "parent": str(r.get("parent name") or "Parent"), "phone": norm_phone(r.get("parent mobile")),
                      "route": rid,
                      "fee_total": int(r.get("annual fee") or 0), "fee_paid": int(r.get("fee paid") or 0),
                      "marks": marks.get(sid, {})})
    staff = []
    for t in rows("Staff"):
        if t.get("name") and t.get("mobile"):
            staff.append({"name": str(t["name"]).strip(), "role": "teacher",
                          "class": int(t.get("class teacher of") or 0) or None, "phone": norm_phone(t["mobile"])})
    if not studs:
        raise ValueError("No students found. " + "; ".join(errors[:5]))
    load_data({"students": studs, "staff": [s for s in staff if s["class"]], "routes": routes_}, by=by)
    return {"students": len(studs), "staff": len(staff), "routes": len(routes_), "errors": errors[:20]}
