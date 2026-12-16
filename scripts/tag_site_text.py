"""Give every plain-text heading/paragraph/list item on the public website a stable `data-edit` label,
so admin / super admin can change the wording from the portal (Website tab). Safe to run again: labels
already present are kept, new text gets new labels. Run: python3 scripts/tag_site_text.py"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TAGS = ("h1", "h2", "h3", "p", "li", "span", "b", "em", "small", "div")


def main():
    html = (ROOT / "index.html").read_text()
    body_start = html.index("<body>")
    script_start = html.index("<script>")
    head, body, tail = html[:body_start], html[body_start:script_start], html[script_start:]
    used = set(re.findall(r'data-edit="([^"]+)"', html))
    section = ["top"]
    counters = {}
    out, pos = [], 0
    # a simple element is <tag attrs>plain text</tag> with no child elements inside
    pat = re.compile(r'<(section)\b[^>]*?(?:id="([^"]+)")?[^>]*>|<(%s)\b([^>]*)>([^<>]{3,600})</\3>' % "|".join(TAGS))
    for m in pat.finditer(body):
        if m.group(1):
            cls = re.search(r'class="([^"]+)"', m.group(0))
            section[0] = m.group(2) or (cls.group(1).split()[0] if cls else "sec")
            continue
        tag, attrs, text = m.group(3), m.group(4), m.group(5)
        if "data-edit" in attrs or not text.strip() or "{" in text or 'class="ic"' in attrs or 'class="k"' in attrs \
                or 'class="num"' in attrs or 'id="' in attrs and tag == "span":
            continue
        n = counters.get(section[0], 0) + 1
        counters[section[0]] = n
        key = f"{section[0]}.{n}"
        while key in used:
            n += 1
            counters[section[0]] = n
            key = f"{section[0]}.{n}"
        used.add(key)
        out.append(body[pos:m.start()])
        out.append(f'<{tag}{attrs} data-edit="{key}">{text}</{tag}>')
        pos = m.end()
    out.append(body[pos:])
    (ROOT / "index.html").write_text(head + "".join(out) + tail)
    print(len(used), "editable texts")


if __name__ == "__main__":
    main()
