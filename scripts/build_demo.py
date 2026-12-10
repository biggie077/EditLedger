"""Build dist/demo.html: a single self-contained page that runs the real engine in the browser.

The Python package (minus the FastAPI layer) is embedded as text and loaded into
Pyodide at runtime; the frontend modules are bundled with esbuild. Usage:

    python scripts/build_demo.py
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "backend" / "editledger"
FRONTEND = ROOT / "frontend"
DIST = ROOT / "dist"
SKIP = {"api.py"}  # the HTTP layer needs FastAPI, which the browser build doesn't use


def python_sources() -> dict[str, str]:
    files = sorted(PKG.glob("*.py")) + sorted((PKG / "migrations").glob("*.sql"))
    return {
        str(f.relative_to(PKG.parent)).replace("\\", "/"): f.read_text(encoding="utf-8")
        for f in files
        if f.name not in SKIP
    }


def bundle_js() -> str:
    result = subprocess.run(
        ["npx", "--yes", "esbuild@0.24.0", str(FRONTEND / "src" / "main.js"), "--bundle", "--format=iife", "--target=es2022", "--minify-syntax"],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def script_safe(text: str) -> str:
    return text.replace("</", "<\\/")


def main() -> None:
    html = (FRONTEND / "index.html").read_text(encoding="utf-8")
    css = (FRONTEND / "styles.css").read_text(encoding="utf-8")
    sources = json.dumps(python_sources())
    js = bundle_js()

    css_tag = '<link rel="stylesheet" href="styles.css">'
    js_tag = '<script type="module" src="src/main.js"></script>'
    assert css_tag in html and js_tag in html, "index.html placeholders changed"
    html = html.replace(css_tag, f"<style>\n{css}</style>")
    html = html.replace(
        js_tag,
        f"<script>window.EDITLEDGER_PY_SOURCES = {script_safe(sources)};</script>\n<script>\n{script_safe(js)}</script>",
    )
    DIST.mkdir(exist_ok=True)
    out = DIST / "demo.html"
    out.write_text(html, encoding="utf-8")
    print(f"wrote {out} ({out.stat().st_size // 1024} KB, {len(json.loads(sources))} embedded engine files)")


if __name__ == "__main__":
    sys.exit(main())
