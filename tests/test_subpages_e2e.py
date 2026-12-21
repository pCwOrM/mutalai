from __future__ import annotations

import functools
import http.server
import socketserver
import threading
from pathlib import Path
from typing import Iterator

import pytest
from playwright.sync_api import sync_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "docs"


@pytest.fixture(scope="module")
def docs_base_url() -> Iterator[str]:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(DOCS_DIR))
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        httpd.shutdown()


CONTRAST_JS = """(selectors) => {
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
        failures.push({sel, txt: (el.innerText || '').slice(0, 30), cr: +cr.toFixed(2), fg: st.color, bg: `rgb(${bg.r},${bg.g},${bg.b})`});
      }
    });
  }
  return failures;
}"""


@pytest.mark.parametrize("page_file", ["kilavuz.html", "akademik.html"])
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
def test_subpages_responsive_and_wcag_contrast(
    docs_base_url: str, page_file: str, theme: str, label: str, vp: dict[str, int]
) -> None:
    selectors = [
        ".card h2", ".card h3", "p", "li", "th", "td", ".badge",
        ".nav-link", "#themeToggleBtn", "footer", "footer a", "code",
    ]
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport=vp)
        ctx.add_init_script(f"localStorage.setItem('mutalai_theme', '{theme}');")
        page = ctx.new_page()

        console_errors: list[str] = []
        page_errors: list[str] = []
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: page_errors.append(str(e)))

        page.goto(f"{docs_base_url}/{page_file}", wait_until="domcontentloaded")
        page.wait_for_timeout(250)
        assert page.evaluate("() => document.documentElement.dataset.theme") == theme

        ux = page.evaluate(
            """() => {
              const sw = document.documentElement.scrollWidth;
              const iw = window.innerWidth;
              const smallTargets = [];
              document.querySelectorAll('button, .nav-link').forEach(el => {
                const r = el.getBoundingClientRect();
                if (r.width === 0 || r.height === 0) return;
                if (r.height < 36) smallTargets.push({txt: (el.innerText||'').slice(0,25), h: Math.round(r.height)});
              });
              return {sw, iw, overflow: sw > iw + 1, smallTargets};
            }"""
        )
        assert not ux["overflow"], f"{page_file}/{theme}/{label} overflow: {ux['sw']} > {ux['iw']}"
        assert ux["smallTargets"] == [], f"{page_file}/{theme}/{label} small targets: {ux['smallTargets']}"

        failures = page.evaluate(CONTRAST_JS, selectors)
        assert failures == [], f"{page_file}/{theme}/{label} WCAG failures: {failures}"
        assert console_errors == [], f"{page_file}/{theme}/{label} console errors: {console_errors}"
        assert page_errors == [], f"{page_file}/{theme}/{label} page errors: {page_errors}"

        ctx.close()
        browser.close()


def test_cross_page_navigation_and_theme_persistence(docs_base_url: str) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 375, "height": 812})
        ctx.add_init_script("if (!localStorage.getItem('mutalai_theme')) localStorage.setItem('mutalai_theme', 'light');")
        page = ctx.new_page()

        page.goto(f"{docs_base_url}/index.html", wait_until="domcontentloaded")
        assert page.evaluate("() => document.documentElement.dataset.theme") == "light"
        page.locator("#themeToggleBtn").click()
        assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"

        page.locator("nav.site-nav a.nav-link:has-text('Kullanım Kılavuzu')").click()
        page.wait_for_url("**/kilavuz.html")
        assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"

        page.locator("nav.site-nav a.nav-link:has-text('Teknik & Akademik')").click()
        page.wait_for_url("**/akademik.html")
        assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"

        page.locator("nav.site-nav a.nav-link:has-text('Stüdyo')").first.click()
        page.wait_for_url("**/index.html")
        assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"

        ctx.close()
        browser.close()
