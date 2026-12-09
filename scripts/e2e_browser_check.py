"""Headless browser smoke check for the built Verdict frontend SPA.

Starts uvicorn on an ephemeral port against an isolated temporary app DB and
``examples/sales.csv``, signs up an analyst account, verifies HTTP 200 across
every core SPA route, and renders routes using Playwright (if installed) or
headless Chrome/Chromium CLI to confirm DOM mounting without uncaught JS errors.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROUTES = (
    "/",
    "/login",
    "/ask",
    "/data",
    "/saved",
    "/review",
    "/knowledge",
    "/contracts",
    "/trust",
    "/audit",
    "/agents",
    "/profiles",
    "/performance",
    "/connections",
    "/organization",
    "/organization/members",
    "/organization/api-keys",
    "/organization/policies",
    "/usage",
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _find_chrome_binary() -> str | None:
    candidates = [
        os.environ.get("CHROME_BIN", ""),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        shutil.which("google-chrome") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return cand
    return None


def _run_server_script(script_path: Path) -> None:
    script_path.write_text(
        '''
import json, sys
from pathlib import Path
import uvicorn
from verdict.api.main import create_app
from verdict.api.state import AppState, Database, ModelEntry
from verdict.engine.ingest import ingest
from verdict.store.db import Store

def main():
    tmp = Path(sys.argv[1])
    port = int(sys.argv[2])
    sales_db = ingest(Path("examples/sales.csv"), out_dir=tmp / "dbs").db_path

    class ScriptedWriter:
        def write(self, prompt: str, n: int):
            return ["```sql\\nSELECT city, SUM(amount) AS revenue FROM sales GROUP BY city\\n```"] * n

    state = AppState(
        store=Store(tmp / "app.db"),
        models=[ModelEntry("qwen", "Qwen Scripted", "own", True)],
        preloaded=[Database("sales", "Sales sample", sales_db, "preloaded", description="Sample sales CSV")],
        results_dir=tmp / "results",
        writer_factory=lambda m: ScriptedWriter(),
        reachable=lambda m: True,
        signup_credits=100,
        auth_rate_per_minute=0,
        ask_rate_per_minute=0,
    )
    app = create_app(state, frontend_dist=Path("frontend/dist"))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")

if __name__ == "__main__":
    main()
''',
        encoding="utf-8",
    )


def _check_with_playwright(base: str, token: str) -> list[str]:
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context()
            ctx.add_init_script(f"window.localStorage.setItem('verdict.token', {json.dumps(token)});")
            page = ctx.new_page()
            page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
            page.on(
                "console",
                lambda msg: errors.append(f"console.error: {msg.text}") if msg.type == "error" else None,
            )
            for route in ROUTES:
                resp = page.goto(f"{base}{route}", wait_until="networkidle", timeout=15000)
                if resp is None or resp.status != 200:
                    errors.append(f"{route}: status={resp.status if resp else None}")
                root_html = page.locator("#root").inner_html()
                if not root_html.strip():
                    errors.append(f"{route}: empty #root container")
        finally:
            browser.close()
    return errors


def _check_with_chrome_cli(chrome_bin: str, base: str) -> list[str]:
    def check_route(route: str) -> list[str]:
        errs: list[str] = []
        proc = subprocess.run(
            [
                chrome_bin,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--enable-logging=stderr",
                "--virtual-time-budget=1200",
                "--dump-dom",
                f"{base}{route}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            errs.append(f"{route}: chrome exited with {proc.returncode}")
            return errs
        dom = proc.stdout or ""
        if '<div id="root"></div>' in dom or '<div id="root">' not in dom:
            errs.append(f"{route}: React root did not mount cleanly")
        if route == "/" and 'aria-label="The trust layer for AI-generated analytics."' not in dom:
            errs.append("/: Landing headline aria-label missing")
        for line in (proc.stderr or "").splitlines():
            if "INFO:CONSOLE" in line and base in line and ("Uncaught" in line or "TypeError" in line or "ReferenceError" in line):
                errs.append(f"{route}: {line.strip()}")
        return errs

    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for route_errs in pool.map(check_route, ROUTES):
            errors.extend(route_errs)
    return errors


def main() -> int:
    repo = Path(__file__).resolve().parent.parent
    dist = repo / "frontend" / "dist"
    if not (dist / "index.html").is_file():
        print("frontend/dist/index.html missing; run 'cd frontend && npm run build' first.", file=sys.stderr)
        return 2

    tmp = Path(tempfile.mkdtemp(prefix="verdict_browser_e2e_"))
    port = _free_port()
    srv_script = tmp / "run_browser_srv.py"
    _run_server_script(srv_script)

    env = dict(os.environ, PYTHONPATH=str(repo))
    proc = subprocess.Popen([sys.executable, str(srv_script), str(tmp), str(port)], cwd=str(repo), env=env)
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"{base}/api/health", timeout=0.5) as r:
                    if json.loads(r.read()).get("ok"):
                        break
            except (OSError, ValueError, http.client.HTTPException):  # not up yet
                time.sleep(0.1)
        else:
            print("Timed out waiting for uvicorn startup.", file=sys.stderr)
            return 2

        # Verify HTTP 200 on every SPA route directly via HTTP client
        for route in ROUTES:
            with urllib.request.urlopen(f"{base}{route}", timeout=5) as r:
                if r.status != 200 or b"<title>" not in r.read():
                    print(f"Route {route} failed HTTP 200 check", file=sys.stderr)
                    return 1

        req = urllib.request.Request(
            f"{base}/api/auth/signup",
            data=json.dumps({"name": "Browser Check", "email": "smoke@verdict.local", "password": "password123"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            token = json.loads(r.read())["token"]

        try:
            import playwright  # noqa: F401
            engine = "playwright"
            errors = _check_with_playwright(base, token)
        except ImportError:
            chrome_bin = _find_chrome_binary()
            if chrome_bin is None:
                print("Neither playwright nor Chrome/Chromium CLI found; verified HTTP 200 on all routes only.")
                return 0
            engine = chrome_bin
            errors = _check_with_chrome_cli(chrome_bin, base)

        if errors:
            print("Browser smoke check failed:", file=sys.stderr)
            for err in errors:
                print(f"  - {err}", file=sys.stderr)
            return 1

        print(f"Browser smoke check passed across {len(ROUTES)} routes using {engine}.")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
