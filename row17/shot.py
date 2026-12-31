"""Picture of Settings, Dependencies from the running Avibe, desktop and phone. Optional: press the update button first."""

import sys

from playwright.sync_api import sync_playwright

url, out = sys.argv[1], sys.argv[2]
click = len(sys.argv) > 3
CLIP = """() => { const c = { writeText: async () => {}, readText: async () => '' };
  Object.defineProperty(navigator, 'clipboard', { value: c, configurable: false }); }"""
with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    try:
        for name, size in (("desktop", (1440, 960)), ("phone", (390, 1200))):
            if click and name == "phone":
                continue
            ctx = browser.new_context(viewport={"width": size[0], "height": size[1]}, device_scale_factor=2, locale="zh-CN", color_scheme="light")
            ctx.add_init_script(f"({CLIP})()")
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            row = page.get_by_text("模型网关引擎", exact=False).first
            row.wait_for(state="visible", timeout=60000)
            page.wait_for_timeout(2500)
            if click:
                page.get_by_role("button", name="更新", exact=True).first.click(timeout=20000)
                page.wait_for_timeout(1500)
            row.scroll_into_view_if_needed()
            page.screenshot(path=out.replace(".png", f".{name}.png"))
            ctx.close()
    finally:
        browser.close()
