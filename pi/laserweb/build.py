"""Builds index.html from page.tpl.html + sprite.svg, and copies it into ../../site for Cloudflare Pages.

Run from this folder:  python3 build.py
"""
import re
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
SITE = HERE.parent.parent / "site"

EXTRA = "".join(
    f'<symbol id="i-{n}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    f'stroke-linecap="round" stroke-linejoin="round">{d}</symbol>'
    for n, d in [
        ("upload", '<path d="M12 16V4"/><path d="m7 9 5-5 5 5"/><path d="M4 16v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3"/>'),
        ("bt", '<path d="m7 7 10 10-5 5V2l5 5L7 17"/>'),
        ("swap", '<path d="M7 4 3 8l4 4"/><path d="M3 8h14"/><path d="m17 20 4-4-4-4"/><path d="M21 16H7"/>'),
        ("shield", '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/>'),
        ("clock", '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
        ("redo", '<path d="M20 12a8 8 0 1 1-2.3-5.7"/><path d="M20 4v5h-5"/>'),
        ("move", '<path d="M12 3v18M3 12h18"/><path d="m9 6 3-3 3 3M9 18l3 3 3-3M6 9l-3 3 3 3M18 9l3 3-3 3"/>'),
    ]
)

tpl = (HERE / "page.tpl.html").read_text(encoding="utf-8")
sprite = (HERE / "sprite.svg").read_text(encoding="utf-8").replace("</svg>\n", EXTRA + "</svg>\n", 1)
out = tpl.replace("%%SPRITE%%\n", sprite)

used = set(re.findall(r"#i-([a-z]+)", out)) | set(re.findall(r'ic\("([a-z]+)"\)', out))
have = set(re.findall(r'symbol id="i-([a-z]+)"', out))
missing = used - have
assert not missing, f"missing icons: {missing}"

(HERE / "index.html").write_text(out, encoding="utf-8")
shutil.copy(HERE / "index.html", SITE / "index.html")
print("built index.html and copied it to", SITE)
