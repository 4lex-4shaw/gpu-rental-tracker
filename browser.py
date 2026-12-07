"""Headless Chrome (system google-chrome via Playwright channel='chrome'); one shared browser per process."""
from __future__ import annotations
import time
_pw = _b = None

def _browser():
    global _pw, _b
    if _b is None:
        from playwright.sync_api import sync_playwright
        _pw = sync_playwright().start()
        _b = _pw.chromium.launch(channel="chrome", headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
    return _b

def render_text(url: str, wait_ms: int = 4000, hard_timeout_s: int = 90, goto_timeout_ms: int = 30000):
    """Load url in headless Chrome. Raises TimeoutError if wall-clock hard_timeout_s is exceeded."""
    from core import UA
    deadline = time.monotonic() + hard_timeout_s

    def _remaining_ms() -> int:
        return max(0, int((deadline - time.monotonic()) * 1000))

    def _check(stage: str):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"browser hard timeout ({hard_timeout_s}s) during {stage}: {url}")

    ctx = _browser().new_context(user_agent=UA, viewport={"width": 1400, "height": 2400})
    pg = ctx.new_page()
    try:
        rem = max(1000, _remaining_ms())
        pg.set_default_timeout(min(goto_timeout_ms, rem))
        # Prefer a bounded domcontentloaded navigate; fall back once if needed, still under the hard cap.
        _check("goto")
        try:
            pg.goto(url, timeout=min(goto_timeout_ms, max(1000, _remaining_ms())), wait_until="domcontentloaded")
        except Exception:
            _check("goto-retry")
            rem = _remaining_ms()
            if rem < 1000:
                raise TimeoutError(f"browser hard timeout ({hard_timeout_s}s) during goto-retry: {url}")
            pg.goto(url, timeout=rem, wait_until="commit")
        _check("wait")
        rem = _remaining_ms()
        if rem > 0:
            pg.wait_for_timeout(min(wait_ms, rem))
        _check("extract")
        return pg.content(), pg.inner_text("body")
    finally:
        ctx.close()

def close():
    global _pw, _b
    try:
        if _b: _b.close()
        if _pw: _pw.stop()
    finally:
        _pw = _b = None
