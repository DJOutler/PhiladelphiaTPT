"""Local browser UI for the Philadelphia Tenant Power Tool MCP data functions."""

from pathlib import Path
import csv
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from mcp_server import search_atlas

app = FastAPI(title="Philadelphia Tenant Power Tool")
INDEX = Path(__file__).parent / "static" / "index.html"
app.mount("/static", StaticFiles(directory=INDEX.parent), name="static")


class AddressQuery(BaseModel):
    address: str


class FeedbackQuery(BaseModel):
    sentiment: str
    liked: str = ""
    improved: str = ""
    added: str = ""


@app.on_event("startup")
async def start_browser() -> None:
    global PLAYWRIGHT_RUNTIME, SHARED_BROWSER
    from playwright.async_api import async_playwright
    PLAYWRIGHT_RUNTIME = await async_playwright().start()
    SHARED_BROWSER = await PLAYWRIGHT_RUNTIME.chromium.launch(headless=True)


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(INDEX)


FEEDBACK_CSV = INDEX.parent.parent / "feedback.csv"
FEEDBACK_FIELDS = ["timestamp", "sentiment", "what_liked", "what_could_be_improved", "what_could_be_added"]
ATLAS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
PLAYWRIGHT_RUNTIME = None
SHARED_BROWSER = None


@app.post("/api/feedback")
async def save_feedback(feedback: FeedbackQuery) -> dict[str, str]:
    sentiment = feedback.sentiment.lower().strip()
    if sentiment not in {"positive", "negative"}:
        raise HTTPException(status_code=400, detail="Feedback must be positive or negative")
    if not any(value.strip() for value in (feedback.liked, feedback.improved, feedback.added)):
        raise HTTPException(status_code=400, detail="Feedback response is empty")
    new_file = not FEEDBACK_CSV.exists()
    with FEEDBACK_CSV.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FEEDBACK_FIELDS)
        if new_file:
            writer.writeheader()
        writer.writerow({"timestamp": datetime.now(timezone.utc).isoformat(), "sentiment": sentiment, "what_liked": feedback.liked.strip(), "what_could_be_improved": feedback.improved.strip(), "what_could_be_added": feedback.added.strip()})
    return {"status": "saved"}


@app.get("/feedback.csv")
async def feedback_csv() -> PlainTextResponse:
    content = FEEDBACK_CSV.read_text(encoding="utf-8") if FEEDBACK_CSV.exists() else ",".join(FEEDBACK_FIELDS) + "\n"
    return PlainTextResponse(content, media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="TPT Feedback.csv"'})


@app.get("/feedback")
async def feedback_page() -> HTMLResponse:
    return HTMLResponse("""<!doctype html><html><head><meta charset='utf-8'><title>TPT Feedback</title><style>body{font:16px Georgia,serif;max-width:1200px;margin:40px auto;color:#3f3027;background:#fbf8f0}h1{font:900 36px Arial,sans-serif;color:#315d86}a{color:#315d86}table{border-collapse:collapse;width:100%;background:white}th,td{border:1px solid #dfd2bd;padding:10px;text-align:left;vertical-align:top}th{background:#f7e7a8}</style></head><body><h1>TPT Feedback</h1><p><a href='/feedback.csv'>Download feedback CSV</a></p><table id='feedback'><thead><tr><th>Timestamp</th><th>Sentiment</th><th>What they liked</th><th>What could be improved</th><th>What could be added</th></tr></thead><tbody></tbody></table><script>fetch('/feedback.csv').then(r=>r.text()).then(text=>{const lines=text.trim().split(/\r?\n/).slice(1);document.querySelector('tbody').innerHTML=lines.map(line=>{const cells=line.match(/("(?:[^"]|"")*"|[^,]*)/g).filter(Boolean).slice(0,5).map(x=>x.replace(/^"|"$/g,'').replace(/""/g,'"'));return '<tr>'+cells.map(x=>'<td>'+x.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))+'</td>').join('')+'</tr>'}).join('')})</script></body></html>""")


async def render_atlas(address: str) -> dict[str, Any]:
    """Open Atlas in a real browser and extract the expanded result tables."""
    from playwright.async_api import async_playwright

    normalized_address = " ".join(address.strip().upper().split())
    cached = ATLAS_CACHE.get(normalized_address)
    if cached and time.time() - cached[0] < 300:
        return cached[1]
    encoded_address = quote(normalized_address, safe="")
    url = f"https://atlas.phila.gov/{encoded_address}/"
    global PLAYWRIGHT_RUNTIME, SHARED_BROWSER
    if PLAYWRIGHT_RUNTIME is None:
        PLAYWRIGHT_RUNTIME = await async_playwright().start()
        SHARED_BROWSER = await PLAYWRIGHT_RUNTIME.chromium.launch(headless=True)
    page = await SHARED_BROWSER.new_page()
    try:
            sections: dict[str, Any] = {}
            for section_name, route in (("Licenses & Inspections", "/li"),):
                section_url = f"https://atlas.phila.gov/{encoded_address}{route}"
                try:
                    await page.goto(section_url, wait_until="commit", timeout=20000)
                except Exception as exc:
                    sections[section_name] = {"tables": [], "note": f"Atlas navigation did not complete: {exc}"}
                    continue
                await page.wait_for_timeout(1000)
                # Atlas renders the tables asynchronously. Some addresses have no
                # populated tables, so do not fail the whole request when none appear.
                try:
                    await page.locator("table, [role='table']").first.wait_for(state="attached", timeout=20000)
                except Exception:
                    sections[section_name] = {"tables": [], "note": "Atlas did not return a rendered table before the hosted request timed out."}
                    continue
                tables = []
                for table in await page.locator("table, [role='table']").all():
                    rows = []
                    row_locator = table.locator("tr")
                    if await row_locator.count() == 0:
                        row_locator = table.locator("[role='row']")
                    for row in await row_locator.all():
                        cell_locator = row.locator("th, td")
                        if await cell_locator.count() == 0:
                            cell_locator = row.locator("[role='columnheader'], [role='cell']")
                        cells = await cell_locator.all_inner_texts()
                        if cells:
                            rows.append([cell.strip() for cell in cells])
                    if rows:
                        # Keep the heading that Atlas renders immediately before each table.
                        # This avoids assigning a later table to the wrong category when an
                        # earlier category is empty.
                        title = await table.evaluate("""el => {
                          const text = n => n && n.innerText && n.innerText.trim();
                          const heading = n => n && n.matches && n.matches('h1,h2,h3,h4,h5,h6') ? text(n) : (n && n.querySelector ? text(n.querySelector('h1,h2,h3,h4,h5,h6')) : '');
                          if (el.caption && text(el.caption)) return text(el.caption);
                          if (el.getAttribute('aria-label')) return el.getAttribute('aria-label').trim();
                          let current = el;
                          for (let level = 0; level < 6 && current; level++, current = current.parentElement) {
                            let node = current.previousElementSibling;
                            while (node) {
                              const h = heading(node);
                              if (h) return h;
                              node = node.previousElementSibling;
                            }
                            const labelled = current.getAttribute && current.getAttribute('aria-labelledby');
                            if (labelled) { const h = text(document.getElementById(labelled)); if (h) return h; }
                          }
                          return '';
                        }""")
                        tables.append({"title": title, "rows": rows})
                sections[section_name] = {"tables": tables}
            result = {"address": address, "url": page.url, "sections": sections}
            if any(section.get("tables") for section in sections.values()):
                ATLAS_CACHE[normalized_address] = (time.time(), result)
            return result
    finally:
        await page.close()


@app.post("/api/address-search")
async def address_search(query: AddressQuery) -> dict[str, Any]:
    if not query.address.strip():
        raise HTTPException(status_code=400, detail="Enter a street address")
    try:
        atlas = await render_atlas(query.address)
    except Exception as exc:
        atlas = {"error": str(exc), "address": query.address, "headings": [], "tables": [], "text": ""}
    return {"address": query.address, "atlas": atlas}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("web_app:app", host="127.0.0.1", port=8000, reload=False)
