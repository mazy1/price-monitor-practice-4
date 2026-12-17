import json
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app import App
from catalog import starter_catalog
from collector import Collector
from prices import CollectionError, extraction
from storage import Storage, utc_now


def markup(offers, sku="32743000"):
    data = {"@context": "https://schema.org", "@type": "Product", "mpn": sku, "offers": offers}
    return '<script type="application/ld+json">' + json.dumps(data) + "</script>"


class FixturePrices:
    def price(self, offer):
        if offer["store"] == "teploujut":
            raise CollectionError("Магазин недоступен.")
        return 1250000


class MarkupTests(unittest.TestCase):
    def test_selects_current_rub_price_by_exact_article(self):
        html = markup({"@type": "Offer", "price": "12000.50", "priceCurrency": "RUB"})
        html += markup({"@type": "Offer", "price": "10", "priceCurrency": "RUB"}, "32743001")
        self.assertEqual(extraction(html, "32743000"), 1200050)
        with self.assertRaisesRegex(CollectionError, "артикул"):
            extraction(html, "3274300")

    def test_ruble_symbol_in_store_micromarkup(self):
        html = ('<title>Смеситель 32743000</title><link itemprop="availability" href="https://schema.org/InStock">'
                '<span itemprop="price" content="13 450 ₽">13 450 ₽</span><meta itemprop="priceCurrency" content="RUB">')
        self.assertEqual(extraction(html, "32743000"), 1345000)

    def test_unavailable_or_ambiguous_prices_are_rejected(self):
        unavailable = markup({"@type": "Offer", "price": 100, "priceCurrency": "RUB",
                              "availability": "https://schema.org/OutOfStock"})
        foreign = markup({"@type": "Offer", "price": 100, "priceCurrency": "USD"})
        ambiguous = markup([{"@type": "Offer", "price": n, "priceCurrency": "RUB"} for n in (100, 200)])
        for html in (unavailable, foreign, ambiguous):
            with self.assertRaises(CollectionError):
                extraction(html, "32743000")


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "prices.sqlite3"
        self.storage = Storage(self.db, starter_catalog()[:1])

    def test_history_keeps_minimum_and_logs_failures_separately(self):
        run1, offers = self.storage.claim("manual")
        first = offers[0]["id"]
        second = offers[1]["id"]
        self.assertIsNone(self.storage.claim("manual"))
        self.storage.record(run1, first, 8500)
        self.storage.record(run1, second, 9300)
        self.storage.finish(run1)
        run2, _ = self.storage.claim("manual")
        self.storage.record(run2, first, error="HTTP 503")
        self.storage.record(run2, second, 10200)
        self.storage.finish(run2)
        reopened = Storage(self.db, starter_catalog())
        product, = reopened.dashboard()["products"]
        self.assertEqual(product["minimum"]["price_kopecks"], 8500)
        selected = next(offer for offer in product["offers"] if offer["id"] == first)
        self.assertEqual((selected["price_kopecks"], selected["error"]), (8500, "HTTP 503"))
        self.assertEqual(len(reopened.history(product["id"])), 4)

    def test_http_workflow_and_automatic_schedule(self):
        collector = Collector(self.storage, FixturePrices)
        with App(("127.0.0.1", 0), self.storage, collector) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            worker.start()
            collector.start_scheduler()
            try:
                root = f"http://127.0.0.1:{server.server_port}"
                bad = {"name": "Проверка", "sku": "65432100", "offers": [
                    {"store": "teploujut", "url": "https://example.test/card"},
                    {"store": "santehnika1", "url": "https://santehnika1.ru/catalog/smesiteli/test-65432100/"},
                ]}
                self.assertEqual(self.call(root, "/api/products", bad)[0], 400)
                bad["offers"].pop(0)
                self.assertEqual(self.call(root, "/api/products", bad)[0], 400)
                self.assertEqual(self.call(root, "/api/runs", {})[0], 202)
                run = self.wait_for_runs(root, 1)
                self.assertEqual((run["trigger"], run["succeeded"], run["failed"]), ("manual", 1, 1))
                self.assertEqual(self.call(root, "/api/schedule", {"enabled": True, "interval_minutes": 15})[0], 200)
                self.storage.save_schedule(True, 15, utc_now() - timedelta(minutes=16))
                run = self.wait_for_runs(root, 2)
                self.assertEqual((run["trigger"], run["succeeded"], run["failed"]), ("scheduled", 1, 1))
                response = self.call(root, "/api/products/1/history")[1]
                self.assertEqual(len(response["checks"]), 4)
            finally:
                collector.stop()
                server.shutdown()
                worker.join()

    def test_removed_store_is_preserved_in_database_and_excluded_from_comparison(self):
        run, _ = self.storage.claim("manual")
        with self.storage.connect() as con:
            offer = con.execute(
                "INSERT INTO offers(product_id,store,url) VALUES (1,'vannaa','https://vannaa.ru/c/smesitel-test')"
            ).lastrowid
        self.storage.record(run, offer, 2000)
        self.storage.finish(run)
        product, = self.storage.dashboard()["products"]
        self.assertEqual(len(product["offers"]), 2)
        self.assertIsNone(product["minimum"])
        self.assertEqual(self.storage.history(1), [])
        with self.storage.connect() as con:
            self.assertEqual(con.execute("SELECT price_kopecks FROM checks").fetchone()[0], 2000)
        _, offers = self.storage.claim("manual")
        self.assertEqual({item["store"] for item in offers}, {"teploujut", "santehnika1"})

    def wait_for_runs(self, root, count):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            runs = self.call(root, "/api/dashboard")[1]["runs"]
            if len(runs) == count and runs[0]["status"] == "completed":
                return runs[0]
            time.sleep(.04)
        self.fail(f"Expected {count} completed runs")

    @staticmethod
    def call(root, route, payload=None):
        request = Request(root+route, data=json.dumps(payload).encode() if payload is not None else None,
                          headers={"Content-Type": "application/json", "X-Price-Request": "1"})
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)


if __name__ == "__main__":
    unittest.main()
