"""For browser cases, inside the sandbox:

    from hg_browser import page
    with page("name") as p:
        p.goto("http://127.0.0.1:8000")
        assert p.title() == "Home"

Writes /results/<name>.png and /results/<name>.json (console errors, page errors, failed requests).
"""
import json
import os
from contextlib import contextmanager


@contextmanager
def page(name="page", results=os.environ.get("HG_RESULTS", "/results")):
    from playwright.sync_api import sync_playwright

    log = {"console_errors": [], "page_errors": [], "failed_requests": []}
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        p = browser.new_page()
        p.on("console", lambda m: m.type == "error" and log["console_errors"].append(m.text))
        p.on("pageerror", lambda e: log["page_errors"].append(str(e)))
        p.on("requestfailed", lambda r: log["failed_requests"].append(f"{r.method} {r.url}: {r.failure}"))
        p.on("response", lambda r: r.status >= 400 and log["failed_requests"].append(f"{r.status} {r.url}"))
        try:
            yield p
        finally:
            try:
                p.screenshot(path=f"{results}/{name}.png", full_page=True)
            finally:
                with open(f"{results}/{name}.json", "w") as f:
                    json.dump(log, f, indent=2)
                browser.close()
