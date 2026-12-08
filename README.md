# Philadelphia Tenant Power Tool MCP

Read-only Python MCP server and local tenant-facing site for Philadelphia Atlas, L&I, and related public data.

## Run

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
python mcp_server.py
```

The server uses stdio transport, so an MCP host can launch it with `python /absolute/path/to/mcp_server.py`.

## Browser site

Install the requirements and the Playwright browser, then run `python web_app.py` and open <http://127.0.0.1:8000>. The site opens Atlas in a headless browser, expands the relevant sections, and reads the rendered tables.

Tools include `search_atlas` for address-specific Atlas pages, `list_datasets`, `search_carto`, `carto_schema`, and `search_arcgis` for `violation_definitions` and `building_certificates`. The browser site uses Atlas as the primary address summary and Carto/ArcGIS as supporting detail.

All requests are read-only and capped at 500 records per call. Carto table names can be overridden with `PHL_CARTO_<DATASET>_TABLE` environment variables if the upstream API changes.
