#!/usr/bin/env python3
"""Read-only Wine Tracker API sidecar. Python stdlib only.

Opens the app SQLite database in mode=ro. Authenticate with
Authorization: Bearer <WINE_API_TOKEN>. GET /health is unauthenticated
for in-cluster probes and is not served via Ingress.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import hmac
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

DB_PATH = os.environ.get("DB_PATH", "/data/wine-tracker/wine.db")
BIND = os.environ.get("BIND", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))
TOKEN = os.environ.get("WINE_API_TOKEN", "")

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
DEFAULT_TIMELINE_LIMIT = 50
MAX_TIMELINE_LIMIT = 500

WINE_FIELDS = (
    "id",
    "name",
    "year",
    "type",
    "region",
    "quantity",
    "rating",
    "notes",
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

LOG = logging.getLogger("wine-api")


def connect() -> sqlite3.Connection:
    if not os.path.isfile(DB_PATH):
        raise FileNotFoundError(DB_PATH)
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def wine_row(row: sqlite3.Row) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in WINE_FIELDS:
        if key not in row.keys():
            continue
        value = row[key]
        if key in JSON_OBJECT_FIELDS and isinstance(value, str) and value:
            try:
                value = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                pass
        out[key] = value
    return out


def parse_bool(raw: str | None) -> bool | None:
    if raw is None or raw == "":
        return None
    v = raw.strip().lower()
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


class Handler(BaseHTTPRequestHandler):
    server_version = "wine-api/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Path and status only. Never log headers or query strings.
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

        if not token_ok(self.headers.get("Authorization", "")):
            self._error(401, "unauthorized")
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
            where.append("type = ? COLLATE NOCASE")
            params.append(wine_type)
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


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not TOKEN:
        LOG.error("WINE_API_TOKEN is empty; refusing to start")
        raise SystemExit(1)
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    LOG.info("listening on %s:%s db=%s", BIND, PORT, DB_PATH)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
