"""Website content that the school edits itself (portal -> Website tab; admin and super admin).

Only plain text is stored: the website writes it with textContent, so nobody can inject scripts or links.
"Rich" fields allow two marks only: a new line becomes a line break and *word* becomes the gold italic.
Every save is kept in a short history so a mistake can be undone.
"""
import re
import time

import store

KEY = re.compile(r"^[a-z0-9_-]{1,30}\.[a-z0-9_-]{1,30}$")
FACTS = {"recognition": 120, "register_no": 40, "udise": 20, "phone": 20, "email": 80, "timings": 120,
         "address": 160, "whatsapp": 20}
SECTIONS = ("teaching", "character", "beyond", "safety", "parents", "word", "voice", "ai", "gallery")
MAX_TEXT = 1200
DEFAULT_FACTS = {"register_no": ""}  # shown only after the office enters the real number


def get() -> dict:
    d = store.get("site:content") or {}
    facts = dict(DEFAULT_FACTS)
    facts.update(d.get("facts") or {})
    return {"text": d.get("text") or {}, "facts": {k: v for k, v in facts.items() if v},
            "hidden": d.get("hidden") or [], "notice": d.get("notice") or {"on": False, "text": ""},
            "updated": d.get("updated"), "by": d.get("by")}


def save(patch: dict, by: str) -> dict:
    cur = store.get("site:content") or {}
    text = dict(cur.get("text") or {})
    for k, v in (patch.get("text") or {}).items():
        if not KEY.match(k):
            raise ValueError(f"Unknown field {k}")
        v = str(v or "").replace("\r", "").strip()
        if len(v) > MAX_TEXT:
            raise ValueError("Text is too long (max 1200 letters per field)")
        if v:
            text[k] = v
        else:
            text.pop(k, None)  # empty = back to the original website text
    if len(text) > 400:
        raise ValueError("Too many changed fields")
    facts = dict(cur.get("facts") or {})
    for k, v in (patch.get("facts") or {}).items():
        if k not in FACTS:
            raise ValueError(f"Unknown fact {k}")
        facts[k] = str(v or "").strip()[:FACTS[k]]
    hidden = cur.get("hidden") or []
    if "hidden" in patch:
        hidden = [x for x in patch["hidden"] if x in SECTIONS]
    notice = cur.get("notice") or {"on": False, "text": ""}
    if "notice" in patch:
        n = patch["notice"] or {}
        notice = {"on": bool(n.get("on")), "text": str(n.get("text") or "").strip()[:200]}
    hist = store.get("site:history", []) or []
    if cur:
        hist.insert(0, {"at": cur.get("updated"), "by": cur.get("by"), "content": cur})
    store.set("site:history", hist[:20])
    new = {"text": text, "facts": facts, "hidden": hidden, "notice": notice, "updated": int(time.time()), "by": by}
    store.set("site:content", new)
    return get()


def history() -> list[dict]:
    return [{"i": i, "at": h.get("at"), "by": h.get("by")} for i, h in enumerate(store.get("site:history", []) or [])]


def undo(i: int, by: str) -> dict:
    hist = store.get("site:history", []) or []
    if not 0 <= i < len(hist):
        raise ValueError("Version not found")
    old = hist[i]["content"]
    return save({"text": {k: "" for k in (get()["text"])} | old.get("text", {}), "facts": old.get("facts", {}),
                 "hidden": old.get("hidden", []), "notice": old.get("notice", {})}, by)
