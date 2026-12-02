import posixpath
import re
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import unquote
from zipfile import ZipFile

from calibre.ebooks.metadata import check_isbn, normalize_isbn
from lxml import etree, html


def isbn(value):
    s = re.sub(r"[\s-]", "", str(value or "").strip().upper().removeprefix("URN:ISBN:"))
    if not re.fullmatch(r"(?:[0-9]{9}[0-9X]|97[89][0-9]{10})", s) or not check_isbn(s):
        return ""
    return normalize_isbn(s)


def asin(value):
    s = str(value or "").upper().strip()
    return s if re.fullmatch(r"B[A-Z0-9]{9}", s) else ""


def kindle_key(key):
    return key in ("asin", "mobi-asin", "amazon") or key.startswith("amazon_")


def norm(s):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", s).casefold()))


@dataclass
class Evidence:
    labelled: set = field(default_factory=set)
    isbns: set = field(default_factory=set)
    asins: set = field(default_factory=set)
    title: str = ""
    authors: list = field(default_factory=list)
    cover: bytes = b""

    def add_ids(self, ids):
        for key, value in ids.items():
            if key == "isbn" and (number := isbn(value)):
                self.isbns.add(number)
            elif kindle_key(key) and (code := asin(value)):
                self.asins.add(code)


NUMBER = r"(?:97[89][ -]?)?(?:[0-9][ -]?){9}[0-9Xx](?![ -]?[0-9])"
DIGITAL = r"(?:e[\s-]?book|e[\s-]?pub|digital|electronic|kindle)"
LABELS = [
    re.compile(r"\be[- ]?ISBN(?:-1[03])?\s*[:#]?\s*(" + NUMBER + ")", re.IGNORECASE),
    re.compile(
        r"\b"
        + DIGITAL
        + r"(?:\s+(?:edition|format))?\s*[:(]?\s*(?:ISBN(?:-1[03])?)?\s*[):#-]*\s*("
        + NUMBER
        + ")",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:ISBN(?:-1[03])?\s*[:#]?\s*)?("
        + NUMBER
        + r")\s*\(\s*"
        + DIGITAL
        + r"\s*\)",
        re.IGNORECASE,
    ),
]


def epub_evidence(stream, evidence):
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with ZipFile(stream) as archive:

        def read(name, limit):
            info = archive.getinfo(name)
            if info.file_size > limit:
                return b""
            with archive.open(info) as entry:
                data = entry.read(limit + 1)
                return data if len(data) <= limit else b""

        container = etree.fromstring(read("META-INF/container.xml", 256_000), parser)
        opf_name = container.xpath('//*[local-name()="rootfile"]/@full-path')[0]
        opf = etree.fromstring(read(opf_name, 2_000_000), parser)
        metadata = opf.xpath('//*[local-name()="metadata"]')[0]

        def values(tag):
            return [
                s.strip()
                for s in metadata.xpath("./*[local-name()=$tag]/text()", tag=tag)
                if s.strip()
            ]

        evidence.title = next(iter(values("title")), "")
        evidence.authors = values("creator")
        for node in metadata.xpath('./*[local-name()="identifier"]'):
            if number := isbn(node.text):
                evidence.isbns.add(number)
            scheme = node.get("{http://www.idpf.org/2007/opf}scheme", "").casefold()
            if kindle_key(scheme) and (code := asin(node.text)):
                evidence.asins.add(code)
        cover_ids = metadata.xpath('./*[@name="cover"]/@content')
        items = {}
        for item in opf.xpath('//*[local-name()="manifest"]/*[@href]'):
            href = unquote(item.get("href").split("#")[0])
            path = posixpath.normpath(posixpath.join(posixpath.dirname(opf_name), href))
            items[item.get("id")] = path
            is_cover = (
                "cover-image" in item.get("properties", "").split()
                or item.get("id") in cover_ids
            )
            if (
                is_cover
                and item.get("media-type", "").startswith("image/")
                and path in archive.NameToInfo
            ):
                evidence.cover = read(path, 12_000_000)
        spine = opf.xpath('//*[local-name()="spine"]/*/@idref')
        paths = [
            p
            for p in items.values()
            if re.search(r"copyright|colophon|imprint", p, re.IGNORECASE)
        ]
        paths += [items[key] for key in spine[:8] if key in items]
        for path in list(dict.fromkeys(paths))[:16]:
            if path not in archive.NameToInfo or not path.lower().endswith(
                (".htm", ".html", ".xhtml", ".xml")
            ):
                continue
            data = read(path, 512_000)
            if not data:
                continue
            doc = html.fromstring(data)
            for block in doc.xpath("//p|//li|//td|//div[not(div or p)]|//body[not(*)]"):
                line = " ".join(" ".join(block.itertext()).split())
                for pattern in LABELS:
                    evidence.labelled.update(
                        filter(None, (isbn(v) for v in pattern.findall(line)))
                    )
