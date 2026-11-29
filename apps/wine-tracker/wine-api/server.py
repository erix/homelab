#!/usr/bin/env python3
"""Wine Tracker API sidecar. Python stdlib only.

Read endpoints open the app SQLite database in mode=ro. Write endpoints
log in to the Wine Tracker app on localhost and reuse its /add, /edit,
/api/vivino-search, /api/vivino-image, and /api/analyze-wine flows so
the app owns the database, image storage, and timeline.

Authenticate with Authorization: Bearer <WINE_API_TOKEN>. GET /health
is unauthenticated for in-cluster probes and is not served via Ingress.
There is no delete endpoint.
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import logging
import os
import re
import socket
import sqlite3
import threading
import uuid
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlparse
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    Request,
    build_opener,
)

DB_PATH = os.environ.get("DB_PATH", "/data/wine-tracker/wine.db")
BIND = os.environ.get("BIND", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))
TOKEN = os.environ.get("WINE_API_TOKEN", "")
APP_BASE = os.environ.get("APP_BASE_URL", "http://127.0.0.1:5050").rstrip("/")
APP_USER = os.environ.get("SOMMELIER_USERNAME", "sommelier")
APP_PASSWORD = os.environ.get("SOMMELIER_PASSWORD", "")

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
DEFAULT_TIMELINE_LIMIT = 50
MAX_TIMELINE_LIMIT = 500
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_BODY_BYTES = 14 * 1024 * 1024
IMAGE_FETCH_TIMEOUT = 20
APP_TIMEOUT = 30
ANALYZE_TIMEOUT = 90

ALLOWED_IMAGE_TYPES = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
}
ALLOWED_IMAGE_EXT = {"jpg", "jpeg", "png", "webp", "gif"}
VIVINO_IMAGE_HOSTS = {"images.vivino.com", "pictures.vivino.com"}

WINE_TYPES = (
    "Rotwein",
    "Weisswein",
    "Rosé",
    "Schaumwein",
    "Dessertwein",
    "Likörwein",
    "Anderes",
)
TYPE_ALIASES = {
    "red": "Rotwein",
    "red wine": "Rotwein",
    "rot": "Rotwein",
    "rotwein": "Rotwein",
    "white": "Weisswein",
    "white wine": "Weisswein",
    "weiss": "Weisswein",
    "weiß": "Weisswein",
    "weisswein": "Weisswein",
    "weißwein": "Weisswein",
    "rose": "Rosé",
    "rosé": "Rosé",
    "rosé wine": "Rosé",
    "sparkling": "Schaumwein",
    "sparkling wine": "Schaumwein",
    "champagne": "Schaumwein",
    "sekt": "Schaumwein",
    "schaumwein": "Schaumwein",
    "dessert": "Dessertwein",
    "dessert wine": "Dessertwein",
    "dessertwein": "Dessertwein",
    "fortified": "Likörwein",
    "fortified wine": "Likörwein",
    "port": "Likörwein",
    "sherry": "Likörwein",
    "likörwein": "Likörwein",
    "other": "Anderes",
    "anderes": "Anderes",
}

WINE_FIELDS = (
    "id",
    "name",
    "year",
    "type",
    "region",
    "quantity",
    "rating",
    "notes",
    "image",
    "added",
    "purchased_at",
    "price",
    "drink_from",
    "drink_until",
    "location",
    "grape",
    "vivino_id",
    "bottle_format",
    "maturity_data",
    "taste_profile",
    "food_pairings",
)
JSON_OBJECT_FIELDS = ("maturity_data", "taste_profile", "food_pairings")
FORM_FIELDS = (
    "name",
    "year",
    "type",
    "region",
    "quantity",
    "rating",
    "notes",
    "purchased_at",
    "price",
    "drink_from",
    "drink_until",
    "location",
    "grape",
    "vivino_id",
    "bottle_format",
    "maturity_data",
    "taste_profile",
    "food_pairings",
    "ai_image",
)

LOG = logging.getLogger("wine-api")
_app_lock = threading.Lock()
_app_jar = CookieJar()


class LoginRequired(Exception):
    pass


class AppError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.message = message
        self.status = status


class HTTPNoLoginRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        path = urlparse(newurl).path.rstrip("/") or "/"
        if path == "/login":
            raise LoginRequired()
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class SafeImageRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_image_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def connect() -> sqlite3.Connection:
    if not os.path.isfile(DB_PATH):
        raise FileNotFoundError(DB_PATH)
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def wine_row(row: sqlite3.Row) -> dict[str, Any]:
    out: dict[str, Any] = {}
    keys = row.keys()
    for key in WINE_FIELDS:
        if key not in keys:
            continue
        value = row[key]
        if key in JSON_OBJECT_FIELDS and isinstance(value, str) and value:
            try:
                value = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                pass
        out[key] = value
    return out


def parse_bool(raw: Any) -> bool | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return raw
    v = str(raw).strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    return None


def parse_int(raw: str | None, default: int, lo: int, hi: int) -> int:
    if raw is None or raw == "":
        return default
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def token_ok(header: str) -> bool:
    if not TOKEN:
        return False
    expected = f"Bearer {TOKEN}".encode()
    provided = header.encode()
    if len(provided) != len(expected):
        return False
    return hmac.compare_digest(provided, expected)


def normalize_wine_type(value: Any) -> str | None:
    if value is None or value == "":
        return None
    raw = str(value).strip()
    if raw in WINE_TYPES:
        return raw
    return TYPE_ALIASES.get(raw.lower(), raw)


def _is_public_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_image_url(url: str) -> str:
    raw = (url or "").strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise AppError("image_url must be http or https", 400)
    host = parsed.hostname
    if not host:
        raise AppError("image_url host is missing", 400)
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise AppError("image_url host could not be resolved", 400) from exc
    for info in infos:
        ip = info[4][0]
        if not _is_public_ip(ip):
            raise AppError("image_url host is not allowed", 400)
    return raw


def sniff_image_ext(content_type: str, content: bytes, filename: str = "") -> str | None:
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype in ALLOWED_IMAGE_TYPES:
        return ALLOWED_IMAGE_TYPES[ctype]
    if filename and "." in filename:
        ext = filename.rsplit(".", 1)[1].lower()
        if ext in ALLOWED_IMAGE_EXT:
            return "jpg" if ext == "jpeg" else ext
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if content.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if content.startswith(b"RIFF") and b"WEBP" in content[:16]:
        return "webp"
    if content.startswith(b"GIF87a") or content.startswith(b"GIF89a"):
        return "gif"
    return None


def decode_data_uri(raw: str) -> tuple[bytes, str, str]:
    text = (raw or "").strip()
    match = re.fullmatch(r"data:(image/[a-zA-Z0-9.+-]+);base64,(.+)", text, re.DOTALL)
    if not match:
        # Allow a bare base64 blob if it decodes to a known image type.
        try:
            blob = base64.b64decode(text, validate=True)
        except Exception as exc:
            raise AppError("image must be a data URI or base64 image", 400) from exc
        ext = sniff_image_ext("", blob)
        if not ext:
            raise AppError("image must be a jpeg, png, webp, or gif", 400)
        if len(blob) > MAX_IMAGE_BYTES:
            raise AppError("image exceeds 10MB limit", 400)
        ctype = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}[ext]
        return blob, ctype, f"upload.{ext}"
    ctype = match.group(1).lower()
    if ctype not in ALLOWED_IMAGE_TYPES:
        raise AppError("image must be a jpeg, png, webp, or gif", 400)
    try:
        blob = base64.b64decode(match.group(2), validate=False)
    except Exception as exc:
        raise AppError("image data URI is not valid base64", 400) from exc
    if len(blob) > MAX_IMAGE_BYTES:
        raise AppError("image exceeds 10MB limit", 400)
    if not sniff_image_ext(ctype, blob):
        raise AppError("image payload is not a valid image", 400)
    ext = ALLOWED_IMAGE_TYPES[ctype]
    return blob, ctype, f"upload.{ext}"


def fetch_image_url(url: str) -> tuple[bytes, str, str]:
    safe = validate_image_url(url)
    req = Request(safe, method="GET")
    req.add_header(
        "User-Agent",
        "Mozilla/5.0 (compatible; SommelierBot/1.0; +https://erix-homelab.site)",
    )
    req.add_header("Accept", "image/jpeg,image/png,image/webp,image/gif,image/*;q=0.8")
    try:
        with build_opener(SafeImageRedirect()).open(req, timeout=IMAGE_FETCH_TIMEOUT) as resp:
            validate_image_url(resp.geturl())
            ctype = resp.headers.get("Content-Type", "")
            clen = resp.headers.get("Content-Length")
            if clen and clen.isdigit() and int(clen) > MAX_IMAGE_BYTES:
                raise AppError("image exceeds 10MB limit", 400)
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise AppError("image exceeds 10MB limit", 400)
                chunks.append(chunk)
            blob = b"".join(chunks)
    except AppError:
        raise
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise AppError("failed to fetch image_url", 400) from exc
    ext = sniff_image_ext(ctype, blob, urlparse(safe).path)
    if not ext:
        raise AppError("image_url did not return a jpeg, png, webp, or gif", 400)
    ctype_out = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}[ext]
    return blob, ctype_out, f"download.{ext}"


def encode_multipart(fields: dict[str, str], files: list[tuple[str, str, str, bytes]]) -> tuple[bytes, str]:
    boundary = f"----WineApi{uuid.uuid4().hex}"
    lines: list[bytes] = []
    for name, value in fields.items():
        lines.append(f"--{boundary}".encode())
        lines.append(f'Content-Disposition: form-data; name="{name}"'.encode())
        lines.append(b"")
        lines.append(str(value).encode("utf-8"))
    for field, filename, ctype, content in files:
        lines.append(f"--{boundary}".encode())
        lines.append(
            f'Content-Disposition: form-data; name="{field}"; filename="{filename}"'.encode()
        )
        lines.append(f"Content-Type: {ctype}".encode())
        lines.append(b"")
        lines.append(content)
    lines.append(f"--{boundary}--".encode())
    lines.append(b"")
    body = b"\r\n".join(lines)
    return body, f"multipart/form-data; boundary={boundary}"


def _app_opener():
    return build_opener(HTTPCookieProcessor(_app_jar), HTTPNoLoginRedirect())


def _is_login_response(status: int, url: str, content_type: str) -> bool:
    path = urlparse(url).path.rstrip("/") or "/"
    if path == "/login":
        return True
    if status in (401, 403) and "html" in (content_type or "").lower():
        return True
    return False


def app_login() -> None:
    if not APP_PASSWORD:
        raise AppError("write user is not configured", 503)
    # Drop previous cookies so a stale session cannot mask a failed login.
    _app_jar.clear()
    body = urlencode({"username": APP_USER, "password": APP_PASSWORD}).encode()
    req = Request(
        f"{APP_BASE}/login",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "text/html,application/json",
        },
    )
    try:
        with _app_opener().open(req, timeout=APP_TIMEOUT) as resp:
            final = resp.geturl()
            status = getattr(resp, "status", 200)
            if _is_login_response(status, final, resp.headers.get("Content-Type", "")):
                raise AppError("app login failed", 502)
    except LoginRequired as exc:
        raise AppError("app login failed", 502) from exc
    except HTTPError as exc:
        if exc.code in (401, 403) or urlparse(exc.geturl()).path.rstrip("/") == "/login":
            raise AppError("app login failed", 502) from exc
        raise AppError("app login failed", 502) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise AppError("wine tracker app is unreachable", 502) from exc


def app_request(
    method: str,
    path: str,
    *,
    form: dict[str, str] | None = None,
    json_body: Any = None,
    files: list[tuple[str, str, str, bytes]] | None = None,
    timeout: int = APP_TIMEOUT,
    retry: bool = True,
) -> tuple[int, Any, str]:
    with _app_lock:
        return _app_request_locked(
            method,
            path,
            form=form,
            json_body=json_body,
            files=files,
            timeout=timeout,
            retry=retry,
        )


def _app_request_locked(
    method: str,
    path: str,
    *,
    form: dict[str, str] | None,
    json_body: Any,
    files: list[tuple[str, str, str, bytes]] | None,
    timeout: int,
    retry: bool,
) -> tuple[int, Any, str]:
    if not any(cookie.name == "session" for cookie in _app_jar):
        app_login()

    url = urljoin(APP_BASE + "/", path.lstrip("/"))
    headers = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}
    data = None
    if files is not None or (form is not None and method != "GET"):
        data, ctype = encode_multipart(form or {}, files or [])
        headers["Content-Type"] = ctype
    elif json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif form is not None and method == "GET":
        url += ("&" if "?" in url else "?") + urlencode(form)
    req = Request(url, data=data, method=method, headers=headers)
    try:
        with _app_opener().open(req, timeout=timeout) as resp:
            raw = resp.read()
            status = getattr(resp, "status", 200)
            ctype = resp.headers.get("Content-Type", "")
            final = resp.geturl()
    except LoginRequired:
        if retry:
            app_login()
            return _app_request_locked(
                method, path, form=form, json_body=json_body, files=files, timeout=timeout, retry=False
            )
        raise AppError("app session expired", 502)
    except HTTPError as exc:
        raw = exc.read()
        status = exc.code
        ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
        final = exc.geturl() if hasattr(exc, "geturl") else url
        if _is_login_response(status, final, ctype) or status == 401:
            # 401 from /api/* is the app's unauthenticated JSON; retry login once.
            if retry:
                app_login()
                return _app_request_locked(
                    method, path, form=form, json_body=json_body, files=files, timeout=timeout, retry=False
                )
    except (URLError, TimeoutError, OSError) as exc:
        raise AppError("wine tracker app is unreachable", 502) from exc

    text = raw.decode("utf-8", "replace")
    if _is_login_response(status, final, ctype) and "json" not in ctype:
        if retry:
            app_login()
            return _app_request_locked(
                method, path, form=form, json_body=json_body, files=files, timeout=timeout, retry=False
            )
        raise AppError("app session expired", 502)
    payload: Any
    try:
        payload = json.loads(text) if text else {}
    except json.JSONDecodeError:
        payload = {"ok": False, "error": "app_non_json", "status": status}
    return status, payload, ctype


def form_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    text = str(value).strip()
    return text


def wine_form_from_payload(payload: dict[str, Any], *, defaults: dict[str, Any] | None = None) -> dict[str, str]:
    src = dict(defaults or {})
    # Accept analyze/vivino aliases without overwriting explicit fields.
    if "type" not in payload and payload.get("wine_type") is not None:
        payload = {**payload, "type": payload.get("wine_type")}
    if "year" not in payload and payload.get("vintage") is not None:
        payload = {**payload, "year": payload.get("vintage")}
    src.update({k: v for k, v in payload.items() if k in FORM_FIELDS or k in ("wine_type", "vintage")})
    if "type" in src or "wine_type" in payload:
        typ = normalize_wine_type(src.get("type") or payload.get("wine_type"))
        if typ is not None:
            src["type"] = typ
    out: dict[str, str] = {}
    for key in FORM_FIELDS:
        if key not in src and key not in payload:
            continue
        value = form_value(src.get(key, payload.get(key)))
        if value is None:
            continue
        out[key] = value
    return out


def edit_form_from_wine(wine: dict[str, Any], updates: dict[str, str] | None = None) -> dict[str, str]:
    form: dict[str, str] = {}
    for key in FORM_FIELDS:
        if key == "ai_image":
            continue
        value = wine.get(key)
        text = form_value(value)
        if text is None:
            continue
        form[key] = text
    if updates:
        form.update(updates)
    if "name" not in form or not form["name"].strip():
        raise AppError("wine is missing a name", 500)
    return form


def is_vivino_image_url(url: str) -> bool:
    raw = url.strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    host = (urlparse(raw).hostname or "").lower()
    return host in VIVINO_IMAGE_HOSTS


def vivino_search(query: str) -> list[dict[str, Any]]:
    query = (query or "").strip()
    if len(query) < 2:
        raise AppError("vivino query must be at least 2 characters", 400)
    status, payload, _ = app_request("GET", "/api/vivino-search?" + urlencode({"q": query}))
    if status != 200 or not (payload or {}).get("ok"):
        err = (payload or {}).get("error") or "vivino_search_failed"
        raise AppError(str(err), 502 if status >= 500 else status)
    results = payload.get("results") or []
    if not isinstance(results, list):
        raise AppError("vivino_search_failed", 502)
    return results


def pick_vivino_result(results: list[dict[str, Any]], *, vivino_id: Any = None, name: str = "") -> dict[str, Any] | None:
    if not results:
        return None
    if vivino_id not in (None, ""):
        try:
            want = int(vivino_id)
        except (TypeError, ValueError):
            want = None
        if want is not None:
            for item in results:
                try:
                    if int(item.get("vivino_id")) == want:
                        return item
                except (TypeError, ValueError):
                    continue
    if name:
        needle = name.strip().lower()
        for item in results:
            candidate = str(item.get("name") or "").strip().lower()
            if candidate == needle or needle in candidate or candidate in needle:
                return item
    return results[0]


def attach_vivino_image(image_url: str) -> str:
    status, payload, _ = app_request("POST", "/api/vivino-image", json_body={"url": image_url})
    if status != 200 or not (payload or {}).get("ok") or not payload.get("filename"):
        err = (payload or {}).get("error") or "vivino_image_failed"
        raise AppError(str(err), 502 if status >= 500 else status)
    return str(payload["filename"])


def collect_image(payload: dict[str, Any]) -> tuple[list[tuple[str, str, str, bytes]], str | None, list[str]]:
    """Return (files for /add, ai_image filename, notes)."""
    notes: list[str] = []
    files: list[tuple[str, str, str, bytes]] = []
    raw_image = payload.get("image")
    image_url = (payload.get("image_url") or "").strip() or None

    if isinstance(raw_image, str) and raw_image.strip():
        blob, ctype, filename = decode_data_uri(raw_image)
        files.append(("image", filename, ctype, blob))
        return files, None, notes

    if image_url:
        if is_vivino_image_url(image_url):
            try:
                filename = attach_vivino_image(image_url)
                return files, filename, notes
            except AppError as exc:
                notes.append(f"vivino image skipped: {exc.message}")
                return files, None, notes
        blob, ctype, filename = fetch_image_url(image_url)
        files.append(("image", filename, ctype, blob))
        return files, None, notes
    return files, None, notes


def add_wine(payload: dict[str, Any]) -> dict[str, Any]:
    notes: list[str] = []
    extras: dict[str, Any] = {}
    lookup = parse_bool(payload.get("vivino_lookup")) is True
    vivino_id = payload.get("vivino_id")
    query = (payload.get("vivino_query") or payload.get("name") or "").strip()
    if vivino_id not in (None, "") and not lookup:
        # A vivino_id alone is stored on the wine; lookup is opt-in for metadata/image.
        pass
    if lookup:
        if len(query) < 2:
            raise AppError("vivino_lookup requires name or vivino_query", 400)
        try:
            results = vivino_search(query)
        except AppError as exc:
            if payload.get("name"):
                notes.append(f"vivino lookup failed: {exc.message}")
                results = []
            else:
                raise
        match = pick_vivino_result(results, vivino_id=vivino_id, name=payload.get("name") or "")
        extras["vivino_results"] = [
            {
                "vivino_id": r.get("vivino_id"),
                "name": r.get("name"),
                "year": r.get("year"),
                "wine_type": r.get("wine_type"),
            }
            for r in results[:5]
        ]
        if not match:
            if not payload.get("name"):
                raise AppError("vivino_not_found", 404)
            notes.append("vivino lookup returned no match")
        else:
            extras["vivino_match"] = {
                "vivino_id": match.get("vivino_id"),
                "name": match.get("name"),
                "year": match.get("year"),
            }
            filled = {
                "name": payload.get("name") or match.get("name"),
                "year": payload["year"] if "year" in payload else match.get("year"),
                "type": payload["type"] if "type" in payload else match.get("wine_type"),
                "region": payload["region"] if "region" in payload else match.get("region"),
                "grape": payload["grape"] if "grape" in payload else match.get("grape"),
                "price": payload["price"] if "price" in payload else match.get("price"),
                "rating": payload["rating"] if "rating" in payload else match.get("rating"),
                "vivino_id": payload["vivino_id"] if payload.get("vivino_id") not in (None, "") else match.get("vivino_id"),
            }
            payload = {**payload, **{k: v for k, v in filled.items() if v not in (None, "")}}
            if not payload.get("image") and not payload.get("image_url") and match.get("image_url"):
                payload = {**payload, "image_url": match.get("image_url")}

    form = wine_form_from_payload(payload)
    if not form.get("name"):
        raise AppError("name is required", 400)
    if "quantity" not in form:
        form["quantity"] = "1"
    try:
        qty = int(float(form["quantity"]))
    except (TypeError, ValueError) as exc:
        raise AppError("quantity must be an integer", 400) from exc
    if qty < 0:
        raise AppError("quantity must be >= 0", 400)
    form["quantity"] = str(qty)

    files, ai_image, image_notes = collect_image(payload)
    notes.extend(image_notes)
    if ai_image:
        form["ai_image"] = ai_image

    status, body, _ = app_request("POST", "/add", form=form, files=files)
    if status != 200 or not (body or {}).get("ok"):
        err = (body or {}).get("error") or "add_failed"
        raise AppError(str(err), 502 if status >= 500 else status)
    result = {"ok": True, "wine": body.get("wine"), "stats": body.get("stats")}
    if notes:
        result["notes"] = notes
    result.update(extras)
    return result


def restock_wine(wine_id: int, add: int | None = None, quantity: int | None = None) -> dict[str, Any]:
    status, body, _ = app_request("GET", f"/api/wine/{wine_id}")
    if status == 404 or (isinstance(body, dict) and not body and status == 404):
        raise AppError("not found", 404)
    if status != 200:
        # The app returns the wine object directly, or 401/html on failure.
        if isinstance(body, dict) and body.get("error") == "unauthorized":
            raise AppError("app session expired", 502)
        if status == 404:
            raise AppError("not found", 404)
    wine = body if isinstance(body, dict) and "id" in body else (body or {}).get("wine")
    if not isinstance(wine, dict) or wine.get("id") is None:
        # 1.11.0 /api/wine/<id> returns the wine_json dict directly (no ok wrapper).
        if isinstance(body, dict) and "name" in body:
            wine = body
        else:
            raise AppError("not found", 404)

    old_qty = int(wine.get("quantity") or 0)
    if add is not None and quantity is not None:
        raise AppError("provide either add or quantity, not both", 400)
    if add is not None:
        if add == 0:
            raise AppError("add must be a non-zero integer", 400)
        new_qty = old_qty + add
    elif quantity is not None:
        new_qty = quantity
    else:
        raise AppError("add or quantity is required", 400)
    if new_qty < 0:
        raise AppError("quantity must be >= 0", 400)

    form = edit_form_from_wine(wine, {"quantity": str(new_qty)})
    status, body, _ = app_request("POST", f"/edit/{wine_id}", form=form, files=[])
    if status != 200 or not (body or {}).get("ok"):
        if status in (302, 404):
            raise AppError("not found", 404)
        err = (body or {}).get("error") or "restock_failed"
        raise AppError(str(err), 502 if status >= 500 else status)
    return {
        "ok": True,
        "wine": body.get("wine"),
        "stats": body.get("stats"),
        "previous_quantity": old_qty,
        "added": new_qty - old_qty,
    }


def analyze_label(payload: dict[str, Any]) -> dict[str, Any]:
    notes: list[str] = []
    raw_image = payload.get("image")
    image_url = (payload.get("image_url") or "").strip()
    if isinstance(raw_image, str) and raw_image.strip():
        blob, ctype, filename = decode_data_uri(raw_image)
    elif image_url:
        blob, ctype, filename = fetch_image_url(image_url)
    else:
        raise AppError("image or image_url is required", 400)
    content = blob
    status, body, _ = app_request(
        "POST",
        "/api/analyze-wine",
        form={},
        files=[("image", filename, ctype, content)],
        timeout=ANALYZE_TIMEOUT,
    )
    if status != 200 or not (body or {}).get("ok"):
        err = (body or {}).get("error") or "analyze_failed"
        code = 400 if err in {"no_api_key", "no_image", "invalid_provider"} else (502 if status >= 500 else status)
        result = {"ok": False, "error": err}
        if body and body.get("message"):
            result["message"] = body["message"]
        if body and body.get("image_filename"):
            result["image_filename"] = body["image_filename"]
        if notes:
            result["notes"] = notes
        if not body or not body.get("ok"):
            if status != 200:
                raise AppError(str(err), code)
        return result
    fields = body.get("fields") or {}
    suggested = {
        "name": fields.get("name"),
        "type": normalize_wine_type(fields.get("wine_type")),
        "year": fields.get("vintage"),
        "region": fields.get("region"),
        "grape": fields.get("grape"),
        "price": fields.get("price"),
        "notes": fields.get("notes"),
        "drink_from": fields.get("drink_from"),
        "drink_until": fields.get("drink_until"),
        "bottle_format": fields.get("bottle_format"),
        "maturity_data": fields.get("maturity_data"),
        "taste_profile": fields.get("taste_profile"),
        "food_pairings": fields.get("food_pairings"),
        "ai_image": body.get("image_filename"),
    }
    result = {
        "ok": True,
        "fields": fields,
        "suggested": suggested,
        "image_filename": body.get("image_filename"),
    }
    if notes:
        result["notes"] = notes
    return result


class Handler(BaseHTTPRequestHandler):
    server_version = "wine-api/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        path = urlparse(self.path).path
        LOG.info("%s %s", self.command, path)

    def _send(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        payload = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status: int, message: str) -> None:
        self._send(status, {"ok": False, "error": message})

    def _read_json(self) -> dict[str, Any]:
        length_raw = self.headers.get("Content-Length")
        if length_raw is not None:
            try:
                length = int(length_raw)
            except ValueError:
                raise AppError("invalid content-length", 400)
            if length < 0 or length > MAX_BODY_BYTES:
                raise AppError("request body too large", 413)
            raw = self.rfile.read(length)
        else:
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = self.rfile.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BODY_BYTES:
                    raise AppError("request body too large", 413)
                chunks.append(chunk)
            raw = b"".join(chunks)
        if not raw:
            return {}
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype and ctype not in ("application/json", "text/json"):
            raise AppError("content-type must be application/json", 415)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AppError("invalid json", 400) from exc
        if not isinstance(payload, dict):
            raise AppError("json object required", 400)
        return payload

    def _require_auth(self) -> bool:
        if not token_ok(self.headers.get("Authorization", "")):
            self._error(401, "unauthorized")
            return False
        return True

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)

        if path == "/health":
            try:
                with connect() as con:
                    con.execute("SELECT 1").fetchone()
                self._send(200, {"ok": True})
            except FileNotFoundError:
                self._send(503, {"ok": False, "error": "database missing"})
            except sqlite3.Error:
                self._send(503, {"ok": False, "error": "database unavailable"})
            return

        if not self._require_auth():
            return

        try:
            if path == "/wines":
                self._list_wines(qs)
                return
            m = re.fullmatch(r"/wines/(\d+)", path)
            if m:
                self._get_wine(int(m.group(1)))
                return
            if path == "/summary":
                self._summary()
                return
            if path == "/timeline":
                self._timeline(qs)
                return
            self._error(404, "not found")
        except FileNotFoundError:
            self._error(503, "database missing")
        except sqlite3.Error:
            LOG.exception("sqlite error")
            self._error(500, "database error")

    def do_HEAD(self) -> None:  # noqa: N802
        if urlparse(self.path).path.rstrip("/") == "/health":
            self._send(200, {"ok": True})
            return
        self._error(405, "method not allowed")

    def do_POST(self) -> None:  # noqa: N802
        self._handle_write("POST")

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle_write("PATCH")

    def _handle_write(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == "/health":
            self._error(405, "method not allowed")
            return
        if not self._require_auth():
            return
        try:
            payload = self._read_json()
            if method == "POST" and path == "/wines":
                self._send(200, add_wine(payload))
                return
            m = re.fullmatch(r"/wines/(\d+)/restock", path)
            if method == "POST" and m:
                add = _optional_int(payload, "add")
                # POST /restock: `quantity` means bottles to add, not an absolute set.
                qty_add = _optional_int(payload, "quantity")
                if add is None and qty_add is None:
                    raise AppError("add or quantity is required", 400)
                if add is None:
                    add = qty_add
                if add <= 0:
                    raise AppError("restock quantity must be a positive integer", 400)
                self._send(200, restock_wine(int(m.group(1)), add=add))
                return
            m = re.fullmatch(r"/wines/(\d+)/quantity", path)
            if method == "PATCH" and m:
                add = _optional_int(payload, "add")
                quantity = _optional_int(payload, "quantity") if "quantity" in payload else None
                self._send(200, restock_wine(int(m.group(1)), add=add, quantity=quantity))
                return
            if method == "POST" and path == "/analyze-label":
                result = analyze_label(payload)
                self._send(200 if result.get("ok") else 400, result)
                return
            if method in ("POST", "PATCH") and path.startswith("/wines"):
                self._error(404, "not found")
                return
            self._error(404, "not found")
        except AppError as exc:
            self._error(exc.status, exc.message)
        except FileNotFoundError:
            self._error(503, "database missing")
        except sqlite3.Error:
            LOG.exception("sqlite error")
            self._error(500, "database error")
        except Exception:
            LOG.exception("write error")
            self._error(500, "internal error")

    def _list_wines(self, qs: dict[str, list[str]]) -> None:
        q = (qs.get("q") or [""])[0].strip()
        wine_type = (qs.get("type") or [""])[0].strip()
        location = (qs.get("location") or [""])[0].strip()
        in_stock = parse_bool((qs.get("in_stock") or [None])[0])
        limit = parse_int((qs.get("limit") or [None])[0], DEFAULT_LIMIT, 1, MAX_LIMIT)
        offset = parse_int((qs.get("offset") or [None])[0], 0, 0, 1_000_000)

        where: list[str] = []
        params: list[Any] = []
        if q:
            like = f"%{q}%"
            # There is no separate producer column; name is the wine/producer title.
            where.append("(name LIKE ? COLLATE NOCASE OR region LIKE ? COLLATE NOCASE OR grape LIKE ? COLLATE NOCASE)")
            params.extend([like, like, like])
        if wine_type:
            mapped = normalize_wine_type(wine_type) or wine_type
            where.append("type = ? COLLATE NOCASE")
            params.append(mapped)
        if location:
            where.append("location = ? COLLATE NOCASE")
            params.append(location)
        if in_stock is True:
            where.append("quantity > 0")
        elif in_stock is False:
            where.append("quantity = 0")

        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with connect() as con:
            total = con.execute(f"SELECT COUNT(*) FROM wines {clause}", params).fetchone()[0]
            rows = con.execute(
                f"SELECT * FROM wines {clause} ORDER BY name COLLATE NOCASE, year, id LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        self._send(
            200,
            {
                "ok": True,
                "items": [wine_row(r) for r in rows],
                "total": total,
                "limit": limit,
                "offset": offset,
            },
        )

    def _get_wine(self, wine_id: int) -> None:
        with connect() as con:
            row = con.execute("SELECT * FROM wines WHERE id = ?", (wine_id,)).fetchone()
        if not row:
            self._error(404, "not found")
            return
        self._send(200, {"ok": True, "wine": wine_row(row)})

    def _summary(self) -> None:
        with connect() as con:
            by_type = [
                dict(r)
                for r in con.execute(
                    "SELECT type, COUNT(*) AS count, SUM(quantity) AS bottles "
                    "FROM wines GROUP BY type ORDER BY type"
                )
            ]
            total_bottles = con.execute(
                "SELECT COALESCE(SUM(quantity), 0) FROM wines WHERE quantity > 0"
            ).fetchone()[0]
            in_stock = con.execute(
                "SELECT COUNT(*) FROM wines WHERE quantity > 0"
            ).fetchone()[0]
            out_of_stock = con.execute(
                "SELECT COUNT(*) FROM wines WHERE quantity = 0"
            ).fetchone()[0]
        self._send(
            200,
            {
                "ok": True,
                "total_bottles": total_bottles,
                "in_stock": in_stock,
                "out_of_stock": out_of_stock,
                "by_type": by_type,
            },
        )

    def _timeline(self, qs: dict[str, list[str]]) -> None:
        limit = parse_int(
            (qs.get("limit") or [None])[0],
            DEFAULT_TIMELINE_LIMIT,
            1,
            MAX_TIMELINE_LIMIT,
        )
        with connect() as con:
            rows = con.execute(
                """
                SELECT t.id, t.wine_id, t.action, t.quantity, t.timestamp, w.name AS wine_name
                FROM timeline t
                LEFT JOIN wines w ON w.id = t.wine_id
                ORDER BY t.timestamp DESC, t.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        items = [
            {
                "id": r["id"],
                "wine_id": r["wine_id"],
                "wine_name": r["wine_name"],
                "action": r["action"],
                "quantity": r["quantity"],
                "timestamp": r["timestamp"],
            }
            for r in rows
        ]
        self._send(200, {"ok": True, "items": items, "limit": limit})


def _optional_int(payload: dict[str, Any], key: str) -> int | None:
    if key not in payload or payload[key] is None or payload[key] == "":
        return None
    try:
        value = int(payload[key])
    except (TypeError, ValueError) as exc:
        raise AppError(f"{key} must be an integer", 400) from exc
    return value


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not TOKEN:
        LOG.error("WINE_API_TOKEN is empty; refusing to start")
        raise SystemExit(1)
    if not APP_PASSWORD:
        LOG.warning("SOMMELIER_PASSWORD is empty; write endpoints will return 503")
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    LOG.info("listening on %s:%s db=%s app=%s", BIND, PORT, DB_PATH, APP_BASE)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
