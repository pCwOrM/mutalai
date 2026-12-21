from __future__ import annotations

import functools
import http.server
import json
import os
import socketserver
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Iterator

import pytest
from playwright.sync_api import Page, Route, sync_playwright

API_BASE = "https://nyqkutkprfgumdtcpxfi.supabase.co/functions/v1/mutalai-api"
PUB_KEY = "sb_publishable_Jspsq43LGsjyp4rwO4KSzw_NoPoswJr"


def _install_api_contract_mock(page: Page) -> None:
    """Keep /v1/health live; stub POST endpoints so headless CI does not trip production reCAPTCHA v3."""

    def handle_route(route: Route) -> None:
        url = route.request.url
        if url.endswith("/v1/health"):
            route.continue_()
            return

        if url.endswith("/v1/ask") and route.request.method == "POST":
            body = json.loads(route.request.post_data or "{}")
            query = str(body.get("query") or "")
            mode = str(body.get("mode") or "ask")
            as_of = str(body.get("as_of_date") or "2026-12-21")
            esas_no = str(body.get("esas_no") or "")
            d_from = body.get("decision_date_from")
            d_to = body.get("decision_date_to")

            if d_from and d_to and d_from > d_to:
                route.fulfill(
                    status=400,
                    content_type="application/json",
                    body=json.dumps({
                        "error": "invalid_request",
                        "message": "Ters tarih aralığı: decision_date_from > decision_date_to.",
                    }),
                )
                return

            if "mars" in query.lower() or "asteroit" in query.lower():
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "mode": mode,
                        "status": "abstained_draft",
                        "requires_human_review": True,
                        "as_of_date": as_of,
                        "pii_gate": {"redactions": {"tckn": 0, "iban": 0, "email": 0, "phone": 0}, "total_redacted": 0, "masked_query": query},
                        "open_texture": {"verdict": ".belirsiz .eksikOlgu", "note": "Doğrulanmış chunk_id bulunamadı."},
                        "llm_cascade": {"source": "system1_deterministic_fallback", "model": "lean-tr-law-system1", "attempts": []},
                        "answer": "ÇEKİMSER TASLAK (abstained_draft): Doğrulanmış kaynak bulunamadı.",
                        "verified_citations": [],
                        "audit_warnings": [],
                        "aym_deferral_notes": [],
                    }),
                )
                return

            if esas_no == "2024/1120":
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "mode": mode,
                        "status": "verified_response",
                        "requires_human_review": True,
                        "as_of_date": as_of,
                        "pii_gate": {"redactions": {"tckn": 0, "iban": 0, "email": 0, "phone": 0}, "total_redacted": 0, "masked_query": query},
                        "open_texture": {"verdict": ".saglandi", "terms": [], "note": "Doğrulandı."},
                        "llm_cascade": {"source": "gemini_cascade", "model": "gemini-3.5-flash-lite", "attempts": [{"provider": "gemini", "model": "gemini-3.5-flash-lite", "status": 200}]},
                        "answer": "6098 sayılı TBK m.344 kira artış tavanı Yargıtay 3. HD E.2024/1120 K.2024/2340 [lean_tr_law:yargitay:3hd:e2024-1120:k2024-2340:c0].",
                        "verified_citations": [{
                            "chunk_id": "lean_tr_law:yargitay:3hd:e2024-1120:k2024-2340:c0",
                            "title": "Yargıtay 3. HD — TBK m.344 Kira Artış Tavanı",
                            "content": "Konut kiralarında yıllık artış oranı yasal sınırlarla bağlıdır.",
                            "norm_rank": 1,
                            "section_kind": "holding",
                            "esas_no": "2024/1120",
                            "karar_no": "2024/2340",
                            "open_texture_flag": False,
                            "checksum_sha256": "abc123def4567890abc123def4567890",
                            "source_url": "https://mevzuat.gov.tr/",
                        }],
                        "audit_warnings": [],
                        "aym_deferral_notes": [],
                    }),
                )
                return

            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "mode": mode,
                    "status": "verified_response",
                    "requires_human_review": True,
                    "as_of_date": as_of,
                    "pii_gate": {"redactions": {"tckn": 1, "iban": 1, "email": 0, "phone": 0}, "total_redacted": 2, "masked_query": query},
                    "open_texture": {"verdict": ".belirsiz .acikDoku", "terms": ["haklı neden"], "note": "Hâkim takdir alanı şerhi eklendi."},
                    "llm_cascade": {"source": "gemini_cascade", "model": "gemini-3.5-flash-lite", "attempts": [{"provider": "gemini", "model": "gemini-3.5-flash-lite", "status": 200}]},
                    "answer": "4857 sayılı İş Kanunu m.17 ve m.25 kapsamında doğrulanmış taslak [lean_tr_law:kanun:4857:madde-17:d2026-12-21:c0].",
                    "verified_citations": [{
                        "chunk_id": "lean_tr_law:kanun:4857:madde-17:d2026-12-21:c0",
                        "title": "Kanun 4857 Madde 17",
                        "content": "Belirsiz süreli iş sözleşmelerinin feshinden önce durumun diğer tarafa bildirilmesi gerekir.",
                        "norm_rank": 3,
                        "section_kind": "provision",
                        "open_texture_flag": True,
                        "checksum_sha256": "deadbeef12345678deadbeef12345678",
                        "source_url": "https://mevzuat.gov.tr/",
                    }],
                    "audit_warnings": [{
                        "source_corpus": "eonurk/TR-law",
                        "law_no": "4857",
                        "flag_kind": "open_texture_review",
                        "open_texture_verdict": ".belirsiz .acikDoku",
                        "severity": "amber",
                        "detail": "4857 m.25/II haklı neden kavramı açık dokuludur.",
                        "lean_module": "TrLaw/OpenTexture.lean",
                    }],
                    "aym_deferral_notes": [],
                }),
            )
            return

        if url.endswith("/v1/verify-citations") and route.request.method == "POST":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "ok": False,
                    "checked_law_nos": ["5307", "5543", "4857"],
                    "verified_chunks": [{"chunk_id": "lean_tr_law:kanun:4857:madde-17:d2026-12-21:c0"}],
                    "unverified_chunk_ids": ["lean_tr_law:uydurma:sahte-madde:c0"],
                    "audit_warnings": [{
                        "source_corpus": "eonurk/TR-law",
                        "law_no": "5307",
                        "flag_kind": "aym_annulment",
                        "open_texture_verdict": ".ihlal",
                        "severity": "red",
                        "detail": "5307 sayılı Kanun mülga/AYM iptal uyarısı.",
                        "lean_module": "MevzuatAtifAudit.lean",
                    }],
                    "open_texture_hits": [],
                }),
            )
            return

        route.continue_()

    page.route("**/functions/v1/mutalai-api/v1/**", handle_route)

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


def test_live_api_health_and_recaptcha_enforcement() -> None:
    headers = {"apikey": PUB_KEY, "Content-Type": "application/json"}
    with urllib.request.urlopen(urllib.request.Request(f"{API_BASE}/v1/health", headers=headers), timeout=15) as r:
        assert r.status == 200
        h = json.loads(r.read().decode("utf-8"))
        assert h.get("status") == "ok"
        assert (h.get("verified_chunks") or 0) >= 40
        assert (h.get("audit_flags") or 0) >= 20
        assert h.get("recaptcha_enforced") is True

    def assert_http_err(path: str, payload: dict, expected_status: int, expected_err: str) -> None:
        req = urllib.request.Request(
            f"{API_BASE}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=15)
        assert exc.value.code == expected_status
        body = json.loads(exc.value.read().decode("utf-8"))
        assert body.get("error") == expected_err

    assert_http_err("/v1/ask", {"query": "4857 ihbar", "mode": "ask"}, 400, "recaptcha_missing")
    assert_http_err("/v1/ask", {"query": "4857 ihbar", "mode": "ask", "recaptcha_token": "forged-bot-token"}, 403, "recaptcha_failed")
    assert_http_err("/v1/verify-citations", {"text": "4857", "chunk_ids": []}, 400, "recaptcha_missing")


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
        _install_api_contract_mock(page)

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


def test_live_api_health_and_recaptcha_enforcement() -> None:
    headers = {"apikey": PUB_KEY, "Content-Type": "application/json"}
    with urllib.request.urlopen(urllib.request.Request(f"{API_BASE}/v1/health", headers=headers), timeout=15) as r:
        assert r.status == 200
        h = json.loads(r.read().decode("utf-8"))
        assert h.get("status") == "ok"
        assert (h.get("verified_chunks") or 0) >= 40
        assert (h.get("audit_flags") or 0) >= 20
        assert h.get("recaptcha_enforced") is True

    def assert_http_err(path: str, payload: dict, expected_status: int, expected_err: str) -> None:
        req = urllib.request.Request(
            f"{API_BASE}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=15)
        assert exc.value.code == expected_status
        body = json.loads(exc.value.read().decode("utf-8"))
        assert body.get("error") == expected_err

    assert_http_err("/v1/ask", {"query": "4857 ihbar", "mode": "ask"}, 400, "recaptcha_missing")
    assert_http_err("/v1/ask", {"query": "4857 ihbar", "mode": "ask", "recaptcha_token": "forged-bot-token"}, 403, "recaptcha_failed")
    assert_http_err("/v1/verify-citations", {"text": "4857", "chunk_ids": []}, 400, "recaptcha_missing")


def test_functional_end_to_end_flows_on_mobile(target_url: str) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 375, "height": 812})
        page = ctx.new_page()
        _install_api_contract_mock(page)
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


def test_live_api_health_and_recaptcha_enforcement() -> None:
    headers = {"apikey": PUB_KEY, "Content-Type": "application/json"}
    with urllib.request.urlopen(urllib.request.Request(f"{API_BASE}/v1/health", headers=headers), timeout=15) as r:
        assert r.status == 200
        h = json.loads(r.read().decode("utf-8"))
        assert h.get("status") == "ok"
        assert (h.get("verified_chunks") or 0) >= 40
        assert (h.get("audit_flags") or 0) >= 20
        assert h.get("recaptcha_enforced") is True

    def assert_http_err(path: str, payload: dict, expected_status: int, expected_err: str) -> None:
        req = urllib.request.Request(
            f"{API_BASE}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=15)
        assert exc.value.code == expected_status
        body = json.loads(exc.value.read().decode("utf-8"))
        assert body.get("error") == expected_err

    assert_http_err("/v1/ask", {"query": "4857 ihbar", "mode": "ask"}, 400, "recaptcha_missing")
    assert_http_err("/v1/ask", {"query": "4857 ihbar", "mode": "ask", "recaptcha_token": "forged-bot-token"}, 403, "recaptcha_failed")
    assert_http_err("/v1/verify-citations", {"text": "4857", "chunk_ids": []}, 400, "recaptcha_missing")
