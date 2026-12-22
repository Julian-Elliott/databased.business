"""Open the built site in a browser, take screenshots, and run every query on the DS-001 datasheet.

A query has to return in the browser what scripts/check_ds001.py published in report.json. Exits 1 if one doesn't.
Usage: python3 scripts/verify.py (after npm run build; needs playwright). Screenshots go to verify-out/.
"""
import asyncio, json, pathlib, subprocess, sys, time
from playwright.async_api import async_playwright

ROOT = pathlib.Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
OUT = ROOT / "verify-out"
PORT = 8772
SITE = f"http://127.0.0.1:{PORT}"
REPORT = json.loads((ROOT / "public/data/ds001/report.json").read_text())


async def finished(page):
    """Wait for the explorer, then return its status line and the result table as text."""
    await page.wait_for_function(
        "() => !document.getElementById('run').disabled && /row|^Error/.test(document.getElementById('status').textContent)", timeout=180_000)
    status = await page.text_content("#status")
    table = await page.evaluate("[...document.querySelectorAll('#result tr')].map((r) => [...r.children].map((c) => c.textContent))")
    return status, table


def as_shown(value):
    """Numbers compare as numbers: the browser prints 13 where Python prints 13.0."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return str(value)


def matches(test, table):
    if len(table) < 2:
        return False
    if "rows" in test:  # a claim: every row of its evidence
        return [[as_shown(v) for v in row] for row in table[1:]] == [[as_shown(v) for v in row.values()] for row in test["rows"]]
    return table[1][table[0].index("ok")] == ("true" if test["status"] == "pass" else "false")


async def main():
    OUT.mkdir(exist_ok=True)
    server = subprocess.Popen([sys.executable, "-m", "http.server", str(PORT), "--bind", "127.0.0.1"], cwd=DIST, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1)
    problems = []
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch()
            page = await browser.new_page(viewport={"width": 1440, "height": 900})
            page.on("pageerror", lambda e: problems.append(f"page error: {e}"))
            for path, name in (("/", "shelf"), ("/datasheets/ds-003/", "ds-003"), ("/datasheets/ds-001/", "ds-001")):
                await page.goto(SITE + path, wait_until="networkidle")
                await page.screenshot(path=str(OUT / f"{name}.png"), full_page=True)

            tests = {t["sql"]: t for t in REPORT["claims"] + REPORT["checks"] if t.get("sql")}
            links = page.locator("a[data-sql]")
            for i in range(await links.count()):
                test = tests[await links.nth(i).get_attribute("data-sql")]
                await page.evaluate("document.getElementById('status').textContent = ''")
                await links.nth(i).click()
                status, table = await finished(page)
                good = matches(test, table)
                print("ok  " if good else "FAIL", test["id"], "·", status)
                if not good:
                    problems.append(f"{test['id']}: the browser and report.json disagree")

            await page.fill("#sql", "SELECT '-- not a comment' AS note, count(*) AS rows FROM south_wales -- national")
            await page.click("#run")
            status, table = await finished(page)
            if len(table) < 2 or table[1][0] != "-- not a comment":
                problems.append(f"a comment marker inside a string breaks the explorer: {status}")

            for sheet in ("ds-001", "ds-002"):  # the example query on each released datasheet
                await page.goto(f"{SITE}/datasheets/{sheet}/", wait_until="networkidle")
                await page.click("#run")
                status, table = await finished(page)
                print(sheet, "example ·", status)
                if len(table) < 2:
                    problems.append(f"{sheet}: the example query returned nothing")

            phone = await browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True)
            for path, name in (("/", "shelf-phone"), ("/datasheets/ds-001/", "ds-001-phone")):
                await phone.goto(SITE + path, wait_until="networkidle")
                await phone.screenshot(path=str(OUT / f"{name}.png"), full_page=True)
                if await phone.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth"):
                    problems.append(f"{name}: the page scrolls sideways on a phone")
            await browser.close()
    finally:
        server.terminate()
    print("\n".join(problems) or "no problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
