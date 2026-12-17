import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit


@dataclass(frozen=True)
class Shop:
    name: str
    hosts: tuple[str, ...]
    path_prefix: str


STORES = {
    "vannaa": Shop("Ваннаа.Ру", ("vannaa.ru", "www.vannaa.ru"), "/c/smesitel-"),
    "teploujut": Shop("ТеплоУют", ("teploujut.ru", "www.teploujut.ru"), "/smesitel-"),
    "santehnika1": Shop("Сантехника № 1", ("santehnika1.ru", "www.santehnika1.ru"), "/catalog/smesiteli/"),
}


def check_url(store, url):
    shop = STORES[store]
    if len(url) > 400 or not url.isascii() or any(char.isspace() for char in url):
        raise ValueError(f"{shop.name}: укажите полный HTTPS-адрес карточки.")
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ValueError(f"{shop.name}: адрес карточки некорректен.") from exc
    host = parsed.netloc.lower()
    if parsed.scheme != "https" or host not in shop.hosts:
        raise ValueError(f"{shop.name}: ссылка должна вести на {shop.hosts[0]} по HTTPS.")
    if parsed.query:
        raise ValueError(f"{shop.name}: уберите параметры после знака вопроса в ссылке.")
    if not parsed.path.lower().startswith(shop.path_prefix) or not re.fullmatch(r"/[A-Za-z0-9_/-]+", parsed.path):
        raise ValueError(f"{shop.name}: укажите прямую ссылку на карточку смесителя.")
    return urlunsplit(("https", host, parsed.path, "", ""))


def starter_catalog():
    rows = (
        ("Grohe Eurosmart New", "33300002", (
            "/c/smesitel-dlya-vanny-grohe-eurosmart-new-hrom-33300002",
            "/smesitel-dlya-vanny-grohe-eurosmart-khrom-33300002/",
            "/catalog/smesiteli/smesitel_dlya_vanny_grohe_eurosmart_33300002/",
        )),
        ("Grohe Euroeco", "32743000", (
            "/c/smesitel-grohe-euroeco-32743000-dlia-vanny",
            "/smesitel-dlya-vanny-s-dushem-grohe-euroeco-32743000/",
            "/catalog/smesiteli/smesitel_dlya_vanny_grohe_euroeco_32743000/",
        )),
        ("Grohe Eurosmart Cosmopolitan", "32832000", (
            "/c/smesitel-dlya-vanny-s-dushevym-garniturom-grohe-eurosmart-cosmopolitan-hrom-32832000",
            "/smesitel-dlya-vanny-s-dushem-grohe-eurosmart-cosmopolitan-32832000/",
            "/catalog/smesiteli/smesitel_grohe_eurosmart_cosmopolitan_32832000_dlya_vanny_s_dushem/",
        )),
    )
    return [
        {"name": name, "sku": sku, "offers": [
            {"store": key, "url": check_url(key, "https://" + shop.hosts[0] + path)}
            for (key, shop), path in zip(STORES.items(), paths, strict=True)
        ]}
        for name, sku, paths in rows
    ]
