"""Daily backups of all school data, kept outside the database (Vercel Blob, private store).

Incremental, to save storage:
  * a FULL copy once a week (or when there is none yet), and
  * every other day only the records that CHANGED since the last backup, plus the list of all record
    names at that moment (so a restore also knows what had been deleted).
To restore a day we take the newest full copy before it and apply the daily changes after it, in order.

Every backup file is one encrypted blob (AES-256-GCM with the school's data key, the same key as the
database); inside, the records are still in their sealed database form. Without the data key a backup
is unreadable, so keep the key safe. Restores work from the backup files alone (the list of restore
points comes from the file names), so they still work if the database itself is lost.

Short-lived data (login codes, rate counters, street-name cache, live van positions) is not backed up.
"""
import base64
import gzip
import io
import json
import os
import re
import secrets
import time

import store

PREFIX = "spv-backups/"
KEEP_DAYS = int(os.getenv("BACKUP_KEEP_DAYS", "30"))
FULL_EVERY_DAYS = 7
SKIP = ("spv:van:trail:", "spv:van:latest", "spv:van:alive", "spv:van:attempts", "spv:geo", "spv:backup:")
NAME = re.compile(r"(\d{8}-\d{6})-(full|inc|prerestore)\.bin$")


# ---------------------------------------------------------------- where backup files live
class _Local:
    """Development / tests: a folder on disk."""
    def __init__(self, folder):
        from pathlib import Path
        self.d = Path(folder)
        self.d.mkdir(parents=True, exist_ok=True)

    def put(self, name, data):
        (self.d / name).write_bytes(data)

    def get(self, name):
        return (self.d / name).read_bytes()

    def list(self):
        return sorted(p.name for p in self.d.iterdir() if NAME.search(p.name))

    def delete(self, names):
        for n in names:
            (self.d / n).unlink(missing_ok=True)


class _Blob:
    """Vercel Blob, private store connected to the project (BLOB_READ_WRITE_TOKEN)."""
    def put(self, name, data):
        from vercel.blob import sync
        sync.put_blob(PREFIX + name, data, access="private", content_type="application/octet-stream",
                      allow_overwrite=True, cache_control_max_age=60)

    def get(self, name):
        from vercel.blob import sync
        return bytes(sync.get_blob(PREFIX + name, access="private").body)

    def list(self):
        from vercel.blob import sync
        return sorted(b.pathname[len(PREFIX):] for b in sync.query_blobs(prefix=PREFIX) if NAME.search(b.pathname))

    def delete(self, names):
        from vercel.blob import sync
        if names:
            sync.delete_blob([PREFIX + n for n in names])


def target():
    if os.getenv("SPV_BACKUP_DIR"):
        return _Local(os.getenv("SPV_BACKUP_DIR"))
    if os.getenv("BLOB_READ_WRITE_TOKEN"):
        return _Blob()
    return None


def ready() -> bool:
    return target() is not None


# ---------------------------------------------------------------- packing (gzip + AES-256-GCM)
def _pack(obj: dict) -> bytes:
    raw = gzip.compress(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode())
    kid = store.current_kid()
    if not kid:
        return b"SPVB0" + raw  # development only (no key): plain gzip
    nonce = secrets.token_bytes(12)
    ct = store._cipher(kid).encrypt(nonce, raw, b"spv-backup")
    return b"SPVB1" + bytes([kid]) + nonce + ct


def _unpack(data: bytes) -> dict:
    if data[:5] == b"SPVB0":
        return json.loads(gzip.decompress(data[5:]))
    if data[:5] != b"SPVB1":
        raise ValueError("This is not an SPV backup file")
    kid, nonce, ct = data[5], data[6:18], data[18:]
    try:
        raw = store._cipher(kid).decrypt(nonce, ct, b"spv-backup")
    except Exception:
        raise ValueError(f"This backup can't be opened with the current key "
                         f"({'DATA_KEY_2' if kid == 2 else 'DATA_KEY'} is needed)")
    return json.loads(gzip.decompress(raw))


# ---------------------------------------------------------------- reading the database
def _rows(since: float | None) -> tuple[dict, list[str]]:
    """(changed rows in stored/sealed form, names of ALL current records) - only lasting records."""
    if store.backend() == "postgres":
        allk = [r[0] for r in store._pg_run("SELECT k FROM spv_kv WHERE exp IS NULL AND k LIKE 'spv:%'")]
        if since is None:
            rows = store._pg_run("SELECT k, v FROM spv_kv WHERE exp IS NULL AND k LIKE 'spv:%'")
        else:
            rows = store._pg_run("""SELECT k, v FROM spv_kv WHERE exp IS NULL AND k LIKE 'spv:%'
                                    AND updated_at > to_timestamp(:s)""", s=since)
        got = dict(rows)
    else:  # local file: no change times, so every backup carries everything
        with store._lock:
            d = store._fload()
        got = {k: v for k, v in d.items() if k.startswith("spv:") and not (isinstance(v, dict) and "__exp" in v)}
        allk = list(got)
    keep = lambda k: not k.startswith(SKIP)
    return {k: v for k, v in got.items() if keep(k)}, sorted(k for k in allk if keep(k))


def _audit_rows(since: float | None) -> list:
    if store.backend() != "postgres":
        return []
    q = "SELECT extract(epoch from at), action, role, v FROM spv_audit"
    rows = store._pg_run(q + (" WHERE at > to_timestamp(:s)" if since is not None else ""),
                         **({"s": since} if since is not None else {}))
    return [[float(a), b, c, d] for a, b, c, d in rows]


# ---------------------------------------------------------------- making backups
def points() -> list[dict]:
    """Restore points, newest first: [{name, at, type}]."""
    t = target()
    if not t:
        return []
    out = []
    for n in t.list():
        m = NAME.search(n)
        import calendar
        at = calendar.timegm(time.strptime(m.group(1), "%Y%m%d-%H%M%S"))  # names are in UTC
        out.append({"name": n, "at": at, "type": m.group(2)})
    return sorted(out, key=lambda x: x["at"], reverse=True)


def run(kind: str = "auto", by: str = "cron") -> dict:
    """Make today's backup. kind: auto (full weekly, else changes only) | full | prerestore."""
    t = target()
    if not t:
        raise ValueError("Backup storage is not connected (BLOB_READ_WRITE_TOKEN missing)")
    started = time.time()
    pts = points()
    fulls = [p for p in pts if p["type"] in ("full", "prerestore")]
    if kind == "auto":
        kind = "full" if not fulls or started - fulls[0]["at"] > FULL_EVERY_DAYS * 86400 else "inc"
    db_now = float(store._pg_run("SELECT extract(epoch from now())")[0][0]) if store.backend() == "postgres" else started
    since = None
    if kind == "inc" and pts:
        last = store.get("backup:last") or {}
        # Start exactly where the last backup started, by the database's own clock (1 s overlap). If that
        # note is missing, go back 2 minutes before the newest file: a few records twice, never one missed.
        since = (last["db_at"] - 1) if last.get("name") == pts[0]["name"] and last.get("db_at") else pts[0]["at"] - 120
    rows, allk = _rows(since)
    payload = {"v": 1, "type": kind, "at": started, "since": since, "by": by, "rows": rows, "keys": allk,
               "audit": _audit_rows(since)}
    if any(p["at"] >= int(started) for p in pts):
        started = float(int(pts[0]["at"]) + 1)  # one file per second at most (names carry the second)
    name = time.strftime("%Y%m%d-%H%M%S", time.gmtime(started)) + f"-{kind}.bin"
    data = _pack(payload)
    t.put(name, data)
    removed = _prune(t)
    info = {"name": name, "type": kind, "records": len(rows), "of": len(allk), "bytes": len(data),
            "seconds": round(time.time() - started, 1), "removed_old": removed}
    store.set("backup:last", dict(info, at=started, by=by, db_at=db_now))
    return info


def _prune(t) -> int:
    """Delete backups older than KEEP_DAYS, but never a full copy that kept daily changes still depend on."""
    pts = sorted(points(), key=lambda x: x["at"])
    cutoff = time.time() - KEEP_DAYS * 86400
    keep = {p["name"] for p in pts if p["at"] >= cutoff}
    first_kept = next((p for p in pts if p["name"] in keep), None)
    if first_kept and first_kept["type"] == "inc":
        base = [p for p in pts if p["at"] < first_kept["at"] and p["type"] in ("full", "prerestore")]
        if base:
            base = base[-1]
            keep |= {p["name"] for p in pts if p["at"] >= base["at"]}
    gone = [p["name"] for p in pts if p["name"] not in keep]
    if gone:
        t.delete(gone)
    return len(gone)


# ---------------------------------------------------------------- restoring
def state_at(name: str) -> dict:
    """Rebuild the full data as it was at restore point `name` (newest full before it + changes after)."""
    t = target()
    chain_all = sorted(points(), key=lambda x: x["at"])
    idx = next((i for i, p in enumerate(chain_all) if p["name"] == name), None)
    if idx is None:
        raise ValueError("Restore point not found")
    start = max((i for i in range(idx + 1) if chain_all[i]["type"] in ("full", "prerestore")), default=None)
    if start is None:
        raise ValueError("No full backup before this point; it can't be restored")
    rows, audit, keys = {}, [], []
    for p in chain_all[start:idx + 1]:
        b = _unpack(t.get(p["name"]))
        rows.update(b["rows"])
        audit += b.get("audit", [])
        keys = b["keys"]
    keyset = set(keys)
    return {"rows": {k: v for k, v in rows.items() if k in keyset}, "keys": keys, "audit": audit,
            "at": chain_all[idx]["at"]}


def restore(name: str | None = None, data: bytes | None = None, by: str = "") -> dict:
    """Put the data back as it was at a restore point (or from a downloaded backup file).
    A full 'prerestore' backup of the current data is made first, so a restore can itself be undone."""
    if data is not None:
        b = _unpack(data)
        if b.get("type") not in ("full", "prerestore", "download"):
            raise ValueError("Use a full backup file (the one from 'Download backup')")
        snap = {"rows": b["rows"], "keys": b["keys"], "audit": b.get("audit", []), "at": b["at"]}
    else:
        snap = state_at(name)
    if not snap["keys"]:
        raise ValueError("This backup is empty; refusing to restore it")
    try:
        pre = run("prerestore", by=by or "restore") if ready() else None
    except Exception as e:
        raise ValueError(f"Could not save the current data before restoring ({type(e).__name__}); nothing changed")
    cur_rows, cur_keys = _rows(None)
    drop = [k for k in cur_keys if k not in set(snap["keys"])]
    if store.backend() == "postgres":
        conn_rows = list(snap["rows"].items())
        for i in range(0, len(conn_rows), 200):
            store._raw_set_many(dict(conn_rows[i:i + 200]))
        if drop:
            store._pg_run("DELETE FROM spv_kv WHERE k = ANY(:ks)", ks=drop)
        if snap["audit"]:  # bring back activity entries that were lost (no duplicates: same time + action)
            have = {(round(float(a), 3), b) for a, b in store._pg_run(
                "SELECT extract(epoch from at), action FROM spv_audit")}
            for at, action, role, v in snap["audit"]:
                if (round(float(at), 3), action) not in have:
                    store._pg_run("INSERT INTO spv_audit (at, action, role, v) VALUES (to_timestamp(:t), :a, :r, CAST(:v AS JSONB))",
                                  t=float(at), a=action, r=role, v=json.dumps(v, ensure_ascii=False))
    else:
        with store._lock:
            d = store._fload()
            for k in drop:
                d.pop(k, None)
            d.update(snap["rows"])
            store._fsave(d)
    return {"restored_to": snap["at"], "records": len(snap["rows"]), "removed": len(drop),
            "undo_point": pre["name"] if pre else None}


def download() -> tuple[str, bytes]:
    """One encrypted file with ALL data, for the super admin to keep outside Vercel (laptop, Google Drive)."""
    rows, allk = _rows(None)
    now = time.time()
    data = _pack({"v": 1, "type": "download", "at": now, "rows": rows, "keys": allk, "audit": _audit_rows(None)})
    return f"spv-backup-{time.strftime('%Y-%m-%d', time.localtime(now))}.spvbackup", data


# ---------------------------------------------------------------- check a backup file (no restore)
def inspect(data: bytes) -> dict:
    """Open a downloaded backup with the school's key and say what is inside, without changing anything."""
    b = _unpack(data)
    rows = b.get("rows", {})

    def count(key):
        k = "spv:" + key
        if k not in rows:
            return None
        try:
            v = store._open(k, rows[k])
            v = store._unwrap(v)
            return len(v) if isinstance(v, (list, dict)) else None
        except Exception:
            return None
    return {"at": b.get("at"), "type": b.get("type"), "records": len(rows), "students": count("students"),
            "staff": count("staff_roles"), "routes": count("routes"), "fee_entries": count("fee_entries"),
            "activity": len(b.get("audit", [])), "key": "DATA_KEY_2" if data[5:6] == b"\x02" else "DATA_KEY"}


# ---------------------------------------------------------------- weekly copy to the owner's own computer
# A download key lets ONE computer fetch the encrypted full backup and nothing else. Only its hash is
# stored. The key lives inside the setup file the super admin downloads; it can be cancelled any time.
def copy_keys() -> list[dict]:
    return store.get("backup:copykeys", []) or []


def make_copy_key(label: str, by: str) -> str:
    import hashlib
    token = "spvdl_" + secrets.token_urlsafe(32)
    rec = {"id": secrets.token_hex(4), "h": hashlib.sha256(token.encode()).hexdigest(), "label": label[:60],
           "by": by, "at": int(time.time()), "last": None, "count": 0}

    def add(cur):
        if len([x for x in cur if not x.get("off")]) >= 3:
            raise ValueError("Three computers already have weekly copies. Cancel one first.")
        return cur + [rec]
    store.update("backup:copykeys", add, [])
    return token


def use_copy_key(token: str) -> dict | None:
    import hashlib, hmac as _h
    if not token.startswith("spvdl_"):
        return None
    h = hashlib.sha256(token.encode()).hexdigest()
    hit = {}

    def touch(cur):
        for x in cur:
            if not x.get("off") and _h.compare_digest(x["h"], h):
                x["last"], x["count"] = int(time.time()), x.get("count", 0) + 1
                hit["x"] = dict(x)
        return cur
    store.update("backup:copykeys", touch, [])
    return hit.get("x")


def cancel_copy_key(kid: str) -> None:
    def off(cur):
        for x in cur:
            if x["id"] == kid:
                x["off"] = int(time.time())
        return cur
    store.update("backup:copykeys", off, [])


WEEKLY_PS1 = r'''# SPV School - weekly backup copy to this computer (made by the SPV Portal app)
# Every week: download the full encrypted backup into this folder, then delete copies older than 14 days.
# A copy is deleted only after a new one has downloaded and been checked, so this folder is never empty.
$ErrorActionPreference = 'Stop'
$Dir  = Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'SPV Backups'
$Url  = '__URL__'
$Key  = '__KEY__'
$Keep = 14
$Log  = Join-Path $Dir 'backup-log.txt'
New-Item -ItemType Directory -Force -Path $Dir | Out-Null
$name = 'spv-backup-' + (Get-Date -Format 'yyyy-MM-dd') + '.spvbackup'
$tmp  = Join-Path $Dir ($name + '.part')
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -Uri $Url -Headers @{ Authorization = "Bearer $Key" } -OutFile $tmp -UseBasicParsing -TimeoutSec 180
    $bytes = [IO.File]::ReadAllBytes($tmp)
    if ($bytes.Length -lt 200 -or [Text.Encoding]::ASCII.GetString($bytes, 0, 4) -ne 'SPVB') { throw 'The download was not a backup file' }
    Move-Item -Force $tmp (Join-Path $Dir $name)
    $old = Get-ChildItem $Dir -Filter 'spv-backup-*.spvbackup' | Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-$Keep) }
    if ($old) { $old | Remove-Item -Force }
    Add-Content $Log ("{0}  OK      {1}  {2:N0} KB  (deleted {3} old)" -f (Get-Date -Format 'yyyy-MM-dd HH:mm'), $name, ($bytes.Length / 1KB), @($old).Count)
} catch {
    Remove-Item $tmp -ErrorAction SilentlyContinue
    Add-Content $Log ("{0}  FAILED  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm'), $_.Exception.Message)
    exit 1
}
'''

INSTALL_PS1 = r'''$ErrorActionPreference = 'Stop'
$Dir = Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'SPV Backups'
New-Item -ItemType Directory -Force -Path $Dir | Out-Null
$Script = Join-Path $Dir 'spv-weekly-backup.ps1'
[IO.File]::WriteAllText($Script, [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__WEEKLY__')))
$action   = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $Script + '"')
$trigger  = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At 11am
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 15)
$me       = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
try {
    Register-ScheduledTask -TaskName 'SPV School weekly backup' -Action $action -Trigger $trigger -Settings $settings -Principal $me `
        -Description 'Downloads the SPV School backup every Sunday and deletes copies older than 2 weeks.' -Force | Out-Null
} catch {
    Write-Host ('Could not create the weekly task: ' + $_.Exception.Message) -ForegroundColor Red
    Write-Host 'Right-click SPV-weekly-backup-setup.cmd and choose "Run as administrator", then try again.'
    return
}
Write-Host ''
Write-Host 'Weekly backup is set up: every Sunday at 11 AM (or the next time this PC is on).' -ForegroundColor Green
Write-Host ('Folder: ' + $Dir)
Write-Host 'Making the first copy now...'
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $Script
if ($LASTEXITCODE -eq 0) { Write-Host 'First copy saved.' -ForegroundColor Green } else { Write-Host 'First copy failed - see backup-log.txt in the folder.' -ForegroundColor Red }
Get-Content (Join-Path $Dir 'backup-log.txt') -Tail 1
Start-Process explorer.exe $Dir
'''


def windows_setup(token: str, url: str) -> bytes:
    """A double-click .cmd that installs the weekly copy (no admin rights needed). The installer is the
    text after the #SPV-INSTALL# marker; cmd stops before it and PowerShell reads it from this same file."""
    weekly = WEEKLY_PS1.replace("__URL__", url).replace("__KEY__", token)
    inst = INSTALL_PS1.replace("__WEEKLY__", base64.b64encode(weekly.encode("utf-8")).decode())
    cmd = ("@echo off\r\n"
           "title SPV School - weekly backup setup\r\n"
           "echo Setting up the weekly SPV School backup on this computer...\r\n"
           'set "SPVSELF=%~f0"\r\n'
           "powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "
           "\"$t=[IO.File]::ReadAllText($env:SPVSELF); $i=$t.LastIndexOf('#SPV-INSTALL#'); "
           "Invoke-Expression $t.Substring($i+13)\"\r\n"
           "echo.\r\n"
           "echo You can close this window.\r\n"
           "pause\r\n"
           "exit /b\r\n"
           "#SPV-INSTALL#\r\n")
    return (cmd + inst.replace("\r\n", "\n").replace("\n", "\r\n")).encode("ascii")
