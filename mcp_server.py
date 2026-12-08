"""Read-only MCP server for Philadelphia L&I and related public data."""

from __future__ import annotations

import json
import os
from typing import Any
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup
from mcp.server.fastmcp import FastMCP


mcp = FastMCP("Philadelphia Tenant Power Tool")

_CARTO_SQL = "https://phl.carto.com/api/v2/sql"
_MAX_LIMIT = 500
_ATLAS_URL = "https://atlas.phila.gov"

# Carto table names used by the City API Explorer. They can be overridden if
# the City renames a table without requiring a code change.
CARTO_TABLES = {
    "complaints": os.getenv("PHL_CARTO_COMPLAINTS_TABLE", "complaints"),
    "violations": os.getenv("PHL_CARTO_VIOLATIONS_TABLE", "violations"),
    "imm_dang": os.getenv("PHL_CARTO_IMM_DANG_TABLE", "imm_dang"),
    "unsafe": os.getenv("PHL_CARTO_UNSAFE_TABLE", "unsafe"),
    "case_investigations": os.getenv("PHL_CARTO_CASE_INVESTIGATIONS_TABLE", "case_investigations"),
    "appeals": os.getenv("PHL_CARTO_APPEALS_TABLE", "appeals"),
    "court_appeals": os.getenv("PHL_CARTO_COURT_APPEALS_TABLE", "court_appeals"),
    "board_decisions": os.getenv("PHL_CARTO_BOARD_DECISIONS_TABLE", "board_decisions"),
}

ARCGIS_LAYERS = {
    "violation_definitions": "https://services.arcgis.com/fLeGjb7u4uXqeF9q/ArcGIS/rest/services/VIOLATION_DEFINITION/FeatureServer/0/query",
    "building_certificates": "https://services.arcgis.com/fLeGjb7u4uXqeF9q/arcgis/rest/services/BUILDING_CERT_SUMMARY/FeatureServer/0/query",
}


def _limit(value: int) -> int:
    return max(1, min(int(value), _MAX_LIMIT))


async def _get_json(url: str, params: dict[str, Any]) -> dict[str, Any]:
    timeout = httpx.Timeout(30.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        response = await client.get(url, params=params)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict):
        raise ValueError("The upstream API returned a non-object JSON response")
    return data


async def _carto(sql: str) -> dict[str, Any]:
    return await _get_json(_CARTO_SQL, {"q": sql})


@mcp.tool()
async def search_atlas(address: str) -> dict[str, Any]:
    """Fetch and summarize the public Atlas page for a Philadelphia address."""
    address = address.strip()
    if not address:
        raise ValueError("Address is required")
    # Atlas's address route is emitted with a trailing encoded space, e.g.
    # /432%20PINE%20ST%20. Without it Atlas may return only the application shell.
    base_url = f"{_ATLAS_URL}/{quote(address.upper() + ' ', safe='')}"
    timeout = httpx.Timeout(30.0, connect=10.0)

    async def fetch_page(path: str) -> dict[str, Any]:
        url = base_url.rstrip("/") + path
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(url)
            response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        for node in soup(["script", "style", "noscript"]):
            node.decompose()
        headings = [h.get_text(" ", strip=True) for h in soup.find_all(["h1", "h2", "h3"]) if h.get_text(strip=True)]
        tables = []
        for table in soup.find_all("table"):
            rows = []
            for row in table.find_all("tr"):
                cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"])]
                if cells:
                    rows.append(cells)
            if rows:
                tables.append(rows)
        text = soup.get_text(" ", strip=True)
        known_sections = ["Property Assessments", "Deeds", "Licenses & Inspections", "Zoning", "Voting", "City Services & Facilities", "Nearby Activity", "Permits", "Inspections", "Violations", "Business Licenses"]
        return {"url": str(response.url), "headings": headings or [section for section in known_sections if section.lower() in text.lower()], "tables": tables, "text": text[:20000]}

    pages = {"overview": await fetch_page(""), "licenses_inspections": await fetch_page("/li"), "voting": await fetch_page("/voting")}
    headings = [heading for page in pages.values() for heading in page["headings"]]
    return {"address": address, "url": base_url, "headings": headings, "pages": pages}


def _sql_text(value: str) -> str:
    """Escape a user-entered value for a quoted SQL literal."""
    return value.replace("'", "''")


@mcp.tool()
async def search_carto_address(dataset: str, address: str, limit: int = 100) -> dict[str, Any]:
    """Find an address anywhere in the JSON representation of Carto rows."""
    if dataset not in CARTO_TABLES:
        raise ValueError(f"Unknown dataset. Choose one of: {', '.join(CARTO_TABLES)}")
    table = CARTO_TABLES[dataset]
    needle = _sql_text(address.strip())
    sql = f'''SELECT * FROM "{table}" AS t WHERE to_jsonb(t)::text ILIKE '%{needle}%' LIMIT {_limit(limit)}'''
    result = await _carto(sql)
    return {"dataset": dataset, "rows": result.get("rows", []), "count": len(result.get("rows", []))}


@mcp.tool()
async def search_carto(
    dataset: str,
    where: str = "1=1",
    limit: int = 100,
    offset: int = 0,
    order_by: str = "",
) -> dict[str, Any]:
    """Search a Philadelphia Carto dataset. Use only trusted SQL expressions in where/order_by."""
    if dataset not in CARTO_TABLES:
        raise ValueError(f"Unknown dataset. Choose one of: {', '.join(CARTO_TABLES)}")
    table = CARTO_TABLES[dataset]
    safe_limit = _limit(limit)
    safe_offset = max(0, int(offset))
    order = f" ORDER BY {order_by}" if order_by else ""
    sql = f'SELECT * FROM "{table}" WHERE {where}{order} LIMIT {safe_limit} OFFSET {safe_offset}'
    result = await _carto(sql)
    return {"dataset": dataset, "sql": sql, "rows": result.get("rows", []), "count": len(result.get("rows", []))}


@mcp.tool()
async def carto_schema(dataset: str) -> dict[str, Any]:
    """Return columns and one sample row for a Philadelphia Carto dataset."""
    if dataset not in CARTO_TABLES:
        raise ValueError(f"Unknown dataset. Choose one of: {', '.join(CARTO_TABLES)}")
    table = CARTO_TABLES[dataset]
    result = await _carto(f'SELECT * FROM "{table}" LIMIT 1')
    return {"dataset": dataset, "columns": result.get("fields", {}), "sample": result.get("rows", [])}


@mcp.tool()
async def search_arcgis(
    dataset: str,
    where: str = "1=1",
    out_fields: str = "*",
    result_offset: int = 0,
    result_record_count: int = 100,
    order_by_fields: str = "",
) -> dict[str, Any]:
    """Query one of the configured Philadelphia ArcGIS FeatureServer layers."""
    if dataset not in ARCGIS_LAYERS:
        raise ValueError(f"Unknown dataset. Choose one of: {', '.join(ARCGIS_LAYERS)}")
    params = {
        "where": where,
        "outFields": out_fields,
        "returnGeometry": "false",
        "f": "json",
        "resultOffset": max(0, int(result_offset)),
        "resultRecordCount": _limit(result_record_count),
    }
    if order_by_fields:
        params["orderByFields"] = order_by_fields
    result = await _get_json(ARCGIS_LAYERS[dataset], params)
    if "error" in result:
        raise ValueError(json.dumps(result["error"]))
    return {"dataset": dataset, "fields": result.get("fields", []), "features": result.get("features", []), "exceededTransferLimit": result.get("exceededTransferLimit", False)}


@mcp.tool()
async def list_datasets() -> dict[str, Any]:
    """List all available named data sources and their upstream API families."""
    return {"carto": list(CARTO_TABLES), "arcgis": list(ARCGIS_LAYERS)}


if __name__ == "__main__":
    mcp.run()
