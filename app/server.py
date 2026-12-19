"""HTTP-сервер управленческой аналитики ООО «Экспим-Консалт» (stdlib ThreadingHTTPServer)."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
import sys
import threading
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.analytics import (
    get_dashboard,
    get_lot_drilldown,
    get_product_drilldown,
    get_products,
    get_sale_drilldown,
    get_sql_preview,
    simulate_sync,
)
from app.db import ensure_initialized, get_connection, get_db_path, reset_to_tz_seed
from app.fifo_engine import (
    InsufficientStockError,
    ValidationError,
    add_receipt,
    add_sale,
    preview_sale,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
_SALE_DRILLDOWN_RE = re.compile(r"^/api/sales/(\d+)/drilldown$")
_PRODUCT_DRILLDOWN_RE = re.compile(r"^/api/products/(\d+)/drilldown$")
_LOT_DRILLDOWN_RE = re.compile(r"^/api/lots/(\d+)/drilldown$")
_MAX_BODY_BYTES = 1_048_576  # 1 МБ


class PayloadTooLargeError(Exception):
    """Исключение при превышении допустимого размера тела HTTP-запроса."""

_EXTRA_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


class ExpimHTTPServer(ThreadingHTTPServer):
    """Многопоточный HTTP-сервер с привязкой к пути SQLite БД и блокировкой записи."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        db_path: str | Path | None = None,
        *,
        quiet: bool = False,
    ) -> None:
        self.db_path = get_db_path(db_path)
        self.write_lock = threading.Lock()
        self.quiet = quiet
        super().__init__(server_address, ExpimRequestHandler)


class ExpimRequestHandler(BaseHTTPRequestHandler):
    """Обработчик REST API и статических файлов прототипа."""

    server: ExpimHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        if not getattr(self.server, "quiet", False):
            super().log_message(format, *args)

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for header_name, header_value in extra_headers.items():
                self.send_header(header_name, header_value)
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, code: str, message: str, details: Any = None) -> None:
        payload: dict[str, Any] = {"error": code, "message": message}
        if details is not None:
            payload["details"] = details
        self._send_json(status, payload)

    def _send_method_not_allowed(self) -> None:
        self._send_json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            {
                "error": "method_not_allowed",
                "message": f"HTTP-метод {self.command} не поддерживается; используйте GET или POST",
            },
            extra_headers={"Allow": "GET, POST"},
        )

    def _read_json_body(self, *, allow_empty: bool = False) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len.strip() == "" or raw_len.strip() == "0":
            if allow_empty:
                return {}
            raise ValidationError("Ожидается JSON-тело запроса")

        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValidationError("Некорректный заголовок Content-Length") from exc

        if length < 0:
            raise ValidationError("Некорректный заголовок Content-Length")
        if length > _MAX_BODY_BYTES:
            raise PayloadTooLargeError("Превышен допустимый размер тела запроса")
        if length == 0:
            if allow_empty:
                return {}
            raise ValidationError("Пустое тело запроса")

        raw_bytes = self.rfile.read(length)
        if not raw_bytes.strip():
            if allow_empty:
                return {}
            raise ValidationError("Пустое тело запроса")

        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("Некорректный JSON в теле запроса") from exc

        if not isinstance(parsed, dict):
            raise ValidationError("JSON-тело запроса должно быть объектом")
        return parsed

    @staticmethod
    def _extract_filter_params(query: dict[str, list[str]]) -> tuple[str | None, str | None, str]:
        date_from = (query.get("from") or query.get("date_from") or [None])[0]
        date_to = (query.get("to") or query.get("date_to") or [None])[0]
        marketplace = (query.get("marketplace") or ["ALL"])[0]
        return date_from, date_to, marketplace

    def _serve_static(self, req_path: str) -> None:
        unquoted_path = unquote(req_path)
        if "\x00" in req_path or "\x00" in unquoted_path:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "validation_error", "Некорректный путь к файлу")
            return
        if req_path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()
            return
        rel_path = "index.html" if req_path in ("", "/") else unquoted_path.lstrip("/")
        if rel_path.startswith("static/"):
            rel_path = rel_path[len("static/"):] or "index.html"
        try:
            static_root = STATIC_DIR.resolve()
            candidate = (static_root / rel_path).resolve()

            if candidate != static_root and static_root not in candidate.parents:
                self._send_error_json(HTTPStatus.FORBIDDEN, "forbidden", "Доступ к пути запрещён")
                return

            if candidate.is_dir():
                candidate = (candidate / "index.html").resolve()

            if not candidate.is_file():
                self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Файл {req_path} не найден")
                return

            content_type = _EXTRA_MIME_TYPES.get(candidate.suffix.lower())
            if not content_type:
                guessed, _ = mimetypes.guess_type(str(candidate))
                content_type = guessed or "application/octet-stream"

            data = candidate.read_bytes()
        except (ValueError, OSError):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "validation_error", "Некорректный путь к файлу")
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if "\x00" in path or "\x00" in unquote(path):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "validation_error", "Некорректный путь запроса")
            return
        query = parse_qs(parsed.query)

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        conn = get_connection(self.server.db_path)
        try:
            if path == "/api/health":
                prod_count = int(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0])
                sales_count = int(conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0])
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "db_path": str(self.server.db_path),
                        "products_count": prod_count,
                        "sales_count": sales_count,
                    },
                )
                return

            if path == "/api/dashboard":
                df, dt, mkt = self._extract_filter_params(query)
                self._send_json(HTTPStatus.OK, get_dashboard(conn, df, dt, mkt))
                return

            if path == "/api/products":
                self._send_json(HTTPStatus.OK, {"products": get_products(conn)})
                return

            if path == "/api/sql-preview":
                df, dt, mkt = self._extract_filter_params(query)
                query_name = (query.get("query") or query.get("name") or ["pnl_by_product"])[0]
                self._send_json(HTTPStatus.OK, get_sql_preview(conn, df, dt, mkt, query_name=query_name))
                return

            sale_match = _SALE_DRILLDOWN_RE.match(path)
            if sale_match:
                sale_id = int(sale_match.group(1))
                data = get_sale_drilldown(conn, sale_id)
                if data is None:
                    self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Продажа #{sale_id} не найдена")
                    return
                self._send_json(HTTPStatus.OK, data)
                return

            prod_match = _PRODUCT_DRILLDOWN_RE.match(path)
            if prod_match:
                product_id = int(prod_match.group(1))
                df, dt, mkt = self._extract_filter_params(query)
                data = get_product_drilldown(conn, product_id, df, dt, mkt)
                if data is None:
                    self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Товар #{product_id} не найден")
                    return
                self._send_json(HTTPStatus.OK, data)
                return

            lot_match = _LOT_DRILLDOWN_RE.match(path)
            if lot_match:
                lot_id = int(lot_match.group(1))
                data = get_lot_drilldown(conn, lot_id)
                if data is None:
                    self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Партия #{lot_id} не найдена")
                    return
                self._send_json(HTTPStatus.OK, data)
                return

            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Неизвестный endpoint: {path}")
        except ValidationError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "validation_error", str(exc))
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error", str(exc))
        finally:
            conn.close()

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if "\x00" in path or "\x00" in unquote(path):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "validation_error", "Некорректный путь запроса")
            return

        if not path.startswith("/api/"):
            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Endpoint {path} не найден")
            return

        with self.server.write_lock:
            conn = get_connection(self.server.db_path)
            try:
                if path == "/api/receipts":
                    body = self._read_json_body(allow_empty=False)
                    receipt = add_receipt(conn, body)
                    self._send_json(
                        HTTPStatus.CREATED,
                        {
                            "status": "created",
                            "lot_id": receipt["lot_id"],
                            "retroactive": receipt["retroactive"],
                            "receipt": receipt,
                            "dashboard": get_dashboard(conn),
                        },
                    )
                    return

                if path == "/api/sales":
                    body = self._read_json_body(allow_empty=False)
                    sale = add_sale(conn, body)
                    self._send_json(
                        HTTPStatus.CREATED,
                        {
                            "status": "created",
                            "sale_id": sale["id"],
                            "retroactive": sale["retroactive"],
                            "sale": sale,
                            "dashboard": get_dashboard(conn),
                        },
                    )
                    return

                if path == "/api/sales/preview":
                    body = self._read_json_body(allow_empty=False)
                    result = preview_sale(conn, body)
                    self._send_json(HTTPStatus.OK, result)
                    return

                if path == "/api/simulate-sync":
                    body = self._read_json_body(allow_empty=True)
                    scenario = str(body.get("scenario") or "ozon_batch")
                    result = simulate_sync(conn, scenario=scenario)
                    result["dashboard"] = get_dashboard(conn)
                    self._send_json(HTTPStatus.OK, result)
                    return

                if path == "/api/reset":
                    reset_info = reset_to_tz_seed(conn)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "status": "reset",
                            "message": "База сброшена к контрольным данным ТЗ",
                            "recalculation": reset_info,
                            "dashboard": get_dashboard(conn),
                        },
                    )
                    return

                self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Неизвестный endpoint: {path}")
            except PayloadTooLargeError as exc:
                self.close_connection = True
                self._send_error_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    "payload_too_large",
                    str(exc),
                )
            except InsufficientStockError as exc:
                self._send_error_json(
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                    "insufficient_stock",
                    str(exc),
                    details=exc.to_dict(),
                )
            except ValidationError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "validation_error", str(exc))
            except Exception as exc:
                self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error", str(exc))
            finally:
                conn.close()

    def do_PUT(self) -> None:  # noqa: N802
        self._send_method_not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802
        self._send_method_not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802
        self._send_method_not_allowed()


def create_server(
    host: str = "127.0.0.1",
    port: int = 8080,
    db_path: str | Path | None = None,
    *,
    quiet: bool = False,
) -> ExpimHTTPServer:
    """Инициализировать БД (при необходимости засеять) и создать HTTP-сервер."""
    resolved_db = get_db_path(db_path)
    conn = get_connection(resolved_db)
    try:
        ensure_initialized(conn)
    finally:
        conn.close()

    return ExpimHTTPServer((host, port), db_path=resolved_db, quiet=quiet)


def main(argv: list[str] | None = None) -> None:
    """Точка входа CLI для запуска веб-сервера."""
    parser = argparse.ArgumentParser(description="Сервер управленческой аналитики ООО «Экспим-Консалт»")
    parser.add_argument("--host", default="127.0.0.1", help="Хост привязки (по умолчанию 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Порт (по умолчанию 8080)")
    parser.add_argument("--db", default=None, help="Путь к файлу SQLite БД (по умолчанию data/expim.db)")
    args = parser.parse_args(argv)

    server = create_server(host=args.host, port=args.port, db_path=args.db)
    actual_host, actual_port = server.server_address
    print(f"EXPIM Analytics server running at http://{actual_host}:{actual_port} (db: {server.db_path})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server...")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
