import argparse
import json
import logging
import re
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from catalog import STORES, check_url, starter_catalog
from collector import Collector
from storage import Storage


ROOT = Path(__file__).resolve().parent
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
LOG = logging.getLogger(__name__)


class RequestError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def product_data(data):
    name = data.get("name")
    sku = data.get("sku")
    offers = data.get("offers")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
        raise ValueError("Укажите название товара длиной до 120 символов.")
    if not isinstance(sku, str) or not re.fullmatch(r"[A-Za-z0-9._/-]{2,40}", sku.strip()):
        raise ValueError("Укажите артикул из 2–40 символов. Допустимы латинские буквы и цифры, дефис, точка, / и _.")
    if not isinstance(offers, list) or not 1 <= len(offers) <= len(STORES):
        raise ValueError("Добавьте хотя бы одну ссылку на карточку товара.")
    good = []
    seen = set()
    for offer in offers:
        if not isinstance(offer, dict):
            raise ValueError("Некорректная карточка магазина.")
        store, url = offer.get("store"), offer.get("url")
        if not isinstance(store, str) or store not in STORES or store in seen:
            raise ValueError("Для каждого магазина укажите одну ссылку.")
        if not isinstance(url, str):
            raise ValueError("Укажите ссылку на карточку товара.")
        good.append({"store": store, "url": check_url(store, url.strip())})
        seen.add(store)
    return name.strip(), sku.strip().upper(), good


class App(ThreadingHTTPServer):
    def __init__(self, address, storage, collector):
        self.storage = storage
        self.collector = collector
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server: App

    def setup(self):
        super().setup()
        self.connection.settimeout(12)

    def log_message(self, format, *args):
        pass

    def reply(self, http_status, content, content_type):
        self.send_response(http_status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def json(self, http_status, **data):
        self.reply(http_status, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def local(self, changing=False):
        hosts = {f"{host}:{self.server.server_port}" for host in ("127.0.0.1", "localhost")}
        host = self.headers.get("Host", "").lower()
        origin = self.headers.get("Origin")
        if host not in hosts or (changing and origin and origin.lower() != f"http://{host}"):
            self.json(403, message="Откройте локальную страницу приложения.")
            return False
        if changing and self.headers.get("X-Price-Request") != "1":
            self.json(403, message="Используйте элементы управления приложения.")
            return False
        return True

    def do_GET(self):
        if not self.local():
            return
        path = urlsplit(self.path).path
        try:
            if path in ASSETS:
                filename, media = ASSETS[path]
                self.reply(200, (ROOT / "static" / filename).read_bytes(), media)
            elif path == "/api/dashboard":
                stores = [{"id": id_, "name": shop.name} for id_, shop in STORES.items()]
                self.json(200, stores=stores, **self.server.storage.dashboard())
            elif (match := re.fullmatch(r"/api/products/([1-9][0-9]{0,15})/history", path)):
                history = self.server.storage.history(int(match.group(1)))
                if history is None:
                    self.json(404, message="Товар не найден.")
                else:
                    self.json(200, checks=history)
            else:
                self.json(404, message="Страница не найдена.")
        except (OSError, sqlite3.Error):
            LOG.exception("Ошибка чтения")
            self.json(503, message="Данные временно недоступны.")

    def do_POST(self):
        if not self.local(changing=True):
            return
        path = urlsplit(self.path).path
        try:
            data = self.read_json()
            if path == "/api/products":
                product = self.server.storage.add_product(*product_data(data))
                self.json(201, id=product, message="Товар добавлен.")
            elif path == "/api/runs":
                run = self.server.collector.start("manual")
                if run is None:
                    self.json(409, message="Сбор уже идёт или каталог пока пуст.")
                else:
                    self.json(202, id=run, message="Сбор запущен.")
            elif path == "/api/schedule":
                enabled, minutes = data.get("enabled"), data.get("interval_minutes")
                if type(enabled) is not bool or type(minutes) is not int or not 15 <= minutes <= 10080:
                    raise ValueError("Задайте интервал от 15 до 10 080 минут.")
                self.json(200, **self.server.storage.save_schedule(enabled, minutes))
            else:
                self.json(404, message="Страница не найдена.")
        except RequestError as error:
            self.json(error.status, message=str(error))
        except (ValueError, UnicodeError) as error:
            self.json(400, message=str(error))
        except TimeoutError:
            self.json(408, message="Время ожидания запроса истекло.")
        except (OSError, sqlite3.Error):
            LOG.exception("Ошибка записи")
            self.json(503, message="Данные временно недоступны.")

    def read_json(self):
        if self.headers.get_content_type() != "application/json":
            raise RequestError(415, "Ожидается запрос JSON.")
        length = self.headers.get("Content-Length", "")
        if not length.isascii() or not length.isdecimal() or len(length) > 10:
            raise RequestError(411, "Не указан размер запроса.")
        if int(length) > 20000:
            raise RequestError(413, "Запрос слишком большой.")
        try:
            data = json.loads(self.rfile.read(int(length)))
        except ValueError as exc:
            raise ValueError("Некорректный JSON запроса.") from exc
        if not isinstance(data, dict):
            raise ValueError("Запрос должен быть объектом JSON.")
        return data


def main():
    parser = argparse.ArgumentParser(description="Сервер мониторинга цен")
    parser.add_argument("--db", default=ROOT / "data" / "prices.sqlite3", type=Path)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--empty", action="store_true", help="Не добавлять начальный каталог в новую базу")
    args = parser.parse_args()
    try:
        args.db.parent.mkdir(exist_ok=True, parents=True)
        logging.basicConfig(filename=args.db.with_suffix(".log"), encoding="utf-8", level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(message)s")
        storage = Storage(args.db, () if args.empty else starter_catalog())
        collector = Collector(storage)
        with App(("127.0.0.1", args.port), storage, collector) as server:
            print(f"http://127.0.0.1:{server.server_port}", flush=True)
            collector.start_scheduler()
            try:
                server.serve_forever()
            finally:
                collector.stop()
    except KeyboardInterrupt:
        return 0
    except (OSError, sqlite3.Error, ValueError):
        LOG.exception("Не удалось запустить сервер")
        print("Не удалось запустить мониторинг. Проверьте порт, каталог данных и журнал.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
