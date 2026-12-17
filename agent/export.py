"""Readable Excel export of the school data (super admin only).

Unlike a backup, this file is NOT encrypted: anyone who has it can read names, mobile numbers and fees.
It is for working with the data in Excel, not for safekeeping (use the encrypted backups for that).
"""
import datetime as dt
import io
import time

import store

ROLE = {"superadmin": "Super admin", "principal": "Principal", "correspondent": "Correspondent",
        "admin": "Admin", "teacher": "Class teacher", "driver": "Van driver"}


def _safe(v):
    """Text that starts like a formula stays text (no =HYPERLINK tricks when opened in Excel)."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def _when(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%d-%m-%Y %H:%M") if ts else ""


def build(attendance_days: int = 60) -> tuple[str, bytes]:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    import frontdesk
    import school

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    head_font, head_fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="16204A")

    def sheet(title, cols, rows, widths=None):
        ws = wb.create_sheet(title)
        ws.append(cols)
        for c in ws[1]:
            c.font, c.fill = head_font, head_fill
            c.alignment = Alignment(vertical="center")
        for r in rows:
            ws.append([_safe(v) for v in r])
        ws.freeze_panes = "A2"
        if rows:
            ws.auto_filter.ref = ws.dimensions
        for i, col in enumerate(cols, 1):
            w = (widths or {}).get(col) or min(40, max(10, len(col) + 2,
                                                       *[len(str(r[i - 1] or "")) + 2 for r in rows[:300]] or [0]))
            ws.column_dimensions[get_column_letter(i)].width = w
        return ws

    studs = sorted(school.students(), key=lambda s: (int(s["class"]), str(s.get("section") or ""), s.get("sno", 0)))
    routes = {r["id"]: r for r in school.routes()}
    sheet("Students", ["Admission no", "Name", "Class", "Section", "Gender", "Parent", "Parent mobile", "Van route",
                       "Fee total", "Fee paid", "Balance"],
          [[s["id"], s["name"], int(s["class"]), s.get("section") or "", s.get("gender") or "", s.get("parent") or "",
            s.get("phone") or "", (routes.get(s.get("route")) or {}).get("name") or s.get("route") or "",
            int(s.get("fee_total") or 0), int(s.get("fee_paid") or 0),
            int(s.get("fee_total") or 0) - int(s.get("fee_paid") or 0)] for s in studs])

    who = {m["phone"]: f"{m.get('name') or ROLE.get(m['role'], m['role'])}" for m in school.team()}
    nm = lambda ph: who.get(ph, ph or "")
    pays = [[p.get("date") or "", s["id"], s["name"], int(s["class"]), int(p.get("amount") or 0), p.get("mode") or "",
             p.get("ref") or "", nm(p.get("entered_by")), nm(p.get("approved_by"))]
            for s in studs for p in (s.get("payments") or [])]
    sheet("Fee payments", ["Date", "Admission no", "Name", "Class", "Amount", "Mode", "Reference", "Entered by",
                           "Approved by"], sorted(pays, key=lambda r: r[0], reverse=True))

    ents = store.get("fee_entries", []) or []
    sheet("Fee entries", ["Entered on", "Status", "Admission no", "Name", "Class", "Amount", "Mode", "Reference",
                          "Entered by", "Decided by", "Reason"],
          [[_when(e.get("at")), e.get("status"), e.get("student"), e.get("name"), e.get("class"), e.get("amount"),
            e.get("mode"), e.get("ref") or "", e.get("by_name") or e.get("by") or "", e.get("decided_by") or "",
            e.get("reason") or ""] for e in ents])

    sheet("Staff & logins", ["Name", "Mobile", "Role", "Class"],
          [[m.get("name") or "", m.get("phone") or "", ROLE.get(m["role"], m["role"]), m.get("class") or ""]
           for m in sorted(school.team(), key=lambda m: (m["role"], str(m.get("class") or "")))])

    vans = []
    for r in routes.values():
        vans.append([r["id"], r.get("name") or "", r.get("van_no") or "", r.get("van_model") or "", r.get("seats") or "",
                     r.get("driver") or "", r.get("driver_phone") or "", r.get("licence_no") or "",
                     r.get("licence_expiry") or "", r.get("attender") or "", r.get("attender_phone") or "",
                     r.get("insurance_expiry") or "", r.get("fitness_expiry") or "",
                     sum(1 for s in studs if s.get("route") == r["id"]),
                     " → ".join(st.get("name", "") for st in r.get("stops") or [] if isinstance(st, dict))])
    sheet("Vans & routes", ["Route", "Name", "Van no", "Model", "Seats", "Driver", "Driver mobile", "Licence no",
                            "Licence expiry", "Attender", "Attender mobile", "Insurance expiry", "Fitness expiry",
                            "Students", "Stops (in order)"], vans, {"Stops (in order)": 70})

    today = dt.date.fromisoformat(school.today())
    days = [(today - dt.timedelta(days=i)).isoformat() for i in range(attendance_days)]
    keys = [f"att:{d}:{c}" for d in days for c in range(1, 11)]
    got = {}
    for i in range(0, len(keys), 200):
        got.update(store.get_many(keys[i:i + 200]))
    names = {s["id"]: s["name"] for s in studs}
    att = []
    for k in keys:
        sh = got.get(k)
        if not sh:
            continue
        marks = sh.get("marks") or {}
        absent = [sid for sid, v in marks.items() if v == "A"]
        att.append([sh.get("date"), sh.get("class"), sum(1 for v in marks.values() if v == "P"), len(absent),
                    ", ".join(f"{names.get(sid, sid)} ({sid})" for sid in absent), sh.get("by_name") or ""])
    sheet(f"Attendance ({attendance_days} days)", ["Date", "Class", "Present", "Absent", "Absent students", "Marked by"],
          att, {"Absent students": 70})

    fd = frontdesk.items() if hasattr(frontdesk, "items") else (store.get("frontdesk", []) or [])
    sheet("Enquiries & visits", ["Received", "Type", "Status", "Name", "Mobile", "Child", "Class", "Date wanted",
                                 "Time", "Message", "From", "Handled by", "Note"],
          [[_when(x.get("at")), x.get("kind"), x.get("status"), x.get("name"), x.get("phone"), x.get("child") or "",
            x.get("cls") or "", x.get("date") or "", x.get("slot") or "", x.get("msg") or "", x.get("from") or "",
            x.get("by") or "", x.get("note") or ""] for x in fd], {"Message": 60})

    info = wb.create_sheet("About this file", 0)
    for row in (["SPV School data export"], [f"Made on {_when(time.time())} (IST)"], [],
                ["This file is NOT encrypted. It contains children's names, parents' mobile numbers and fees."],
                ["Keep it private, don't forward it, and delete it when you are done."],
                ["For safekeeping use the encrypted backups (Backups tab), not this file."], [],
                ["Sheets:"], *[[f"  {ws.title}: {ws.max_row - 1} rows"] for ws in wb.worksheets if ws.title != "About this file"]):
        info.append(row)
    info["A1"].font = Font(bold=True, size=14)
    info.column_dimensions["A"].width = 95

    buf = io.BytesIO()
    wb.save(buf)
    return f"SPV-school-data-{today.isoformat()}.xlsx", buf.getvalue()
