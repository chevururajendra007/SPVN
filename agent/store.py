"""Storage for the SPV portal: a small key -> JSON document API on the Vercel (Neon) Postgres database.

Security (see docs/SECURITY.md):
  * Production uses ONLY the Vercel Neon Postgres database (DATABASE_URL, added by the Vercel Neon
    integration). If it is missing on Vercel the app refuses to start ("fail closed"); it never falls
    back to a temporary or local file.
  * Every connection is TLS with certificate AND hostname verification. A non-local database URL with
    sslmode=disable is rejected.
  * Every stored value is encrypted in the app with AES-256-GCM before it reaches the database
    (DATA_KEY, a Vercel environment secret). Someone with database access but without the Vercel key
    sees only ciphertext. The key name is bound to each value so ciphertexts cannot be swapped.
  * Database credentials and DATA_KEY live only in Vercel environment variables, never in code.
  * A local JSON file is allowed only for development and tests on a laptop (never on Vercel).

Keys (prefixed "spv:"): students, staff_roles, routes, circulars, updates, outbox, audit, meta,
  att:<date>:<class>, hw:<class>, feerem:<student id>, otp:<phone>, van:latest, van:trail:<device>
"""
import base64
import json
import os
import secrets
import ssl
import threading
import time
import urllib.parse
from pathlib import Path

PREFIX = "spv:"
_lock = threading.RLock()


class StorageError(RuntimeError):
    pass


def _pg_url() -> str:
    """Direct (unpooled) Neon connection first. Neon's pooler (PgBouncer, transaction mode) can send the
    two halves of one query to different servers, which pg8000 reports as
    'unnamed prepared statement does not exist'. Each app instance keeps only one connection anyway."""
    for k in ("DATABASE_URL_UNPOOLED", "POSTGRES_URL_NON_POOLING", "DATABASE_URL", "POSTGRES_URL"):
        v = (os.getenv(k) or "").strip()
        if v:
            return v
    return ""


def on_vercel() -> bool:
    return bool(os.getenv("VERCEL"))


def backend() -> str:
    if _pg_url():
        return "postgres"
    if on_vercel():
        raise StorageError("Database not configured: connect the Vercel Neon database (DATABASE_URL).")
    return "file"


def _require_key():
    """Fail closed: on Vercel, children's data is never written unencrypted (review M5)."""
    if on_vercel() and not current_kid():
        raise StorageError("DATA_KEY is not set: refusing to store school data unencrypted.")


def durable() -> bool:
    return backend() == "postgres" or not on_vercel()


# ---------------------------------------------------------------- encryption (AES-256-GCM)
# Two key slots, so the key can be replaced without losing data:
#   DATA_KEY    the original key (slot 1)
#   DATA_KEY_2  a newer key (slot 2). When it is set, everything new is sealed with it and older records
#               are moved over automatically (rotate_keys). The original key is then no longer needed.
# Each sealed record says which slot sealed it ("kid"), so reading never has to guess.
_aeads = {}


def _env_any_case(name: str) -> str:
    """Env value by name, ignoring letter case (the owner added 'Data_Key_2' in Vercel)."""
    v = os.getenv(name)
    if v is None:
        v = next((val for k, val in os.environ.items() if k.upper() == name), "")
    return (v or "").strip()


def _decode_key(name: str):
    raw = _env_any_case(name) if name == "DATA_KEY_2" else os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        key = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except Exception:
        key = b""
    if len(key) != 32:
        raise StorageError(f"{name} must be 32 bytes, base64 encoded")
    return key


def _key_bytes(kid: int | None = None):
    if kid is None:
        kid = current_kid()
    return _decode_key("DATA_KEY_2" if kid == 2 else "DATA_KEY") if kid else None


def key2_problem() -> str | None:
    """Why DATA_KEY_2 can't be used (None = fine or not set). A bad value is ignored, never fatal."""
    if not _env_any_case("DATA_KEY_2"):
        return None
    try:
        _decode_key("DATA_KEY_2")
        return None
    except StorageError:
        return "DATA_KEY_2 is set but is not a valid key (it must be the exact 43-character key from the app)"


def current_kid() -> int:
    """Which key slot new data is sealed with (0 = none). A broken DATA_KEY_2 falls back to DATA_KEY."""
    if _env_any_case("DATA_KEY_2") and key2_problem() is None:
        return 2
    return 1 if os.getenv("DATA_KEY", "").strip() else 0


def encryption_on() -> bool:
    return current_kid() > 0


def _cipher(kid: int):
    if kid not in _aeads:
        k = _key_bytes(kid)
        if k is None:
            raise StorageError(f"Data was sealed with {'DATA_KEY_2' if kid == 2 else 'DATA_KEY'}, which is not set")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        _aeads[kid] = AESGCM(k)
    return _aeads[kid]


def _seal(key: str, value):
    """Encrypt one value. The storage key is authenticated data, so a value cannot be moved to another key."""
    kid = current_kid()
    if not kid:
        return value
    nonce = secrets.token_bytes(12)
    ct = _cipher(kid).encrypt(nonce, json.dumps(value, ensure_ascii=False).encode(), key.encode())
    out = {"enc": 1, "d": base64.b64encode(nonce + ct).decode()}
    if kid != 1:
        out["kid"] = kid
    return out


def _open(key: str, stored):
    if isinstance(stored, dict) and stored.get("enc") == 1 and "d" in stored:
        blob = base64.b64decode(stored["d"])
        return json.loads(_cipher(int(stored.get("kid", 1))).decrypt(blob[:12], blob[12:], key.encode()))
    return stored  # older plaintext row (encrypted on the next write, or by encrypt_existing())


def _unwrap(val):
    if isinstance(val, dict) and "__exp" in val:
        return None if val["__exp"] < time.time() else val["v"]
    return val


# ---------------------------------------------------------------- Postgres (pg8000, pure Python)
_pg = None


def _ssl_context(url: urllib.parse.ParseResult):
    q = urllib.parse.parse_qs(url.query)
    local = url.hostname in ("localhost", "127.0.0.1", "::1")
    if q.get("sslmode") == ["disable"]:
        if local:
            return None  # laptop / test database only
        raise StorageError("Refusing an unencrypted database connection (sslmode=disable)")
    ctx = ssl.create_default_context()          # verifies the server certificate ...
    ctx.check_hostname = True                    # ... and that it belongs to this host
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return None if local and not q.get("sslmode") else ctx


def _pg_conn():
    global _pg
    if _pg is None:
        import pg8000.native
        u = urllib.parse.urlparse(_pg_url())
        _pg = pg8000.native.Connection(
            user=urllib.parse.unquote(u.username or ""), password=urllib.parse.unquote(u.password or ""),
            host=u.hostname, port=u.port or 5432, database=(u.path or "/postgres")[1:],
            ssl_context=_ssl_context(u), timeout=8, application_name="spv-portal")
        _pg.run("""CREATE TABLE IF NOT EXISTS spv_kv (
                     k TEXT PRIMARY KEY, v JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        _pg.run("ALTER TABLE spv_kv ADD COLUMN IF NOT EXISTS exp TIMESTAMPTZ")
        _pg.run("""CREATE TABLE IF NOT EXISTS spv_audit (
                     id BIGSERIAL PRIMARY KEY, at TIMESTAMPTZ NOT NULL DEFAULT now(),
                     action TEXT NOT NULL, role TEXT NOT NULL DEFAULT '', v JSONB NOT NULL)""")
        _pg.run("CREATE INDEX IF NOT EXISTS spv_audit_at ON spv_audit (at DESC)")
        _pg.run("""CREATE TABLE IF NOT EXISTS spv_ctr (
                     k TEXT PRIMARY KEY, n BIGINT NOT NULL, exp TIMESTAMPTZ NOT NULL)""")
    return _pg


_pg_lock = threading.RLock()  # one connection per instance; requests run in parallel threads


_TIMING = None  # set below (per request: [queries, ms])


def timing() -> tuple[int, float]:
    t = _TIMING.get() if _TIMING else None
    return (t[0], t[1]) if t else (0, 0.0)


def _pg_run(sql, **params):
    t0 = time.perf_counter()
    try:
        return _pg_run_inner(sql, **params)
    finally:
        t = _TIMING.get() if _TIMING else None
        if t is not None:
            t[0] += 1
            t[1] += (time.perf_counter() - t0) * 1000


def _pg_run_inner(sql, **params):
    global _pg
    with _pg_lock:
        for attempt in (1, 2):  # reconnect once if Neon closed an idle connection (fail fast if it is down)
            try:
                return _pg_conn().run(sql, **params)
            except StorageError:
                raise
            except Exception:
                try:
                    if _pg is not None:
                        _pg.close()
                except Exception:
                    pass
                _pg = None
                if attempt == 2:
                    raise


def tls_status() -> dict:
    """What the live connection is actually using (for the admin status card)."""
    if backend() != "postgres":
        return {"tls": False}
    rows = _pg_run("SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
    return {"tls": bool(rows and rows[0][0]), "version": rows[0][1] if rows else None}


# ---------------------------------------------------------------- local file (development only)
def _file() -> Path:
    return Path(os.getenv("SPV_STORE_FILE", Path(__file__).parent / "spv_store.json"))


def _fload() -> dict:
    f = _file()
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


def _fsave(d: dict):
    f = _file()
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    tmp.replace(f)


# ---------------------------------------------------------------- raw read/write (stored form)
def _raw_get(k):
    if backend() == "postgres":
        rows = _pg_run("SELECT v FROM spv_kv WHERE k = :k", k=k)
        return rows[0][0] if rows else None  # pg8000 already decodes JSONB
    with _lock:
        return _fload().get(k)


def _raw_set_many(items: dict, ttl: int | None = None):
    if backend() == "postgres":
        _pg_run("""INSERT INTO spv_kv (k, v, updated_at, exp)
                   SELECT k, CAST(v AS JSONB), now(), CASE WHEN :t > 0 THEN now() + make_interval(secs => :t) END
                   FROM unnest(CAST(:ks AS TEXT[]), CAST(:vs AS TEXT[])) AS t(k, v)
                   ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v, updated_at = now(), exp = EXCLUDED.exp""",
                ks=list(items), vs=[json.dumps(v, ensure_ascii=False) for v in items.values()], t=int(ttl or 0))
    else:
        with _lock:
            d = _fload()
            d.update(items)
            _fsave(d)


# ---------------------------------------------------------------- per-request read cache
# One page can read the same document (e.g. the student list) many times. Inside one request we read
# and decrypt it once; writes update the cache. Copies are returned so callers can't change the cache.
import contextvars
import copy

_REQ_CACHE: contextvars.ContextVar = contextvars.ContextVar("spv_req_cache", default=None)
_MISS = object()


_TIMING = contextvars.ContextVar("spv_db_timing", default=None)


def begin_request():
    """Start a fresh read cache (and query timer) for this request (called by the web middleware)."""
    _TIMING.set([0, 0.0])
    return _REQ_CACHE.set({})


def end_request(token):
    _REQ_CACHE.reset(token)


def _cache_get(key):
    c = _REQ_CACHE.get()
    if c is None or key not in c:
        return _MISS
    return copy.deepcopy(c[key])


def _cache_put(key, val):
    c = _REQ_CACHE.get()
    if c is not None:
        c[key] = copy.deepcopy(val)


# ---------------------------------------------------------------- public API
def get(key: str, default=None):
    hit = _cache_get(key)
    if hit is not _MISS:
        return default if hit is None else hit
    ensure_ready()
    k = PREFIX + key
    raw = _raw_get(k)
    val = None if raw is None else _unwrap(_open(k, raw))
    _cache_put(key, val)
    return default if val is None else val


def get_many(keys: list[str]) -> dict:
    """Fetch many keys in one round trip. Returns {key: value} for keys that exist."""
    if not keys:
        return {}
    out = {}
    if _REQ_CACHE.get() is not None:
        missing = []
        for k in keys:
            hit = _cache_get(k)
            if hit is _MISS:
                missing.append(k)
            elif hit is not None:
                out[k] = hit
        keys = missing
        if not keys:
            return out
    ensure_ready()
    full = [PREFIX + k for k in keys]
    if backend() == "postgres":
        rows = dict(_pg_run("SELECT k, v FROM spv_kv WHERE k = ANY(:ks)", ks=full))
    else:
        with _lock:
            d = _fload()
        rows = {k: d[k] for k in full if k in d}
    got = {}
    for k, raw in rows.items():
        val = _unwrap(_open(k, raw))
        if val is not None:
            got[k[len(PREFIX):]] = val
    for k in keys:
        _cache_put(k, got.get(k))
    return out | got


def set(key: str, value, ttl: int | None = None):  # noqa: A001 - mirrors Redis naming
    ensure_ready()
    k = PREFIX + key
    val = {"__exp": time.time() + ttl, "v": value} if ttl else value
    _raw_set_many({k: _seal(k, val)}, ttl)
    _cache_put(key, value)


def set_many(items: dict):
    """Write many keys in one round trip (used when loading data)."""
    ensure_ready()
    if items:
        _raw_set_many({PREFIX + k: _seal(PREFIX + k, v) for k, v in items.items()})
        for k, v in items.items():
            _cache_put(k, v)


def delete(key: str):
    _cache_put(key, None)
    ensure_ready()
    k = PREFIX + key
    if backend() == "postgres":
        _pg_run("DELETE FROM spv_kv WHERE k = :k", k=k)
    else:
        with _lock:
            d = _fload()
            d.pop(k, None)
            _fsave(d)


def push(key: str, item, cap: int = 500):
    """Prepend to a list document, keeping the newest `cap` items (locked: parallel pushes never lose items)."""
    update(key, lambda items: ([item] + (items or []))[:cap], [])
    return item


# ---------------------------------------------------------------- safe concurrent writes
def update(key: str, fn, default=None):
    """Read-change-write one document under a lock, so two people saving at the same moment can't overwrite
    each other. `fn(current)` gets a private copy and returns the new value; if it raises, nothing changes.
    Returns the new value."""
    import copy as _copy
    ensure_ready()
    k = PREFIX + key

    def compute(raw):
        cur = _unwrap(_open(k, raw)) if raw is not None else None
        return fn(_copy.deepcopy(default if cur is None else cur))

    if backend() == "postgres":
        t0 = time.perf_counter()
        with _pg_lock:
            conn = _pg_conn()
            try:
                conn.run("BEGIN")
                conn.run("SELECT pg_advisory_xact_lock(hashtext(:k))", k=k)  # works even if the row is new
                rows = conn.run("SELECT v FROM spv_kv WHERE k = :k", k=k)
                new = compute(rows[0][0] if rows else None)
                conn.run("""INSERT INTO spv_kv (k, v, updated_at, exp) VALUES (:k, CAST(:v AS JSONB), now(), NULL)
                            ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v, updated_at = now(), exp = NULL""",
                         k=k, v=json.dumps(_seal(k, new), ensure_ascii=False))
                conn.run("COMMIT")
            except BaseException:
                try:
                    conn.run("ROLLBACK")
                except Exception:
                    global _pg
                    _pg = None
                raise
            finally:
                t = _TIMING.get() if _TIMING else None
                if t is not None:
                    t[0] += 4
                    t[1] += (time.perf_counter() - t0) * 1000
    else:
        with _lock:
            d = _fload()
            new = compute(d.get(k))
            d[k] = _seal(k, new)
            _fsave(d)
    _cache_put(key, new)
    return new


def incr(key: str, ttl: int) -> int:
    """Atomic counter that resets after `ttl` seconds (rate limits, failed-login counts). Keys are hashed."""
    import hashlib
    k = hashlib.sha256((PREFIX + key).encode()).hexdigest()
    if backend() == "postgres":
        ensure_ready()
        rows = _pg_run("""INSERT INTO spv_ctr (k, n, exp) VALUES (:k, 1, now() + make_interval(secs => :t))
                          ON CONFLICT (k) DO UPDATE SET
                            n = CASE WHEN spv_ctr.exp < now() THEN 1 ELSE spv_ctr.n + 1 END,
                            exp = CASE WHEN spv_ctr.exp < now() THEN EXCLUDED.exp ELSE spv_ctr.exp END
                          RETURNING n""", k=k, t=int(ttl))
        return int(rows[0][0])
    with _lock:
        d = _fload()
        c = d.get("ctr:" + k)
        now = time.time()
        n = 1 if not c or c["exp"] < now else c["n"] + 1
        d["ctr:" + k] = {"n": n, "exp": c["exp"] if c and c["exp"] >= now else now + ttl}
        _fsave(d)
        return n


def rotate_keys(limit: int = 5000) -> int:
    """Move records sealed with the original DATA_KEY over to DATA_KEY_2. Each row is swapped only if it has
    not changed meanwhile (compare-and-set), so nothing a user saves at the same moment is lost."""
    if current_kid() != 2 or backend() != "postgres":
        return 0
    rows = _pg_run("""SELECT k, v FROM spv_kv WHERE k LIKE 'spv:%' AND (v ? 'enc') AND COALESCE(v->>'kid', '1') <> '2'
                      LIMIT :n""", n=limit)
    moved = 0
    for k, v in rows:
        try:
            new = _seal(k, _open(k, v))
        except Exception as e:
            print(f"[store] could not move {k[:30]} to the new key: {type(e).__name__}")
            continue
        r = _pg_run("UPDATE spv_kv SET v = CAST(:new AS JSONB) WHERE k = :k AND v = CAST(:old AS JSONB) RETURNING 1",
                    k=k, new=json.dumps(new, ensure_ascii=False), old=json.dumps(v, ensure_ascii=False))
        moved += len(r or [])
    if moved:
        print(f"[store] moved {moved} records to DATA_KEY_2")
    return moved


def key_status() -> dict:
    """For the super admin's status card: which key is in use and how many records still need the old one."""
    out = {"slot": current_kid(), "old_records": None, "problem": key2_problem()}
    if backend() == "postgres" and current_kid() == 2:
        rows = _pg_run("""SELECT count(*) FROM spv_kv WHERE k LIKE 'spv:%' AND (v ? 'enc')
                          AND COALESCE(v->>'kid', '1') <> '2'""")
        out["old_records"] = int(rows[0][0])
    return out


def encrypt_existing() -> int:
    """Encrypt any rows still stored as plain JSON (e.g. written before DATA_KEY was set)."""
    if not encryption_on() or backend() != "postgres":
        return 0
    rows = _pg_run("SELECT k, v FROM spv_kv WHERE k LIKE 'spv:%' AND NOT (v ? 'enc')")
    if rows:
        _raw_set_many({k: _seal(k, v) for k, v in rows})
    return len(rows)


_checked = False


def ensure_ready():
    """Called once per server start: fail closed without the database, encrypt old plaintext rows."""
    global _checked
    if _checked:
        return
    backend()  # raises on Vercel without DATABASE_URL
    _require_key()
    _checked = True
    if backend() == "postgres":
        encrypt_existing()
        try:
            rotate_keys()
        except Exception as e:  # never block the app; the next start or the daily job tries again
            print(f"[store] key rotation paused: {type(e).__name__}")


# ---------------------------------------------------------------- activity log (append-only rows)
AUDIT_DAYS = 400  # kept a little over a school year


def audit_add(action: str, role: str, payload: dict) -> None:
    """One row per action; never overwritten or capped. Who/what is encrypted; time, action, role are not."""
    ensure_ready()
    now = time.time()
    if backend() == "postgres":
        _pg_run("INSERT INTO spv_audit (action, role, v) VALUES (:a, :r, CAST(:v AS JSONB))",
                a=action[:60], r=(role or "")[:20],
                v=json.dumps(_seal("spv_audit", dict(payload, at=now)), ensure_ascii=False))
    else:
        with _lock:
            d = _fload()
            d.setdefault("__audit", []).append({"at": now, "action": action, "role": role or "",
                                                "v": _seal("spv_audit", dict(payload, at=now))})
            _fsave(d)


def _migrate_old_audit():
    """Move entries from the old single 'audit' document (capped at 1000) into the append-only log, once."""
    old = get("audit")
    if not old:
        return
    for x in reversed(old):
        payload = {"by": x.get("by", ""), "name": "", "detail": x.get("detail") or {}, "ip": "", "device": ""}
        if backend() == "postgres":
            _pg_run("INSERT INTO spv_audit (at, action, role, v) VALUES (to_timestamp(:t), :a, '', CAST(:v AS JSONB))",
                    t=float(x.get("at", 0)), a=str(x.get("action", ""))[:60],
                    v=json.dumps(_seal("spv_audit", dict(payload, at=x.get("at", 0))), ensure_ascii=False))
        else:
            with _lock:
                d = _fload()
                d.setdefault("__audit", []).append({"at": x.get("at", 0), "action": x.get("action", ""), "role": "",
                                                    "v": _seal("spv_audit", dict(payload, at=x.get("at", 0)))})
                _fsave(d)
    delete("audit")


def audit_list(since: float, until: float, action: str = "", role: str = "", limit: int = 3000) -> list[dict]:
    ensure_ready()
    _migrate_old_audit()
    if backend() == "postgres":
        rows = _pg_run("""SELECT id, extract(epoch from at), action, role, v FROM spv_audit
                          WHERE at >= to_timestamp(:s) AND at < to_timestamp(:u)
                            AND (:a = '' OR action = :a) AND (:r = '' OR role = :r)
                          ORDER BY at DESC LIMIT :n""", s=since, u=until, a=action, r=role, n=limit)
        raw = [(r[0], float(r[1]), r[2], r[3], r[4]) for r in rows]
    else:
        with _lock:
            items = _fload().get("__audit", [])
        raw = [(i, x["at"], x["action"], x["role"], x["v"]) for i, x in enumerate(items)
               if since <= x["at"] < until and (not action or x["action"] == action) and (not role or x["role"] == role)]
        raw = sorted(raw, key=lambda r: -r[1])[:limit]
    out = []
    for i, at, a, r, v in raw:
        try:
            p = _open("spv_audit", v)
        except Exception:
            p = {"detail": {"note": "could not be read"}}
        out.append(dict(p, id=i, at=at, action=a, role=r))
    return out


def purge_expired() -> int:
    """Delete expired rows (OTPs, rate counters, cached street names). Run daily by the cron job."""
    if backend() != "postgres":
        return 0
    a = _pg_run("DELETE FROM spv_kv WHERE exp IS NOT NULL AND exp < now() RETURNING 1")
    b = _pg_run("DELETE FROM spv_ctr WHERE exp < now() RETURNING 1")
    c = _pg_run(f"DELETE FROM spv_audit WHERE at < now() - interval '{int(AUDIT_DAYS)} days' RETURNING 1")
    return len(a or []) + len(b or []) + len(c or [])


def health() -> dict:
    try:
        b = backend()
        get("meta")  # an encrypted record: proves the database is reachable AND DATA_KEY decrypts it
        return {"backend": b, "ok": True, "durable": durable(), "encrypted": encryption_on()}
    except Exception as e:  # surfaced on the admin status card
        return {"backend": "none", "ok": False, "error": type(e).__name__, "durable": False,
                "encrypted": encryption_on() if not isinstance(e, StorageError) else False}
