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


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize(
    "label,vp",
    [
        ("xs_360", {"width": 360, "height": 800}),
        ("mobile_375", {"width": 375, "height": 812}),
        ("tablet_768", {"width": 768, "height": 1024}),
        ("desktop_1280", {"width": 1280, "height": 900}),
    ],
)
def test_responsive_layout_ux_and_zero_errors(target_url: str, theme: str, label: str, vp: dict[str, int]) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport=vp)
        ctx.add_init_script(f"localStorage.setItem('mutalai_theme', '{theme}');")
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
        assert page.evaluate("() => document.documentElement.dataset.theme") == theme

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
        assert not ux["overflow"], f"{theme}/{label} horizontal overflow: {ux['sw']} > {ux['iw']}"
        assert ux["smallBtns"] == [], f"{theme}/{label} touch targets < 36px: {ux['smallBtns']}"
        assert ux["smallInputs"] == [], f"{theme}/{label} inputs < 16px font-size: {ux['smallInputs']}"
        assert r"\$0" not in page.locator("body").inner_text()
        assert console_errors == [], f"{theme}/{label} console errors: {console_errors}"
        assert page_errors == [], f"{theme}/{label} page errors: {page_errors}"
        ctx.close()
        browser.close()


def test_theme_toggle_persistence_and_wcag_contrast(target_url: str) -> None:
    contrast_js = """(selectors) => {
      function parseRgb(str) {
        const m = str.match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?\\)/);
        if (!m) return null;
        return {r: +m[1], g: +m[2], b: +m[3], a: m[4] === undefined ? 1 : +m[4]};
      }
      function blend(fg, bg) {
        const a = fg.a;
        return {
          r: Math.round(fg.r * a + bg.r * (1 - a)),
          g: Math.round(fg.g * a + bg.g * (1 - a)),
          b: Math.round(fg.b * a + bg.b * (1 - a)),
          a: 1,
        };
      }
      function effectiveBg(el) {
        const layers = [];
        let cur = el;
        while (cur && cur.nodeType === 1) {
          const c = parseRgb(getComputedStyle(cur).backgroundColor);
          if (c && c.a > 0) layers.push(c);
          cur = cur.parentElement;
        }
        let acc = {r: 255, g: 255, b: 255, a: 1};
        for (let i = layers.length - 1; i >= 0; i--) {
          acc = layers[i].a >= 0.999 ? layers[i] : blend(layers[i], acc);
        }
        return acc;
      }
      function lum(c) {
        const s = [c.r, c.g, c.b].map(v => {
          v /= 255;
          return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
        });
        return 0.2126 * s[0] + 0.7152 * s[1] + 0.0722 * s[2];
      }
      function ratio(fg, bg) {
        const l1 = lum(fg), l2 = lum(bg);
        return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
      }
      const failures = [];
      for (const sel of selectors) {
        document.querySelectorAll(sel).forEach(el => {
          const r = el.getBoundingClientRect();
          if (r.width === 0 || r.height === 0) return;
          const st = getComputedStyle(el);
          if (st.visibility === 'hidden' || st.display === 'none') return;
          const fg = parseRgb(st.color);
          if (!fg) return;
          const bg = effectiveBg(el);
          const cr = ratio(fg, bg);
          if (cr < 4.5) {
            failures.push({sel, txt: (el.innerText || el.value || '').slice(0, 30), cr: +cr.toFixed(2), fg: st.color, bg: `rgb(${bg.r},${bg.g},${bg.b})`});
          }
        });
      }
      return failures;
    }"""

    selectors = [
        ".kpi .v", ".kpi .l", ".card h2", "label", "textarea", "input", "select",
        ".tab-btn", ".btn", ".chip", ".out-pre", ".badge", ".chunk-id-btn",
        ".chunk-content", ".warn-item", "footer", "footer a", "#themeToggleBtn",
    ]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 375, "height": 812})
        ctx.add_init_script("if (!localStorage.getItem('mutalai_theme')) localStorage.setItem('mutalai_theme', 'light');")
        page = ctx.new_page()

        page.goto(target_url, wait_until="networkidle")
        page.wait_for_function(
            "() => (document.getElementById('healthPill')?.textContent || '').includes('Supabase Aktif')",
            timeout=20000,
        )

        # Toggle light -> dark and verify persistence across reload
        assert page.evaluate("() => document.documentElement.dataset.theme") == "light"
        assert page.locator("#themeToggleBtn").inner_text().strip() == "Koyu Tema"
        page.locator("#themeToggleBtn").click()
        assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"
        assert page.locator("#themeToggleBtn").inner_text().strip() == "Açık Tema"

        page.reload(wait_until="networkidle")
        assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"

        # Populate live results (citations, audit warnings, badges)
        page.locator("button.chip:has-text('İş Kanunu 4857 + PII Testi')").click()
        page.locator("#runAskBtn").click()
        page.wait_for_function(
            "() => (document.getElementById('statusBadges')?.textContent || '').includes('verified_response')",
            timeout=20000,
        )

        dark_failures = page.evaluate(contrast_js, selectors)
        assert dark_failures == [], f"Dark theme WCAG AA contrast failures (< 4.5): {dark_failures}"

        # Switch back to light and check contrast on the same populated DOM
        page.locator("#themeToggleBtn").click()
        assert page.evaluate("() => document.documentElement.dataset.theme") == "light"
        page.wait_for_timeout(300)
        light_failures = page.evaluate(contrast_js, selectors)
        assert light_failures == [], f"Light theme WCAG AA contrast failures (< 4.5): {light_failures}"

        # Also check Tab 2 in both themes
        page.locator("button.tab-btn:has-text('Atıf Kilidi')").click()
        page.locator("#runVerifyBtn").click()
        page.wait_for_function(
            "() => (document.getElementById('verifyVisual')?.textContent || '').includes('Doğrulanmamış Atıf Tespit Edildi')",
            timeout=20000,
        )
        tab2_light = page.evaluate(contrast_js, selectors)
        assert tab2_light == [], f"Tab 2 Light contrast failures: {tab2_light}"
        page.locator("#themeToggleBtn").click()
        page.wait_for_timeout(300)
        tab2_dark = page.evaluate(contrast_js, selectors)
        assert tab2_dark == [], f"Tab 2 Dark contrast failures: {tab2_dark}"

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
