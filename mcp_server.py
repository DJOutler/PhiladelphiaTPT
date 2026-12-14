"""Read-only MCP server for Philadelphia L&I and related public data."""

from __future__ import annotations

import json
import os
import asyncio
import re
import time
from typing import Any
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup
from mcp.server.fastmcp import FastMCP


mcp = FastMCP("Philadelphia Tenant Power Tool")

_CARTO_SQL = "https://phl.carto.com/api/v2/sql"
_CARTO_SQL_ALTERNATE = "https://cityofphiladelphia.carto.com/api/v2/sql"
_MAX_LIMIT = 500
_ATLAS_URL = "https://atlas.phila.gov"
_DATABRIDGE_URL = "https://databridge-api.citygeo.phila.city/api/get"
_AIS_URL = "https://api.phila.gov/ais/v1/search"
_AIS_URL_V2 = "https://api.phila.gov/ais/v2/search"
_ATLAS_API_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_ATLAS_CACHE_SECONDS = 900

# Carto table names used by the City API Explorer. They can be overridden if
# the City renames a table without requiring a code change.
CARTO_TABLES = {
    "complaints": os.getenv("PHL_CARTO_COMPLAINTS_TABLE", "complaints"),
    "violations": os.getenv("PHL_CARTO_VIOLATIONS_TABLE", "li_violations"),
    "imm_dang": os.getenv("PHL_CARTO_IMM_DANG_TABLE", "imm_dang"),
    "unsafe": os.getenv("PHL_CARTO_UNSAFE_TABLE", "unsafe"),
    "case_investigations": os.getenv("PHL_CARTO_CASE_INVESTIGATIONS_TABLE", "case_investigations"),
    "permits": os.getenv("PHL_CARTO_PERMITS_TABLE", "permits"),
    "appeals": os.getenv("PHL_CARTO_APPEALS_TABLE", "appeals"),
    "court_appeals": os.getenv("PHL_CARTO_COURT_APPEALS_TABLE", "court_appeals"),
    "board_decisions": os.getenv("PHL_CARTO_BOARD_DECISIONS_TABLE", "board_decisions"),
}

ARCGIS_LAYERS = {
    "violations_arcgis": "https://services.arcgis.com/fLeGjb7u4uXqeF9q/ArcGIS/rest/services/VIOLATIONS/FeatureServer/0/query",
    "inspections_arcgis": "https://services.arcgis.com/fLeGjb7u4uXqeF9q/ArcGIS/rest/services/CASE_INVESTIGATIONS/FeatureServer/0/query",
    "permits_arcgis": "https://services.arcgis.com/fLeGjb7u4uXqeF9q/ArcGIS/rest/services/PERMITS/FeatureServer/0/query",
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
    last_error = None
    for endpoint in (_CARTO_SQL, _CARTO_SQL_ALTERNATE):
        try:
            return await _get_json(endpoint, {"q": sql})
        except Exception as exc:
            last_error = exc
    raise last_error


async def _databridge(table: str, where: str, fields: str) -> dict[str, Any]:
    return await _get_json(_DATABRIDGE_URL, {"table": table, "where": where, "fields": fields, "limit": 1000, "out_sr": 4326})


async def _resolve_ais_address(address: str) -> dict[str, str]:
    # AIS's documented search route takes the address in the path.  Passing it
    # only as a `query` parameter can return a valid envelope with no matches.
    encoded_address = quote(address, safe="")
    base_params = {"include_units": "true", "opa_only": "true", "page": 1}
    for endpoint in (_AIS_URL_V2, _AIS_URL):
        try:
            result = await _get_json(f"{endpoint}/{encoded_address}", base_params)
            # AIS has returned both GeoJSON and wrapper-shaped responses over
            # time.  Accept either form so an upstream shape change does not
            # silently turn a valid address into an empty result.
            features = result.get("features", [])
            if not features and isinstance(result.get("data"), dict):
                features = result["data"].get("features", [])
            if not features and isinstance(result.get("data"), list):
                features = result["data"]
            if not features and isinstance(result.get("results"), list):
                features = result["results"]
            wanted = ("eclipse_location_id", "li_address_key", "li_parcel_id", "opa_account_num")
            def find_identifiers(value: Any) -> dict[str, str]:
                if isinstance(value, dict):
                    found = {key: str(value[key]) for key in wanted if value.get(key) not in (None, "")}
                    if found:
                        return found
                    for child in value.values():
                        found = find_identifiers(child)
                        if found:
                            return found
                elif isinstance(value, list):
                    for child in value:
                        found = find_identifiers(child)
                        if found:
                            return found
                return {}
            found = find_identifiers(result)
            if found:
                return found
        except Exception:
            continue
    return {}


@mcp.tool()
async def search_atlas(address: str) -> dict[str, Any]:
    """Search the public data services used for Atlas's L&I records.

    This is intentionally API-first.  Atlas is a JavaScript application and
    rendering its page in a headless browser is unreliable on hosted servers;
    the underlying Carto and ArcGIS services provide structured records.
    """
    address = address.strip()
    if not address:
        raise ValueError("Address is required")
    normalized = " ".join(address.upper().split())
    resolved_ids = await _resolve_ais_address(normalized)
    cached = _ATLAS_API_CACHE.get(normalized)
    if cached and time.time() - cached[0] < _ATLAS_CACHE_SECONDS:
        return cached[1]

    # Fast path: query the same Databridge violations table Atlas uses before
    # starting the slower historical Carto/ArcGIS searches.
    try:
        fast_fields = "objectid,posse_jobid,addressobjectid,parcel_id_num,casenumber,casecreateddate,casecompleteddate,casetype,casestatus,caseprioritydesc,violationnumber,violationdate,violationcode,violationcodetitle,violationstatus,violationresolutiondate,violationresolutioncode,mostrecentinvestigation,systemofrecord,address,unit_type,unit_num,zip,underappeal"
        address_clause = f"address = '{_sql_text(normalized)}'"
        li_clause = " OR ".join(filter(None, [
            f"addressobjectid IN ('{_sql_text(resolved_ids['li_address_key'])}')" if resolved_ids.get("li_address_key") else "",
            f"parcel_id_num IN ('{_sql_text(resolved_ids['li_parcel_id'])}')" if resolved_ids.get("li_parcel_id") else "",
        ]))
        hansen_opa = f"opa_account_num IN ('{_sql_text(resolved_ids['opa_account_num'])}')" if resolved_ids.get("opa_account_num") else ""
        eclipse_clause = " OR ".join(filter(None, [
            f"addressobjectid IN ('{_sql_text(resolved_ids['eclipse_location_id'])}')" if resolved_ids.get("eclipse_location_id") else "",
            f"parcel_id_num IN ('{_sql_text(resolved_ids['li_parcel_id'])}')" if resolved_ids.get("li_parcel_id") else "",
        ]))
        eclipse_opa = hansen_opa
        branches = []
        if li_clause or hansen_opa:
            branches.append(f"(({address_clause} OR {li_clause}) OR ({hansen_opa} AND systemofrecord IN ('HANSEN')))")
        if eclipse_clause or eclipse_opa:
            branches.append(f"(({eclipse_clause}) OR ({eclipse_opa} AND systemofrecord IN ('ECLIPSE')))")
        fast_where = " OR ".join(branches) or address_clause
        fast_result = await asyncio.wait_for(_databridge("violations", fast_where, fast_fields), timeout=12)
        fast_payload = fast_result.get("data", fast_result.get("features", []))
        fast_features = fast_payload.get("features", []) if isinstance(fast_payload, dict) else fast_payload
        fast_rows = [feature.get("properties", feature) for feature in fast_features]
        # Atlas's own Databridge link does not send `fields`; retry in that
        # exact shape when the field-limited request returns no rows.
        if not fast_rows:
            raw_result = await asyncio.wait_for(
                _get_json(_DATABRIDGE_URL, {"table": "violations", "where": fast_where, "limit": 1000, "out_sr": 4326}),
                timeout=12,
            )
            raw_payload = raw_result.get("data", raw_result.get("features", []))
            raw_features = raw_payload.get("features", []) if isinstance(raw_payload, dict) else raw_payload
            fast_rows = [feature.get("properties", feature) for feature in raw_features]
        if fast_rows:
            response = {"address": address, "url": f"{_ATLAS_URL}/{quote(normalized, safe='')}/li", "sections": {"Licenses & Inspections": {"tables": [{"title": "Violations", "dataset": "databridge_violations", "rows": fast_rows}]}}, "record_count": len(fast_rows), "resolved_ids": resolved_ids, "dataset_errors": {}, "source": "City Databridge service used by Atlas"}
            _ATLAS_API_CACHE[normalized] = (time.time(), response)
            return response
    except Exception as exc:
        databridge_error = type(exc).__name__

    semaphore = asyncio.Semaphore(4)

    async def carto_dataset(dataset: str) -> dict[str, Any]:
        last_error = ""
        for attempt in range(2):
            try:
                async with semaphore:
                    result = await asyncio.wait_for(search_carto_address(dataset, address, 100), timeout=8)
                return {"dataset": dataset, "rows": result.get("rows", []), "error": ""}
            except Exception as exc:
                last_error = str(exc)
                if attempt == 0:
                    await asyncio.sleep(0.25)
        return {"dataset": dataset, "rows": [], "error": last_error}

    carto_results = await asyncio.gather(*(carto_dataset(name) for name in CARTO_TABLES))
    tables = []
    labels = {
        "complaints": "Complaints", "violations": "Violations",
        "imm_dang": "Immediate Danger", "unsafe": "Unsafe Conditions",
        "case_investigations": "Inspections", "permits": "Permits", "appeals": "L&I Appeals",
        "court_appeals": "Court Appeals", "board_decisions": "Board Decisions",
    }
    for result in carto_results:
        if result["rows"]:
            tables.append({"title": labels.get(result["dataset"], result["dataset"]), "dataset": result["dataset"], "rows": result["rows"]})
    dataset_errors = {result["dataset"]: result["error"] for result in carto_results if result["error"]}

    # Atlas often connects inspections and violations through a case-file ID.
    # Use IDs found in returned appeal/investigation rows as a second search key
    # when an address-only query does not find the related records.
    related_ids = set()
    address_object_ids = set()
    parcel_ids = set()
    opa_accounts = set()
    # Seed the public ArcGIS/OpenData lookups with the identifiers resolved
    # directly from AIS.  Previously these sets only populated from other
    # returned tables, so ArcGIS never received the known L&I location ID.
    for key in ("li_address_key", "eclipse_location_id"):
        if resolved_ids.get(key):
            address_object_ids.add(str(resolved_ids[key]))
    if resolved_ids.get("li_parcel_id"):
        parcel_ids.add(str(resolved_ids["li_parcel_id"]))
    if resolved_ids.get("opa_account_num"):
        opa_accounts.add(str(resolved_ids["opa_account_num"]))
    for table in tables:
        for row in table["rows"]:
            for key, value in row.items():
                if value and key.lower() == "addressobjectid":
                    address_object_ids.add(str(value))
                if value and key.lower() == "parcel_id_num":
                    parcel_ids.add(str(value))
                if value and key.lower() == "opa_account_num":
                    opa_accounts.add(str(value))
                if value and re.search(r"case|file|job", key, re.I) and re.match(r"(?:CF|CA|VI)-\d{4}-\d+", str(value), re.I):
                    related_ids.add(str(value))
    existing = {table["dataset"] for table in tables}
    for dataset, title in (("violations_arcgis", "Violations"), ("inspections_arcgis", "Inspections"), ("permits_arcgis", "Permits")):
        if title in {table["title"] for table in tables}:
            continue
        rows = []
        if address_object_ids:
            for object_id in address_object_ids:
                try:
                    result = await asyncio.wait_for(search_arcgis(dataset, f"addressobjectid = '{_sql_text(object_id)}'", result_record_count=100), timeout=5)
                    rows.extend(feature.get("attributes", {}) for feature in result.get("features", []))
                except Exception:
                    continue
        if not rows:
            try:
                address_parts = normalized.split(" ", 1)
                if len(address_parts) == 2 and address_parts[0].isdigit():
                    where = f"address LIKE '%{_sql_text(address_parts[0])}%' AND address LIKE '%{_sql_text(address_parts[1])}%'"
                else:
                    where = f"address LIKE '%{_sql_text(normalized)}%'"
                result = await asyncio.wait_for(search_arcgis(dataset, where, result_record_count=100), timeout=5)
                rows.extend(feature.get("attributes", {}) for feature in result.get("features", []))
                if not rows and len(address_parts) == 2 and address_parts[0].isdigit():
                    number_where = f"address LIKE '%{_sql_text(address_parts[0])}%'"
                    result = await asyncio.wait_for(search_arcgis(dataset, number_where, result_record_count=100), timeout=5)
                    street_token = address_parts[1].split()[0]
                    for feature in result.get("features", []):
                        attrs = feature.get("attributes", {})
                        if street_token in str(attrs.get("address", "")).upper():
                            rows.append(attrs)
            except Exception:
                pass
        if rows:
            tables.append({"title": title, "dataset": dataset, "rows": rows})

    # Atlas's current L&I results are served through Databridge. Use the same
    # identifier logic exposed by Atlas for violations.
    if "Violations" not in {table["title"] for table in tables}:
        try:
            identifier_clauses = [f"address = '{_sql_text(normalized)}'"]
            if address_object_ids:
                identifier_clauses.append(f"addressobjectid IN ({','.join(repr(_sql_text(value)) for value in address_object_ids)})")
            if parcel_ids:
                identifier_clauses.append(f"parcel_id_num IN ({','.join(repr(_sql_text(value)) for value in parcel_ids)})")
            if opa_accounts:
                identifier_clauses.append(f"(opa_account_num IN ({','.join(repr(_sql_text(value)) for value in opa_accounts)}) AND systemofrecord IN ('ECLIPSE'))")
            where = " OR ".join(identifier_clauses)
            fields = "objectid,posse_jobid,addressobjectid,parcel_id_num,casenumber,casecreateddate,casecompleteddate,council_district,casetype,casestatus,caseresponsibility,caseprioritydesc,violationnumber,violationdate,violationcode,violationcodetitle,violationstatus,violationresolutiondate,violationresolutioncode,mostrecentinvestigation,publicnov,opa_account_num,address,unit_type,unit_num,zip,censustract,opa_owner,systemofrecord,geocode_x,geocode_y,underappeal"
            result = await asyncio.wait_for(_databridge("violations", where, fields), timeout=8)
            payload = result.get("data", result.get("features", []))
            rows = payload.get("features", []) if isinstance(payload, dict) else payload
            rows = [row.get("properties", row) for row in rows]
            if rows:
                tables.append({"title": "Violations", "dataset": "databridge_violations", "rows": rows})
        except Exception as exc:
            dataset_errors["databridge_violations"] = str(exc)
    for dataset in ("violations", "case_investigations"):
        if dataset in existing or not related_ids:
            continue
        found = []
        async def find_case(case_id):
            try:
                return await asyncio.wait_for(search_carto_address(dataset, case_id, 100), timeout=4)
            except Exception:
                return {"rows": []}
        case_results = await asyncio.gather(*(find_case(case_id) for case_id in related_ids))
        for result in case_results:
            found.extend(result.get("rows", []))
        if found:
            title = "Violations" if dataset == "violations" else "Inspections"
            tables.append({"title": title, "dataset": dataset, "rows": found})

    # Older L&I feeds are keyed by the City's address object ID.  Use that
    # identifier when Atlas provides it, because the displayed address text
    # is not always stored identically across the historical datasets.
    existing = {table["dataset"] for table in tables}
    for dataset in ("violations", "case_investigations"):
        if dataset in existing or not address_object_ids:
            continue
        table_name = CARTO_TABLES[dataset]
        found = []
        for object_id in address_object_ids:
            try:
                result = await asyncio.wait_for(_carto(f'''SELECT * FROM "{table_name}" WHERE addressobjectid = '{_sql_text(object_id)}' LIMIT 100'''), timeout=5)
                found.extend(result.get("rows", []))
            except Exception:
                continue
        if found:
            title = "Violations" if dataset == "violations" else "Inspections"
            tables.append({"title": title, "dataset": dataset, "rows": found})

    # ArcGIS certificates do not expose one consistent address field, so use
    # the service's JSON response and apply a normalized address match locally.
    try:
        certs = await asyncio.wait_for(search_arcgis("building_certificates", result_record_count=500), timeout=4)
        needle = re.sub(r"[^A-Z0-9 ]", "", normalized)
        cert_rows = []
        for feature in certs.get("features", []):
            attrs = feature.get("attributes", {})
            haystack = re.sub(r"[^A-Z0-9 ]", "", " ".join(str(v or "") for v in attrs.values()).upper())
            if needle and needle in haystack:
                cert_rows.append(attrs)
        if cert_rows:
            tables.append({"title": "Building Certifications", "dataset": "building_certificates", "rows": cert_rows})
    except Exception:
        pass

    # Carto and ArcGIS can both return the same Atlas category. Merge those
    # results so the site renders one table per Atlas section.
    merged_tables = []
    by_title = {}
    identity_fields = ("casenumber", "case_number", "violationnumber", "permitnumber", "appealnumber", "licensenumber", "id", "objectid")
    def row_identity(row):
        if not isinstance(row, dict):
            return json.dumps(row, sort_keys=True, default=str)
        for field in identity_fields:
            for key, value in row.items():
                if key.lower() == field and value not in (None, "", "No Data"):
                    return f"{field}:{value}"
        return json.dumps(row, sort_keys=True, default=str)
    for table in tables:
        title = table.get("title", table.get("dataset", "Records"))
        if title not in by_title:
            copy_table = {**table, "rows": list(table.get("rows", []))}
            by_title[title] = copy_table
            merged_tables.append(copy_table)
        else:
            existing_rows = by_title[title]["rows"]
            seen = {row_identity(row) for row in existing_rows}
            for row in table.get("rows", []):
                marker = row_identity(row)
                if marker not in seen:
                    existing_rows.append(row)
                    seen.add(marker)
    tables = merged_tables

    response = {
        "address": address,
        "url": f"{_ATLAS_URL}/{quote(normalized, safe='')}/li",
        "sections": {"Licenses & Inspections": {"tables": tables}},
        "record_count": sum(len(table.get("rows", [])) for table in tables),
        "dataset_errors": dataset_errors,
        "resolved_ids": resolved_ids,
        "source": "City Carto and ArcGIS services used by Atlas",
    }
    if response["record_count"] > 0:
        _ATLAS_API_CACHE[normalized] = (time.time(), response)
    return response


def _sql_text(value: str) -> str:
    """Escape a user-entered value for a quoted SQL literal."""
    return value.replace("'", "''")


@mcp.tool()
async def search_carto_address(dataset: str, address: str, limit: int = 100) -> dict[str, Any]:
    """Find an address anywhere in the JSON representation of Carto rows."""
    if dataset not in CARTO_TABLES:
        raise ValueError(f"Unknown dataset. Choose one of: {', '.join(CARTO_TABLES)}")
    table = CARTO_TABLES[dataset]
    cleaned = " ".join(address.strip().upper().split())
    needle = _sql_text(cleaned)
    parts = cleaned.split(" ", 1)
    if table in {"li_violations", "li_case_inspections", "li_permits"}:
        if re.match(r"^(?:CF|CA|VI)-\d{4}-\d+$", cleaned, re.I):
            where = f"casenumber ILIKE '%{needle}%'"
        else:
            where = f"address ILIKE '%{needle}%'"
        sql = f'''SELECT * FROM "{table}" AS t WHERE {where} LIMIT {_limit(limit)}'''
        result = await _carto(sql)
        return {"dataset": dataset, "rows": result.get("rows", []), "count": len(result.get("rows", []))}
    if len(parts) == 2 and parts[0].isdigit():
        number, street = _sql_text(parts[0]), _sql_text(parts[1])
        where = f"(to_jsonb(t)::text ILIKE '%{needle}%' OR (to_jsonb(t)::text ILIKE '%{number}%' AND to_jsonb(t)::text ILIKE '%{street}%'))"
    else:
        where = f"to_jsonb(t)::text ILIKE '%{needle}%'"
    sql = f'''SELECT * FROM "{table}" AS t WHERE {where} LIMIT {_limit(limit)}'''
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
