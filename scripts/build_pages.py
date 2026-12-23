"""Make the static web page for GitHub Pages in dist/.

Run it with: python scripts/build_pages.py [address of the live API]
Without an address, the page shows only the saved samples.
"""

import re
import shutil
import sys
from pathlib import Path

from docpointer.api import SAMPLE_IDS, page_csp

ROOT = Path(__file__).parent.parent
META = '<meta name="docpointer-api" content="">'


def build(api: str, target: Path) -> None:
    api = api.rstrip("/")
    if api and not re.fullmatch(r"https://[A-Za-z0-9.-]+", api):
        raise SystemExit("The API address must look like https://api.example.com")
    html = (ROOT / "src/docpointer/static/index.html").read_text(encoding="utf-8")
    # A static host cannot send the header. A browser ignores frame-ancestors in a meta tag.
    csp = page_csp(html).split("; frame-ancestors")[0]
    csp = csp.replace("connect-src 'self'", f"connect-src 'self' {api}".rstrip())
    metas = f'<meta http-equiv="Content-Security-Policy" content="{csp}">\n'
    metas += f'<meta name="docpointer-api" content="{api}">'
    if html.count(META) != 1:
        raise SystemExit("The page must have one docpointer-api tag.")
    shutil.rmtree(target, ignore_errors=True)
    for sample_id in SAMPLE_IDS:
        (target / "samples" / sample_id).mkdir(parents=True)
        shutil.copy(ROOT / "samples" / sample_id / "saved.json", target / "samples" / sample_id)
    shutil.copy(ROOT / "samples/index.json", target / "samples")
    (target / "index.html").write_text(html.replace(META, metas), encoding="utf-8")
    (target / "robots.txt").write_text("User-agent: *\nDisallow: /\n")


if __name__ == "__main__":
    build(sys.argv[1] if len(sys.argv) > 1 else "", ROOT / "dist")
