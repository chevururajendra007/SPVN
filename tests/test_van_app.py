"""SPV-Van (/van/) must be the current portal code with its own name, scope and service worker."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("make_van_app", ROOT / "scripts" / "make_van_app.py")
mk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mk)


def test_van_app_is_up_to_date_with_the_portal():
    assert (ROOT / "van" / "index.html").read_text() == mk.page(), "run: python3 scripts/make_van_app.py"
    assert (ROOT / "van" / "sw.js").read_text() == mk.worker()
    assert (ROOT / "van" / "manifest.webmanifest").read_text() == mk.manifest()


def test_van_app_identity():
    m = json.loads((ROOT / "van" / "manifest.webmanifest").read_text())
    assert m["short_name"] == "SPV-Van" and m["start_url"] == m["scope"] == m["id"] == "/van/"
    assert "<title>SPV-Van</title>" in (ROOT / "van" / "index.html").read_text()
    assert "'/van/" in (ROOT / "van" / "sw.js").read_text() and "/app/" not in (ROOT / "van" / "sw.js").read_text()
    for i in ("icon-192.png", "icon-512.png", "maskable-512.png", "apple-touch-icon.png"):
        assert (ROOT / "van" / "icons" / i).stat().st_size > 1000
    v = json.loads((ROOT / "vercel.json").read_text())
    assert any(h["source"] == "/van/sw.js" for h in v["headers"])


def test_app_version_matches_server():
    import re
    import sys
    sys.path.insert(0, str(ROOT / "agent"))
    import version
    page = (ROOT / "app" / "index.html").read_text()
    assert re.search(r"const APP_VERSION='([^']+)'", page).group(1) == version.APP_VERSION, "bump both"
    assert version.MIN_VERSION <= version.APP_VERSION
