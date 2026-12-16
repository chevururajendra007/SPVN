"""Bulk upload from Excel (.xlsx) or CSV, done by the school office (admin, super admin, principal, correspondent).

  students  - one class at a time: new admissions are added, existing ones (same Admission No) are updated
  parents   - update parent name / mobile / area of existing students, matched by Admission No
  teachers  - class teachers: name, mobile, class (and subject); they can then log in to the portal

Every upload is checked first (preview: what will be added, changed or rejected per row) and saved only when
the user confirms. Fee columns are applied only for principal-level roles. Removing students who are not in the
file ("replace this class") is also principal-level only. Uploads can never give anyone a management role.
"""
import csv
import io
import re
import time

import store

COLUMNS = {
    "students": ["Admission No", "Student Name", "Class", "Section", "Gender", "Parent Name", "Parent Mobile",
                 "Area", "Route", "Bus Stop", "Annual Fee"],
    "parents": ["Admission No", "Parent Name", "Parent Mobile", "Area"],
    "teachers": ["Teacher Name", "Mobile", "Class Teacher Of", "Subject"],
}
ALIASES = {  # header text people actually use -> our field
    "admission no": "id", "admission number": "id", "adm no": "id", "admn no": "id", "roll no": "id", "id": "id",
    "student name": "name", "name of the student": "name", "student": "name", "name": "name",
    "class": "class", "std": "class", "standard": "class", "section": "section", "sec": "section",
    "gender": "gender", "sex": "gender", "boy/girl": "gender",
    "parent name": "parent", "father name": "parent", "father": "parent", "mother name": "parent", "guardian": "parent",
    "parent mobile": "phone", "mobile": "phone", "phone": "phone", "mobile no": "phone", "phone number": "phone",
    "father mobile": "phone", "contact": "phone", "area": "area", "village": "area", "place": "area",
    "route": "route", "bus route": "route", "van": "route", "bus stop": "stop", "stop": "stop",
    "annual fee": "fee_total", "fee": "fee_total", "total fee": "fee_total",
    "teacher name": "tname", "teacher": "tname", "class teacher of": "tclass", "class teacher": "tclass",
    "subject": "subject", "subjects": "subject",
}


def safe_xlsx(content: bytes, max_unzipped: int = 60_000_000, max_files: int = 300):
    """Refuse 'zip bombs': a small .xlsx that unpacks to gigabytes would crash the server."""
    import zipfile
    try:
        z = zipfile.ZipFile(io.BytesIO(content))
        infos = z.infolist()
    except zipfile.BadZipFile:
        raise ValueError("This is not a valid Excel (.xlsx) file")
    if len(infos) > max_files or sum(i.file_size for i in infos) > max_unzipped or \
            any(i.compress_size and i.file_size / i.compress_size > 1000 for i in infos):
        raise ValueError("This Excel file is too large or damaged. Save a fresh copy from the template.")


def _rows(content: bytes, filename: str) -> list[dict]:
    if filename.lower().endswith(".csv") or content[:4] != b"PK\x03\x04":
        text = content.decode("utf-8-sig", errors="replace")
        data = list(csv.reader(io.StringIO(text)))
    else:
        safe_xlsx(content)
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
        ws = wb[wb.sheetnames[0]]
        data = [list(r) for r in ws.iter_rows(values_only=True)]
    data = [r for r in data if r and any(str(c or "").strip() for c in r)]
    if len(data) < 2:
        raise ValueError("The file has no rows under the header. Use the template.")
    head = [ALIASES.get(re.sub(r"[^a-z/ ]", "", str(h or "").lower()).strip(), "") for h in data[0]]
    if not any(head):
        raise ValueError("Could not find the column names in the first row. Use the template.")
    out = []
    for i, r in enumerate(data[1:], 2):
        d = {"_row": i}
        for k, v in zip(head, r):
            if k and v not in (None, ""):
                d[k] = (str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)).strip()
        out.append(d)
    if len(out) > 2000:
        raise ValueError("Too many rows (max 2000 per file)")
    return out


def _gender(g: str) -> str:
    g = (g or "").strip().lower()
    return "M" if g in ("m", "male", "boy", "b") else "F" if g in ("f", "female", "girl", "g") else ""


def _route_stop(route: str, stop: str, routes: list[dict]) -> tuple[str, str]:
    route = (route or "").strip().lower()
    r = next((x for x in routes if route and (x["id"].lower() == route or x["name"].lower() == route
                                               or x["name"].lower().startswith(route))), None)
    if not r:
        return "Own", ""
    s = next((x["id"] for x in r.get("stops", []) if x["name"].lower() == (stop or "").strip().lower()), "")
    return r["id"], s


def run(kind: str, content: bytes, filename: str, cls: int | None, by: str, can_fees: bool,
        replace: bool = False, apply: bool = False) -> dict:
    import school
    if kind not in COLUMNS:
        raise ValueError("Choose what you are uploading")
    rows = _rows(content, filename)
    res = {"kind": kind, "added": [], "updated": [], "unchanged": 0, "errors": [], "removed": [], "applied": False}

    if kind == "teachers":
        team = school.team()
        new_team = list(team)
        for r in rows:
            name, phone, tcls = r.get("tname") or r.get("name"), r.get("phone"), r.get("tclass") or r.get("class")
            try:
                from auth import norm_phone, valid_mobile
                phone = norm_phone(phone or "")
                if not name or not valid_mobile(phone):
                    raise ValueError("needs Teacher Name and a valid 10-digit Mobile")
                tcls = int(tcls)
                if not 1 <= tcls <= 10:
                    raise ValueError("Class Teacher Of must be 1 to 10")
            except (ValueError, TypeError) as e:
                res["errors"].append(f"Row {r['_row']}: {e if str(e) else 'Class Teacher Of must be a number'}")
                continue
            old = next((m for m in new_team if m["phone"] == phone and m["role"] == "teacher"), None)
            others = [m for m in new_team if m["role"] == "teacher" and m.get("class") == tcls and m["phone"] != phone]
            new_team = [m for m in new_team if not (m["role"] == "teacher" and (m["phone"] == phone or m in others))]
            new_team.append({"phone": phone, "name": name[:60], "role": "teacher", "class": tcls,
                             "subject": (r.get("subject") or "")[:60]})
            label = f"{name} · Class {tcls}" + (f" (replaces {', '.join(o['name'] for o in others)})" if others else "")
            (res["updated"] if old else res["added"]).append(label)
        if apply and (res["added"] or res["updated"]):
            store.update("staff_roles", lambda cur: [m for m in cur if m["role"] != "teacher"]
                         + [m for m in new_team if m["role"] == "teacher"], [])
            res["applied"] = True
        res.update(added_count=len(res["added"]), updated_count=len(res["updated"]), removed_count=0)
        return res

    studs = school.students()
    by_id = {s["id"]: i for i, s in enumerate(studs)}
    routes = school.routes()
    seen = set()
    touched = {}
    for r in rows:
        sid = (r.get("id") or "").upper()
        try:
            if kind == "parents":
                if sid not in by_id:
                    raise ValueError(f"Admission No {sid or '(empty)'} not found")
                cur = studs[by_id[sid]]
                f = {k: r[k] for k in ("parent", "phone", "area") if r.get(k)}
                new = school._clean_student(f, cur, False)
            else:
                rc = r.get("class") or cls
                if cls and rc and int(rc) != int(cls):
                    raise ValueError(f"is Class {rc}, but you chose Class {cls}")
                route, stop = _route_stop(r.get("route", ""), r.get("stop", ""), routes) if r.get("route") else (None, None)
                f = {"name": r.get("name"), "class": rc, "section": r.get("section"), "gender": _gender(r.get("gender", "")) or None,
                     "parent": r.get("parent"), "phone": r.get("phone"), "area": r.get("area"), "route": route, "stop": stop}
                f = {k: v for k, v in f.items() if v not in (None, "")}
                if r.get("fee_total") and can_fees:
                    f["fee_total"] = int(float(re.sub(r"[^0-9.]", "", r["fee_total"]) or 0))
                if not sid:
                    raise ValueError("needs an Admission No")
                if sid in seen:
                    raise ValueError(f"Admission No {sid} is repeated in the file")
                if sid in by_id:
                    cur = studs[by_id[sid]]
                else:
                    cur = {"id": sid, "sno": 0, "name": "", "class": rc, "section": "A", "gender": "", "parent": "",
                           "phone": "", "route": "Own", "stop": "", "area": "", "marks": {}, "fee_total": 0, "fee_paid": 0}
                new = school._clean_student(f, cur, can_fees)
            seen.add(sid)
        except (ValueError, TypeError) as e:
            res["errors"].append(f"Row {r['_row']}: {e}")
            continue
        label = f"{sid} · {new['name']} · Class {new['class']}"
        if sid in by_id:
            before = studs[by_id[sid]]
            same = lambda x, y: str("" if x is None else x) == str("" if y is None else y)
            if not all(same(before.get(k), new.get(k)) for k in ("name", "class", "section", "gender", "parent", "phone",
                                                                 "area", "route", "stop", "fee_total")):
                res["updated"].append(label)
                if before.get("phone") and str(new.get("phone")) != str(before.get("phone")):
                    res.setdefault("_phone_changes", []).append((label, before["phone"], new.get("phone")))
                studs[by_id[sid]] = new
                touched[sid] = new
            else:
                res["unchanged"] += 1
        else:
            new["sno"] = 1 + max([x.get("sno", 0) for x in studs if int(x["class"]) == int(new["class"])] + [0])
            studs.append(new)
            by_id[sid] = len(studs) - 1
            touched[sid] = new
            res["added"].append(label)
    if kind == "students" and replace:
        if not can_fees:
            raise ValueError("Only the principal / correspondent / super admin can remove students not in the file")
        if not cls:
            raise ValueError("Choose the class to replace")
        gone = [s for s in studs if int(s["class"]) == int(cls) and s["id"] not in seen]
        res["removed"] = [f"{s['id']} · {s['name']}" for s in gone]
        studs = [s for s in studs if s not in gone]
    if apply and (res["added"] or res["updated"] or res["removed"]):
        gone_ids = {x.split(" · ")[0] for x in res["removed"]}

        def merge(cur):  # apply only this file's changes onto the latest list; keep fee payments made meanwhile
            out = []
            for x in cur:
                if x["id"] in gone_ids:
                    continue
                n = touched.pop(x["id"], None)
                if n is not None:
                    n = dict(n, fee_paid=x.get("fee_paid", n.get("fee_paid", 0)))
                    if x.get("payments"):
                        n["payments"] = x["payments"]
                out.append(n or x)
            return out + list(touched.values())
        store.update("students", merge, [])
        store.push("upload_log", {"at": int(time.time()), "by": by, "kind": kind, "class": cls,
                                  "added": len(res["added"]), "updated": len(res["updated"]),
                                  "removed": len(res["removed"])}, cap=500)
        res["applied"] = True
    for k in ("added", "updated", "removed"):
        res[f"{k}_count"] = len(res[k])
        res[k] = res[k][:300]
    res["errors"] = res["errors"][:200]
    return res


def template(kind: str, cls: int | None = None) -> bytes:
    """Excel template; for students of one class it is pre-filled with the current list (edit and upload)."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    import school
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = kind.title()
    cols = COLUMNS[kind]
    ws.append(cols)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1C2577")
    names = {r["id"]: r["name"] for r in school.routes()}
    stopn = lambda s: school.stop_name(s.get("route"), s.get("stop"))
    if kind in ("students", "parents"):
        for s in sorted(school.students(), key=lambda x: (int(x["class"]), x.get("sno", 0))):
            if cls and int(s["class"]) != int(cls):
                continue
            if kind == "students":
                ws.append([s["id"], s["name"], s["class"], s.get("section", "A"), s.get("gender", ""), s.get("parent", ""),
                           s.get("phone", ""), s.get("area", ""), names.get(s.get("route"), ""), stopn(s), s.get("fee_total", "")])
            else:
                ws.append([s["id"], s.get("parent", ""), s.get("phone", ""), s.get("area", "")])
    elif kind == "teachers":
        for t in school.team():
            if t["role"] == "teacher":
                ws.append([t["name"], t["phone"], t.get("class") or "", t.get("subject", "")])
    for row in ws.iter_rows(min_row=2):  # a name like =HYPERLINK(...) must stay text, never a formula
        for c in row:
            if isinstance(c.value, str) and c.value[:1] in ("=", "+", "-", "@", "\t", "\r"):
                c.value = "'" + c.value
    for i, c in enumerate(cols):
        ws.column_dimensions[chr(65 + i)].width = max(14, len(c) + 4)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
