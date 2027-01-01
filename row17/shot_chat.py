"""A picture of one chat of the running Avibe, and its words. shot_chat.py URL OUT.png"""
import sys

from playwright.sync_api import sync_playwright

CLIP = """() => { const c = { writeText: async () => {}, readText: async () => '' };
  Object.defineProperty(navigator, 'clipboard', { value: c, configurable: false }); }"""
with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN", color_scheme="light")
    ctx.add_init_script(f"({CLIP})()")
    page = ctx.new_page()
    page.goto(sys.argv[1], wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(9000)
    page.screenshot(path=sys.argv[2])
    print("    THE PAGE SAYS:", " ".join((page.evaluate("(document.querySelector('main') || document.body).innerText") or "").split())[-500:], flush=True)
    browser.close()
