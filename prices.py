import json
import re
import time
from decimal import Decimal
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

from catalog import STORES, check_url


AGENT = "PriceMonitorStudy/1.0"
LIMIT = 3 * 1024 * 1024
RUBLES = {"RUB", "RUR", "₽"}


class CollectionError(Exception):
    pass


def typed(obj, kind):
    value = obj.get("@type", [])
    for candidate in value if isinstance(value, list) else [value]:
        if isinstance(candidate, str) and candidate.rstrip("/").rsplit("/", 1)[-1] == kind:
            return True
    return False


def all_objects(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from all_objects(item)
    elif isinstance(value, list):
        for item in value:
            yield from all_objects(item)


def has_sku(sku, values):
    pattern = re.compile(r"(?<![A-Z0-9])" + re.escape(sku) + r"(?![A-Z0-9])", re.I)
    return any(pattern.search(str(value)) for value in values if isinstance(value, (str, int)))


def in_stock(value):
    if not isinstance(value, str):
        return True
    return value.rstrip("/").rsplit("/", 1)[-1] not in {"OutOfStock", "SoldOut", "Discontinued"}


def kopecks(value, currency):
    if str(currency).strip().upper() not in RUBLES:
        return None
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        return None
    number = re.sub(r"\s*₽\s*$", "", str(value))
    number = re.sub(r"[\s\u00a0\u202f]", "", number).replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", number):
        return None
    cents = int(Decimal(number) * 100)
    return cents if cents > 0 else None


class ProductMarkup(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.active = None
        self.buffer = []
        self.documents = []
        self.names = []
        self.meta = {}

    def handle_starttag(self, tag, raw):
        attrs = dict(raw)
        if tag in {"title", "h1"}:
            self.active, self.buffer = tag, []
        if tag == "script" and str(attrs.get("type")).lower().strip() == "application/ld+json":
            self.active, self.buffer = tag, []
        prop = attrs.get("property") or attrs.get("itemprop")
        for key in str(prop).split():
            content = attrs.get("content")
            if content and key in {
                "price", "priceCurrency", "availability", "product:price:amount", "product:price:currency",
                "og:price:amount", "og:price:currency", "og:title", "product:availability",
            }:
                self.meta.setdefault(key, []).append(content)
        if tag == "link" and prop == "availability" and attrs.get("href"):
            self.meta.setdefault("availability", []).append(attrs["href"])

    def handle_endtag(self, tag):
        if tag != self.active:
            return
        text = "".join(self.buffer).strip()
        if tag == "script":
            try:
                self.documents.append(json.loads(text, parse_float=Decimal))
            except (ValueError, RecursionError):
                pass
        else:
            self.names.append(text)
        self.active, self.buffer = None, []

    def handle_data(self, data):
        if self.active:
            self.buffer.append(data)


def extraction(html, sku):
    parser = ProductMarkup()
    parser.feed(html)
    objects = list(all_objects(parser.documents))
    products = [item for item in objects if typed(item, "Product")]
    matches = [
        item for item in products
        if has_sku(sku, (item.get("sku"), item.get("mpn"), item.get("name"), item.get("model")))
    ]
    page_verified = has_sku(sku, parser.names + parser.meta.get("og:title", []))
    if not matches and not page_verified:
        raise CollectionError("В карточке не найден указанный артикул.")
    if not matches and len(products) == 1:
        matches = products
    references = {item["@id"]: item for item in objects if isinstance(item.get("@id"), str) and typed(item, "Offer")}
    prices = set()
    for product in matches:
        offers = product.get("offers", [])
        offers = offers if isinstance(offers, list) else [offers]
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            if len(offer) == 1 and isinstance(offer.get("@id"), str):
                offer = references.get(offer["@id"], {})
            if not typed(offer, "Offer") and offer.get("@type"):
                continue
            if not in_stock(offer.get("availability")):
                raise CollectionError("Карточка указывает, что товар недоступен.")
            price = kopecks(offer.get("price"), offer.get("priceCurrency"))
            if price:
                prices.add(price)
    if not prices and (page_verified or matches):
        for key in ("availability", "product:availability"):
            if any(not in_stock(item) for item in parser.meta.get(key, [])):
                raise CollectionError("Карточка указывает, что товар недоступен.")
        for key, currency_key in (("product:price:amount", "product:price:currency"),
                                  ("og:price:amount", "og:price:currency"), ("price", "priceCurrency")):
            currencies = {v.upper().strip() for v in parser.meta.get(currency_key, [])}
            values = parser.meta.get(key, [])
            if len(currencies) != 1 or not values:
                continue
            currency = currencies.pop()
            prices.update(value for item in values if (value := kopecks(item, currency)))
            if prices:
                break
    if len(prices) > 1:
        raise CollectionError("В карточке несколько разных цен предложения.")
    if not prices:
        raise CollectionError("Текущая цена в рублях не найдена в разметке карточки.")
    return prices.pop()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, new_url):
        return None


class WebPrices:
    def __init__(self):
        self.opener = build_opener(NoRedirect())
        self.robots = {}
        self.next_request = {}

    def pause(self, store, delay):
        time.sleep(max(0, self.next_request.get(store, 0) - time.monotonic()))
        self.next_request[store] = time.monotonic() + delay

    def download(self, store, url, robots=False):
        for attempt in range(4):
            if robots:
                parsed = urlsplit(url)
                if parsed.scheme != "https" or parsed.netloc not in STORES[store].hosts or parsed.path != "/robots.txt":
                    raise CollectionError("Файл robots.txt перенаправляет на другой ресурс.")
                delay = 1.5
            else:
                try:
                    check_url(store, url)
                except ValueError as exc:
                    raise CollectionError(str(exc)) from exc
                rules = self.rules(store, url)
                if rules is not None and not rules.can_fetch(AGENT, url):
                    raise CollectionError("Правила robots.txt запрещают запрос карточки.")
                delay = max(1.5, (rules.crawl_delay(AGENT) or 0) if rules else 0)
                if delay > 60:
                    raise CollectionError("Магазин требует слишком большой интервал между запросами.")
            self.pause(store, delay)
            try:
                request = Request(url, headers={"User-Agent": AGENT, "Accept": "text/html,text/plain"})
                with self.opener.open(request, timeout=9) as response:
                    media = response.headers.get_content_type()
                    if not robots and media not in {"text/html", "application/xhtml+xml"}:
                        raise CollectionError("Магазин не вернул HTML карточки.")
                    charset = response.headers.get_content_charset() or "utf-8"
                    data = bytearray()
                    deadline = time.monotonic()+14
                    while True:
                        chunk = response.read1(min(65536, LIMIT+1-len(data)))
                        if not chunk:
                            break
                        data.extend(chunk)
                        if len(data) > LIMIT or time.monotonic() > deadline:
                            raise CollectionError("Превышен допустимый размер или время чтения страницы.")
                try:
                    return data.decode(charset, errors="replace")
                except LookupError:
                    return data.decode("utf-8", errors="replace")
            except HTTPError as exc:
                location = exc.headers.get("Location")
                status = exc.code
                exc.close()
                if status in {301, 302, 303, 307, 308} and location and attempt < 3:
                    url = urljoin(url, location)
                    continue
                if robots and status in {404, 410}:
                    return None
                label = "Файл robots.txt" if robots else "Карточка"
                raise CollectionError(f"{label} недоступна (HTTP {status}).") from exc
            except (TimeoutError, URLError, OSError) as exc:
                raise CollectionError("Не удалось соединиться с магазином.") from exc
        raise CollectionError("Магазин превысил предел перенаправлений.")

    def rules(self, store, url):
        host = urlsplit(url).netloc
        if host not in self.robots:
            try:
                content = self.download(store, f"https://{host}/robots.txt", robots=True)
                parser = None
                if content is not None:
                    if re.search(r"<\s*(?:html|!doctype)\b", content, re.I):
                        raise CollectionError("Магазин вернул HTML вместо robots.txt.")
                    parser = RobotFileParser()
                    parser.parse(content.splitlines())
                self.robots[host] = parser
            except CollectionError as error:
                self.robots[host] = error
        cached = self.robots[host]
        if isinstance(cached, CollectionError):
            raise cached
        return cached

    def price(self, offer):
        return extraction(self.download(offer["store"], offer["url"]), offer["sku"])
