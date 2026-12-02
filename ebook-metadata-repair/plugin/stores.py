import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from calibre.utils.localization import canonicalize_lang
from calibre_plugins.ebook_metadata_repair_calibre_plugin.edition import asin, isbn
from lxml import etree, html

HOSTS = (
    "barnesandnoble.com",
    "bn.com",
    "shopify.com",
    "googleapis.com",
    "google.com",
    "googleusercontent.com",
    "amazon.com",
    "media-amazon.com",
    "images-amazon.com",
    "ssl-images-amazon.com",
)


def trusted(url):
    parts = urlsplit(url)
    host = parts.hostname or ""
    return parts.scheme == "https" and any(
        host == d or host.endswith("." + d) for d in HOSTS
    )


class Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not trusted(newurl):
            raise ValueError("unexpected store redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def preferences():
    from calibre.utils.config import JSONConfig

    return JSONConfig("plugins/ebook_metadata_repair")


def fetch(url, limit=7_000_000):
    if not trusted(url):
        raise ValueError("unexpected store URL")
    request = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; calibre ebook metadata repair)",
            "Accept-Language": "en-US,en;q=0.8",
        },
    )
    if url.startswith("https://www.googleapis.com/books/v1/"):
        key = preferences().get("google_key", "")
        if key:
            request.add_unredirected_header("X-Goog-Api-Key", key)
    with build_opener(Redirect()).open(request, timeout=10) as reply:
        data = reply.read(limit + 1)
    if len(data) > limit:
        raise ValueError("store response exceeds size limit")
    return data


@dataclass
class Record:
    source: str
    title: str
    authors: tuple = ()
    publisher: str = ""
    pubdate: str = ""
    language: str = ""
    series: str = ""
    number: float | None = None
    covers: list = field(default_factory=list)
    needs_ebook_evidence: bool = False
    listed_isbn: str = ""


SOURCE_ORDER = ("Google Books", "Amazon Kindle", "Barnes & Noble")


class StoreBusy(ValueError):
    """The Kindle browser is unavailable for this batch."""


class BatchSources:
    """One sequential repair batch shares identifier results and HTTP backoff."""

    def __init__(self):
        self.paused_hosts = {}
        self.kindle_pause = ""
        self.lookup = lru_cache(maxsize=128)(self._lookup)

    def download(self, url, limit=7_000_000):
        host = urlsplit(url).hostname
        if host in self.paused_hosts:
            raise HTTPError(
                url, self.paused_hosts[host], "request paused for this batch", {}, None
            )
        try:
            return fetch(url, limit)
        except HTTPError as err:
            if (
                err.code == 429
                or (host == "www.googleapis.com" and err.code in (401, 403))
                or (err.code == 503 and err.headers and err.headers.get("Retry-After"))
            ):
                self.paused_hosts[host] = err.code
            raise

    def _lookup(self, source, key, by_isbn):
        if source == "Google Books":
            return google(key, self.download)
        if source == "Barnes & Noble":
            return barnes(key, self.download)
        if self.kindle_pause:
            raise StoreBusy(self.kindle_pause)
        try:
            return amazon(key, by_isbn=by_isbn)
        except StoreBusy as err:
            self.kindle_pause = str(err)
            raise


def google(key, download=None):
    download = download or fetch
    if not preferences().get("google_key"):
        return google_feed(key, download)
    query = urlencode({"q": "isbn:" + key, "filter": "ebooks", "maxResults": 10})
    try:
        response = json.loads(
            download("https://www.googleapis.com/books/v1/volumes?" + query)
        )
    except HTTPError as err:
        if err.code not in (401, 403, 429, 500, 502, 503, 504):
            raise
        return google_feed(key, download)
    records = []
    for volume in response.get("items", []):
        info = volume["volumeInfo"]
        ids = {
            isbn(v["identifier"])
            for v in info.get("industryIdentifiers", [])
            if v["type"] in ("ISBN_10", "ISBN_13")
        }
        if ids - {""} != {key} or volume.get("saleInfo", {}).get("isEbook") is not True:
            continue
        images = info.get("imageLinks", {})
        cover = next(
            (
                images[k]
                for k in ("extraLarge", "large", "medium", "small", "thumbnail")
                if images.get(k)
            ),
            "",
        )
        covers = [cover.replace("http://", "https://", 1)] if cover else []
        if covers and re.fullmatch(r"[A-Za-z0-9_-]+", volume.get("id", "")):
            covers.insert(0, google_cover_url(volume["id"]))
        records.append(
            Record(
                "Google Books",
                info["title"],
                tuple(info.get("authors", [])),
                info.get("publisher", ""),
                info.get("publishedDate", ""),
                canonicalize_lang(info.get("language", "")) or "",
                covers=list(dict.fromkeys(covers)),
            )
        )
    return records


def google_cover_url(volume_id, zoom=0):
    return f"https://books.google.com/books/content?id={volume_id}&printsec=frontcover&img=1&zoom={zoom}"


def google_feed(key, download):
    # Calibre's Google provider uses this public feed and its volume details.
    # Search results can be fuzzy. Check the identifiers in the details.
    query = urlencode({"q": "isbn:" + key, "max-results": 5})
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    feed = etree.fromstring(
        download("https://books.google.com/books/feeds/volumes?" + query), parser
    )
    records = []
    for entry in feed.findall("{*}entry"):
        gid = entry.findtext("{*}id", "").rsplit("/", 1)[-1]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", gid):
            continue
        raw = download("https://www.google.com/books/feeds/volumes/" + gid)
        root = etree.fromstring(raw, parser)
        ids = [
            isbn(v.text[5:])
            for v in root.findall("{*}identifier")
            if (v.text or "").startswith("ISBN:")
        ]
        links = {
            n.get("rel", "").rsplit("/", 1)[-1]: n.get("href", "")
            for n in root.findall("{*}link")
        }
        buy = urlsplit(links.get("buylink", ""))
        if (
            set(ids) - {""} != {key}
            or buy.hostname != "play.google.com"
            or not buy.path.startswith("/store/books/")
        ):
            continue
        titles = [n.text for n in root.findall("{*}title") if n.text]
        authors = tuple(n.text for n in root.findall("{*}creator") if n.text)
        covers = (
            [google_cover_url(gid), google_cover_url(gid, 3)]
            if "thumbnail" in links
            else []
        )
        records.append(
            Record(
                "Google Books",
                titles[0],
                authors,
                root.findtext("{*}publisher", ""),
                root.findtext("{*}date", ""),
                canonicalize_lang(root.findtext("{*}language", "")) or "",
                covers=covers,
                needs_ebook_evidence=True,
            )
        )
    return records


def bn_product(doc, key):
    # React Router encodes the product as references into a flat table. Follow
    # only named fields of the product whose own EAN and format match.
    for script in doc.xpath(
        '//script[contains(text(),"streamController.enqueue")]/text()'
    ):
        arg = re.search(r'streamController\.enqueue\(("(?:\\.|[^"\\])*")\)', script)
        if not arg:
            continue
        payload = json.loads(arg[1])
        if not payload.startswith("["):
            continue
        table = json.loads(payload)

        def at(i, table=table):
            return table[i] if type(i) is int and 0 <= i < len(table) else None

        def fields(node):
            if not isinstance(node, dict):
                return {}
            return {
                at(int(k[1:])): at(i)
                for k, i in node.items()
                if re.fullmatch(r"_\d+", k)
            }

        def value(row, name):
            return fields(row.get(name)).get("value") or ""

        for obj in table:
            row = fields(obj)
            if (
                row.get("productType") != "eBook"
                or row.get("handle") != key
                or not row.get("vendor")
            ):
                continue
            if value(row, "ean") != key:
                continue
            authors = []
            number = None
            for ref in row.get("metafields") or []:
                meta = fields(at(ref))
                if meta.get("key") == "seriesNumber" and re.fullmatch(
                    r"\d+(?:\.\d+)?", str(meta.get("value"))
                ):
                    number = float(meta["value"])
                if meta.get("key") == "keyContributor":
                    people = json.loads(meta["value"])
                    authors = [
                        p["fullName"]
                        for p in people
                        if p.get("jobName") == "Author" and p.get("fullName")
                    ]
            return Record(
                "Barnes & Noble",
                row["title"],
                tuple(authors),
                row["vendor"],
                value(row, "publicationDate")[:10],
                canonicalize_lang(value(row, "language")) or "",
                value(row, "seriesTitle"),
                number,
            )
    return None


def barnes(key, download=None):
    download = download or fetch
    try:
        raw = download("https://www.barnesandnoble.com/w/?ean=" + key)
    except HTTPError as err:
        if err.code == 404:
            return []
        raise
    doc = html.fromstring(raw)
    record = bn_product(doc, key)
    saw_variants = False
    for script in doc.xpath('//script[@type="application/ld+json"]/text()'):
        try:
            data = json.loads(script)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        for group in data.get("@graph", [data]):
            for item in group.get("hasVariant", []):
                saw_variants = True
                if (
                    item.get("sku") != key
                    or item.get("bookFormat", "").split("/")[-1].lower() != "ebook"
                ):
                    continue
                record = record or Record("Barnes & Noble", item["name"])
                if isinstance(item.get("image"), str):
                    record.covers = [item["image"]]
                return [record]
    if record:
        return [record]
    if not saw_variants:
        raise ValueError("could not read the B&N edition listing")
    return []


def words(node):
    return " ".join(
        " ".join(node.itertext()).replace("\u200e", "").replace("\u200f", "").split()
    )


def amazon_detail(data, kindle_id, ebook_isbn):
    doc = html.fromstring(data)
    page_ids = doc.xpath('//input[@id="ASIN"]/@value|//input[@name="ASIN"]/@value')
    if set(page_ids) != {kindle_id}:
        return []
    format_nodes = doc.xpath(
        '//*[@id="productSubtitle" or @id="binding"] | '
        '//*[@id="formats" or @id="tmmSwatches"]//*['
        'contains(concat(" ",normalize-space(@class)," ")," selected ") or '
        'contains(concat(" ",normalize-space(@class)," ")," a-button-selected ")]'
    )
    details = {}
    for node in doc.xpath(
        '//*[@id="detailBullets_feature_div"]//li | //table[contains(@id,"productDetails")]//tr'
    ):
        chunks = [x.strip(" :\n\t\u200e\u200f") for x in node.itertext()]
        chunks = [x for x in chunks if x]
        if len(chunks) >= 2:
            details[chunks[0].lower()] = " ".join(chunks[1:])
    for node in doc.xpath("//*[@data-rpi-attribute-name]"):
        label = node.xpath('.//*[contains(@class,"rpi-attribute-label")]')
        val = node.xpath('.//*[contains(@class,"rpi-attribute-value")]')
        if label and val:
            details[words(label[0]).lower()] = words(val[0])
    if not (
        any("kindle" in words(n).lower() for n in format_nodes)
        or "text-to-speech" in details
        or "enhanced typesetting" in details
    ):
        return []
    product_isbns = {
        isbn(v) for k, v in details.items() if k in ("isbn-13", "isbn-10", "isbn")
    } - {""}
    if ebook_isbn and product_isbns != {ebook_isbn}:
        return []
    titles = doc.xpath('//*[@id="productTitle"]')
    if not titles:
        return []
    authors = []
    for block in doc.xpath(
        '//*[@id="bylineInfo"]//*[contains(concat(" ",normalize-space(@class)," ")," author ")]'
    ):
        if "(Author)" in words(block) or not block.xpath(
            './/*[contains(@class,"contribution")]'
        ):
            names = block.xpath(".//a[1]")
            if names:
                authors.append(words(names[0]))
    date = details.get("publication date", "")
    try:
        date = datetime.strptime(date, "%B %d, %Y").date().isoformat()
    except ValueError:
        pass
    series = ""
    number = None
    for node in doc.xpath(
        '//*[@id="seriesBulletWidget_feature_div" or @id="rpi-attribute-book_details-series"]'
    ):
        match = re.search(
            r"\bBook\s+(\d+(?:\.\d+)?)\s+of\s+\d+\s*:\s*(.+)",
            words(node),
            re.IGNORECASE,
        )
        if match:
            number, series = float(match[1]), match[2].strip()
    covers = [
        "https://ec2.images-amazon.com/images/P/" + kindle_id + ".01.MAIN._SCRM_.jpg"
    ]
    covers += doc.xpath(
        '//*[@id="landingImage" or @id="ebooksImgBlkFront"]/@data-old-hires'
    )
    covers += doc.xpath('//*[@id="ebooksImgBlkFront"]/@src')
    title = words(titles[0])
    if series and number is not None:
        suffix = f" ({series} Book {number:g})"
        if title.casefold().endswith(suffix.casefold()):
            title = title[: -len(suffix)]
    return [
        Record(
            "Amazon Kindle",
            title,
            tuple(dict.fromkeys(authors)),
            details.get("publisher", ""),
            date,
            canonicalize_lang(details.get("language", "")) or "",
            series,
            number,
            list(dict.fromkeys(u for u in covers if trusted(u))),
            listed_isbn=next(iter(product_isbns)) if len(product_isbns) == 1 else "",
        )
    ]


def amazon(key, by_isbn=True):
    from calibre.web.automate.metadata import BrowserFailed, run_in_browser

    # Use the same maintained browser worker as calibre's Amazon source. An
    # ISBN search must still prove its ISBN on the selected Kindle detail page.
    if by_isbn:
        operation = "search"
        args = {
            "site": "www.amazon.com",
            "domain": "com",
            "query": key,
            "department": "digital-text",
            "max_results": 3,
            "prefer_kindle": True,
        }
    else:
        operation = "details"
        args = {"urls": ["https://www.amazon.com/dp/" + key]}
    try:
        response = run_in_browser("amazon", operation, args, timeout=120)
    except BrowserFailed as err:
        reason = str(err).partition("\n")[0]
        raise StoreBusy(f"Kindle browser paused for this batch ({reason})") from err
    if response.get("error"):
        if response.get("kind") == "captcha":
            raise StoreBusy("Amazon requested a challenge; paused for this batch")
        raise ValueError(response["error"])
    matches = []
    errors = []
    for detail in response.get("details", []):
        if detail.get("error"):
            errors.append(detail["error"])
            continue
        url = urlsplit(detail["url"])
        match = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:/|$)", url.path)
        if url.hostname != "www.amazon.com" or not match or not asin(match[1]):
            continue
        if by_isbn or match[1] == key:
            matches.extend(
                amazon_detail(detail["html"], match[1], key if by_isbn else "")
            )
    if errors and not matches:
        raise ValueError(errors[0])
    return matches
