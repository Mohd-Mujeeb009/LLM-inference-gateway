"""Run the actual dashboard against a fresh Uvicorn process in Chromium."""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright


def main():
    env = os.environ.copy() | {"GATEWAY_MODE": "mock", "GATEWAY_API_KEYS": "gw_demo_key"}
    port = 18769
    url = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=env,
    )
    try:
        for _ in range(100):
            try:
                if httpx.get(url + "/healthz", trust_env=False).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            time.sleep(0.1)
        else:
            raise RuntimeError("gateway did not become healthy")
        with sync_playwright() as pw:
            executable = shutil.which("google-chrome") or shutil.which("chromium")
            browser = pw.chromium.launch(executable_path=executable, headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 850})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(url)
            page.locator("#key").fill("gw_demo_key")
            page.locator("#connect").click()
            page.wait_for_function(
                "document.querySelector('#status').textContent.includes('READY')"
            )
            page.locator("#send").click()
            page.wait_for_function(
                "document.querySelector('#response-info').textContent.includes('MISS')"
            )
            page.locator("#send").click()
            page.wait_for_function(
                "document.querySelector('#response-info').textContent.includes('HIT')"
            )
            page.locator("#stream").check()
            page.locator("#prompt").fill("stream test")
            page.locator("#send").click()
            page.wait_for_function(
                "document.querySelector('#answer').textContent.includes('stream test')"
            )
            page.wait_for_function("document.querySelector('#requests').textContent === '3'")
            assert not errors, errors
            assert page.locator("#trace tr").count() == 3
            page.screenshot(path=Path("dashboard-preview.png"), full_page=True)
            page.set_viewport_size({"width": 390, "height": 844})
            page.screenshot(path=Path("dashboard-mobile.png"), full_page=True)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (
                "mobile overflow",
                page.evaluate("({width:innerWidth, scroll:document.documentElement.scrollWidth})"),
            )
            browser.close()
            print("Browser verified: authentication, MISS/HIT, SSE, usage, trace, and mobile width")
    finally:
        process.terminate()
        process.wait(timeout=10)


if __name__ == "__main__":
    main()
