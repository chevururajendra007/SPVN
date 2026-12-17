"""Evaluation tests for the SPV portal: logins, role access, attendance alerts, fee reminders,
homework, circulars, parent updates, vans, agent answers and Excel import.

Run:  SPV_SEED=<seed.json> python -m pytest tests -q
      (add DATABASE_URL=postgresql://... to run the same tests on Postgres)
The seed file is the test data (not in the repo, because it has real test phone numbers).
"""
import base64
import gzip
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SEED = os.getenv("SPV_SEED")
pytestmark = pytest.mark.skipif(not SEED, reason="set SPV_SEED to the test seed.json")



def _people():
    """Pick test people from the seed itself, so no real names or numbers live in this public repo."""
    import re
    seed = json.loads(Path(SEED).read_text(encoding="utf-8"))
    ok = lambda ph: re.fullmatch(r"[6-9]\d{9}", ph)
    staff = {t["phone"]: t for t in seed["staff"]}
    real = sorted([s for s in seed["students"] if ok(s["phone"])], key=lambda s: s["class"])
    dual_kid = next(s for s in real if s["phone"] in staff)               # parent who is also a teacher
    teacher = next(t for t in seed["staff"] if t["class"] == dual_kid["class"])
    a = next(s for s in real if s["phone"] != dual_kid["phone"])          # lowest-class other parent
    principal = next(s for s in real if s["phone"] not in (a["phone"], dual_kid["phone"]) and s["route"] == a["route"])
    other = next(s for s in reversed(real) if s["route"] not in (a["route"], "Own")
                 and s["fee_paid"] / s["fee_total"] < .7)
    route_name = next(r["name"] for r in seed["routes"] if r["id"] == a["route"])
    return dual_kid, teacher, a, principal, other, route_name


if SEED:
    KID_D, TEACHER, KID_A, KID_P, KID_O, ROUTE_A = _people()
    PRINCIPAL, PARENT_A, DUAL_PHONE, TEACHER_PHONE = KID_P["phone"], KID_A["phone"], KID_D["phone"], TEACHER["phone"]
    OTHER_PARENT = KID_O["phone"]


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    os.environ.update({
        "SPV_STORE_FILE": str(tmp_path_factory.mktemp("db") / "store.json"),
        "OTP_DEV_MODE": "true", "JWT_SECRET": "test-secret", "PRINCIPAL_PHONES": PRINCIPAL,
        "SUPERADMIN_PHONES": PRINCIPAL, "ADMIN_PHONES": DUAL_PHONE, "CORRESPONDENT_PHONES": PRINCIPAL, "VAN_KEY": "vankey", "CRON_SECRET": "cron",
        "LLM_PROVIDER": "offline", "ADMIN_PASSKEY": "false", "GEOCODE": "off", "OTP_SENDS_PER_HOUR": "100000", "OTP_TRIES_PER_PHONE_HOUR": "100000", "OTP_TRIES_PER_IP_HOUR": "100000", "DATA_KEY": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8",
        "SEED_DATA": base64.b64encode(gzip.compress(Path(SEED).read_bytes())).decode()})
    for k in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_ID"):
        os.environ.pop(k, None)
    sys.path.insert(0, str(ROOT / "agent"))
    sys.path.insert(0, str(ROOT))
    if os.getenv("DATABASE_URL"):
        import store
        store._pg_run("DROP TABLE IF EXISTS spv_kv")
        store._pg = None
    from fastapi.testclient import TestClient

    from api.index import app
    return TestClient(app)


def login(client, phone, role=None):
    import store
    store.delete(f"otp:{phone}")  # tests log in many times; the 30 s resend limit has its own test
    r = client.post("/api/auth/otp", json={"phone": phone})
    assert r.status_code == 200, r.text
    v = client.post("/api/auth/verify", json={"phone": phone, "code": r.json()["dev_code"]}).json()
    assert "roles" in v, v
    roles = [x["role"] for x in v["roles"]]
    h = {"Authorization": f"Bearer {v['token']}", "X-Role": role or roles[0], "X-Device": OFFICE_DEVICE}
    if (role or roles[0]) == "admin":
        _approve_device(client, h, phone)
    return h, roles


OFFICE_DEVICE = "office-pc-" + "a" * 30


def _approve_device(client, admin_headers, phone):
    """First admin call from a device registers it as pending; the principal approves it once."""
    if client.get("/api/portal/team", headers=admin_headers).status_code == 200:
        return
    import auth
    store_devices = __import__("store").get("devices", []) or []
    dev_id = auth.device_ref(admin_headers["X-Device"], phone)
    assert any(d["id"] == dev_id and d["status"] == "pending" for d in store_devices)
    p, _ = login(client, PRINCIPAL, "principal")
    assert client.post(f"/api/portal/devices/{dev_id}/approve", headers=p).status_code == 200
    assert client.get("/api/portal/team", headers=admin_headers).status_code == 200


def test_unknown_number_cannot_login(client):
    assert client.post("/api/auth/otp", json={"phone": "9000000001"}).status_code == 404


def test_wrong_otp_rejected_and_resend_limited(client):
    import store
    store.delete(f"otp:{OTHER_PARENT}")
    client.post("/api/auth/otp", json={"phone": OTHER_PARENT})
    assert client.post("/api/auth/verify", json={"phone": OTHER_PARENT, "code": "000000"}).status_code == 400
    assert client.post("/api/auth/otp", json={"phone": OTHER_PARENT}).status_code == 429
    for _ in range(4):
        client.post("/api/auth/verify", json={"phone": OTHER_PARENT, "code": "000000"})
    assert client.post("/api/auth/verify", json={"phone": OTHER_PARENT, "code": "000000"}).status_code == 429


def test_one_number_two_roles(client):
    _, roles = login(client, DUAL_PHONE)
    assert roles == ["admin", "teacher", "parent"]


def test_parent_sees_only_own_child(client):
    h, _ = login(client, PARENT_A, "parent")
    kids = client.get("/api/portal/parent", headers=h).json()["children"]
    assert [k["name"] for k in kids] == [KID_A["name"]]
    first = KID_A["name"].split()[0].lower()
    assert [r["name"] for r in client.get(f"/api/portal/search?q={first}", headers=h).json()["results"]] == [KID_A["name"]]
    assert client.get(f"/api/portal/student/{KID_O['id']}", headers=h).status_code == 404  # other family
    assert client.get("/api/portal/dashboard", headers=h).status_code == 403


def test_role_cannot_be_faked(client):
    h, _ = login(client, PARENT_A, "parent")
    h["X-Role"] = "principal"
    assert client.get("/api/portal/dashboard", headers=h).status_code == 403


def test_teacher_attendance_absent_alerts_parent_once(client):
    h, roles = login(client, TEACHER_PHONE, "teacher")
    cls = client.get("/api/portal/class?cls=9", headers=h).json()
    assert cls["class"] == TEACHER["class"]  # a class teacher always gets their own class
    marks = {s["id"]: ("A" if s["id"] == KID_D["id"] else "P") for s in cls["students"]}
    r = client.post("/api/portal/attendance", headers=h, json={"cls": 1, "marks": marks}).json()
    assert r["class"] == TEACHER["class"] and r["absent"] == 1
    msg = r["messages"][0]
    assert msg["status"] == "queued" and f"wa.me/91{DUAL_PHONE}" in msg["link"] and "ABSENT" in msg["link"].upper()
    again = client.post("/api/portal/attendance", headers=h, json={"marks": marks}).json()
    assert again["messages"] == []  # no duplicate alert on re-save
    p, _ = login(client, DUAL_PHONE, "parent")
    kid = client.get("/api/portal/parent", headers=p).json()["children"][0]
    assert kid["attendance"]["today"] == "A"


def test_attendance_needs_every_student(client):
    h, _ = login(client, TEACHER_PHONE, "teacher")
    assert client.post("/api/portal/attendance", headers=h, json={"marks": {KID_D["id"]: "P"}}).status_code == 400


def test_principal_dashboard_and_search(client):
    h, roles = login(client, PRINCIPAL, "principal")
    assert {"superadmin", "principal", "correspondent", "parent"} <= set(roles)
    d = client.get("/api/portal/dashboard", headers=h).json()
    assert d["students"] == 100 and d["attendance"]["marked"] >= 1
    assert d["fees"]["flagged"] and all(x["pct"] > 30 for x in d["fees"]["flagged"])
    st = d["fees"]["status"]  # pie chart: every student is in exactly one fee group
    assert st["paid"] + st["low"] + st["high"] == d["students"] and st["high"] == len(d["fees"]["flagged"])
    assert isinstance(d["fleet"], list)
    assert client.get(f"/api/portal/search?q={KID_O['id']}", headers=h).json()["results"][0]["class"] == KID_O["class"]


def test_fee_reminder_rule():
    import school
    s = {"fee_total": 10000, "fee_paid": 6000}
    assert school.fee_flag(s) and not school.fee_flag({"fee_total": 10000, "fee_paid": 7000})
    assert school.reminder_due(s, None, "2026-11-25")
    assert not school.reminder_due(s, "2026-11-10", "2026-11-25")  # 15 days
    assert school.reminder_due(s, "2026-11-04", "2026-11-25")      # 21 days


def test_fee_reminders_run_once_per_three_weeks(client):
    h, _ = login(client, PRINCIPAL, "principal")
    first = client.post("/api/portal/fees/remind", headers=h).json()
    assert first["count"] > 0
    assert any(m["name"] == KID_O["name"] and m["status"] == "queued" for m in first["messages"])
    assert client.post("/api/portal/fees/remind", headers=h).json()["count"] == 0
    assert client.get("/api/cron/fee-reminders").status_code == 401
    assert client.get("/api/cron/fee-reminders", headers={"Authorization": "Bearer cron"}).json()["count"] == 0


def test_payment_clears_reminder(client):
    h, _ = login(client, PRINCIPAL, "principal")
    bal = KID_O["fee_total"] - KID_O["fee_paid"]
    e = client.post("/api/portal/fees/payment", headers=h, json={"student": KID_O["id"], "amount": bal, "mode": "UPI"}).json()
    assert e["status"] == "approved"  # principal's own entry is approved at once
    card = client.get(f"/api/portal/student/{KID_O['id']}", headers=h).json()
    assert card["balance"] == 0 and not card["fee_flag"] and card["payments"][-1]["mode"] == "UPI"


def test_circular_to_staff(client):
    t, _ = login(client, TEACHER_PHONE, "teacher")
    items = client.get("/api/portal/circulars", headers=t).json()["items"]
    assert "pls inform about fees" in items[-1]["text"]
    p, _ = login(client, PRINCIPAL, "principal")
    client.post("/api/portal/circulars", headers=p, json={"text": "Staff meeting at 4 pm"})
    assert client.get("/api/portal/circulars", headers=t).json()["items"][0]["text"] == "Staff meeting at 4 pm"
    a, _ = login(client, PARENT_A, "parent")
    assert client.get("/api/portal/circulars", headers=a).status_code == 403


def test_admin_update_reaches_right_class(client):
    h, _ = login(client, DUAL_PHONE, "admin")
    r = client.post("/api/portal/updates", headers=h, json={"text": "Class picnic on Friday", "audience": str(KID_D["class"])}).json()
    assert r["messages"]["queued"] >= 1
    p, _ = login(client, DUAL_PHONE, "parent")
    assert client.get("/api/portal/parent", headers=p).json()["updates"][0]["text"] == "Class picnic on Friday"
    a, _ = login(client, PARENT_A, "parent")
    assert all(u["text"] != "Class picnic on Friday" for u in client.get("/api/portal/parent", headers=a).json()["updates"])


def test_homework_to_class_parents(client):
    h, _ = login(client, TEACHER_PHONE, "teacher")
    r = client.post("/api/portal/homework", headers=h, json={"subject": "Maths", "text": "Table of 7"}).json()
    assert r["item"]["class"] == TEACHER["class"] and r["messages"]["queued"] == 1 and r["group_link"].startswith("https://wa.me/?text=")
    p, _ = login(client, DUAL_PHONE, "parent")
    kid = client.get("/api/portal/parent", headers=p).json()["children"][0]
    assert kid["homework"][0]["text"] == "Table of 7"
    assert kid["teacher_phone"] == TEACHER["phone"]  # parents can call / WhatsApp the class teacher


def test_van_gps_and_route_privacy(client):
    assert client.post("/api/van/loc/wrong?id=111&lat=14.04&lon=79.98").status_code == 403
    assert client.post("/api/van/loc/vankey?id=111&lat=14.04&lon=79.98&speed=10").json()["ok"]
    h, _ = login(client, PRINCIPAL, "principal")
    rs = client.get("/api/portal/routes", headers=h).json()["routes"]
    assert any(r["device_id"] == "111" and r["name"].startswith("Unassigned") for r in rs)
    client.post(f"/api/portal/routes/{KID_A['route']}", headers=h, json={"device_id": "111", "driver": "Ravi"})
    # a second phone after setup is kept as "Unassigned" (not rejected) so it can be linked
    assert client.post("/api/van/loc/vankey?id=999&lat=14&lon=79").json()["ok"]
    rs = client.get("/api/portal/routes", headers=h).json()
    assert any(r["device_id"] == "999" and r["id"] == "dev-999" for r in rs["routes"])
    seen = {x["id"]: x for x in rs["attempts"]}  # every attempt is visible to management, also rejected ones
    assert seen["999"]["ok"] and seen["111"]["ok"]
    client.post("/api/van/loc/wrong?id=777&lat=14&lon=79")
    # Traccar Client posting a form body (needs no extra library on Vercel)
    r = client.post("/api/van/loc/vankey", content=b"id=555&lat=14.03&lon=79.97&speed=5&batt=80",
                    headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.json()["ok"]
    assert any(x["device_id"] == "555" for x in client.get("/api/portal/routes", headers=h).json()["routes"])
    client.post("/api/van/loc/wrong?id=777&lat=14&lon=79")
    last = client.get("/api/portal/routes", headers=h).json()["attempts"][0]
    assert last["id"] == "777" and not last["ok"] and "key" in last["reason"]
    import store as _st  # start this phone fresh: the points above were seconds apart (would be an "impossible jump")
    _st.update("van:latest", lambda d: {k: v for k, v in d.items() if k != "111"}, {})
    client.post("/api/van/loc/vankey", json={"device_id": "111", "location": {
        "timestamp": "2030-01-01T00:00:00Z", "coords": {"latitude": 14.05, "longitude": 79.99, "speed": 8}}})
    import time as _t  # phone uploading its 3-week-old offline backlog must not move the van
    client.post(f"/api/van/loc/vankey?id=111&lat=13.50&lon=79.50&timestamp={int(_t.time() - 21 * 86400)}")
    a, _ = login(client, PARENT_A, "parent")
    mine = client.get("/api/portal/routes", headers=a).json()["routes"]
    assert [r["id"] for r in mine] == [KID_A["route"]] and mine[0]["position"]["lat"] == 14.05
    d, _ = login(client, OTHER_PARENT, "parent")  # other family on another route must not see it
    assert all(r["id"] != KID_A["route"] for r in client.get("/api/portal/routes", headers=d).json()["routes"])


def test_agent_answers_from_own_data(client):
    a, _ = login(client, PARENT_A, "parent")
    reply = client.post("/api/portal/chat", headers=a, json={"message": "How is my child doing?"}).json()["reply"]
    assert KID_A["name"] in reply and KID_O["name"] not in reply
    reply = client.post("/api/portal/chat", headers=a, json={"message": "where is the van?"}).json()["reply"]
    assert ROUTE_A in reply
    p, _ = login(client, PRINCIPAL, "principal")
    assert "classes marked" in client.post("/api/portal/chat", headers=p, json={"message": "today's attendance"}).json()["reply"]
    assert KID_O["name"] in client.post("/api/portal/chat", headers=p, json={"message": f"search {KID_O['id']}"}).json()["reply"]


def test_team_and_excel_import(client):
    h, _ = login(client, PRINCIPAL, "superadmin")
    assert client.post("/api/portal/team", headers=h, json={"phone": "9000011111", "name": "Office", "role": "teacher"}).status_code == 400
    xlsx = Path(SEED).with_name("SPV_Test_Students.xlsx")
    if xlsx.exists():
        r = client.post("/api/portal/import", headers=h, content=xlsx.read_bytes()).json()
        assert r["students"] == 100 and r["staff"] == 10 and r["routes"] == 3 and not r["errors"]
        p, _ = login(client, DUAL_PHONE, "parent")
        kid = client.get("/api/portal/parent", headers=p).json()["children"][0]
        assert kid["marks"]["SA1"]["Maths"] > 0


def test_admin_fee_entry_needs_principal_approval(client):
    a, _ = login(client, DUAL_PHONE, "admin")
    kid = next(x for x in json.loads(Path(SEED).read_text())["students"]
               if x["class"] == 2 and x["fee_paid"] < x["fee_total"])
    before = client.get(f"/api/portal/student/{kid['id']}", headers=a).json()["fee_paid"]
    e = client.post("/api/portal/fees/payment", headers=a, json={"student": kid["id"], "amount": 1000, "mode": "Cash"}).json()
    assert e["status"] == "pending"
    assert client.get(f"/api/portal/student/{kid['id']}", headers=a).json()["fee_paid"] == before  # not applied yet
    assert client.post(f"/api/portal/fees/entries/{e['id']}/approve", headers=a, json={}).status_code == 403
    p, _ = login(client, PRINCIPAL, "principal")
    d0 = client.get("/api/portal/dashboard", headers=p).json()["fees"]
    assert d0["pending"] >= 1
    ok = client.post(f"/api/portal/fees/entries/{e['id']}/approve", headers=p, json={}).json()
    assert ok["status"] == "approved"
    assert client.get(f"/api/portal/student/{kid['id']}", headers=p).json()["fee_paid"] == before + 1000
    d1 = client.get("/api/portal/dashboard", headers=p).json()["fees"]["collection"]["today"]
    assert d1["total"] >= 1000 and d1["modes"]["Cash"] >= 1000
    assert client.post(f"/api/portal/fees/entries/{e['id']}/approve", headers=p, json={}).status_code == 400
    e2 = client.post("/api/portal/fees/payment", headers=a, json={"student": kid["id"], "amount": 500, "mode": "UPI"}).json()
    r = client.post(f"/api/portal/fees/entries/{e2['id']}/reject", headers=p, json={"reason": "wrong amount"}).json()
    assert r["status"] == "rejected"
    assert client.get(f"/api/portal/student/{kid['id']}", headers=p).json()["fee_paid"] == before + 1000
    mine = client.get("/api/portal/fees/entries", headers=a).json()["items"]
    assert {x["status"] for x in mine} >= {"approved", "rejected"}


def test_admin_is_write_only(client):
    a, _ = login(client, DUAL_PHONE, "admin")
    assert client.post("/api/portal/team", headers=a, json={"phone": "9000011111", "name": "X", "role": "admin"}).status_code == 403
    assert client.delete(f"/api/portal/team/{TEACHER_PHONE}/teacher", headers=a).status_code == 403
    # since Dec 2026 the admin keeps the vans & drivers records (school's request), but cannot delete a van
    assert client.post("/api/portal/routes/R1", headers=a, json={"driver": "X"}).status_code == 200
    assert client.delete("/api/portal/vans/R1", headers=a).status_code == 403
    assert client.post("/api/portal/import", headers=a, content=b"x").status_code == 403
    assert client.post("/api/portal/attendance", headers=a, json={"cls": 1, "marks": {}}).status_code == 403
    assert client.get("/api/portal/team", headers=a).json()["can_assign"] is False


def test_superadmin_assigns_roles(client):
    sa, _ = login(client, PRINCIPAL, "superadmin")
    assert client.get("/api/portal/team", headers=sa).json()["can_assign"] is True
    assert client.post("/api/portal/team", headers=sa, json={"phone": "9123456780", "name": "New Admin", "role": "admin"}).json()["ok"]
    _, roles = login(client, "9123456780")
    assert roles == ["admin"]
    client.delete("/api/portal/team/9123456780/admin", headers=sa)
    assert client.post("/api/auth/otp", json={"phone": "9123456780"}).status_code == 404


def test_teacher_fee_reminder_own_class_once_a_day(client):
    t, _ = login(client, TEACHER_PHONE, "teacher")
    r = client.post(f"/api/portal/fees/remind/{KID_D['id']}", headers=t)
    assert r.status_code in (200, 400)  # 400 if this child's fee was already paid or reminded today
    if r.status_code == 200:
        assert r.json()["status"] == "queued" and "fee is pending" in r.json()["link"].lower().replace("%20", " ")
        assert "Rs" not in r.json()["link"]
        assert client.post(f"/api/portal/fees/remind/{KID_D['id']}", headers=t).status_code == 400
    assert client.post(f"/api/portal/fees/remind/{KID_O['id']}", headers=t).status_code == 400  # other class


def test_absent_message_text():
    import school
    msg = school.absent_message({"name": "Ravi", "class": 4})
    assert msg.startswith("Dear parent, your kid: Name: Ravi (Class 4) is absent today. Kindly check and do the needful.")


def test_practicals_plan_and_marking(client):
    import practicals
    weeks = practicals.all_weeks()
    assert len(weeks) == 40 and all(set(w["activities"]) == set(practicals.BANDS) for w in weeks)
    assert all(w["inspired"].startswith(("Japan", "Europe", "Netherlands", "Finland", "Germany", "Denmark",
                                         "Switzerland", "Montessori", "Estonia", "Norway")) for w in weeks)
    t, _ = login(client, TEACHER_PHONE, "teacher")
    v = client.get("/api/portal/practicals", headers=t).json()
    assert v["class"] == TEACHER["class"] and len(v["weeks"]) == 40
    client.post("/api/portal/practicals/done", headers=t, json={"no": v["current"], "note": "Done in the ground"})
    p, _ = login(client, PRINCIPAL, "principal")
    sv = client.get("/api/portal/dashboard", headers=p).json()["practicals"]
    assert sv["done_count"] >= 1
    k, _ = login(client, DUAL_PHONE, "parent")
    assert client.get("/api/portal/parent", headers=k).json()["children"][0]["practical"]["activity"]


def test_lesson_summary_without_ai_and_share(client, monkeypatch):
    for k in ("AI_GATEWAY_API_KEY", "VERCEL_OIDC_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    t, _ = login(client, TEACHER_PHONE, "teacher")
    text = ("Plants make their own food by photosynthesis. Leaves contain chlorophyll which captures sunlight. "
            "Roots absorb water from the soil. Stems carry water to the leaves. Plants release oxygen into the air.")
    r = client.post("/api/portal/lessons/summarize", headers=t, json={"subject": "Science", "text": text}).json()
    assert r["source"] == "simple" and "KEY POINTS" in r["summary"]
    img = "data:image/jpeg;base64,/9j/4AAQ"
    assert client.post("/api/portal/lessons/summarize", headers=t, json={"images": [img]}).status_code == 400
    s = client.post("/api/portal/lessons", headers=t, json={"subject": "Science", "summary": r["summary"]}).json()
    assert s["item"]["class"] == TEACHER["class"] and s["messages"]["queued"] >= 1
    k, _ = login(client, DUAL_PHONE, "parent")
    kid = client.get("/api/portal/parent", headers=k).json()["children"][0]
    assert kid["lessons"][0]["subject"] == "Science"


def test_lesson_summary_with_ai(client, monkeypatch):
    import lessons
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "test")
    seen = {}
    def fake(content, hdr):
        seen["n"] = sum(1 for c in content if c["type"] == "image_url")
        return "TITLE: Water cycle\nKEY POINTS:\n- Water evaporates"
    monkeypatch.setattr(lessons, "_call_ai", fake)
    t, _ = login(client, TEACHER_PHONE, "teacher")
    img = "data:image/jpeg;base64," + base64.b64encode(b"x" * 100).decode()
    r = client.post("/api/portal/lessons/summarize", headers=t, json={"subject": "Science", "images": [img, img]}).json()
    assert r["source"] == "ai" and seen["n"] == 2 and r["summary"].startswith("TITLE: Water cycle")


def test_fee_amounts_only_for_principal_and_admin(client):
    c, _ = login(client, PRINCIPAL, "correspondent")   # correspondent = same access as principal
    assert client.get("/api/portal/dashboard", headers=c).status_code == 200
    assert client.get("/api/portal/fees/entries", headers=c).status_code == 200
    assert "balance" in client.get(f"/api/portal/search?q={KID_O['id']}", headers=c).json()["results"][0]
    t, _ = login(client, TEACHER_PHONE, "teacher")
    kids = client.get("/api/portal/class", headers=t).json()["students"]
    assert all("balance" not in k and "fee_total" not in k and "fee_due" in k for k in kids)
    assert all(m["kind"] != "fee" for m in client.get("/api/portal/outbox", headers=t).json()["items"])
    p, _ = login(client, PRINCIPAL, "principal")
    assert "balance" in client.get(f"/api/portal/search?q={KID_O['id']}", headers=p).json()["results"][0]
    a, _ = login(client, DUAL_PHONE, "admin")
    assert client.get("/api/portal/dashboard", headers=a).status_code == 200
    k, _ = login(client, DUAL_PHONE, "parent")
    assert "fee_total" in client.get("/api/portal/parent", headers=k).json()["children"][0]  # own child's fees


def test_teacher_reminder_has_no_amount():
    import school
    s = {"name": "Ravi", "class": 4, "fee_total": 20000, "fee_paid": 5000}
    assert "Rs" not in school.fee_note(s) and "pending" in school.fee_note(s)


def test_admin_only_from_approved_office_device(client, monkeypatch):
    a, _ = login(client, DUAL_PHONE, "admin")          # this device was approved by the principal
    other = dict(a, **{"X-Device": "home-phone-" + "b" * 30})
    r = client.get("/api/portal/team", headers=other)
    assert r.status_code == 403 and "not yet approved" in r.json()["detail"]
    assert client.get("/api/portal/team", headers=dict(a, **{"X-Device": ""})).status_code == 403
    import auth, store
    dev = auth.device_ref(other["X-Device"], DUAL_PHONE)
    p, _ = login(client, PRINCIPAL, "principal")
    listed = client.get("/api/portal/devices", headers=p).json()["items"]
    assert any(d["id"] == dev and d["status"] == "pending" and "h" not in d for d in listed)
    assert client.get("/api/portal/devices", headers=a).status_code == 403   # admin cannot approve itself
    mine = auth.device_ref(a["X-Device"], DUAL_PHONE)
    rv = client.post(f"/api/portal/devices/{mine}/revoke", headers=p)
    assert rv.status_code == 200, rv.text
    assert "removed" in client.get("/api/portal/team", headers=a).json()["detail"]
    client.post(f"/api/portal/devices/{mine}/approve", headers=p)
    assert client.get("/api/portal/team", headers=a).status_code == 200
    # other roles are not tied to a device
    k, _ = login(client, DUAL_PHONE, "parent")
    assert client.get("/api/portal/parent", headers=dict(k, **{"X-Device": ""})).status_code == 200


def test_admin_only_from_office_internet(client, monkeypatch):
    a, _ = login(client, DUAL_PHONE, "admin")
    monkeypatch.setenv("OFFICE_IPS", "49.204.10.0/24")
    assert client.get("/api/portal/team", headers=dict(a, **{"X-Forwarded-For": "49.204.10.25"})).status_code == 200
    r = client.get("/api/portal/team", headers=dict(a, **{"X-Forwarded-For": "106.200.1.9"}))
    assert r.status_code == 403 and "office internet" in r.json()["detail"]


def test_admin_needs_passkey_on_approved_device(client, monkeypatch):
    a, _ = login(client, DUAL_PHONE, "admin")          # approved device, passkey switched off in tests
    monkeypatch.setenv("ADMIN_PASSKEY", "true")
    r = client.get("/api/portal/team", headers=a)
    assert r.status_code == 403 and r.json()["detail"].startswith("[passkey-setup]")
    o = client.post("/api/portal/passkey/register/options", headers=a).json()
    assert o["challenge"] and o["rp"]["id"] == "testserver" and o["authenticatorSelection"]["userVerification"] == "required"
    other = dict(a, **{"X-Device": "home-phone-" + "c" * 30})
    assert client.post("/api/portal/passkey/register/options", headers=other).status_code == 403
    bad = client.post("/api/portal/passkey/register/verify", headers=a, json={"credential": {"id": "x"}})
    assert bad.status_code == 400
    p, _ = login(client, PRINCIPAL, "principal")
    assert client.get("/api/portal/dashboard", headers=p).status_code == 200   # other roles unaffected


def _sign(body: bytes) -> str:
    import hashlib, hmac
    return "sha256=" + hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()


def _wa_msg(sender, text):
    return json.dumps({"entry": [{"changes": [{"value": {"messages": [
        {"from": "91" + sender, "type": "text", "text": {"body": text}}]}}]}]}).encode()


def test_free_whatsapp_login(client, monkeypatch):
    monkeypatch.setenv("WA_LOGIN_NUMBER", "919000012345")
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "app-secret")
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "vt")
    assert client.get("/api/auth/config").json()["wa_login"] is True
    assert client.get("/api/whatsapp/webhook?hub.mode=subscribe&hub.verify_token=vt&hub.challenge=42").text == "42"
    assert client.get("/api/whatsapp/webhook?hub.mode=subscribe&hub.verify_token=no&hub.challenge=42").status_code == 403
    import store
    store.delete(f"wal_last:{PARENT_A}")
    r = client.post("/api/auth/wa/start", json={"phone": PARENT_A}).json()
    assert r["link"].startswith("https://wa.me/919000012345?text=LOGIN%20SPV%20") and len(r["code"]) == 6
    assert client.get(f"/api/auth/wa/status?poll={r['poll']}").json()["status"] == "pending"
    good = _wa_msg(PARENT_A, r["text"])
    assert client.post("/api/whatsapp/webhook", content=good, headers={"X-Hub-Signature-256": "sha256=00"}).status_code == 401
    wrong = _wa_msg(OTHER_PARENT, r["text"])                  # someone else sends the code
    assert client.post("/api/whatsapp/webhook", content=wrong, headers={"X-Hub-Signature-256": _sign(wrong)}).json()["verified"] == 0
    assert client.get(f"/api/auth/wa/status?poll={r['poll']}").json()["status"] == "pending"
    assert client.get("/api/auth/wa/status?poll=guess").json()["status"] == "expired"
    assert client.post("/api/whatsapp/webhook", content=good, headers={"X-Hub-Signature-256": _sign(good)}).json()["verified"] == 1
    st = client.get(f"/api/auth/wa/status?poll={r['poll']}").json()
    assert st["status"] == "verified" and st["phone"] == PARENT_A and st["token"]
    assert client.get(f"/api/auth/wa/status?poll={r['poll']}").json()["status"] == "expired"   # one-time
    h = {"Authorization": f"Bearer {st['token']}", "X-Role": "parent"}
    assert client.get("/api/portal/parent", headers=h).json()["children"][0]["name"] == KID_A["name"]
    assert client.post("/api/auth/wa/start", json={"phone": "9000000001"}).status_code == 404


def test_sessions_last_a_year():
    import auth, base64, json as j
    t = auth.make_token("9876543210")
    body = j.loads(base64.urlsafe_b64decode(t.split(".")[0] + "=="))
    import time
    assert body["exp"] - time.time() > 360 * 86400


def test_bus_stops_and_student_area_stop_and_parent_eta(client):
    a, _ = login(client, DUAL_PHONE, "admin")
    rid = KID_A["route"]
    r = client.put(f"/api/portal/routes/{rid}/stops", headers=a, json={"stops": [
        {"name": "School gate", "lat": 14.0400, "lon": 79.9800},
        {"name": "NCR Nagar", "lat": 14.0600, "lon": 79.9900}]}).json()
    # the admin can't delete: the old stops stay until the super admin approves their removal
    old = [x for x in r["stops"] if x["name"] not in ("School gate", "NCR Nagar")]
    assert [s["name"] for s in r["stops"]][:2] == ["School gate", "NCR Nagar"] and old and r["held_for_approval"]
    sa, _ = login(client, PRINCIPAL, "superadmin")
    req = next(x for x in client.get("/api/portal/delete-requests", headers=sa).json()["items"]
               if x["kind"] == "stops" and x["status"] == "pending")
    assert client.post(f"/api/portal/delete-requests/{req['id']}", headers=sa, json={"approve": True}).json()["status"] == "approved"
    r = next(x for x in client.get("/api/portal/routes", headers=sa).json()["routes"] if x["id"] == rid)
    assert [s["name"] for s in r["stops"]] == ["School gate", "NCR Nagar"] and r["stops"][1]["id"]
    stop_id = r["stops"][1]["id"]
    t, _ = login(client, TEACHER_PHONE, "teacher")
    assert client.put(f"/api/portal/routes/{rid}/stops", headers=t, json={"stops": []}).status_code == 403
    e = client.put(f"/api/portal/students/{KID_A['id']}", headers=a,
                   json={"area": "NCR Nagar", "route": rid, "stop": stop_id}).json()
    assert e["area"] == "NCR Nagar" and e["stop_name"] == "NCR Nagar"
    assert client.put(f"/api/portal/students/{KID_A['id']}", headers=a, json={"stop": "s999"}).status_code == 400
    # van near the stop -> parent sees distance and minutes
    import van
    dev = next(x for x in client.get("/api/portal/routes", headers=a).json()["routes"] if x["id"] == rid).get("device_id") or "eta-dev"
    p, _ = login(client, PRINCIPAL, "principal")
    client.post(f"/api/portal/routes/{rid}", headers=p, json={"device_id": dev})
    assert client.post(f"/api/van/loc/vankey?id={dev}&lat=14.0500&lon=79.9850&speed=10").json()["ok"]
    k, _ = login(client, PARENT_A, "parent")
    kid = client.get("/api/portal/parent", headers=k).json()["children"][0]
    assert kid["my_stop"]["name"] == "NCR Nagar" and kid["van_eta"]["km"] > 0 and kid["van_eta"]["minutes"] >= 1
    d = client.get("/api/portal/dashboard", headers=p).json()
    assert any(f["id"] == rid and f["live"] and f["students"] >= 1 for f in d["fleet"])


def test_student_database_edit_permissions(client):
    a, _ = login(client, DUAL_PHONE, "admin")
    assert client.put(f"/api/portal/students/{KID_O['id']}", headers=a, json={"fee_total": 1}).status_code == 400
    new = client.post("/api/portal/students", headers=a, json={"id": "SPV9901", "name": "New Child", "cls": 4,
                                                             "parent": "Test Parent", "phone": "9876500011",
                                                             "area": "Vidyanagar"}).json()
    assert new["id"] == "SPV9901" and new["class"] == 4 and new["area"] == "Vidyanagar"
    assert client.post("/api/portal/students", headers=a, json={"id": "SPV9901", "name": "Dup", "cls": 4,
                                                              "phone": "9876500011"}).status_code == 400
    assert client.post("/api/portal/students", headers=a, json={"id": "SPV9902", "name": "Bad", "cls": 4,
                                                              "phone": "12345"}).status_code == 400
    assert client.delete("/api/portal/students/SPV9901", headers=a).status_code == 403
    t, _ = login(client, TEACHER_PHONE, "teacher")
    assert client.put(f"/api/portal/students/{KID_O['id']}", headers=t, json={"area": "X"}).status_code == 403
    assert client.get("/api/portal/students", headers=t).status_code == 403
    p, _ = login(client, PRINCIPAL, "principal")
    fee = client.put("/api/portal/students/SPV9901", headers=p, json={"fee_total": 21000}).json()
    assert fee["fee_total"] == 21000
    lst = client.get("/api/portal/students?cls=4&q=new child", headers=p).json()
    assert lst["items"][0]["id"] == "SPV9901" and lst["can_delete"] is True
    assert client.delete("/api/portal/students/SPV9901", headers=p).json()["ok"]
    _, roles = login(client, "9876500011") if False else (None, None)
    assert client.post("/api/auth/otp", json={"phone": "9876500011"}).status_code == 404


def test_van_phone_ids_ignore_case_and_startup_message(client):
    import school
    import store
    store.delete(school._VAN_FIX[0])  # other tests changed the phones; re-apply the school's list
    h, _ = login(client, PRINCIPAL, "principal")
    rs = client.get("/api/portal/routes", headers=h).json()["routes"]
    by_no = {r["name"].split("·")[0].strip(): r for r in rs if not r["id"].startswith("dev-")}
    assert by_no["Route 1"]["device_id"] == "kota route 1"          # school's phone list, applied once
    assert by_no["Route 3"]["device_id"] == "vakadu route 3"
    # Traccar start-up message (no location) is fine, not "rejected"
    r = client.post("/api/van/loc/vankey", content=b"id=Vakadu%20route%203&notificationToken=abc",
                    headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 200
    # capitals / extra spaces in the phone's identifier still match the route
    client.post("/api/van/loc/vankey", content=b"id=Vakadu%20%20Route%203&lat=14.02&lon=79.95&speed=3",
                headers={"Content-Type": "application/x-www-form-urlencoded"})
    r3 = next(r for r in client.get("/api/portal/routes", headers=h).json()["routes"] if r["id"] == by_no["Route 3"]["id"])
    assert r3["live"] and r3["position"]["lat"] == 14.02
    # linking a phone to one route removes it from any other route
    client.post(f"/api/portal/routes/{by_no['Route 1']['id']}", headers=h, json={"device_id": "Vakadu route 3"})
    ids = {r["id"]: r["device_id"] for r in client.get("/api/portal/routes", headers=h).json()["routes"]}
    assert ids[by_no["Route 1"]["id"]] == "vakadu route 3" and ids[by_no["Route 3"]["id"]] == ""


def test_van_place_name_and_nearest_stop(client, monkeypatch):
    import io
    import json as _j
    import urllib.request
    import van
    calls = []

    def fake_open(req, timeout=0):
        url = req if isinstance(req, str) else req.full_url
        calls.append(url)
        if "googleapis" in url:
            return io.BytesIO(_j.dumps({"status": "OK", "results": [
                {"types": ["establishment", "point_of_interest"], "address_components": [
                    {"long_name": "Extra Mart Hyper Market", "types": ["establishment", "point_of_interest"]}]},
                {"types": ["route"], "address_components": [
                    {"long_name": "NCR Nagar Rd", "types": ["route"]},
                    {"long_name": "NCR Nagar", "types": ["sublocality_level_1", "sublocality"]},
                    {"long_name": "Kota", "types": ["locality"]}]}]}).encode())
        assert "SPV-School-Portal" in req.get_header("User-agent")  # OpenStreetMap requires a real app name
        return io.BytesIO(_j.dumps({"name": "", "category": "highway", "address": {
            "road": "NCR Nagar Road", "suburb": "Vidyanagar", "town": "Kota"}}).encode())
    monkeypatch.setenv("GEOCODE", "on")
    monkeypatch.setattr(urllib.request, "urlopen", fake_open)
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    assert van.place_name(14.0391, 79.9712) == "NCR Nagar Road, Vidyanagar, Kota"
    assert van.place_name(14.03912, 79.97118) == "NCR Nagar Road, Vidyanagar, Kota" and len(calls) == 1  # cached
    # OpenStreetMap landmark
    assert van._format_place({"road": "SH377", "town": "Kota"}, "Extra Mart", "shop") == "near Extra Mart, SH377, Kota"
    # Google, when the school adds a key: real Indian street names + landmark
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test-key")
    assert van.place_name(14.0500, 79.9900, "van-g") == "near Extra Mart Hyper Market, NCR Nagar Rd, Kota"
    n = len(calls)
    assert van.place_name(14.05002, 79.99003, "van-g").startswith("near Extra Mart")  # moved 3 m: no new lookup
    assert len(calls) == n
    # Ola Maps (Indian street data, prepaid - no card auto-debit)
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY")
    monkeypatch.setenv("OLA_MAPS_API_KEY", "ola-test")
    seen = []

    def ola_open(req, timeout=0):
        seen.append(req.full_url)
        return io.BytesIO(_j.dumps({"status": "ok", "results": [{
            "formatted_address": "NCR Nagar 2 Main Rd, NCR Nagar, Kota, Andhra Pradesh 524411, India",
            "types": ["route"], "address_components": [
                {"long_name": "NCR Nagar 2 Main Rd", "types": ["route"]},
                {"long_name": "NCR Nagar", "types": ["sublocality"]},
                {"long_name": "Kota", "types": ["locality"]}]}]}).encode())
    monkeypatch.setattr(urllib.request, "urlopen", ola_open)
    assert van.place_name(14.0611, 79.9811, "van-o") == "NCR Nagar 2 Main Rd, Kota"
    assert "api.olamaps.io" in seen[0] and "api_key=ola-test" in seen[0]
    assert van._format_google([{"formatted_address": "Gandhi Rd, Kota, Andhra Pradesh, India"}]) == "Gandhi Rd, Kota"
    # lane name only in the full address line / name -> still shown ("3rd Street, NCR Nagar, Kota")
    ola_lane = [{"name": "", "formatted_address": "3rd Street, NCR Nagar, Kota, Andhra Pradesh 524411, India",
                 "types": ["sublocality"], "address_components": [
                     {"long_name": "NCR Nagar", "types": ["sublocality"]},
                     {"long_name": "Kota", "types": ["locality"]}]}]
    assert van._format_google(ola_lane) == "3rd Street, NCR Nagar, Kota"
    ola_locality_only = [{"formatted_address": "NCR Nagar, Kota, Andhra Pradesh 524411, India",
                          "address_components": [{"long_name": "NCR Nagar", "types": ["locality"]},
                                                 {"long_name": "Kota", "types": ["administrative_area_level_3"]}]},
                         {"name": "Third Street", "formatted_address": "Third Street, NCR Nagar, Kota",
                          "address_components": []}]
    assert van._format_google(ola_locality_only) == "Third Street, NCR Nagar, Kota"
    # real Ola reply for NCR Nagar, Kota (15 Dec 2026): nearest POI first, then the road
    C = lambda sub: [{"long_name": "India", "types": ["country"]}, {"long_name": "Kota", "types": ["administrative_area_level_3"]},
                     {"long_name": "Kota", "types": ["locality"]}, {"long_name": sub, "types": ["sublocality"]}]
    real = [{"name": "SBI ATM", "formatted_address": "SBI ATM, Village Mandal, Vidyanagar, Kota, Andhra Pradesh, 524411, India",
             "address_components": C("Thurpukandriga")},
            {"name": "NCR Nagar Rd", "formatted_address": "NCR Nagar Rd, Kota, Andhra Pradesh, 524413, India",
             "address_components": C("NCR Nagar")},
            {"name": "Children's Hospital", "formatted_address": "Children's Hospital, NCR Nagar Rd, Kota, Andhra Pradesh, 524413, India",
             "address_components": C("NCR Nagar")}]
    assert van._format_google(real) == "near SBI ATM, NCR Nagar Rd, Kota"
    only_area = [{"name": "Kota", "formatted_address": "Kota, Andhra Pradesh, 524413, India", "address_components": C("Thurpukandriga")},
                 {"name": "Shine Dental Clinic", "formatted_address": "Shine Dental Clinic, Kota Byp Rd, Kota, Andhra Pradesh, 524413, India",
                  "address_components": C("Thurpukandriga")}]
    assert van._format_google(only_area) == "near Shine Dental Clinic, Thurpukandriga, Kota"
    st = van.nearest_stop({"lat": 14.0391, "lon": 79.9712},
                          [{"name": "Far", "lat": 14.20, "lon": 79.90}, {"name": "NCR Nagar", "lat": 14.0400, "lon": 79.9712}])
    assert st["name"] == "NCR Nagar" and 50 < st["m"] < 150

def test_van_states_and_rough_fix_skipped():
    import time as _t
    import van
    now = _t.time()
    assert van._state({"ts": now - 20, "kmh": 25}, now)[0] == "moving"
    assert van._state({"ts": now - 20, "kmh": 0}, now)[0] == "stopped"
    assert van._state({"ts": now - 600, "kmh": 0}, now)[0] == "idle"        # parked / phone idle, not "offline"
    assert van._state({"ts": now - 3600, "kmh": 0}, now)[0] == "offline"
    van.save_point({"id": "acc-test", "lat": 14.04, "lon": 79.98, "ts": now - 30, "kmh": 10, "acc": 8})
    assert van.save_point({"id": "acc-test", "lat": 14.09, "lon": 79.90, "ts": now, "kmh": None, "acc": 900}).startswith("rough")
    assert van.save_point({"id": "acc-test", "lat": 14.0410, "lon": 79.98, "ts": now, "kmh": None, "acc": 10}) == "ok"
    import store
    assert store.get("van:latest")["acc-test"]["kmh"] > 5   # speed worked out from the two points


def test_rough_position_keeps_gps_point_but_phone_stays_live():
    import time as _t
    import store
    import van
    now = _t.time()
    van.save_point({"id": "gps-a", "lat": 14.0400, "lon": 79.9800, "ts": now - 60, "kmh": 0, "acc": 9})
    van.save_point({"id": "gps-a", "lat": 14.0450, "lon": 79.9850, "ts": now, "kmh": 0, "acc": 432})
    cur = store.get("van:latest")["gps-a"]
    assert (cur["lat"], cur["lon"]) == (14.04, 79.98) and cur["ts"] == now  # good point kept, phone still fresh
    # a phone that only ever has rough fixes is shown, marked approximate
    van.save_point({"id": "gps-b", "lat": 14.05, "lon": 79.99, "ts": now, "kmh": 0, "acc": 432})
    pos = van._pos(store.get("van:latest")["gps-b"], now, "gps-b")
    assert pos["rough"] and pos["acc"] == 432


def test_heartbeat_without_location_is_accepted_so_the_phone_queue_moves(client):
    import time as _t
    form = {"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}
    # weeks-old saved heartbeat (real Traccar body): must be 200, or Traccar resends it forever
    r = client.post("/api/van/loc/vankey", content=b"id=kota+route+1&timestamp=1795835019&batt=7&charge=true", headers=form)
    assert r.status_code == 200
    # fresh heartbeat: phone on, no GPS fix yet -> shown on the route card
    r = client.post("/api/van/loc/vankey", content=f"id=Hb+Phone&timestamp={int(_t.time())}&batt=15&charge=false".encode(), headers=form)
    assert r.status_code == 200
    h, _ = login(client, PRINCIPAL, "principal")
    rid = next(r["id"] for r in client.get("/api/portal/routes", headers=h).json()["routes"] if not r["id"].startswith("dev-"))
    client.post(f"/api/portal/routes/{rid}", headers=h, json={"device_id": "hb phone"})
    card = next(r for r in client.get("/api/portal/routes", headers=h).json()["routes"] if r["id"] == rid)
    assert card["phone_on"]["battery"] == 15 and card["phone_on"]["charging"] is False


def test_driver_trip_mode(client):
    """Driver logs in with the mobile saved on the route, starts a trip, the page sends GPS, parents see it."""
    h, _ = login(client, PRINCIPAL, "principal")
    rs = [r for r in client.get("/api/portal/routes", headers=h).json()["routes"] if not r["id"].startswith("dev-")]
    rid, other = rs[0]["id"], rs[1]["id"]
    client.post(f"/api/portal/routes/{rid}", headers=h, json={"driver": "Ravi", "driver_phone": "9876500011"})
    d, roles = login(client, "9876500011", "driver")
    assert roles == ["driver"]
    me = client.get("/api/portal/me", headers=d).json()
    assert me["active"]["role"] == "driver" and me["roles"][0]["routes"] == [rid]
    assert client.get("/api/portal/dashboard", headers=d).status_code == 403          # driver sees nothing else
    assert client.post("/api/portal/trip/start", headers=d, json={"route": other}).status_code == 403
    # no trip yet: phone is told to stop
    assert client.post("/api/portal/trip/loc", headers=d, json={"route": rid, "lat": 14.04, "lon": 79.98}).json()["trip"] is False
    assert client.post("/api/portal/trip/start", headers=d, json={"route": rid}).json()["ok"]
    r = client.post("/api/portal/trip/loc", headers=d,
                    json={"route": rid, "lat": 14.0412, "lon": 79.9811, "acc": 6, "speed": 8.3, "battery": 64}).json()
    assert r["trip"] and r["saved"] == "ok"
    card = next(x for x in client.get("/api/portal/routes", headers=h).json()["routes"] if x["id"] == rid)
    assert card["live"] and card["position"]["lat"] == 14.0412 and round(card["position"]["kmh"]) == 30
    assert card["trip"] and card["trip"]["silent"] is False
    assert client.post("/api/portal/trip/stop", headers=d, json={"route": rid}).json()["ok"]
    assert client.post("/api/portal/trip/loc", headers=d, json={"route": rid, "lat": 14.05, "lon": 79.99}).json()["trip"] is False


def test_vans_and_drivers_management(client):
    import school
    a, _ = login(client, DUAL_PHONE, "admin")
    p, _ = login(client, PRINCIPAL, "principal")
    t, _ = login(client, TEACHER_PHONE, "teacher")
    assert client.get("/api/portal/vans", headers=t).status_code == 403
    d = client.get("/api/portal/vans", headers=a).json()
    assert d["vans"] and d["can_delete"] is False
    rid = d["vans"][0]["id"]
    r = client.put(f"/api/portal/vans/{rid}", headers=a, json={
        "van_no": "ap 39 ab 1234", "seats": 26, "driver": "Ravi", "driver_phone": "9876500022",
        "attender": "Lakshmi", "insurance_expiry": "2000-01-01"})
    assert r.status_code == 200 and r.json()["van_no"] == "AP 39 AB 1234"
    assert client.put(f"/api/portal/vans/{rid}", headers=a, json={"driver_phone": "123"}).status_code == 400
    assert client.put(f"/api/portal/vans/{rid}", headers=a, json={"fitness_expiry": "31-03-2027"}).status_code == 400
    al = client.get("/api/portal/dashboard", headers=p).json()["van_alerts"]
    assert any(x["route"] == rid and x["what"] == "Insurance" and x["days_left"] < 0 for x in al)
    new = client.post("/api/portal/vans", headers=a, json={"name": "Route 9 · Test", "van_no": "AP39 X 1"}).json()
    assert new["id"].startswith("R") and new["name"] == "Route 9 · Test"
    assert client.delete(f"/api/portal/vans/{new['id']}", headers=a).status_code == 403   # admin can't delete
    assert client.delete(f"/api/portal/vans/{rid}", headers=p).status_code == 400         # students use it
    assert client.delete(f"/api/portal/vans/{new['id']}", headers=p).json()["ok"]
    # the driver saved here can log in to SPV-Van
    _, roles = login(client, "9876500022")
    assert "driver" in roles
    school.save_van(rid, {"insurance_expiry": ""})


def test_homework_goes_to_parent_phones_as_free_push(client, monkeypatch):
    import push
    sent = []
    monkeypatch.setenv("PUSH", "on")
    monkeypatch.setattr(push, "_one", lambda sub, data, pem: sent.append((sub["endpoint"], data)) or "sent")
    assert len(client.get("/api/push/key").json()["key"]) > 80          # server made its own keys
    p, _ = login(client, DUAL_PHONE, "parent")          # this parent's child is in TEACHER's class
    sub = {"endpoint": "https://fcm.googleapis.com/fcm/send/test-1", "keys": {"p256dh": "x" * 20, "auth": "y" * 8}}
    assert client.post("/api/portal/push", headers=p, json={"subscription": sub}).json()["devices"] == 1
    assert client.post("/api/portal/push", headers=p, json={"subscription": {"endpoint": "http://bad"}}).status_code == 400
    assert client.get("/api/portal/me", headers=p).json()["push_devices"] == 1
    sent.clear()
    t, _ = login(client, TEACHER_PHONE, "teacher")
    cls = TEACHER["class"]
    r = client.post("/api/portal/homework", headers=t, json={"cls": cls, "subject": "Maths", "text": "Page 12, sums 1-5"})
    assert r.status_code == 200, r.text
    assert any("Page 12" in d and "Homework" in d for _, d in sent)
    # a dead subscription is removed automatically
    monkeypatch.setattr(push, "_one", lambda sub, data, pem: "gone")
    push.send_many([(DUAL_PHONE, "update", "x")])
    assert push.count(DUAL_PHONE) == 0


def test_front_desk_enquiries_visits_and_appointments(client, monkeypatch):
    from datetime import date, timedelta
    import push
    day = date.today() + timedelta(days=3)
    if day.weekday() == 6:
        day += timedelta(days=1)
    # website visitor: admission enquiry + school visit (no login)
    r = client.post("/api/public/frontdesk", json={"kind": "admission", "name": "Visitor One", "phone": "9876511111",
                                                    "child": "Kid", "cls": "Class 1 – 5", "msg": "Fees?"})
    assert r.status_code == 200 and r.json()["kind"] == "Admission enquiry"
    assert client.post("/api/public/frontdesk", json={"kind": "visit", "name": "V", "phone": "9876511111"}).status_code == 400  # needs date
    assert client.post("/api/public/frontdesk", json={"kind": "visit", "name": "Vis", "phone": "123", "date": str(day)}).status_code == 400
    assert client.post("/api/public/frontdesk", json={"kind": "visit", "name": "Bot", "phone": "9876511112",
                                                      "date": str(day), "website": "spam"}).status_code == 400
    # parent books a meeting with the principal from the portal
    sent = []
    monkeypatch.setattr(push, "_one", lambda sub, data, pem: sent.append(data) or "sent")
    p, _ = login(client, PARENT_A, "parent")
    client.post("/api/portal/push", headers=p, json={"subscription": {"endpoint": "https://fcm.googleapis.com/x9",
                                                                        "keys": {"p256dh": "a" * 20, "auth": "b" * 8}}})
    r = client.post("/api/portal/frontdesk", headers=p, json={"kind": "principal", "date": str(day), "slot": "Morning 9–11",
                                                             "msg": "About maths"})
    assert r.status_code == 200, r.text
    fid = r.json()["id"]
    assert client.get("/api/portal/parent", headers=p).json()["appointments"][0]["status"] == "new"
    # office sees and confirms; parent gets a phone alert
    t, _ = login(client, TEACHER_PHONE, "teacher")
    assert client.get("/api/portal/frontdesk", headers=t).status_code == 403
    pr, _ = login(client, PRINCIPAL, "principal")
    lst = client.get("/api/portal/frontdesk", headers=pr).json()
    assert lst["counts"]["new"] >= 2 and any(x["id"] == fid for x in lst["items"])
    sent.clear()
    assert client.post(f"/api/portal/frontdesk/{fid}", headers=pr, json={"status": "confirmed", "note": "Room 2"}).json()["status"] == "confirmed"
    assert any("CONFIRMED" in d for d in sent)
    assert client.get("/api/portal/dashboard", headers=pr).json()["frontdesk"]["confirmed"] >= 1
    push.unsubscribe(PARENT_A)


def test_website_content_editing(client):
    a, _ = login(client, DUAL_PHONE, "admin")
    pr, _ = login(client, PRINCIPAL, "principal")
    assert client.get("/api/portal/site", headers=pr).status_code == 403      # admin and super admin only
    pub = client.get("/api/public/site").json()
    assert not pub["facts"].get("register_no") and "by" not in pub  # no fake default number
    r = client.put("/api/portal/site", headers=a, json={
        "text": {"teaching.2": "Our new heading <script>x</script>", "hero.title": "Learn.\\nGrow *together*."},
        "facts": {"phone": "08624 000000", "register_no": "SPV/AP/2027"},
        "hidden": ["voice", "nonsense"], "notice": {"on": True, "text": "Admissions open for 2027-28"}})
    assert r.status_code == 200, r.text
    pub = client.get("/api/public/site").json()
    assert pub["text"]["teaching.2"].startswith("Our new heading")      # stored as text; the page uses textContent
    assert pub["hidden"] == ["voice"] and pub["notice"]["on"] and pub["facts"]["register_no"] == "SPV/AP/2027"
    assert client.put("/api/portal/site", headers=a, json={"text": {"../x": "a"}}).status_code == 400
    assert client.put("/api/portal/site", headers=a, json={"text": {"teaching.2": "x" * 2000}}).status_code == 400
    # empty = back to the original; undo restores the previous version
    client.put("/api/portal/site", headers=a, json={"text": {"teaching.2": ""}})
    assert "teaching.2" not in client.get("/api/public/site").json()["text"]
    h = client.get("/api/portal/site", headers=a).json()["history"]
    client.post("/api/portal/site/undo/0", headers=a)
    assert client.get("/api/public/site").json()["text"]["teaching.2"].startswith("Our new heading")


def test_bulk_upload_students_parents_teachers(client):
    import io
    import openpyxl
    import school
    a, _ = login(client, DUAL_PHONE, "admin")
    sa, _ = login(client, PRINCIPAL, "principal")
    t, _ = login(client, TEACHER_PHONE, "teacher")

    def xlsx(rows):
        wb = openpyxl.Workbook()
        for r in rows:
            wb.active.append(r)
        b = io.BytesIO(); wb.save(b); return b.getvalue()

    up = lambda h, q, data, name="f.xlsx": client.post(f"/api/portal/upload?{q}", headers=h | {"X-Filename": name}, content=data)
    assert up(t, "kind=students&cls=4", b"x").status_code == 403
    # template for class 4 is pre-filled with the current class list
    tpl = client.get("/api/portal/upload/template?kind=students&cls=4", headers=a)
    wb = openpyxl.load_workbook(io.BytesIO(tpl.content))
    rows = list(wb.active.iter_rows(values_only=True))
    assert rows[0][0] == "Admission No" and len(rows) - 1 == len(school.class_students(4))
    same = up(a, "kind=students&cls=4", tpl.content).json()            # unchanged list = nothing to change
    assert same["updated_count"] == 0 and same["added_count"] == 0 and same["unchanged"] == len(rows) - 1
    first = rows[1]
    data = xlsx([["Adm No", "Name of the Student", "Section", "Sex", "Father Name", "Mobile", "Village", "Annual Fee"],
                 ["NEW401", "Kiran Kumar", "A", "Boy", "Ravi", "9876533301", "Vidyanagar", "25000"],
                 [first[0], first[1] + " K", "A", "Girl", first[5], first[6], "Kota", ""],
                 ["", "No Id", "A", "", "X", "9876533302", "", ""],
                 ["NEW402", "Bad Phone", "A", "", "X", "12345", "", ""],
                 ["NEW403", "Wrong Class", "A", "", "X", "9876533303", "", ""]])
    # preview changes nothing
    pv = up(a, "kind=students&cls=4", data).json()
    assert pv["applied"] is False and pv["added_count"] == 2 and pv["updated_count"] == 1 and len(pv["errors"]) == 2
    assert not any(s["id"] == "NEW401" for s in school.students())
    # admin applies: fee column ignored for admin, replace not allowed for admin
    assert up(a, "kind=students&cls=4&replace=1&apply=1", data).status_code == 400
    r = up(a, "kind=students&cls=4&apply=1", data).json()
    assert r["applied"]
    k = next(s for s in school.students() if s["id"] == "NEW401")
    assert k["class"] == 4 and k["gender"] == "M" and k["fee_total"] == 0 and k["area"] == "Vidyanagar"
    # parents sheet (CSV) updates parent details only
    csv = "Admission No,Parent Name,Parent Mobile\nNEW401,Ravi Teja,9876533399\nNOPE,X,9876533398\n".encode()
    r = up(a, "kind=parents&apply=1", csv, "parents.csv").json()
    assert r["updated_count"] == 1 and len(r["errors"]) == 1
    assert next(s for s in school.students() if s["id"] == "NEW401")["phone"] == "9876533399"
    # teachers: new class teacher replaces the old one for that class; can then log in
    r = up(a, "kind=teachers&apply=1", xlsx([["Teacher Name", "Mobile", "Class Teacher Of", "Subject"],
                                             ["Sunitha", "9876533311", 9, "Maths"], ["Bad", "12", 3, ""]])).json()
    assert r["added"] and "Class 9" in r["added"][0] and len(r["errors"]) == 1
    assert school.class_teacher(9)["name"] == "Sunitha"
    _, roles = login(client, "9876533311")
    assert "teacher" in roles
    # principal may replace a class: students missing from the file are removed
    r = up(sa, "kind=students&cls=4&replace=1", xlsx([["Admission No", "Student Name", "Parent Mobile"],
                                                      ["NEW401", "Kiran Kumar", "9876533399"]])).json()
    assert r["removed_count"] == len(school.class_students(4)) - 1 and r["applied"] is False



def test_otp_cannot_be_brute_forced_in_parallel_or_by_resending(client, monkeypatch):
    """Review C1: 20 parallel wrong guesses must all be counted; resending must not reset the hourly limit."""
    from concurrent.futures import ThreadPoolExecutor
    import store
    monkeypatch.setenv("OTP_TRIES_PER_PHONE_HOUR", "10")
    phone = PARENT_A
    store.delete(f"otp:{phone}")
    client.post("/api/auth/otp", json={"phone": phone})
    with ThreadPoolExecutor(8) as ex:
        codes = list(ex.map(lambda i: client.post("/api/auth/verify", json={"phone": phone, "code": f"{i:06d}"}).status_code,
                            range(20)))
    assert codes.count(429) >= 10                      # only 10 attempts per hour, counted atomically
    store.delete(f"otp:{phone}")
    r = client.post("/api/auth/otp", json={"phone": phone}).json()
    assert client.post("/api/auth/verify", json={"phone": phone, "code": r.get("dev_code", "000000")}).status_code == 429


def test_parallel_fee_approval_counts_once_and_import_keeps_payments(client):
    """Review H1 + H4: two people approving the same entry add the payment once; a re-import keeps it."""
    from concurrent.futures import ThreadPoolExecutor
    import school
    s = next(x for x in school.students() if school.balance(x) >= 500)
    before = int(s["fee_paid"])
    e = school.submit_fee_entry(s["id"], 500, "Cash", "", "9876543001", "Office")
    with pytest.raises(ValueError):  # pending entries count against the balance
        school.submit_fee_entry(s["id"], school.balance(s) - 499, "Cash", "", "9876543001", "Office")

    def go(_):
        try:
            return school.decide_fee_entry(e["id"], True, "9876543001", "Principal")["status"]
        except ValueError:
            return "refused"
    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(go, range(6)))
    assert res.count("approved") == 1
    after = school.student(s["id"])
    assert after["fee_paid"] == before + 500 and len(after["payments"]) >= 1
    # an import of the same students (no payment columns) keeps the history
    data = {"students": [dict(x, payments=None) | {"fee_paid": 0} if x["id"] == s["id"] else x
                         for x in school.students()], "staff": []}
    for x in data["students"]:
        x.pop("payments", None) if x["id"] == s["id"] else None
    school.load_data(data, by="9876543001")
    kept = school.student(s["id"])
    assert kept["fee_paid"] == before + 500 and kept["payments"]



def test_fake_van_jumps_are_ignored_and_wrong_keys_throttled(client):
    """Pen test: a spoofed point 30 km away a minute later is dropped; key guessing gets 429."""
    import time as _t
    import van
    now = int(_t.time())
    assert van.save_point({"id": "jumpy", "lat": 14.04, "lon": 79.95, "ts": now - 60, "acc": 5}) == "ok"
    assert van.save_point({"id": "jumpy", "lat": 14.30, "lon": 79.95, "ts": now, "acc": 5}).startswith("impossible")
    assert van.save_point({"id": "jumpy", "lat": 14.045, "lon": 79.95, "ts": now + 1, "acc": 5}) == "ok"
    codes = [client.post(f"/api/van/loc/guess{i}?id=x&lat=14&lon=79", headers={"x-real-ip": "203.0.113.9"}).status_code
             for i in range(35)]
    assert codes[0] == 403 and codes[-1] == 429


def test_pentest_regressions(client):
    """Pen-test findings stay fixed: push SSRF, Excel zip bomb, sign-out everywhere, no public API map."""
    import io, zipfile
    p, _ = login(client, PARENT_A)
    for ep in ("https://169.254.169.254/latest/meta-data", "https://localhost/x", "https://evil.example.com/fcm",
               "https://fcm.googleapis.com.evil.com/x", "http://fcm.googleapis.com/x"):
        sub = {"endpoint": ep, "keys": {"p256dh": "x" * 20, "auth": "y" * 8}}
        assert client.post("/api/portal/push", headers=p, json={"subscription": sub}).status_code == 400, ep
    # zip bomb: 100 MB of zeros squeezed into a tiny .xlsx
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/worksheets/sheet1.xml", b"0" * 100_000_000)
    h, _ = login(client, PRINCIPAL, "principal")
    r = client.post("/api/portal/upload?kind=students&cls=1", headers=dict(h, **{"X-Filename": "a.xlsx"}), content=b.getvalue())
    assert r.status_code == 400 and "too large" in r.json()["detail"]
    # a stolen token stops working after "log out on all devices"
    assert client.get("/api/portal/me", headers=p).status_code == 200
    assert client.post("/api/portal/signout-all", headers=p, json={}).json()["ok"]
    assert client.get("/api/portal/me", headers=p).status_code == 401
    # a parent cannot sign out someone else; the principal can
    p2, _ = login(client, PARENT_A)
    assert client.post("/api/portal/signout-all", headers=p2, json={"phone": PRINCIPAL}).status_code == 403
    assert client.post("/api/portal/signout-all", headers=h, json={"phone": PARENT_A}).json()["ok"]
    assert client.get("/api/portal/me", headers=p2).status_code == 401
    for u in ("/docs", "/openapi.json", "/redoc"):
        assert client.get(u).status_code == 404


def test_data_key_can_be_replaced_without_losing_data(client, monkeypatch):
    """Owner lost the copy of DATA_KEY: adding DATA_KEY_2 keeps old records readable and seals new ones with it."""
    import base64, os, secrets as _s
    import store
    if not os.getenv("DATA_KEY"):
        monkeypatch.setenv("DATA_KEY", base64.urlsafe_b64encode(_s.token_bytes(32)).decode().rstrip("="))
    store._aeads.clear()
    old = store._seal("spv:t", {"a": 1})
    assert "kid" not in old
    monkeypatch.setenv("DATA_KEY_2", base64.urlsafe_b64encode(_s.token_bytes(32)).decode().rstrip("="))
    store._aeads.clear()
    assert store._open("spv:t", old) == {"a": 1}          # old record still readable
    new = store._seal("spv:t", {"a": 2})
    assert new["kid"] == 2 and store._open("spv:t", new) == {"a": 2}
    monkeypatch.delenv("DATA_KEY_2")
    store._aeads.clear()


def test_new_key_any_letter_case_and_bad_value_is_safe(monkeypatch):
    """Owner typed 'Data_Key_2'; a mistyped value must never take the app down."""
    import base64, secrets as _s
    import store
    monkeypatch.setenv("DATA_KEY", base64.urlsafe_b64encode(_s.token_bytes(32)).decode().rstrip("="))
    monkeypatch.setenv("Data_Key_2", base64.urlsafe_b64encode(_s.token_bytes(32)).decode().rstrip("="))
    store._aeads.clear()
    assert store.current_kid() == 2 and store.key2_problem() is None
    monkeypatch.setenv("Data_Key_2", "oops-not-a-key")
    store._aeads.clear()
    assert store.current_kid() == 1 and "not a valid key" in store.key2_problem()
    monkeypatch.delenv("Data_Key_2")
    store._aeads.clear()



def test_admin_deletes_need_superadmin_approval_and_activity_log(client):
    """Admin can only REQUEST deletions; the super admin approves; everything shows in the activity log."""
    import school
    a, _ = login(client, DUAL_PHONE, "admin")
    sid = next(s["id"] for s in school.students() if s["phone"] not in (PARENT_A, DUAL_PHONE, PRINCIPAL))
    assert client.delete(f"/api/portal/students/{sid}", headers=a).status_code == 403          # no direct delete
    assert client.post("/api/portal/delete-requests", headers=a, json={"kind": "student", "target": sid, "reason": ""}).status_code == 400
    req = client.post("/api/portal/delete-requests", headers=a, json={"kind": "student", "target": sid, "reason": "Left the school"}).json()
    assert req["status"] == "pending"
    assert client.post("/api/portal/delete-requests", headers=a, json={"kind": "student", "target": sid, "reason": "again"}).status_code == 400
    assert client.post(f"/api/portal/delete-requests/{req['id']}", headers=a, json={"approve": True}).status_code == 403
    p, _ = login(client, PRINCIPAL, "principal")
    assert client.post(f"/api/portal/delete-requests/{req['id']}", headers=p, json={"approve": True}).status_code == 403
    assert school.student(sid)                                                               # still there
    sa, _ = login(client, PRINCIPAL, "superadmin")
    assert client.post(f"/api/portal/delete-requests/{req['id']}", headers=sa, json={"approve": True}).json()["status"] == "approved"
    assert not school.student(sid)
    assert client.post(f"/api/portal/delete-requests/{req['id']}", headers=sa, json={"approve": True}).status_code == 400  # once only
    # a rejected request deletes nothing
    sid2 = next(s["id"] for s in school.students() if s["phone"] not in (PARENT_A, DUAL_PHONE, PRINCIPAL))
    r2 = client.post("/api/portal/delete-requests", headers=a, json={"kind": "student", "target": sid2, "reason": "test"}).json()
    client.post(f"/api/portal/delete-requests/{r2['id']}", headers=sa, json={"approve": False, "note": "keep"})
    assert school.student(sid2)
    # activity log: super admin only, shows who did what
    assert client.get("/api/portal/activity", headers=p).status_code == 403
    assert client.get("/api/portal/activity", headers=a).status_code == 403
    log = client.get("/api/portal/activity?days=1", headers=sa).json()["items"]
    acts = {x["action"] for x in log}
    assert {"delete_requested", "delete_approved", "delete_rejected", "login"} <= acts
    x = next(x for x in log if x["action"] == "delete_requested")
    assert x["by"] == DUAL_PHONE and x["role"] == "admin" and x["detail"]["reason"]
    # a change without its own log entry is still recorded
    client.post("/api/portal/homework", headers=login(client, TEACHER_PHONE, "teacher")[0],
                json={"subject": "Maths", "text": "Page 10"})
    assert any(x["action"].startswith("POST homework") or x["action"] == "homework" for x in
               client.get("/api/portal/activity?days=1", headers=sa).json()["items"])


def test_incremental_backups_and_restore(client, tmp_path, monkeypatch):
    """Full copy, then changes only; restore any point (also deleted records come back); undo a restore;
    restore from a downloaded file; only the super admin can do any of it."""
    import time as _t
    import backup, school, store
    monkeypatch.setenv("SPV_BACKUP_DIR", str(tmp_path))
    sa, _ = login(client, PRINCIPAL, "superadmin")
    p, _ = login(client, PRINCIPAL, "principal")
    assert client.post("/api/portal/backups/run", headers=p).status_code == 403
    _t.sleep(1.1)  # backups overlap by 1 s on purpose; keep the test's own setup out of that window
    first = client.post("/api/portal/backups/run", headers=sa).json()
    assert first["type"] == "full" and first["records"] > 5
    sid = school.students()[0]["id"]
    name0 = school.student(sid)["name"]
    school.update_student(sid, {"name": "Changed Name"}, "test", True)
    _t.sleep(1.1)
    second = client.post("/api/portal/backups/run", headers=sa).json()
    assert second["type"] == "inc"
    if store.backend() == "postgres":  # only Postgres knows what changed: a handful of records, not all
        assert second["records"] < first["records"] // 2, (second, first)
    gone = school.students()[1]["id"]
    school.delete_student(gone, "test")
    _t.sleep(1.1)
    third = client.post("/api/portal/backups/run", headers=sa).json()
    pts = client.get("/api/portal/backups", headers=sa).json()["points"]
    assert [x["type"] for x in pts][:3] == ["inc", "inc", "full"]
    # restore to the first (full) point: name back, deleted student back
    assert client.post("/api/portal/backups/restore", headers=sa, json={"name": first["name"], "confirm": "nope"}).status_code == 400
    _t.sleep(1.1)
    r = client.post("/api/portal/backups/restore", headers=sa, json={"name": first["name"], "confirm": "RESTORE"}).json()
    assert school.student(sid)["name"] == name0 and school.student(gone)
    # undo the restore with the automatic pre-restore copy
    _t.sleep(1.1)
    client.post("/api/portal/backups/restore", headers=sa, json={"name": r["undo_point"], "confirm": "RESTORE"})
    assert school.student(sid)["name"] == "Changed Name" and not school.student(gone)
    # restore to the middle point (an incremental): name changed, student still there
    _t.sleep(1.1)
    client.post("/api/portal/backups/restore", headers=sa, json={"name": second["name"], "confirm": "RESTORE"})
    assert school.student(sid)["name"] == "Changed Name" and school.student(gone)
    # downloaded file restores everything, and is useless without the data key
    f = client.get("/api/portal/backups/download", headers=sa)
    assert f.status_code == 200 and f.content[:5] in (b"SPVB1", b"SPVB0") and b"Changed Name" not in f.content
    school.update_student(sid, {"name": "After Download"}, "test", True)
    _t.sleep(1.1)
    client.post("/api/portal/backups/restore-file", headers=dict(sa, **{"X-Confirm": "RESTORE"}), content=f.content)
    assert school.student(sid)["name"] == "Changed Name"
    assert client.post("/api/portal/backups/restore-file", headers=dict(sa, **{"X-Confirm": "RESTORE"}),
                       content=b"junk").status_code == 400
    # retention: a full copy that kept daily changes depend on is never deleted
    t = backup.target()
    old = lambda d, k: _t.strftime("%Y%m%d-%H%M%S", _t.gmtime(_t.time() - d * 86400)) + f"-{k}.bin"
    for n in (old(60, "full"), old(40, "full"), old(35, "inc"), old(29, "inc")):
        t.put(n, b"x")
    backup._prune(t)
    left = set(t.list())
    assert old(60, "full") not in left and old(40, "full") in left and old(29, "inc") in left


def test_weekly_copy_to_computer_and_check_file(client):
    """Setup file carries a key that can ONLY fetch the encrypted backup; cancel stops it; check a file."""
    import base64, re
    import school
    sa, _ = login(client, PRINCIPAL, "superadmin")
    p, _ = login(client, PRINCIPAL, "principal")
    assert client.post("/api/portal/backups/copy-setup", headers=p, json={"label": "x"}).status_code == 403
    f = client.post("/api/portal/backups/copy-setup", headers=sa, json={"label": "Home laptop"})
    assert f.status_code == 200 and f.content.startswith(b"@echo off")
    txt = f.content.decode("ascii")
    inst = txt[txt.rindex("#SPV-INSTALL#") + 13:]
    assert "Register-ScheduledTask" in inst and "-StartWhenAvailable" in inst
    weekly = base64.b64decode(re.search(r"FromBase64String\('([^']+)'\)", inst).group(1)).decode()
    key = re.search(r"\$Key  = '([^']+)'", weekly).group(1)
    assert key.startswith("spvdl_") and "AddDays(-$Keep)" in weekly and "$Keep = 14" in weekly
    assert re.search(r"\$Url  = '(https://[^']+/api/backup/weekly)'", weekly)
    # the key fetches the backup, and nothing else
    r = client.get("/api/backup/weekly", headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 200 and r.content[:4] == b"SPVB"
    assert client.get("/api/portal/me", headers={"Authorization": f"Bearer {key}", "X-Role": "superadmin"}).status_code == 401
    assert client.get("/api/backup/weekly", headers={"Authorization": "Bearer spvdl_wrong"}).status_code == 401
    # check the downloaded file
    info = client.post("/api/portal/backups/inspect", headers=sa, content=r.content).json()
    assert info["students"] == len(school.students()) and info["records"] > 5
    assert client.post("/api/portal/backups/inspect", headers=sa, content=b"hello").status_code == 400
    # listed, then cancelled -> stops working
    copies = client.get("/api/portal/backups", headers=sa).json()["copies"]
    c = next(x for x in copies if x["label"] == "Home laptop")
    assert c["last"] and "h" not in c
    client.post(f"/api/portal/backups/copy-keys/{c['id']}/cancel", headers=sa)
    assert client.get("/api/backup/weekly", headers={"Authorization": f"Bearer {key}"}).status_code == 401


def test_excel_export_super_admin_only_and_matches_data(client):
    import io
    import openpyxl
    import school
    sa, _ = login(client, PRINCIPAL, "superadmin")
    p, _ = login(client, PRINCIPAL, "principal")
    assert client.get("/api/portal/export.xlsx", headers=p).status_code == 403
    sid = school.students()[0]["id"]
    school.update_student(sid, {"parent": "=HYPERLINK(\"http://x\",\"click\")"}, "test", True)
    r = client.get("/api/portal/export.xlsx", headers=sa)
    assert r.status_code == 200 and r.headers["content-disposition"].endswith('.xlsx"')
    wb = openpyxl.load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames[0] == "About this file" and {"Students", "Fee payments", "Staff & logins", "Vans & routes"} <= set(wb.sheetnames)
    ws = wb["Students"]
    assert ws.max_row - 1 == len(school.students())
    row = next(r for r in ws.iter_rows(min_row=2, values_only=True) if r[0] == sid)
    assert row[5].startswith("'=")                      # formula stays text
    s = school.student(sid)
    assert row[10] == int(s["fee_total"]) - int(s["fee_paid"])
    assert wb["Vans & routes"].max_row - 1 == len(school.routes())
    acts = [x["action"] for x in client.get("/api/portal/activity?days=1", headers=sa).json()["items"]]
    assert "excel_export" in acts


def test_leave_application_parent_to_class_teacher(client):
    """Parent applies (reason list), only that class's teacher decides, parent is told, no absent alert."""
    import datetime as dt
    import school, store
    kid = school.children(PARENT_A)[0]
    p, _ = login(client, PARENT_A, "parent")
    today = school.today()
    tomorrow = (dt.date.fromisoformat(today) + dt.timedelta(days=1)).isoformat()
    home = client.get("/api/portal/parent", headers=p).json()
    assert set(home["leave_reasons"]) == {"fever", "health", "family", "emergency", "other"}
    bad = lambda body: client.post("/api/portal/leave", headers=p, json=body).status_code
    assert bad({"student": kid["id"], "start": today, "reason": "holiday"}) == 400            # not in the list
    assert bad({"student": kid["id"], "start": today, "reason": "other", "note": ""}) == 400   # 'other' needs a note
    assert bad({"student": kid["id"], "start": tomorrow, "end": today, "reason": "fever"}) == 400
    assert bad({"student": "SPV9999", "start": today, "reason": "fever"}) == 400                # not my child
    lv = client.post("/api/portal/leave", headers=p, json={"student": kid["id"], "start": today, "end": tomorrow,
                                                          "reason": "fever", "note": "Doctor said rest"}).json()
    assert lv["status"] == "pending" and lv["days"] == 2
    assert bad({"student": kid["id"], "start": tomorrow, "reason": "health"}) == 400           # overlaps
    # the class teacher got a message and sees the request
    ct = school.class_teacher(kid["class"])
    if ct:  # an earlier test may have removed this class's teacher
        assert any(m["to"] == ct["phone"] and m["kind"] == "leave" for m in store.get("outbox"))
    other_cls = 10 if int(kid["class"]) != 10 else 9
    other_t = next((t for t in school.team() if t["role"] == "teacher" and int(t["class"]) != int(kid["class"])), None) \
        or school.add_member("9000000771", "Test Teacher", "teacher", other_cls, "test") or \
        next(t for t in school.team() if t["phone"] == "9000000771")
    ot, _ = login(client, other_t["phone"], "teacher")
    assert client.post(f"/api/portal/leave/{lv['id']}", headers=ot, json={"approve": True}).status_code == 403
    assert client.post(f"/api/portal/leave/{lv['id']}", headers=p, json={"approve": True}).status_code == 403
    mgmt, _ = login(client, PRINCIPAL, "principal")
    cls = client.get(f"/api/portal/class?cls={kid['class']}", headers=mgmt).json()
    assert any(x["id"] == lv["id"] for x in cls["leave_requests"])
    ok = client.post(f"/api/portal/leave/{lv['id']}", headers=mgmt, json={"approve": True}).json()
    assert ok["status"] == "approved"
    assert any(m["to"] == PARENT_A and "APPROVED" in m["text"] for m in store.get("outbox"))
    cls = client.get(f"/api/portal/class?cls={kid['class']}", headers=mgmt).json()
    assert cls["on_leave"][kid["id"]] == "Fever / cold"
    # marking the child absent today sends NO absent alert (the parent already told us)
    marks = {s["id"]: "P" for s in cls["students"]}
    marks[kid["id"]] = "A"
    res = client.post("/api/portal/attendance", headers=mgmt, json={"cls": kid["class"], "marks": marks}).json()
    assert res["on_leave"] == 1 and not any(m["student"] == kid["id"] for m in res["messages"])
    # parent can cancel only a pending request
    assert client.post(f"/api/portal/leave/{lv['id']}/cancel", headers=p).status_code == 400
