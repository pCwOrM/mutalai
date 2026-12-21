from __future__ import annotations

import functools
import http.server
import os
import socketserver
import threading
from pathlib import Path
from typing import Iterator

import pytest
from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "docs"


@pytest.fixture(scope="module")
def target_url() -> Iterator[str]:
    env_url = os.environ.get("MUTALAI_URL", "").strip()
    if env_url:
        yield env_url.rstrip("/") + "/"
        return

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(DOCS_DIR))
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}/index.html"
    finally:
        httpd.shutdown()


@pytest.mark.parametrize(
    "label,vp",
    [
        ("xs_360", {"width": 360, "height": 800}),
        ("mobile_375", {"width": 375, "height": 812}),
        ("tablet_768", {"width": 768, "height": 1024}),
        ("desktop_1280", {"width": 1280, "height": 900}),
    ],
)
def test_responsive_layout_ux_and_zero_errors(target_url: str, label: str, vp: dict[str, int]) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport=vp)
        page = ctx.new_page()

        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: page_errors.append(str(e)))

        page.goto(target_url, wait_until="networkidle")
        page.wait_for_function(
            "() => (document.getElementById('healthPill')?.textContent || '').includes('Supabase Aktif')",
            timeout=20000,
        )

        ux = page.evaluate(
            """() => {
              const sw = document.documentElement.scrollWidth;
              const iw = window.innerWidth;
              const smallBtns = [];
              document.querySelectorAll('button').forEach(el => {
                const r = el.getBoundingClientRect();
                if (r.width === 0 || r.height === 0) return;
                if (r.height < 36) smallBtns.push({cls: el.className, h: Math.round(r.height), txt: (el.innerText||'').slice(0,25)});
              });
              const smallInputs = [];
              document.querySelectorAll('input, textarea, select').forEach(el => {
                const r = el.getBoundingClientRect();
                if (r.width === 0 || r.height === 0) return;
                const fs = parseFloat(getComputedStyle(el).fontSize);
                if (fs < 16) smallInputs.push({id: el.id, fs});
              });
              return {sw, iw, overflow: sw > iw + 1, smallBtns, smallInputs};
            }"""
        )
        assert not ux["overflow"], f"{label} horizontal overflow: {ux['sw']} > {ux['iw']}"
        assert ux["smallBtns"] == [], f"{label} touch targets < 36px: {ux['smallBtns']}"
        assert ux["smallInputs"] == [], f"{label} inputs < 16px font-size: {ux['smallInputs']}"
        assert r"\$0" not in page.locator("body").inner_text()
        assert console_errors == [], f"{label} console errors: {console_errors}"
        assert page_errors == [], f"{label} page errors: {page_errors}"
        ctx.close()
        browser.close()


def test_functional_end_to_end_flows_on_mobile(target_url: str) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 375, "height": 812})
        page = ctx.new_page()
        page.goto(target_url, wait_until="networkidle")
        page.wait_for_function(
            "() => (document.getElementById('healthPill')?.textContent || '').includes('Supabase Aktif')",
            timeout=20000,
        )

        # Flow A: 4857 + PII masking + safe_petition_draft
        page.locator("button.chip:has-text('İş Kanunu 4857 + PII Testi')").click()
        page.locator("#runAskBtn").click()
        page.wait_for_function(
            "() => (document.getElementById('statusBadges')?.textContent || '').includes('verified_response')",
            timeout=20000,
        )
        badges_a = page.locator("#statusBadges").inner_text()
        assert "KVKK PII Maskelendi: 2 alan" in badges_a
        assert "OpenTexture: .belirsiz .acikDoku" in badges_a
        assert "requires_human_review" in badges_a
        assert page.locator("#citationsBox .chunk-item").count() >= 1
        assert page.locator("#auditWarningsBox .warn-item").count() >= 1

        # Flow B: Deterministic abstention (abstained_draft)
        page.locator("button.chip:has-text('Çekimserlik Testi')").click()
        page.locator("#runAskBtn").click()
        page.wait_for_function(
            "() => (document.getElementById('statusBadges')?.textContent || '').includes('abstained_draft')",
            timeout=20000,
        )
        assert page.locator("#citationsBox .chunk-item").count() == 0
        assert "requires_human_review" in page.locator("#statusBadges").inner_text()

        # Flow C: Court + Esas No filter
        page.locator("button.chip:has-text('TBK m.344')").click()
        page.locator("#courtSelect").select_option("yargitay")
        page.locator("#esasInput").fill("2024/1120")
        page.locator("#runAskBtn").click()
        page.wait_for_function(
            "() => (document.getElementById('citationsBox')?.textContent || '').includes('2024/1120')",
            timeout=20000,
        )
        page.locator("#courtSelect").select_option("")
        page.locator("#esasInput").fill("")

        # Flow D: Inverted decision_date_from > decision_date_to -> HTTP 400 invalid_request
        page.locator("details.adv-dates summary").first.click()
        page.locator("#dateFrom").fill("2026-06-01")
        page.locator("#dateTo").fill("2025-01-01")
        page.locator("#runAskBtn").click()
        page.wait_for_function(
            "() => (document.getElementById('statusBadges')?.textContent || '').includes('HTTP 400')",
            timeout=20000,
        )
        assert "invalid_request" in page.locator("#statusBadges").inner_text()
        page.locator("#dateFrom").fill("")
        page.locator("#dateTo").fill("")

        # Flow E: Tab 2 POST /v1/verify-citations
        page.locator("button.tab-btn:has-text('Atıf Kilidi')").click()
        page.locator("#runVerifyBtn").click()
        page.wait_for_function(
            "() => (document.getElementById('verifyVisual')?.textContent || '').includes('Doğrulanmamış Atıf Tespit Edildi')",
            timeout=20000,
        )
        vis_txt = page.locator("#verifyVisual").inner_text()
        assert "sahte-madde" in vis_txt
        assert "5307" in vis_txt
        ov_tab2 = page.evaluate("() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
        assert ov_tab2["sw"] <= ov_tab2["iw"] + 1

        ctx.close()
        browser.close()
