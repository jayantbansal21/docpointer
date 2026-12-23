import runpy
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts/build_pages.py"


def test_static_page(tmp_path: Path) -> None:
    build = runpy.run_path(str(SCRIPT))["build"]
    build("https://api.example.com/", tmp_path / "dist")
    html = (tmp_path / "dist/index.html").read_text()
    assert '<meta name="docpointer-api" content="https://api.example.com">' in html
    assert "connect-src 'self' https://api.example.com;" in html
    assert (tmp_path / "dist/samples/noisy-scan/saved.json").is_file()
    with pytest.raises(SystemExit):
        build('https://x"><script>', tmp_path / "dist")
