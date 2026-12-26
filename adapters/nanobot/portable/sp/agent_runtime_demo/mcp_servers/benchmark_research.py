from __future__ import annotations

import argparse
import ast
import csv
import datetime as dt
import gzip
import ipaddress
import io
import json
import math
import mimetypes
import operator
import os
import re
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only research and attachment tools for AssistantBench and GAIA"
    )
    parser.add_argument("--workspace", type=Path, required=True)
    return parser


def _json_result(types: Any, payload: dict[str, Any], *, is_error: bool = False):
    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text",
                text=json.dumps(payload, ensure_ascii=False, default=str),
            )
        ],
        structuredContent=payload,
        isError=is_error,
    )


def _resolve_workspace_path(workspace: Path, user_path: str) -> Path:
    root = workspace.resolve()
    candidate = Path(user_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    if candidate != root and root not in candidate.parents:
        raise ValueError("path escapes the configured workspace")
    if not candidate.is_file():
        raise FileNotFoundError(f"file not found: {candidate}")
    return candidate


_BINARY_OPS: dict[type[ast.operator], Callable[[float, float], float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type[ast.unaryop], Callable[[float], float]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_FUNCTIONS: dict[str, Callable[..., float]] = {
    "abs": abs,
    "ceil": math.ceil,
    "floor": math.floor,
    "log": math.log,
    "log10": math.log10,
    "max": max,
    "min": min,
    "round": round,
    "sqrt": math.sqrt,
}
_CONSTANTS = {"e": math.e, "pi": math.pi}


def _safe_calculate(expression: str) -> int | float:
    if len(expression) > 512:
        raise ValueError("expression is too long")
    tree = ast.parse(expression, mode="eval")

    def evaluate(node: ast.AST) -> int | float:
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPS:
            left = evaluate(node.left)
            right = evaluate(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 100:
                raise ValueError("power exponent exceeds the safety limit")
            return _BINARY_OPS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](evaluate(node.operand))
        if isinstance(node, ast.Name) and node.id in _CONSTANTS:
            return _CONSTANTS[node.id]
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _FUNCTIONS
            and not node.keywords
        ):
            return _FUNCTIONS[node.func.id](*(evaluate(arg) for arg in node.args))
        raise ValueError(f"unsupported expression element: {type(node).__name__}")

    value = evaluate(tree)
    if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError("expression did not produce a finite number")
    return value


def _truncate(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


_SEARCH_STOPWORDS = {
    "a", "an", "and", "are", "at", "before", "by", "for", "from", "have",
    "how", "in", "is", "near", "of", "on", "or", "that", "the", "to", "what",
    "which", "with", "years",
}


def _search_terms(text: str) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9]+", text.lower())
        if len(token) >= 3 and token not in _SEARCH_STOPWORDS
    }


def _rank_search_results(query: str, results: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], float]:
    """Attach a transparent lexical relevance score and rank obvious noise last."""
    query_terms = _search_terms(query)
    ranked: list[dict[str, Any]] = []
    for position, item in enumerate(results):
        haystack = " ".join(
            str(item.get(key) or "") for key in ("title", "snippet", "body", "url", "href")
        )
        matched = query_terms & _search_terms(haystack)
        coverage = len(matched) / max(1, len(query_terms))
        row = dict(item)
        row["relevance"] = round(coverage, 4)
        row["matched_query_terms"] = sorted(matched)
        row["original_rank"] = position + 1
        ranked.append(row)
    ranked.sort(key=lambda row: (-float(row["relevance"]), int(row["original_rank"])))
    return ranked, max((float(row["relevance"]) for row in ranked), default=0.0)


def _validate_public_url(url: str) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("url must be public http or https")
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("local URLs are not allowed")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return parsed
    if not address.is_global:
        raise ValueError("private, loopback, and link-local URLs are not allowed")
    return parsed


def _doh_ipv4(host: str) -> list[str]:
    url = "https://dns.google/resolve?" + urllib.parse.urlencode({"name": host, "type": "A"})
    request = urllib.request.Request(url, headers={"User-Agent": "SemServeResearch/0.2"})
    with urllib.request.urlopen(request, timeout=8) as response:
        data = json.load(response)
    addresses: list[str] = []
    for row in data.get("Answer", []):
        if row.get("type") != 1:
            continue
        try:
            address = ipaddress.ip_address(str(row.get("data")))
        except ValueError:
            continue
        if address.version == 4 and address.is_global:
            addresses.append(str(address))
    return list(dict.fromkeys(addresses))


def _curl_public_url(url: str, *, timeout: int = 15, max_bytes: int = 500_000) -> tuple[bytes, int]:
    """Fetch a public URL, preferring DoH-resolved IPv4 on IPv6-broken hosts."""
    parsed = _validate_public_url(url)
    host = str(parsed.hostname)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addresses = _doh_ipv4(host)
    except Exception:
        addresses = []
    preferred = {
        # Fastly anycast address verified reachable from CUHKSZ_2. Other
        # Nominatim addresses are retained as fallbacks because anycast reachability varies.
        "nominatim.openstreetmap.org": ["151.101.65.91"],
    }.get(host, [])
    addresses = list(dict.fromkeys(preferred + addresses))
    attempts: list[str | None] = addresses[:8] + [None]
    errors: list[str] = []
    marker = b"\n__SEMSERVE_HTTP_STATUS__:"
    for address in attempts:
        command = [
            "curl", "--silent", "--show-error", "--location", "--max-redirs", "5",
            "--connect-timeout", "4", "--max-time", str(timeout),
            "--proto", "=http,https", "--proto-redir", "=http,https",
            "--user-agent", "SemServeResearch/0.2 (+read-only benchmark tool)",
            "--header", "Accept-Language: en-US,en;q=0.9",
            "--write-out", "\n__SEMSERVE_HTTP_STATUS__:%{http_code}",
        ]
        if address is not None:
            command.extend(["--resolve", f"{host}:{port}:{address}"])
        command.append(url)
        completed = subprocess.run(command, capture_output=True, timeout=timeout + 5)
        payload = completed.stdout
        if marker not in payload:
            errors.append(completed.stderr.decode("utf-8", errors="replace")[:300])
            continue
        body, raw_status = payload.rsplit(marker, 1)
        try:
            status = int(raw_status.strip().splitlines()[0])
        except (ValueError, IndexError):
            status = 0
        # Some public data servers transmit the full body but fail to close the
        # connection before curl's timeout. A parseable 2xx body is still useful.
        if 200 <= status < 400 and body:
            if len(body) > max_bytes:
                body = body[:max_bytes]
            return body, status
        errors.append(
            f"address={address or 'system'} status={status} "
            + completed.stderr.decode("utf-8", errors="replace")[:300]
        )
    raise RuntimeError("fetch failed: " + " | ".join(errors[-4:]))


def _fetch_text(url: str, max_chars: int) -> dict[str, Any]:
    body, status = _curl_public_url(url, max_bytes=max(max_chars * 4, 100_000))
    decoded = body.decode("utf-8", errors="replace")
    content_type = "text"
    try:
        parsed_json = json.loads(decoded)
    except json.JSONDecodeError:
        parsed_json = None
    if parsed_json is not None:
        text = json.dumps(parsed_json, ensure_ascii=False, indent=2)
        content_type = "json"
    elif "<html" in decoded[:2000].lower() or "<!doctype html" in decoded[:2000].lower():
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(decoded, "lxml")
        for node in soup(["script", "style", "noscript", "svg"]):
            node.decompose()
        text = soup.get_text("\n", strip=True)
        content_type = "html"
    else:
        text = decoded
    text, truncated = _truncate(text, max_chars)
    return {
        "url": url,
        "http_status": status,
        "content_type": content_type,
        "content": text,
        "characters": len(text),
        "truncated": truncated,
    }


def _nominatim_search(params: dict[str, Any]) -> list[dict[str, Any]]:
    query = dict(params)
    query.update({"format": "jsonv2", "addressdetails": 1, "extratags": 1})
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(query)
    body, _ = _curl_public_url(url, timeout=15, max_bytes=1_000_000)
    data = json.loads(body.decode("utf-8", errors="replace"))
    if not isinstance(data, list):
        raise RuntimeError("Nominatim returned an unexpected response")
    return data


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    value = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(value))


def _nearby_places(place_query: str, categories: list[str], radius_m: int, limit: int) -> dict[str, Any]:
    centers = _nominatim_search({"q": place_query, "limit": 1})
    if not centers:
        raise ValueError(f"place could not be geocoded: {place_query}")
    center = centers[0]
    center_lat, center_lon = float(center["lat"]), float(center["lon"])
    bounds = [float(value) for value in center.get("boundingbox", [])]
    if len(bounds) == 4:
        south, north, west, east = bounds
    else:
        delta_lat = radius_m / 111_320.0
        delta_lon = radius_m / max(1.0, 111_320.0 * math.cos(math.radians(center_lat)))
        south, north, west, east = (
            center_lat - delta_lat,
            center_lat + delta_lat,
            center_lon - delta_lon,
            center_lon + delta_lon,
        )
    # Expand the feature boundary by the requested distance. Distances below
    # are computed to the boundary, not only to a park/building centroid.
    pad_lat = radius_m / 111_320.0
    pad_lon = radius_m / max(1.0, 111_320.0 * math.cos(math.radians(center_lat)))
    viewbox = f"{west - pad_lon},{north + pad_lat},{east + pad_lon},{south - pad_lat}"
    # Nominatim's free-text index uses OSM vocabulary.  In particular, a
    # user/model request for "gym" often has no exact match while the same
    # feature is indexed as "fitness" or "crossfit". Expand only well-known
    # semantic aliases, then retain the caller's original categories in the
    # result for auditability.
    category_aliases = {
        "gym": ("gym", "fitness", "crossfit"),
        "gyms": ("gym", "fitness", "crossfit"),
        "fitness center": ("fitness", "gym", "crossfit"),
        "fitness centre": ("fitness", "gym", "crossfit"),
    }
    search_categories: list[str] = []
    for category in categories:
        for query in category_aliases.get(str(category).strip().lower(), (str(category),)):
            if query not in search_categories:
                search_categories.append(query)

    rows: dict[tuple[str, str, str], dict[str, Any]] = {}
    for category in search_categories:
        for item in _nominatim_search(
            {"q": str(category), "viewbox": viewbox, "bounded": 1, "limit": limit}
        ):
            lat, lon = float(item["lat"]), float(item["lon"])
            nearest_lat = min(max(lat, south), north)
            nearest_lon = min(max(lon, west), east)
            boundary_distance = _haversine_m(lat, lon, nearest_lat, nearest_lon)
            if boundary_distance > radius_m:
                continue
            name = str(item.get("name") or item.get("display_name") or "")
            key = (name.lower(), str(item.get("osm_type")), str(item.get("osm_id")))
            rows[key] = {
                "name": name,
                "display_name": item.get("display_name"),
                "category": item.get("category"),
                "type": item.get("type"),
                "latitude": lat,
                "longitude": lon,
                "distance_to_boundary_m": round(boundary_distance, 1),
                "tags": item.get("extratags") or {},
            }
    places = sorted(rows.values(), key=lambda row: float(row["distance_to_boundary_m"]))[:limit]
    return {
        "place": {
            "name": center.get("display_name"),
            "latitude": center_lat,
            "longitude": center_lon,
            "boundingbox": center.get("boundingbox"),
        },
        "radius_m": radius_m,
        "categories": categories,
        "search_categories": search_categories,
        "places": places,
    }


def _historical_weather(
    location: str,
    date_ranges: list[dict[str, str]],
    threshold_mm: float,
) -> dict[str, Any]:
    if not date_ranges or len(date_ranges) > 16:
        raise ValueError("date_ranges must contain 1 to 16 ranges")
    geocoded = _nominatim_search({"q": location, "limit": 1})
    if not geocoded:
        raise ValueError(f"location could not be geocoded: {location}")
    latitude, longitude = float(geocoded[0]["lat"]), float(geocoded[0]["lon"])
    parsed_ranges: list[tuple[dt.date, dt.date]] = []
    total_days = 0
    for raw in date_ranges:
        start = dt.date.fromisoformat(str(raw["start_date"]))
        end = dt.date.fromisoformat(str(raw["end_date"]))
        if end < start:
            raise ValueError("end_date precedes start_date")
        total_days += (end - start).days + 1
        parsed_ranges.append((start, end))
    if total_days > 366:
        raise ValueError("date ranges exceed the 366-day output safety limit")

    # Fetch Meteostat's public bulk files through the same DoH-aware transport
    # as the other research tools.  The meteostat Python package connects to
    # data.meteostat.net directly, which is unreliable on IPv6-broken research
    # containers and can spend minutes retrying a single request.
    station_body, _ = _curl_public_url(
        "https://bulk.meteostat.net/v2/stations/lite.json.gz",
        timeout=30,
        max_bytes=2_000_000,
    )
    stations = json.loads(gzip.decompress(station_body).decode("utf-8"))
    nearby: list[tuple[float, dict[str, Any]]] = []
    earliest = min(start for start, _ in parsed_ranges)
    latest = max(end for _, end in parsed_ranges)
    for station in stations:
        location_data = station.get("location") or {}
        try:
            station_lat = float(location_data["latitude"])
            station_lon = float(location_data["longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        inventory = (station.get("inventory") or {}).get("daily") or {}
        try:
            inventory_start = dt.date.fromisoformat(str(inventory["start"]))
            inventory_end = dt.date.fromisoformat(str(inventory["end"]))
        except (KeyError, TypeError, ValueError):
            continue
        if inventory_start > latest or inventory_end < earliest:
            continue
        distance = _haversine_m(latitude, longitude, station_lat, station_lon)
        if distance <= 100_000:
            nearby.append((distance, station))
    nearby.sort(key=lambda item: item[0])
    if not nearby:
        raise RuntimeError("no nearby Meteostat stations were found")

    candidates: list[tuple[int, float, str, str, list[dict[str, Any]]]] = []
    for distance, station in nearby[:8]:
        station_id = str(station["id"])
        try:
            daily_body, _ = _curl_public_url(
                f"https://bulk.meteostat.net/v2/daily/{urllib.parse.quote(station_id)}.csv.gz",
                timeout=30,
                max_bytes=2_000_000,
            )
            decoded = gzip.decompress(daily_body).decode("utf-8", errors="replace")
        except Exception:
            continue
        records: dict[str, float] = {}
        # Meteostat daily bulk files intentionally omit a header row.
        columns = [
            "date", "tavg", "tmin", "tmax", "prcp", "snow",
            "wdir", "wspd", "wpgt", "pres", "tsun",
        ]
        for row in csv.DictReader(io.StringIO(decoded), fieldnames=columns):
            try:
                day = dt.date.fromisoformat(str(row.get("date")))
            except ValueError:
                continue
            if not any(start <= day <= end for start, end in parsed_ranges):
                continue
            value = row.get("prcp")
            if value in {None, ""}:
                continue
            try:
                records.setdefault(str(day), float(value))
            except ValueError:
                continue
        if records:
            daily = [{"date": day, "precipitation_mm": value} for day, value in sorted(records.items())]
            raw_name = station.get("name") or {}
            station_name = (
                raw_name.get("en") or next(iter(raw_name.values()), station_id)
                if isinstance(raw_name, dict)
                else str(raw_name or station_id)
            )
            candidates.append(
                (
                    len(daily),
                    -distance,
                    station_id,
                    str(station_name),
                    daily,
                )
            )
    if not candidates:
        raise RuntimeError("nearby Meteostat stations had no precipitation observations")
    _, negative_distance, station_id, station_name, daily = max(candidates)
    wet_days = sum(float(row["precipitation_mm"]) >= threshold_mm for row in daily)
    return {
        "location": geocoded[0].get("display_name"),
        "latitude": latitude,
        "longitude": longitude,
        "station": {
            "id": station_id,
            "name": station_name,
            "distance_m": round(-negative_distance, 1),
        },
        "threshold_mm": threshold_mm,
        "observed_days": len(daily),
        "wet_days": wet_days,
        "wet_day_percentage": round(100.0 * wet_days / len(daily), 3),
        "daily": daily,
        "source": "Meteostat public bulk observations",
    }


def _google_html_search(query: str, limit: int) -> list[dict[str, Any]]:
    from bs4 import BeautifulSoup

    url = "https://www.google.com/search?" + urllib.parse.urlencode(
        {"q": query, "num": limit, "hl": "en"}
    )
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            )
        },
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        html = response.read().decode(response.headers.get_content_charset() or "utf-8", errors="replace")
    soup = BeautifulSoup(html, "lxml")
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for anchor in soup.select("a"):
        heading = anchor.find("h3")
        if heading is None:
            continue
        href = str(anchor.get("href") or "")
        if href.startswith("/url?"):
            href = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("q", [""])[0]
        if not href.startswith(("http://", "https://")) or href in seen:
            continue
        seen.add(href)
        container = anchor.parent.parent if anchor.parent is not None else anchor
        snippet = container.get_text(" ", strip=True)[:1000]
        results.append({"title": heading.get_text(" ", strip=True), "url": href, "snippet": snippet})
        if len(results) >= limit:
            break
    return results


def _duckduckgo_html_search(query: str, limit: int) -> list[dict[str, Any]]:
    """Search DuckDuckGo's static HTML endpoint through the IPv4/DoH fetch path."""
    from bs4 import BeautifulSoup

    url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query})
    body, _ = _curl_public_url(url, timeout=15, max_bytes=1_000_000)
    soup = BeautifulSoup(body, "lxml")
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in soup.select(".result"):
        anchor = item.select_one(".result__a")
        if anchor is None:
            continue
        href = str(anchor.get("href") or "")
        if href.startswith("//"):
            href = "https:" + href
        parsed = urllib.parse.urlparse(href)
        if parsed.netloc.endswith("duckduckgo.com") and parsed.path == "/l/":
            href = urllib.parse.parse_qs(parsed.query).get("uddg", [""])[0]
        if not href.startswith(("http://", "https://")) or href in seen:
            continue
        seen.add(href)
        snippet_node = item.select_one(".result__snippet")
        snippet = snippet_node.get_text(" ", strip=True) if snippet_node is not None else ""
        results.append(
            {
                "title": anchor.get_text(" ", strip=True),
                "url": href,
                "snippet": snippet[:1000],
            }
        )
        if len(results) >= limit:
            break
    return results


def _bing_html_search(query: str, limit: int) -> list[dict[str, Any]]:
    """Search Bing's HTML result page without relying on DDGS backends.

    Some benchmark hosts can reach Bing but not the Startpage endpoint used by
    recent DDGS releases for the nominal ``bing`` backend.  Keeping this small
    parser local avoids turning a reachable search engine into a tool failure.
    """
    from bs4 import BeautifulSoup

    url = "https://www.bing.com/search?" + urllib.parse.urlencode(
        {"q": query, "count": limit, "setlang": "en-US"}
    )
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            )
        },
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        html = response.read().decode(
            response.headers.get_content_charset() or "utf-8",
            errors="replace",
        )
    soup = BeautifulSoup(html, "lxml")
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in soup.select("li.b_algo"):
        anchor = item.select_one("h2 a")
        if anchor is None:
            continue
        href = str(anchor.get("href") or "")
        if not href.startswith(("http://", "https://")) or href in seen:
            continue
        seen.add(href)
        snippet_node = item.select_one("p")
        snippet = (
            snippet_node.get_text(" ", strip=True)
            if snippet_node is not None
            else item.get_text(" ", strip=True)
        )
        results.append(
            {
                "title": anchor.get_text(" ", strip=True),
                "url": href,
                "snippet": snippet[:1000],
            }
        )
        if len(results) >= limit:
            break
    return results


def _extract_document(path: Path, sheet_name: str | None) -> tuple[str, dict[str, Any]]:
    suffix = path.suffix.lower()
    metadata: dict[str, Any] = {
        "mime_type": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
        "size_bytes": path.stat().st_size,
    }

    if suffix in {".txt", ".md", ".json", ".jsonl", ".xml"}:
        return path.read_text(encoding="utf-8", errors="replace"), metadata
    if suffix in {".html", ".htm"}:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="replace"), "lxml")
        return soup.get_text("\n", strip=True), metadata
    if suffix in {".csv", ".tsv"}:
        import pandas as pd

        frame = pd.read_csv(path, sep="\t" if suffix == ".tsv" else ",")
        metadata.update({"rows": len(frame), "columns": list(map(str, frame.columns))})
        return frame.to_csv(index=False), metadata
    if suffix in {".xlsx", ".xlsm"}:
        import pandas as pd

        workbook = pd.ExcelFile(path)
        selected = sheet_name or workbook.sheet_names[0]
        if selected not in workbook.sheet_names:
            raise ValueError(f"unknown sheet {selected!r}; available: {workbook.sheet_names}")
        frame = pd.read_excel(path, sheet_name=selected)
        metadata.update(
            {
                "sheet": selected,
                "sheets": workbook.sheet_names,
                "rows": len(frame),
                "columns": list(map(str, frame.columns)),
            }
        )
        return frame.to_csv(index=False), metadata
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(path)
        metadata["pages"] = len(reader.pages)
        pages = [f"[Page {index}]\n{page.extract_text() or ''}" for index, page in enumerate(reader.pages, 1)]
        return "\n\n".join(pages), metadata
    if suffix == ".docx":
        from docx import Document

        document = Document(path)
        paragraphs = [paragraph.text for paragraph in document.paragraphs if paragraph.text]
        for table_index, table in enumerate(document.tables, 1):
            paragraphs.append(f"[Table {table_index}]")
            paragraphs.extend("\t".join(cell.text for cell in row.cells) for row in table.rows)
        metadata.update({"paragraphs": len(document.paragraphs), "tables": len(document.tables)})
        return "\n".join(paragraphs), metadata
    if suffix == ".pptx":
        from pptx import Presentation

        presentation = Presentation(path)
        slides: list[str] = []
        for index, slide in enumerate(presentation.slides, 1):
            texts = [shape.text for shape in slide.shapes if hasattr(shape, "text") and shape.text]
            slides.append(f"[Slide {index}]\n" + "\n".join(texts))
        metadata["slides"] = len(presentation.slides)
        return "\n\n".join(slides), metadata
    if suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}:
        from PIL import Image
        import pytesseract

        with Image.open(path) as image:
            metadata.update({"width": image.width, "height": image.height, "mode": image.mode})
            text = pytesseract.image_to_string(image)
        metadata["ocr_engine"] = "tesseract"
        return text, metadata
    raise ValueError(
        "unsupported file type; supported: txt, md, json/jsonl, html, csv/tsv, "
        "xlsx/xlsm, pdf, docx, pptx, and common image metadata"
    )


def create_server(workspace: Path):
    from mcp import types
    from mcp.server import Server

    workspace = workspace.resolve()
    lane = os.environ.get("SEMSERVE_TOOL_LANE", "default")
    server = Server(f"semserve-benchmark-research-{lane}", version="0.1.0")

    annotations = types.ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )

    @server.list_tools()
    async def list_tools():
        return [
            types.Tool(
                name="web_search",
                description=(
                    "Search the public web and return ranked titles, URLs, and snippets. "
                    "Use independent tool lanes for parallel benchmark branches. Inspect "
                    "low_relevance before trusting results; use nearby_places, "
                    "historical_weather, or fetch_url when a structured tool applies."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "minLength": 2},
                        "max_results": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                annotations=annotations,
            ),
            types.Tool(
                name="fetch_url",
                description=(
                    "Fetch and extract a static public HTTP(S) page or JSON endpoint. This "
                    "tool uses an IPv4/DoH fallback and is preferred over browser_navigate "
                    "for read-only pages, APIs, and sites which time out in Chromium."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "minLength": 8},
                        "max_chars": {
                            "type": "integer",
                            "minimum": 1000,
                            "maximum": 50000,
                            "default": 12000,
                        },
                    },
                    "required": ["url"],
                    "additionalProperties": False,
                },
                annotations=annotations,
            ),
            types.Tool(
                name="nearby_places",
                description=(
                    "Geocode a named place and find OpenStreetMap places within a distance "
                    "of its boundary. Useful for gyms, stores, restaurants, parks, and other "
                    "location-constrained questions; returns opening-hours and website tags "
                    "when available."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "place_query": {"type": "string", "minLength": 3},
                        "categories": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 2},
                            "minItems": 1,
                            "maxItems": 8,
                        },
                        "radius_m": {
                            "type": "integer",
                            "minimum": 25,
                            "maximum": 5000,
                            "default": 500,
                        },
                        "max_results": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 30,
                            "default": 15,
                        },
                    },
                    "required": ["place_query", "categories"],
                    "additionalProperties": False,
                },
                annotations=annotations,
            ),
            types.Tool(
                name="historical_weather",
                description=(
                    "Retrieve observed daily precipitation from nearby Meteostat stations "
                    "for explicit date ranges and calculate the percentage of days meeting "
                    "a precipitation threshold. Use multiple short ranges to compare the "
                    "same week across several years."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "location": {"type": "string", "minLength": 2},
                        "date_ranges": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "start_date": {"type": "string", "format": "date"},
                                    "end_date": {"type": "string", "format": "date"},
                                },
                                "required": ["start_date", "end_date"],
                                "additionalProperties": False,
                            },
                            "minItems": 1,
                            "maxItems": 16,
                        },
                        "precipitation_threshold_mm": {
                            "type": "number",
                            "minimum": 0,
                            "maximum": 1000,
                            "default": 0.5,
                        },
                    },
                    "required": ["location", "date_ranges"],
                    "additionalProperties": False,
                },
                annotations=annotations,
            ),
            types.Tool(
                name="extract_document",
                description=(
                    "Extract text and structure from a workspace-confined PDF, spreadsheet, "
                    "DOCX, PPTX, HTML, CSV, JSON, or text file; common images are OCRed."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "sheet_name": {"type": "string"},
                        "max_chars": {"type": "integer", "minimum": 1000, "maximum": 500000, "default": 100000},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                annotations=annotations,
            ),
            types.Tool(
                name="calculate",
                description=(
                    "Evaluate a bounded numeric expression with arithmetic, pi/e, and safe "
                    "functions such as sqrt, log, min, max, round, floor, and ceil."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {"expression": {"type": "string", "minLength": 1, "maxLength": 512}},
                    "required": ["expression"],
                    "additionalProperties": False,
                },
                annotations=annotations,
            ),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any] | None):
        arguments = arguments or {}
        try:
            if name == "web_search":
                from ddgs import DDGS

                query = str(arguments["query"])
                limit = int(arguments.get("max_results", 5))
                raw_results: list[dict[str, Any]] = []
                backend_errors: dict[str, str] = {}
                selected_backend = ""
                try:
                    raw_results = _duckduckgo_html_search(query, limit)
                    if raw_results:
                        selected_backend = "duckduckgo-html"
                except Exception as exc:
                    backend_errors["duckduckgo-html"] = str(exc)
                if not raw_results:
                    try:
                        raw_results = _bing_html_search(query, limit)
                        if raw_results:
                            selected_backend = "bing-html"
                    except Exception as exc:
                        backend_errors["bing-html"] = str(exc)
                if not raw_results:
                    try:
                        raw_results = _google_html_search(query, limit)
                        if raw_results:
                            selected_backend = "google-html"
                    except Exception as exc:
                        backend_errors["google-html"] = str(exc)
                for backend in (() if raw_results else ("bing", "brave", "google", "duckduckgo", "wikipedia")):
                    try:
                        raw_results = DDGS(timeout=8).text(
                            query,
                            max_results=limit,
                            backend=backend,
                        )
                    except Exception as exc:
                        backend_errors[backend] = str(exc)
                        continue
                    if raw_results:
                        selected_backend = backend
                        break
                if not raw_results:
                    raise RuntimeError(f"all search backends failed: {backend_errors}")
                results = []
                for item in raw_results:
                    results.append(
                        {
                            "title": item.get("title"),
                            "url": item.get("href") or item.get("url"),
                            "snippet": item.get("body") or item.get("snippet"),
                        }
                    )
                results, best_relevance = _rank_search_results(query, results)
                return _json_result(
                    types,
                    {
                        "ok": True,
                        "lane": lane,
                        "query": query,
                        "backend": selected_backend,
                        "backend_class": (
                            "html_scrape"
                            if selected_backend.endswith("-html")
                            else "third_party_search_aggregator"
                        ),
                        "stability": "unstable_external",
                        "latency_source": "measured_real_call",
                        "results": results,
                        "best_relevance": round(best_relevance, 4),
                        "low_relevance": best_relevance < 0.34,
                        "quality_warning": (
                            "Search results have weak lexical overlap with the query. Do not "
                            "treat them as negative evidence; use a structured tool or revise "
                            "the query."
                            if best_relevance < 0.34
                            else ""
                        ),
                    },
                )
            if name == "fetch_url":
                payload = _fetch_text(
                    str(arguments["url"]),
                    int(arguments.get("max_chars", 12000)),
                )
                payload.update({"ok": True, "lane": lane})
                return _json_result(types, payload)
            if name == "nearby_places":
                payload = _nearby_places(
                    str(arguments["place_query"]),
                    [str(item) for item in arguments["categories"]],
                    int(arguments.get("radius_m", 500)),
                    int(arguments.get("max_results", 15)),
                )
                payload.update({"ok": True, "lane": lane})
                return _json_result(types, payload)
            if name == "historical_weather":
                payload = _historical_weather(
                    str(arguments["location"]),
                    list(arguments["date_ranges"]),
                    float(arguments.get("precipitation_threshold_mm", 0.5)),
                )
                payload.update({"ok": True, "lane": lane})
                return _json_result(types, payload)
            if name == "extract_document":
                path = _resolve_workspace_path(workspace, str(arguments["path"]))
                content, metadata = _extract_document(path, arguments.get("sheet_name"))
                content, truncated = _truncate(content, int(arguments.get("max_chars", 100000)))
                return _json_result(
                    types,
                    {
                        "ok": True,
                        "lane": lane,
                        "path": str(path.relative_to(workspace)),
                        "content": content,
                        "characters": len(content),
                        "truncated": truncated,
                        "metadata": metadata,
                    },
                )
            if name == "calculate":
                expression = str(arguments["expression"])
                return _json_result(
                    types,
                    {
                        "ok": True,
                        "lane": lane,
                        "expression": expression,
                        "result": _safe_calculate(expression),
                    },
                )
            return _json_result(types, {"ok": False, "error": f"unknown tool: {name}"}, is_error=True)
        except Exception as exc:
            return _json_result(
                types,
                {"ok": False, "lane": lane, "tool": name, "error": str(exc)},
                is_error=True,
            )

    return server


async def run_server(workspace: Path) -> None:
    from mcp.server.stdio import stdio_server

    server = create_server(workspace)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    import asyncio

    args = build_parser().parse_args()
    asyncio.run(run_server(args.workspace))


if __name__ == "__main__":
    main()
