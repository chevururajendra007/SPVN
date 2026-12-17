"""SPV portal API (login-only). The public website and Ask SPV widget stay separate in agent.py.

Every /api/portal route needs:  Authorization: Bearer <token>   and   X-Role: <role being used>
Roles are re-checked on every call (auth.session), and each route lists who may call it.

Permissions (least privilege):
  superadmin     everything + assigns roles
  principal      everything except assigning roles; approves fee entries
  correspondent  same as principal (dashboards, fees, approvals, routes, import, attendance)
  admin          WRITE-ONLY: enters fees (pending approval), posts updates/circulars, sends reminders;
                 cannot change or delete existing records, routes, roles or imported data.
                 Works only from the office: approved office device (+ optional office IP / hours).
  Fee amounts and dashboards: ONLY superadmin, principal, correspondent and admin (FEE_ROLES).
  Teachers never receive amounts; parents see only their own children's fees.
  teacher        own class only;  parent: own children only
"""
import hmac
import json
import time
import os

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

import approvals
import auth
import leave
import backup
import notify
import school
import store
import lessons
import passkeys
import practicals
import wa_login
import van
from app_agent import role_chat

router = APIRouter()
MGMT = ("superadmin", "principal", "correspondent", "admin")
APPROVERS = ("superadmin", "principal", "correspondent")   # may change/approve existing records
ALL = ("parent", "teacher") + MGMT
EDITORS = ("admin", "superadmin", "principal", "correspondent")   # may edit the student database and bus stops
FEE_ROLES = ("superadmin", "principal", "correspondent", "admin")   # may see fee amounts and dashboards


def install(app):
    """Middleware: record device id, device label and client IP for this request (used by auth.office_check)."""
    @app.middleware("http")
    async def _request_facts(request: Request, call_next):
        fwd = request.headers.get("x-forwarded-for", "")
        ip = request.headers.get("x-real-ip") or (fwd.split(",")[0].strip() if fwd else "") or \
            (request.client.host if request.client else "")
        auth.REQUEST.set({"device": request.headers.get("x-device", "")[:100],
                          "label": request.headers.get("x-device-label", "")[:80], "ip": ip,
                          "host": request.headers.get("x-forwarded-host") or request.headers.get("host", ""),
                          "proto": request.headers.get("x-forwarded-proto") or request.url.scheme})
        tok = store.begin_request()
        import push
        ptok = push.begin()
        t0 = time.perf_counter()
        try:
            resp = await call_next(request)
            _log_change(request, resp.status_code)
            q, dbms = store.timing()
            total = (time.perf_counter() - t0) * 1000
            resp.headers["Server-Timing"] = f"db;desc=\"{q} queries\";dur={dbms:.0f}, app;dur={total:.0f}"
            if total > 1500:
                print(f"[slow] {request.method} {request.url.path} {total:.0f} ms, db {q} queries {dbms:.0f} ms")
            try:
                push.flush(ptok)
                ptok = None
            except Exception as e:
                print(f"[push] flush failed: {type(e).__name__}")
            return resp
        except Exception as e:  # one readable line in the Vercel logs instead of a cut-off traceback
            import traceback
            tb = traceback.extract_tb(e.__traceback__)
            where = " <- ".join(f"{f.filename.rsplit('/', 1)[-1]}:{f.lineno}" for f in tb[-4:][::-1])
            print(f"[error] {request.method} {request.url.path}: {type(e).__name__}: {str(e)[:300]} at {where}")
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail": "Server error. Please try again."}, status_code=500)
        finally:
            if ptok is not None:
                try:
                    push._PENDING.reset(ptok)
                except Exception:
                    pass
            store.end_request(tok)


# Changes made through the app that have no detailed log entry of their own are still recorded here.
# High-frequency or private-only calls are skipped (GPS every few seconds, chat, push sign-up).
_NO_LOG = ("/api/portal/trip/loc", "/api/portal/chat", "/api/portal/push", "/api/van/", "/api/auth/")


def _log_change(request: Request, status: int):
    try:
        r = auth.REQUEST.get() or {}
        who = r.get("who")
        if request.method not in ("POST", "PUT", "DELETE") or not who or r.get("audited") or status >= 400 \
                or request.url.path.startswith(_NO_LOG):
            return
        store.audit_add(f"{request.method} {_route_name(request.url.path)}", who["role"],
                        {"by": who["phone"], "name": who["name"], "detail": {"path": request.url.path[:120]},
                         "ip": r.get("ip", ""), "device": (r.get("label") or "")[:60]})
    except Exception as e:
        print(f"[audit] not recorded: {type(e).__name__}")


def _route_name(path: str) -> str:
    """'/api/portal/students/SPV0101' -> 'students' (the log groups by what was changed)."""
    parts = [p for p in path.split("/")[3:] if p]
    return "/".join(p for p in parts[:2] if not any(ch.isdigit() for ch in p)) or "portal"


def ctx(authorization: str | None, x_role: str | None, allow: tuple, passkey: bool = True) -> dict:
    token = (authorization or "").removeprefix("Bearer ").strip()
    try:
        c = auth.session(token, x_role, passkey)
    except auth.AuthError as e:
        raise HTTPException(e.status, str(e))
    if c["role"] not in allow:
        raise HTTPException(403, "You do not have access to this section.")
    r = auth.REQUEST.get()
    if isinstance(r, dict):
        r["who"] = {"phone": c["phone"], "role": c["role"], "name": c.get("name") or ""}
    return c


def _err(fn, *a, **k):
    try:
        return fn(*a, **k)
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------------------------------------------------------------- login
class PhoneIn(BaseModel):
    phone: str = Field(min_length=10, max_length=16)


class VerifyIn(PhoneIn):
    code: str = Field(min_length=4, max_length=8)


@router.post("/api/auth/otp")
def otp(body: PhoneIn):
    try:
        return auth.send_otp(body.phone)
    except auth.AuthError as e:
        raise HTTPException(e.status, str(e))


@router.post("/api/auth/verify")
def verify(body: VerifyIn):
    try:
        return auth.verify_otp(body.phone, body.code)
    except auth.AuthError as e:
        raise HTTPException(e.status, str(e))


@router.get("/api/auth/config")
def auth_config():
    """What the login page should offer (no secrets)."""
    return {"wa_login": wa_login.enabled(), "otp_sender": notify.otp_ready(), "otp_dev_mode": auth.dev_mode()}


class WaStartIn(PhoneIn):
    pass


@router.post("/api/auth/wa/start")
def wa_start(body: WaStartIn):
    if not wa_login.enabled():
        raise HTTPException(503, "WhatsApp login is not set up yet.")
    try:
        return wa_login.start(body.phone)
    except auth.AuthError as e:
        raise HTTPException(e.status, str(e))


@router.get("/api/auth/wa/status")
def wa_status(poll: str):
    return wa_login.status(poll[:64])


@router.get("/api/whatsapp/webhook")
def wa_webhook_verify(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and os.getenv("WHATSAPP_VERIFY_TOKEN") and \
            q.get("hub.verify_token") == os.getenv("WHATSAPP_VERIFY_TOKEN"):
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(403, "verification failed")


@router.post("/api/whatsapp/webhook")
async def wa_webhook(request: Request):
    raw = await request.body()
    if not wa_login.check_signature(raw, request.headers.get("x-hub-signature-256")):
        raise HTTPException(401, "bad signature")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "bad json")
    return {"ok": True, "verified": wa_login.handle_webhook(payload)}


# ---------------------------------------------------------------- admin passkey (fingerprint / Windows Hello)
class CredIn(BaseModel):
    credential: dict


def _pk_ctx(authorization, x_role):
    c = ctx(authorization, x_role, ("admin",), passkey=False)
    try:
        return c, auth.current_device(c["phone"])
    except auth.AuthError as e:
        raise HTTPException(e.status, str(e))


def _pk(fn, *a):
    try:
        return fn(*a)
    except auth.AuthError as e:
        raise HTTPException(e.status, str(e))


@router.post("/api/portal/passkey/register/options")
def pk_reg_options(authorization: str = Header(None), x_role: str = Header(None)):
    c, dev = _pk_ctx(authorization, x_role)
    return passkeys.register_options(c["phone"], dev, c.get("name") or "Admin", auth.REQUEST.get())


@router.post("/api/portal/passkey/register/verify")
def pk_reg_verify(body: CredIn, authorization: str = Header(None), x_role: str = Header(None)):
    c, dev = _pk_ctx(authorization, x_role)
    return _pk(passkeys.register_verify, c["phone"], dev, body.credential, auth.REQUEST.get())


@router.post("/api/portal/passkey/unlock/options")
def pk_auth_options(authorization: str = Header(None), x_role: str = Header(None)):
    c, dev = _pk_ctx(authorization, x_role)
    return passkeys.auth_options(c["phone"], dev, auth.REQUEST.get())


@router.post("/api/portal/passkey/unlock/verify")
def pk_auth_verify(body: CredIn, authorization: str = Header(None), x_role: str = Header(None)):
    c, dev = _pk_ctx(authorization, x_role)
    return _pk(passkeys.auth_verify, c["phone"], dev, body.credential, auth.REQUEST.get())


@router.get("/api/portal/status")
def public_status():
    """Public health check: says only whether the service works (no setup details)."""
    return {"ok": store.health()["ok"]}


def status(oidc: str | None = None):
    h = store.health()
    try:
        h |= store.tls_status()
    except Exception:
        h["tls"] = False
    return {"storage": h, "otp_dev_mode": auth.dev_mode(), "otp_sender": notify.otp_ready(),
            "whatsapp": "api" if notify.api_ready() else "one-tap", "jwt": bool(os.getenv("JWT_SECRET")),
            "van_key": bool(os.getenv("VAN_KEY")), "lesson_ai": lessons.ai_ready(oidc), "data_key": _key_state()}


def _key_state() -> dict:
    try:
        return store.key_status()
    except Exception as e:
        return {"slot": store.current_kid(), "error": type(e).__name__}


class SignOutIn(BaseModel):
    phone: str | None = None


@router.post("/api/portal/signout-all")
def signout_all(body: SignOutIn, authorization: str = Header(None), x_role: str = Header(None)):
    """Without a phone: sign out every device of my own number. With a phone: principal / correspondent /
    super admin cut off another number's logins (lost phone, staff who left)."""
    c = ctx(authorization, x_role, ALL + ("driver",), passkey=False)
    target = body.phone or c["phone"]
    if auth.norm_phone(target) != c["phone"] and c["role"] not in APPROVERS:
        raise HTTPException(403, "Only the principal, correspondent or super admin can sign out another number.")
    try:
        auth.sign_out_everywhere(target, c["phone"])
    except auth.AuthError as e:
        raise HTTPException(e.status, str(e))
    return {"ok": True}


# ---------------------------------------------------------------- deletions by the admin need the super admin
class DelReqIn(BaseModel):
    kind: str = Field(max_length=20)
    target: str = Field(max_length=40)
    reason: str = Field("", max_length=300)


class DelDecideIn(BaseModel):
    approve: bool
    note: str = Field("", max_length=300)


@router.post("/api/portal/delete-requests")
def del_request(body: DelReqIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, MGMT)
    if body.kind == "student":
        s = school.student(body.target)
        if not s:
            raise HTTPException(404, "Student not found")
        label = f"{s['id']} · {s['name']} · Class {s['class']}"
    elif body.kind == "van":
        r = next((x for x in school.routes() if x["id"] == body.target), None)
        if not r:
            raise HTTPException(404, "Van / route not found")
        label = f"{r['id']} · {r.get('name') or ''}"
    else:
        raise HTTPException(400, "Unknown request")
    it = _err(approvals.request, body.kind, body.target, label, body.reason, c["phone"], c.get("name") or c["role"])
    auth.audit(c["phone"], "delete_requested", {"kind": body.kind, "target": body.target, "reason": it["reason"]})
    return it


@router.get("/api/portal/delete-requests")
def del_requests(authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, MGMT)
    mine = None if c["role"] == "superadmin" else c["phone"]
    return {"items": approvals.items(by=mine)[:200], "kinds": approvals.KINDS, "can_decide": c["role"] == "superadmin"}


@router.post("/api/portal/delete-requests/{rid}")
def del_decide(rid: str, body: DelDecideIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("superadmin",))
    it = _err(approvals.decide, rid, body.approve, body.note, c["phone"], c.get("name") or "Super admin")
    auth.audit(c["phone"], "delete_approved" if body.approve else "delete_rejected",
               {"kind": it["kind"], "target": it["target"], "requested_by": it["by"]})
    return it


# ---------------------------------------------------------------- backups (super admin)
@router.get("/api/portal/backups")
def backups(authorization: str = Header(None), x_role: str = Header(None)):
    ctx(authorization, x_role, ("superadmin",))
    try:
        pts = backup.points()
        err = None
    except Exception as e:
        pts, err = [], f"Backup storage could not be read ({type(e).__name__})"
    copies = [{k: v for k, v in x.items() if k != "h"} for x in backup.copy_keys() if not x.get("off")]
    return {"ready": backup.ready(), "last": store.get("backup:last"), "points": pts[:120],
            "keep_days": backup.KEEP_DAYS, "error": err, "copies": copies}


class CopySetupIn(BaseModel):
    label: str = Field("My computer", max_length=60)


@router.post("/api/portal/backups/copy-setup")
def backup_copy_setup(body: CopySetupIn, request: Request, authorization: str = Header(None), x_role: str = Header(None)):
    """Download a one-time Windows setup file that copies the full backup to this computer every week."""
    c = ctx(authorization, x_role, ("superadmin",))
    from fastapi.responses import Response
    label = " ".join(body.label.split()) or "My computer"
    token = _err(backup.make_copy_key, label, c["phone"])
    url = str(request.base_url).rstrip("/").replace("http://", "https://") + "/api/backup/weekly"
    auth.audit(c["phone"], "backup_copy_setup", {"computer": label})
    return Response(backup.windows_setup(token, url), media_type="application/octet-stream",
                    headers={"Content-Disposition": 'attachment; filename="SPV-weekly-backup-setup.cmd"',
                             "Cache-Control": "no-store"})


@router.post("/api/portal/backups/copy-keys/{kid}/cancel")
def backup_copy_cancel(kid: str, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("superadmin",))
    backup.cancel_copy_key(kid)
    auth.audit(c["phone"], "backup_copy_cancel", {"id": kid})
    return {"ok": True}


@router.get("/api/backup/weekly")
def backup_weekly(authorization: str = Header(None)):
    """Used only by the weekly task on the super admin's computer: returns the encrypted full backup."""
    from fastapi.responses import Response
    token = (authorization or "")[7:] if (authorization or "").startswith("Bearer ") else ""
    ip = (auth.REQUEST.get() or {}).get("ip", "")
    if store.incr(f"copybad:{ip or 'none'}", 3600) > 20:
        raise HTTPException(429, "Too many tries")
    k = backup.use_copy_key(token) if token else None
    if not k:
        raise HTTPException(401, "This computer's backup key is not valid (it may have been cancelled)")
    if store.incr(f"copyuse:{k['id']}", 86400) > 10:
        raise HTTPException(429, "Too many downloads today")
    name, data = backup.download()
    auth.audit(k["by"], "backup_weekly_copy", {"computer": k["label"], "bytes": len(data)})
    return Response(data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.post("/api/portal/backups/inspect")
async def backup_inspect(request: Request, authorization: str = Header(None), x_role: str = Header(None)):
    """Check a downloaded .spvbackup file: is it readable with our key, from when, what is inside."""
    ctx(authorization, x_role, ("superadmin",))
    data = await request.body()
    if not data or len(data) > 4_400_000:
        raise HTTPException(400, "Choose the backup file (.spvbackup)")
    try:
        return backup.inspect(data)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/api/portal/backups/run")
def backup_now(authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("superadmin",))
    try:
        info = backup.run("auto", by=c["phone"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        print(f"[backup] failed: {type(e).__name__}: {str(e)[:200]}")
        raise HTTPException(502, f"Backup failed ({type(e).__name__}). Please try again.")
    auth.audit(c["phone"], "backup_now", {k: info[k] for k in ("name", "type", "records")})
    return info


@router.get("/api/portal/backups/download")
def backup_download(authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("superadmin",))
    from fastapi.responses import Response
    name, data = backup.download()
    auth.audit(c["phone"], "backup_download", {"bytes": len(data)})
    return Response(data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.get("/api/portal/export.xlsx")
def export_excel(authorization: str = Header(None), x_role: str = Header(None)):
    """Readable Excel of the school data (NOT encrypted) - super admin only, logged."""
    c = ctx(authorization, x_role, ("superadmin",))
    import export
    from fastapi.responses import Response
    name, data = export.build()
    auth.audit(c["phone"], "excel_export", {"bytes": len(data)})
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


class RestoreIn(BaseModel):
    name: str = Field(max_length=80)
    confirm: str = Field(max_length=20)


def _after_restore(c, res, source):
    auth.audit(c["phone"], "restore", {"source": source, "records": res["records"], "undo_point": res["undo_point"]})
    approvals._tell_superadmins(f"SPV Portal: school data was RESTORED to "
                                f"{time.strftime('%d %b %Y %H:%M', time.localtime(res['restored_to'] + 19800))} IST "
                                f"by {c.get('name') or c['phone']}. If this was not expected, call the office now.")


@router.post("/api/portal/backups/restore")
def backup_restore(body: RestoreIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("superadmin",))
    if body.confirm != "RESTORE":
        raise HTTPException(400, "Type RESTORE to confirm")
    try:
        res = backup.restore(name=body.name, by=c["phone"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    _after_restore(c, res, body.name)
    return res


@router.post("/api/portal/backups/restore-file")
async def backup_restore_file(request: Request, authorization: str = Header(None), x_role: str = Header(None),
                              x_confirm: str = Header("")):
    c = ctx(authorization, x_role, ("superadmin",))
    if x_confirm != "RESTORE":
        raise HTTPException(400, "Type RESTORE to confirm")
    data = await request.body()
    if not data or len(data) > 4_400_000:
        raise HTTPException(400, "Choose the backup file (.spvbackup)")
    try:
        res = backup.restore(data=data, by=c["phone"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    _after_restore(c, res, "uploaded file")
    return res


# ---------------------------------------------------------------- activity log (super admin)
@router.get("/api/portal/activity")
def activity(days: int = 7, action: str = "", role: str = "", q: str = "",
             authorization: str = Header(None), x_role: str = Header(None)):
    ctx(authorization, x_role, ("superadmin",))
    days = max(1, min(int(days or 7), 400))
    now = time.time()
    rows = store.audit_list(now - days * 86400, now + 60, action[:60], role[:20])
    if q:
        ql = q.lower().strip()
        rows = [r for r in rows if ql in (r.get("by") or "") or ql in (r.get("name") or "").lower()
                or ql in json.dumps(r.get("detail") or {}, ensure_ascii=False).lower()]
    names = {m["phone"]: m["name"] for m in school.team()}
    for r in rows:
        r["name"] = r.get("name") or names.get(r.get("by"), "")
    return {"items": rows[:1500], "total": len(rows), "actions": sorted({r["action"] for r in rows})}


@router.get("/api/portal/me")
def me(request: Request, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ALL + ("driver",))
    out = {"phone": c["phone"], "active": {k: c[k] for k in ("role", "name") if k in c} | {"class": c.get("class")},
           "roles": auth.roles_for(c["phone"])}
    st = status(request.headers.get("x-vercel-oidc-token"))
    out["status"] = st if c["role"] in MGMT else {"storage": {"durable": st["storage"]["durable"]}}
    try:
        import push
        out["push_devices"] = push.count(c["phone"])
    except Exception:
        out["push_devices"] = 0
    return out


# ---------------------------------------------------------------- parent
@router.get("/api/portal/parent")
def parent_home(authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("parent",))
    kids = school.children(c["phone"])
    routes = {r["id"]: r for r in van.vans(school.routes(), only_routes={k["route"] for k in kids})}
    out = []
    for k in kids:
        ri = routes.get(k.get("route"))
        stop = next((x for x in (ri or {}).get("stops", []) if x["id"] == k.get("stop")), None)
        out.append(school.card(k) | {"my_stop": stop,
                                     "van_eta": van.eta_to_stop((ri or {}).get("position"), stop, bool((ri or {}).get("live"))),
            "attendance": school.student_attendance(k), "homework": school.homework(k["class"], 5),
            "teacher": (school.class_teacher(k["class"]) or {}).get("name"),
            "teacher_phone": (school.class_teacher(k["class"]) or {}).get("phone"),
            "fee_reminder": school.fee_flag(k), "balance_pct": round(school.balance_pct(k) * 100),
            "route_info": routes.get(k.get("route")), "lessons": lessons.notes(k["class"], 5),
            "practical": practicals.class_view(k["class"], school.today())})
    leaves = leave.for_parent(c["phone"])
    ups = {}
    for k in kids:
        for u in school.updates_for(k["class"], 8):
            ups[u["id"]] = u
    for k in out:
        pv = k.pop("practical")
        k["practical"] = next(w for w in pv["weeks"] if w["no"] == pv["current"])
    import frontdesk
    return {"children": out, "updates": sorted(ups.values(), key=lambda u: u["id"], reverse=True)[:8],
            "leaves": leaves, "leave_reasons": leave.REASONS,
            "appointments": frontdesk.mine(c["phone"])}


# ---------------------------------------------------------------- class teacher
def _class_for(c, cls):
    if c["role"] == "teacher":
        return int(c["class"])  # a class teacher only ever gets their own class
    if not cls:
        raise HTTPException(400, "Choose a class")
    return int(cls)


@router.get("/api/portal/class")
def class_view(cls: int = 0, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("teacher",) + MGMT)
    k = _class_for(c, cls)
    sheet = school.att_sheet(school.today(), k)
    ol = leave.on_leave(k, school.today())
    return {"class": k, "date": school.today(), "teacher": (school.class_teacher(k) or {}).get("name"),
            "on_leave": {sid: leave.REASONS.get(x["reason"], "") for sid, x in ol.items()},
            "leave_requests": leave.for_class(k, 40),
            "students": [school.card(s, c["role"] in FEE_ROLES) | {"today": (sheet or {}).get("marks", {}).get(s["id"])}
                         for s in school.class_students(k)],
            "saved": bool(sheet), "homework": school.homework(k, 10), "lessons": lessons.notes(k, 10)}


class LeaveIn(BaseModel):
    student: str = Field(max_length=20)
    start: str = Field(max_length=10)
    end: str = Field("", max_length=10)
    reason: str = Field(max_length=20)
    note: str = Field("", max_length=300)


class LeaveDecideIn(BaseModel):
    approve: bool
    note: str = Field("", max_length=300)


@router.post("/api/portal/leave")
def leave_apply(body: LeaveIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("parent",))
    it = _err(leave.apply, c["phone"], body.student, body.start, body.end, body.reason, body.note)
    auth.audit(c["phone"], "leave_applied", {"student": it["student"], "from": it["from"], "to": it["to"], "reason": it["reason"]})
    return it


@router.post("/api/portal/leave/{lid}")
def leave_decide(lid: str, body: LeaveDecideIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("teacher",) + APPROVERS)
    try:
        it = leave.decide(lid, body.approve, body.note, c["phone"], c.get("name") or c["role"].title(),
                          c.get("class") if c["role"] == "teacher" else None)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    auth.audit(c["phone"], "leave_approved" if body.approve else "leave_declined", {"student": it["student"], "from": it["from"]})
    return it


@router.post("/api/portal/leave/{lid}/cancel")
def leave_cancel(lid: str, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("parent",))
    return _err(leave.cancel, lid, c["phone"])


class AttendanceIn(BaseModel):
    cls: int = 0
    marks: dict[str, str]


@router.post("/api/portal/attendance")
def attendance(body: AttendanceIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("teacher",) + APPROVERS)
    k = _class_for(c, body.cls)
    res = _err(school.save_attendance, k, body.marks, c["phone"], c.get("name", c["role"].title()))
    auth.audit(c["phone"], "attendance", {"class": k, "absent": res["absent"]})
    return res


class HomeworkIn(BaseModel):
    cls: int = 0
    subject: str = Field(min_length=1, max_length=40)
    text: str = Field(min_length=1, max_length=1500)


@router.post("/api/portal/homework")
def homework(body: HomeworkIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("teacher",) + APPROVERS)
    k = _class_for(c, body.cls)
    return _err(school.post_homework, k, body.subject, body.text, c["phone"], c.get("name", ""))


# ---------------------------------------------------------------- management dashboards
@router.get("/api/portal/dashboard")
def dashboard(authorization: str = Header(None), x_role: str = Header(None)):
    ctx(authorization, x_role, FEE_ROLES)
    classes = sorted({int(s["class"]) for s in school.students()})
    return {"attendance": school.attendance_summary(), "trend": school.attendance_trend(7),
            "fees": school.fee_summary(), "students": len(school.students()),
            "practicals": practicals.school_view(school.today(), classes),
            "fleet": _fleet(), "van_alerts": school.van_alerts(), "frontdesk": __import__("frontdesk").counts()}


def _fleet():
    counts = {}
    for s in school.students():
        counts[s.get("route")] = counts.get(s.get("route"), 0) + 1
    return [v | {"students": counts.get(v["id"], 0)} for v in van.vans(school.routes())]


@router.post("/api/portal/fees/remind")
def fees_remind(authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, FEE_ROLES)
    res = school.run_fee_reminders(by=c["phone"])
    auth.audit(c["phone"], "fee_reminders", {"count": res["count"]})
    return res


@router.post("/api/portal/fees/remind/{sid}")
def fee_remind_one(sid: str, authorization: str = Header(None), x_role: str = Header(None)):
    """Class teacher (own class) or management sends one fee reminder to a parent now."""
    c = ctx(authorization, x_role, ("teacher",) + FEE_ROLES)
    cls = c["class"] if c["role"] == "teacher" else None
    res = _err(school.teacher_fee_reminder, sid, cls, c["phone"], c.get("name") or c["role"].title(),
               with_amount=c["role"] in FEE_ROLES)
    auth.audit(c["phone"], "fee_reminder", {"student": sid})
    return res


class PaymentIn(BaseModel):
    student: str
    amount: int = Field(gt=0, lt=1_000_000)
    mode: str = "Cash"
    ref: str = Field("", max_length=40)


@router.post("/api/portal/fees/payment")
def fees_payment(body: PaymentIn, authorization: str = Header(None), x_role: str = Header(None)):
    """Admin entries wait for the principal's approval; a principal's own entry is approved at once."""
    c = ctx(authorization, x_role, ("admin",) + APPROVERS)
    e = _err(school.submit_fee_entry, body.student, body.amount, body.mode, body.ref, c["phone"],
             c.get("name") or c["role"].title(), approve_now=c["role"] in APPROVERS)
    auth.audit(c["phone"], "fee_entry", {"student": body.student, "amount": body.amount, "status": e["status"]})
    return e


@router.get("/api/portal/fees/entries")
def fee_entries(status: str = "", authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, FEE_ROLES)
    items = school.fee_entries(status or None)
    if c["role"] == "admin":  # admin sees what they entered and its status
        items = [e for e in items if e["by"] == c["phone"]]
    return {"items": items[:200]}


class DecisionIn(BaseModel):
    reason: str = Field("", max_length=200)


@router.post("/api/portal/fees/entries/{eid}/{decision}")
def fee_decide(eid: str, decision: str, body: DecisionIn, authorization: str = Header(None),
               x_role: str = Header(None)):
    c = ctx(authorization, x_role, APPROVERS)
    if decision not in ("approve", "reject"):
        raise HTTPException(404, "Unknown action")
    e = _err(school.decide_fee_entry, eid, decision == "approve", c["phone"], c.get("name") or "Principal",
             body.reason)
    auth.audit(c["phone"], f"fee_{decision}", {"entry": eid, "amount": e["amount"]})
    return e


@router.get("/api/portal/search")
def search(q: str = "", authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ALL)
    scope = (school.children(c["phone"]) if c["role"] == "parent"
             else school.class_students(c["class"]) if c["role"] == "teacher" else school.students())
    fees = c["role"] in FEE_ROLES or c["role"] == "parent"  # a parent sees only own children anyway
    return {"results": school.search(q, scope, fees), "scope": c["role"]}


@router.get("/api/portal/student/{sid}")
def student(sid: str, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ALL)
    s = school.student(sid)
    allowed = s and (c["role"] in MGMT or (c["role"] == "teacher" and int(s["class"]) == int(c["class"]))
                     or (c["role"] == "parent" and s["phone"] == c["phone"]))
    if not allowed:
        raise HTTPException(404, "Student not found")
    fees = c["role"] in FEE_ROLES or c["role"] == "parent"
    return school.card(s, fees) | {"attendance": school.student_attendance(s),
                                   "payments": s.get("payments", []) if fees else []}


# ---------------------------------------------------------------- circulars (principal -> staff) and parent updates
class TextIn(BaseModel):
    text: str = Field(min_length=1, max_length=1500)
    audience: str = "all"


@router.get("/api/portal/circulars")
def circulars(authorization: str = Header(None), x_role: str = Header(None)):
    ctx(authorization, x_role, ("teacher",) + MGMT)
    return {"items": school.circulars(30)}


@router.post("/api/portal/circulars")
def post_circular(body: TextIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, MGMT)
    item = _err(school.post_circular, body.text, c["phone"], c.get("name") or c["role"].title())
    auth.audit(c["phone"], "circular", {"id": item["id"]})
    return item


@router.get("/api/portal/updates")
def updates(authorization: str = Header(None), x_role: str = Header(None)):
    ctx(authorization, x_role, MGMT)
    return {"items": school.updates_for(None, 30)}


@router.post("/api/portal/updates")
def post_update(body: TextIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("admin",) + APPROVERS)
    res = _err(school.post_update, body.text, body.audience, c["phone"], c.get("name") or c["role"].title())
    auth.audit(c["phone"], "update", {"audience": body.audience})
    return res


def _my_outbox(c) -> list[dict]:
    items = store.get("outbox", []) or []
    if c["role"] not in FEE_ROLES:  # fee reminders contain amounts
        items = [m for m in items if m["kind"] != "fee"]
    if c["role"] not in APPROVERS:  # security notices go to the principal, not through the office's hands
        items = [m for m in items if m["kind"] != "security"]
    if c["role"] == "teacher":  # a teacher sees only messages for their class's parents
        mine = {s["phone"] for s in school.class_students(c["class"])}
        items = [m for m in items if m["to"] in mine]
    return items


@router.get("/api/portal/outbox")
def outbox(kind: str = "", authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("teacher",) + MGMT)
    items = _my_outbox(c)
    if kind:
        items = [m for m in items if m["kind"] == kind]
    return {"mode": "api" if notify.api_ready() else "one-tap", "items": items[:150]}


@router.post("/api/portal/outbox/{mid}/sent")
def outbox_sent(mid: str, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("teacher",) + MGMT)
    if not any(m["id"] == mid for m in _my_outbox(c)):  # only messages this person may see (review L3)
        raise HTTPException(404, "Message not found")
    return {"ok": notify.mark_sent(mid, c["phone"])}


# ---------------------------------------------------------------- bus routes & live vans
@router.get("/api/portal/routes")
def routes(authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ALL)
    only = None
    if c["role"] == "parent":
        only = {k["route"] for k in school.children(c["phone"])}
    items = van.vans(school.routes(), only_routes=only)
    if c["role"] != "parent":
        counts = {}
        for s in school.students():
            counts[s.get("route")] = counts.get(s.get("route"), 0) + 1
        for v in items:
            v["students"] = counts.get(v["id"], 0)
    return {"routes": items, "attempts": van.attempts() if c["role"] in APPROVERS + ("admin",) else []}


class StopsIn(BaseModel):
    stops: list[dict]


@router.put("/api/portal/routes/{rid}/stops")
def save_stops(rid: str, body: StopsIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, EDITORS)
    stops, held = body.stops, []
    if c["role"] == "admin":  # the admin can't delete stops: removals wait for the super admin
        cur = next((x for x in school.routes() if x["id"] == rid), None)
        if cur:
            keep = {str(x.get("id") or "") for x in body.stops if isinstance(x, dict)}
            held = [x for x in cur["stops"] if x["id"] not in keep]
            stops = list(body.stops) + held
    r = _err(school.save_stops, rid, stops, c["phone"])
    auth.audit(c["phone"], "bus_stops", {"route": rid, "stops": len(r["stops"])})
    if held:
        try:
            approvals.request("stops", rid, f"{r.get('name') or rid}: " + ", ".join(x["name"] for x in held)[:100],
                              "Removed in the bus stop editor", c["phone"], c.get("name") or "Admin",
                              {"stop_ids": sorted(x["id"] for x in held)})
        except ValueError:
            pass  # already waiting
        r = dict(r, held_for_approval=[x["name"] for x in held])
    return r


# ---------------------------------------------------------------- student database (admin + principal)
@router.get("/api/portal/students")
def students_list(cls: int = 0, q: str = "", authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, EDITORS)
    items = [s for s in school.students() if (not cls or int(s["class"]) == cls)]
    if q:
        ql = q.lower()
        items = [s for s in items if ql in s["name"].lower() or ql in s["id"].lower() or ql in s["phone"]
                 or ql in (s.get("area") or "").lower() or ql in (s.get("parent") or "").lower()]
    items.sort(key=lambda s: (int(s["class"]), s.get("sno", 0)))
    return {"items": [school.card(s, True) for s in items[:500]], "routes": school.routes(),
            "can_fee": c["role"] in APPROVERS, "can_delete": c["role"] in APPROVERS}


class StudentIn(BaseModel):
    id: str | None = Field(None, max_length=20)
    name: str | None = Field(None, max_length=80)
    cls: int | None = None
    section: str | None = Field(None, max_length=4)
    gender: str | None = Field(None, max_length=2)
    parent: str | None = Field(None, max_length=80)
    phone: str | None = Field(None, max_length=16)
    area: str | None = Field(None, max_length=60)
    route: str | None = Field(None, max_length=20)
    stop: str | None = Field(None, max_length=10)
    fee_total: int | None = Field(None, ge=0, lt=1_000_000)

    def fields(self):
        d = {k: v for k, v in self.model_dump().items() if v is not None and k not in ("cls",)}
        if self.cls is not None:
            d["class"] = self.cls
        return d


@router.put("/api/portal/students/{sid}")
def student_update(sid: str, body: StudentIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, EDITORS)
    old = school.student(sid) or {}
    s = _err(school.update_student, sid, body.fields(), c["phone"], c["role"] in APPROVERS)
    auth.audit(c["phone"], "student_edit", {"student": sid})
    if old.get("phone") and s.get("phone") != old.get("phone"):
        _alert_contact_change(c, f"{s['name']} (class {s['class']}): parent mobile changed from "
                                 f"…{old['phone'][-4:]} to …{str(s.get('phone'))[-4:]}", old["phone"])
    return school.card(s, True)


@router.post("/api/portal/students")
def student_add(body: StudentIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, EDITORS)
    s = _err(school.add_student, body.fields(), c["phone"], c["role"] in APPROVERS)
    auth.audit(c["phone"], "student_add", {"student": s["id"]})
    return school.card(s, True)


@router.delete("/api/portal/students/{sid}")
def student_delete(sid: str, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, APPROVERS)
    _err(school.delete_student, sid, c["phone"])
    auth.audit(c["phone"], "student_delete", {"student": sid})
    return {"ok": True}


class RouteIn(BaseModel):
    device_id: str | None = Field(None, max_length=40)
    driver: str | None = Field(None, max_length=60)
    driver_phone: str | None = Field(None, max_length=16)


@router.post("/api/portal/routes/{rid}")
def save_route(rid: str, body: RouteIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, APPROVERS + ("admin",))
    r = _err(school.save_route, rid, body.device_id, body.driver, body.driver_phone)
    auth.audit(c["phone"], "route", {"route": rid})
    return r


# ---------------------------------------------------------------- vans & drivers
VAN_EDITORS = ("admin", "superadmin", "principal", "correspondent")


class VanIn(BaseModel):
    name: str | None = Field(None, max_length=60)
    van_no: str | None = Field(None, max_length=20)
    van_model: str | None = Field(None, max_length=40)
    seats: int | None = None
    driver: str | None = Field(None, max_length=60)
    driver_phone: str | None = Field(None, max_length=16)
    licence_no: str | None = Field(None, max_length=30)
    attender: str | None = Field(None, max_length=60)
    attender_phone: str | None = Field(None, max_length=16)
    device_id: str | None = Field(None, max_length=40)
    licence_expiry: str | None = Field(None, max_length=10)
    insurance_expiry: str | None = Field(None, max_length=10)
    fitness_expiry: str | None = Field(None, max_length=10)
    permit_expiry: str | None = Field(None, max_length=10)
    puc_expiry: str | None = Field(None, max_length=10)
    notes: str | None = Field(None, max_length=300)


@router.get("/api/portal/vans")
def vans_list(authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, VAN_EDITORS)
    counts = {}
    for st in school.students():
        counts[st.get("route")] = counts.get(st.get("route"), 0) + 1
    return {"vans": [dict(r, students=counts.get(r["id"], 0)) for r in school.routes()],
            "alerts": school.van_alerts(), "can_delete": c["role"] in APPROVERS}


@router.put("/api/portal/vans/{rid}")
def van_save(rid: str, body: VanIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, VAN_EDITORS)
    old = next((r for r in school.routes() if r["id"] == rid), {}) or {}
    r = _err(school.save_van, rid, body.model_dump(), c["phone"])
    if auth.norm_phone(r.get("driver_phone") or "") != auth.norm_phone(old.get("driver_phone") or ""):
        auth.audit(c["phone"], "driver_phone_change", {"route": rid})
        _alert_contact_change(c, f"{r.get('name') or rid}: van driver mobile changed to …{str(r.get('driver_phone') or '-')[-4:]}",
                              old.get("driver_phone"))
    return r


def _alert_contact_change(c, what: str, old_phone: str | None):
    """A login-granting number changed: tell the principal/correspondent and the old number, so a misuse of
    an admin session can't silently move a child's data to another phone (review M1)."""
    who = f"{c.get('name') or 'Office'} ({c['role']})"
    msg = f"SPV Portal security notice: {what} by {who}. If this was not expected, call the school office."
    tell = {m["phone"] for m in school.team() if m["role"] in ("principal", "correspondent")}
    tell |= {p for p in (os.getenv("PRINCIPAL_PHONES", "") + "," + os.getenv("CORRESPONDENT_PHONES", "")).split(",") if p.strip()}
    if old_phone:
        tell.add(old_phone)
    tell.discard(c["phone"])
    for ph in tell:
        notify.send(auth.norm_phone(ph), msg, "security")


@router.post("/api/portal/vans")
def van_add(body: VanIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, VAN_EDITORS)
    return _err(school.add_van, body.model_dump(), c["phone"])


@router.delete("/api/portal/vans/{rid}")
def van_delete(rid: str, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, APPROVERS)
    _err(school.delete_van, rid, c["phone"])
    return {"ok": True}


# ---------------------------------------------------------------- admin office devices
@router.get("/api/portal/devices")
def devices(authorization: str = Header(None), x_role: str = Header(None)):
    ctx(authorization, x_role, APPROVERS)
    pk = {c["dev"] for c in (store.get("passkeys", []) or [])}
    return {"items": [{k: v for k, v in d.items() if k != "h"} | {"code": auth.device_code(d["id"]), "passkey": d["id"] in pk}
                      for d in (store.get("devices", []) or [])],
            "ip_lock": bool(os.getenv("OFFICE_IPS")), "hours": os.getenv("OFFICE_HOURS", ""),
            "your_ip": auth.REQUEST.get().get("ip", "")}


@router.post("/api/portal/devices/{dev_id}/{action}")
def device_decide(dev_id: str, action: str, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, APPROVERS)
    if action not in ("approve", "revoke"):
        raise HTTPException(404, "Unknown action")
    try:
        return auth.decide_device(dev_id, action == "approve", c["phone"])
    except auth.AuthError as e:
        raise HTTPException(e.status, str(e))


# ---------------------------------------------------------------- admin: team and data
class MemberIn(BaseModel):
    phone: str
    name: str = ""
    role: str
    cls: int | None = None


@router.get("/api/portal/team")
def team(authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("admin",) + APPROVERS)
    env = [{"phone": p, "role": r, "name": f"{auth.ROLE_NAMES[r]} (Vercel setting)", "fixed": True}
           for r, e in auth.ENV_ROLES for p in auth._env_phones(e)]
    return {"items": env + school.team(), "meta": store.get("meta"), "can_assign": c["role"] == "superadmin"}


@router.post("/api/portal/team")
def add_member(body: MemberIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("superadmin",))
    _err(school.add_member, body.phone, body.name, body.role, body.cls, c["phone"])
    auth.audit(c["phone"], "team_add", {"phone": body.phone, "role": body.role})
    return {"ok": True}


@router.delete("/api/portal/team/{phone}/{role}")
def remove_member(phone: str, role: str, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("superadmin",))
    school.remove_member(phone, role)
    auth.audit(c["phone"], "team_remove", {"phone": phone, "role": role})
    return {"ok": True}


@router.post("/api/portal/import")
async def import_excel(request: Request, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, APPROVERS)
    body = await request.body()
    if not body or len(body) > 4_000_000:
        raise HTTPException(400, "Choose an Excel file under 4 MB")
    try:
        res = school.import_excel(body, by=c["phone"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception:
        raise HTTPException(400, "Could not read this file. Use the .xlsx format of the test workbook.")
    auth.audit(c["phone"], "import", res)
    return res


# ---------------------------------------------------------------- lesson scan / upload
class SummarizeIn(BaseModel):
    cls: int = 0
    subject: str = Field("", max_length=40)
    images: list[str] = []
    pdf: str | None = None
    text: str = Field("", max_length=20000)


@router.post("/api/portal/lessons/summarize")
def lesson_summarize(body: SummarizeIn, request: Request, authorization: str = Header(None),
                     x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("teacher",) + APPROVERS)
    k = _class_for(c, body.cls)
    res = _err(lessons.summarize, k, body.subject, body.images, body.pdf, body.text,
               request.headers.get("x-vercel-oidc-token"))
    auth.audit(c["phone"], "lesson_summary", {"class": k, "source": res["source"], "pages": res["pages"]})
    return res | {"class": k}


class LessonIn(BaseModel):
    cls: int = 0
    subject: str = Field("", max_length=40)
    summary: str = Field(min_length=1, max_length=6000)
    send: bool = True


@router.post("/api/portal/lessons")
def lesson_save(body: LessonIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("teacher",) + APPROVERS)
    k = _class_for(c, body.cls)
    return _err(lessons.save_note, k, body.subject, body.summary, c["phone"], c.get("name") or "Teacher", body.send)


# ---------------------------------------------------------------- practical sessions
@router.get("/api/portal/practicals")
def practicals_view(cls: int = 0, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("teacher",) + MGMT)
    if c["role"] != "teacher" and not cls:
        classes = sorted({int(s["class"]) for s in school.students()})
        return {"school": practicals.school_view(school.today(), classes), "weeks": practicals.all_weeks()}
    return practicals.class_view(_class_for(c, cls), school.today())


class PracticalDoneIn(BaseModel):
    no: int
    cls: int = 0
    note: str = Field("", max_length=300)


@router.post("/api/portal/practicals/done")
def practicals_done(body: PracticalDoneIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ("teacher",) + APPROVERS)
    k = _class_for(c, body.cls)
    return _err(practicals.mark_done, body.no, k, c.get("name") or "Teacher", body.note)


# ---------------------------------------------------------------- agent
class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    history: list[dict] = Field(default_factory=list, max_length=20)


@router.post("/api/portal/chat")
def chat(body: ChatIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, ALL)
    return {"reply": role_chat(c, body.message, body.history[-8:])}


# ---------------------------------------------------------------- scheduled jobs (Vercel Cron, daily)
@router.get("/api/cron/backup")
def cron_backup(authorization: str = Header(None)):
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(authorization or "", f"Bearer {secret}"):
        raise HTTPException(401, "cron only")
    try:
        info = backup.run("auto", by="cron")
    except Exception as e:
        print(f"[backup] nightly backup FAILED: {type(e).__name__}: {str(e)[:200]}")
        store.set("backup:failed", {"at": time.time(), "error": type(e).__name__})
        raise HTTPException(500, "backup failed")
    store.delete("backup:failed")
    return info



@router.get("/api/cron/fee-reminders")
def cron_fee(authorization: str = Header(None)):
    secret = os.getenv("CRON_SECRET", "")
    if not secret or not hmac.compare_digest(authorization or "", f"Bearer {secret}"):
        raise HTTPException(401, "cron only")
    out = school.run_fee_reminders(by="cron")
    try:
        out = dict(out or {}, purged=store.purge_expired(), moved_to_new_key=store.rotate_keys())
    except Exception as e:  # housekeeping must never block reminders
        print(f"[cron] purge failed: {type(e).__name__}")
    return out


# ---------------------------------------------------------------- driver trip mode
TRIP_ROLES = ("driver", "superadmin", "principal", "correspondent")


class TripIn(BaseModel):
    route: str = Field(min_length=1, max_length=20)


class TripPoint(TripIn):
    lat: float
    lon: float
    acc: float | None = None
    speed: float | None = None
    heading: float | None = None
    battery: float | None = None


def _trip_route(c: dict, rid: str) -> dict:
    r = next((x for x in school.routes() if x["id"] == rid), None)
    if not r:
        raise HTTPException(404, "Route not found")
    if c["role"] == "driver" and rid not in (c.get("routes") or []):
        raise HTTPException(403, "This route belongs to another driver.")
    return r


@router.get("/api/portal/trip")
def trip_home(authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, TRIP_ROLES)
    rs = [r for r in school.routes() if c["role"] != "driver" or r["id"] in (c.get("routes") or [])]
    return {"routes": [{"id": r["id"], "name": r["name"], "driver": r.get("driver"),
                        "trip": van.trip_get(r["id"])} for r in rs]}


@router.post("/api/portal/trip/start")
def trip_on(body: TripIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, TRIP_ROLES)
    r = _trip_route(c, body.route)
    auth.audit(c["phone"], "trip_start", {"route": r["id"]})
    return {"ok": True, "trip": van.trip_start(r["id"], c["phone"], c.get("name", ""))}


@router.post("/api/portal/trip/stop")
def trip_off(body: TripIn, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, TRIP_ROLES)
    r = _trip_route(c, body.route)
    van.trip_stop(r["id"])
    auth.audit(c["phone"], "trip_stop", {"route": r["id"]})
    return {"ok": True}


@router.post("/api/portal/trip/loc")
def trip_loc(body: TripPoint, authorization: str = Header(None), x_role: str = Header(None)):
    c = ctx(authorization, x_role, TRIP_ROLES)
    r = _trip_route(c, body.route)
    if not van.trip_get(r["id"]):  # trip ended elsewhere (or timed out): tell the phone to stop
        return {"ok": False, "trip": False}
    try:
        res = van.driver_point(r, body.model_dump())
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "trip": True, "saved": res}


# ---------------------------------------------------------------- phone notifications (Web Push)
class PushIn(BaseModel):
    subscription: dict
    label: str = Field("", max_length=60)


@router.get("/api/push/key")
def push_key():
    import push
    return {"key": push.public_key()}


@router.post("/api/portal/push")
def push_on(body: PushIn, request: Request, authorization: str = Header(None), x_role: str = Header(None)):
    import push
    c = ctx(authorization, x_role, ALL)
    n = _err(push.subscribe, c["phone"], body.subscription, body.label)
    push.send_many([(c["phone"], "update", "Alerts are ON. Homework, attendance and school news will come here.")])
    return {"ok": True, "devices": n}


@router.delete("/api/portal/push")
def push_off(authorization: str = Header(None), x_role: str = Header(None)):
    import push
    c = ctx(authorization, x_role, ALL)
    push.unsubscribe(c["phone"])
    return {"ok": True}


# ---------------------------------------------------------------- front desk: enquiries, visits, appointments
DESK = ("superadmin", "principal", "correspondent", "admin")


class DeskIn(BaseModel):
    kind: str = Field("other", max_length=20)
    name: str = Field("", max_length=80)
    phone: str = Field("", max_length=16)
    child: str = Field("", max_length=80)
    cls: str = Field("", max_length=30)
    date: str = Field("", max_length=10)
    slot: str = Field("", max_length=30)
    msg: str = Field("", max_length=600)
    website: str = Field("", max_length=100)   # honeypot


class DeskDecision(BaseModel):
    status: str = Field(max_length=12)
    note: str = Field("", max_length=300)


@router.post("/api/public/frontdesk")
def desk_public(body: DeskIn):
    import frontdesk
    return _err(frontdesk.create, body.model_dump(), auth.REQUEST.get().get("ip", ""))


@router.post("/api/portal/frontdesk")
def desk_parent(body: DeskIn, authorization: str = Header(None), x_role: str = Header(None)):
    import frontdesk
    c = ctx(authorization, x_role, ("parent",))
    f = body.model_dump()
    f["name"] = f.get("name") or c.get("name") or "Parent"
    return _err(frontdesk.create, f, auth.REQUEST.get().get("ip", ""), c["phone"])


@router.get("/api/portal/frontdesk")
def desk_list(status: str = "", authorization: str = Header(None), x_role: str = Header(None)):
    import frontdesk
    ctx(authorization, x_role, DESK)
    return {"items": frontdesk.items(status or None)[:300], "counts": frontdesk.counts(),
            "kinds": frontdesk.KINDS, "slots": frontdesk.SLOTS}


@router.post("/api/portal/frontdesk/{fid}")
def desk_decide(fid: str, body: DeskDecision, authorization: str = Header(None), x_role: str = Header(None)):
    import frontdesk
    c = ctx(authorization, x_role, DESK)
    return _err(frontdesk.decide, fid, body.status, body.note, c.get("name") or c["phone"])


# ---------------------------------------------------------------- website content (school edits it)
SITE_EDITORS = ("admin", "superadmin")


class SiteIn(BaseModel):
    text: dict[str, str] | None = None
    facts: dict[str, str] | None = None
    hidden: list[str] | None = None
    notice: dict | None = None


@router.get("/api/public/site")
def site_public():
    import sitecontent as _site
    from fastapi.responses import JSONResponse
    d = _site.get()
    d.pop("by", None)
    return JSONResponse(d, headers={"Cache-Control": "public, max-age=30"})


@router.get("/api/portal/site")
def site_get(authorization: str = Header(None), x_role: str = Header(None)):
    import sitecontent as _site
    ctx(authorization, x_role, SITE_EDITORS)
    return _site.get() | {"history": _site.history(), "facts_fields": _site.FACTS, "sections": _site.SECTIONS}


@router.put("/api/portal/site")
def site_put(body: SiteIn, authorization: str = Header(None), x_role: str = Header(None)):
    import sitecontent as _site
    c = ctx(authorization, x_role, SITE_EDITORS)
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    out = _err(_site.save, patch, c.get("name") or c["phone"])
    auth.audit(c["phone"], "website_edit", {"fields": sorted((patch.get("text") or {}).keys())[:20]})
    return out


@router.post("/api/portal/site/undo/{i}")
def site_undo(i: int, authorization: str = Header(None), x_role: str = Header(None)):
    import sitecontent as _site
    c = ctx(authorization, x_role, SITE_EDITORS)
    return _err(_site.undo, i, c.get("name") or c["phone"])


# ---------------------------------------------------------------- bulk upload: students (class-wise), parents, teachers
UPLOADERS = ("admin", "superadmin", "principal", "correspondent")


@router.post("/api/portal/upload")
async def upload_data(request: Request, kind: str, cls: int = 0, replace: int = 0, apply: int = 0,
                      authorization: str = Header(None), x_role: str = Header(None), x_filename: str = Header("")):
    import uploads
    c = ctx(authorization, x_role, UPLOADERS)
    body = await request.body()
    if not body or len(body) > 4_000_000:
        raise HTTPException(400, "Choose an Excel (.xlsx) or CSV file under 4 MB")
    if cls and not 1 <= cls <= 10:
        raise HTTPException(400, "Class must be 1 to 10")
    try:
        res = uploads.run(kind, body, x_filename or "", cls or None, c["phone"], c["role"] in APPROVERS,
                          bool(replace), bool(apply))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        print(f"[upload] {type(e).__name__}: {str(e)[:200]}")
        raise HTTPException(400, "Could not read this file. Save it as .xlsx or .csv using the template.")
    changes = res.pop("_phone_changes", [])
    if res["applied"]:
        for label, old_ph, new_ph in changes[:200]:
            _alert_contact_change(c, f"{label}: parent mobile changed from …{str(old_ph)[-4:]} to …{str(new_ph)[-4:]} (upload)", old_ph)
        auth.audit(c["phone"], "upload", {"kind": kind, "class": cls, "added": res.get("added_count", len(res["added"])),
                                          "updated": res.get("updated_count", len(res["updated"]))})
    return res


@router.get("/api/portal/upload/template")
def upload_template(kind: str, cls: int = 0, authorization: str = Header(None), x_role: str = Header(None)):
    import uploads
    from fastapi.responses import Response
    ctx(authorization, x_role, UPLOADERS)
    if kind not in uploads.COLUMNS:
        raise HTTPException(400, "Unknown template")
    name = f"SPV_{kind}{'_class' + str(cls) if cls else ''}.xlsx"
    return Response(uploads.template(kind, cls or None),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---------------------------------------------------------------- app version (update banner / forced update)
@router.get("/api/version")
def app_version():
    import version
    from fastapi.responses import JSONResponse
    return JSONResponse({"version": version.APP_VERSION, "min_version": version.MIN_VERSION, "notes": version.NOTES},
                        headers={"Cache-Control": "no-store"})
