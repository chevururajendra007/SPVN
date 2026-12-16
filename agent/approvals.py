"""Deletions asked for by the admin wait for the super admin.

The admin can never delete anything directly (no delete route accepts the admin role). Instead the admin
files a request here; the super admin approves or rejects it, and only an approval runs the deletion.
Every request and decision is also written to the activity log.
"""
import os
import time

import store

KINDS = {"student": "Remove student", "van": "Delete van / route", "stops": "Remove bus stops"}
STATUSES = ("pending", "approved", "rejected", "failed")


def items(status: str | None = None, by: str | None = None) -> list[dict]:
    out = store.get("del_requests", []) or []
    return [x for x in out if (not status or x["status"] == status) and (not by or x["by"] == by)]


def request(kind: str, target: str, label: str, reason: str, by: str, by_name: str, extra: dict | None = None) -> dict:
    if kind not in KINDS:
        raise ValueError("Unknown request")
    reason = " ".join(str(reason or "").split())[:300]
    if len(reason) < 3:
        raise ValueError("Please write why it should be deleted")
    item = {"id": f"d{time.time_ns() // 1000}", "kind": kind, "target": str(target)[:40], "label": str(label)[:120],
            "reason": reason, "by": by, "by_name": by_name[:60], "at": int(time.time()), "status": "pending",
            "extra": extra or {}}

    def add(cur):
        if any(x["status"] == "pending" and x["kind"] == kind and x["target"] == item["target"]
               and x.get("extra") == item["extra"] for x in cur):
            raise ValueError("This is already waiting for the super admin's approval")
        return ([item] + cur)[:1000]
    store.update("del_requests", add, [])
    _tell_superadmins(f"SPV Portal: {by_name or 'Admin'} asked to {KINDS[kind].lower()}: {item['label']}. "
                      f"Reason: {reason}. Open the app (Dashboard → Approvals) to approve or reject.")
    return item


def decide(rid: str, approve: bool, note: str, by: str, by_name: str) -> dict:
    got = {}

    def claim(cur):  # claim first, so two taps can't run the deletion twice
        x = next((i for i in cur if i["id"] == rid), None)
        if not x:
            raise ValueError("Request not found")
        if x["status"] != "pending":
            raise ValueError(f"Already {x['status']}")
        x.update(status="approved" if approve else "rejected", decided_by=by_name or by, decided_phone=by,
                 decided_at=int(time.time()), note=" ".join(str(note or "").split())[:300])
        got["x"] = dict(x)
        return cur
    store.update("del_requests", claim, [])
    x = got["x"]
    if approve:
        try:
            _run(x, by)
        except Exception as e:
            msg = str(e) if isinstance(e, ValueError) else type(e).__name__

            def fail(cur):
                for i in cur:
                    if i["id"] == rid:
                        i.update(status="failed", note=f"Could not delete: {msg}"[:300])
                return cur
            store.update("del_requests", fail, [])
            raise ValueError(f"Approved, but the deletion failed: {msg}")
    import notify
    notify.send(x["by"], f"SPV Portal: your request to {KINDS[x['kind']].lower()} ({x['label']}) was "
                f"{'APPROVED' if approve else 'REJECTED'} by {by_name or 'the super admin'}."
                + (f" Note: {x['note']}" if x.get("note") else ""), "approval")
    return x


def _run(x: dict, by: str):
    import school
    if x["kind"] == "student":
        school.delete_student(x["target"], by)
    elif x["kind"] == "van":
        school.delete_van(x["target"], by)
    elif x["kind"] == "stops":
        r = next((r for r in school.routes() if r["id"] == x["target"]), None)
        if not r:
            raise ValueError("Route not found")
        gone = set(x["extra"].get("stop_ids", []))
        school.save_stops(x["target"], [s for s in r["stops"] if s["id"] not in gone], by)


def _tell_superadmins(text: str):
    import notify
    import school
    phones = {p.strip() for p in os.getenv("SUPERADMIN_PHONES", "").split(",") if p.strip()}
    phones |= {m["phone"] for m in school.team() if m["role"] == "superadmin"}
    for ph in phones:
        notify.send(ph, text, "approval")
