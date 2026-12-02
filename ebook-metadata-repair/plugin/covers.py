from hashlib import md5
from http.client import HTTPException
from io import BytesIO
from math import sqrt

from calibre.ebooks.metadata.sources.google import GoogleBooks
from calibre_plugins.ebook_metadata_repair_calibre_plugin.stores import (
    SOURCE_ORDER,
    fetch,
)
from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageStat


class Picture:
    def __init__(self, data):
        with Image.open(BytesIO(data)) as source:
            w, h = source.size
            if w * h > 24_000_000 or (min(w, h) >= 600 and not 0.38 <= w / h <= 1.05):
                raise Image.DecompressionBombError("outside cover comparison limits")
            if w < 70 or h < 100 or not 0.38 <= w / h <= 1.05:
                raise ValueError("unexpected cover dimensions")
            rgb = ImageOps.exif_transpose(source).convert("RGB")
        self.width, self.height = rgb.size
        self.thumb = rgb.resize((32, 48), Image.Resampling.LANCZOS)
        if max(ImageStat.Stat(self.thumb).stddev) < 10:
            raise ValueError("blank cover")
        sample = ImageOps.grayscale(rgb).resize((192, 288), Image.Resampling.LANCZOS)
        edges = sample.filter(ImageFilter.FIND_EDGES).crop((2, 2, 190, 286))
        self.edges = ImageStat.Stat(edges).mean[0]
        self.data = data

    def matches(self, other):
        diff = ImageStat.Stat(ImageChops.difference(self.thumb, other.thumb))
        return (
            sqrt(sum(x * x for x in diff.rms) / 3) < 22
            and abs(self.width / self.height - other.width / other.height) < 0.075
        )

    @property
    def good(self):
        return self.width >= 600 and self.height >= 800 and self.edges >= 7


def picture(data):
    try:
        return Picture(data) if data else None
    except (ValueError, OSError):
        return None


def choose_cover(current, embedded, records, stop, notes, download=None):
    download = download or fetch
    try:
        old = picture(current)
    except Image.DecompressionBombError:
        notes.append("Existing cover exceeds comparison limits; kept it")
        return None
    try:
        inside = picture(embedded)
    except Image.DecompressionBombError:
        inside = None
    options = []
    for record in records:
        for url in record.covers:
            if stop.is_set():
                return None
            try:
                data = download(url, 12_000_000)
                if (
                    record.source == "Google Books"
                    and md5(data).hexdigest() in GoogleBooks.DUMMY_IMAGE_MD5
                ):
                    continue
                candidate = picture(data)
            except (
                OSError,
                ValueError,
                HTTPException,
                Image.DecompressionBombError,
            ) as err:
                notes.append(f"{record.source} cover unavailable ({err})")
                continue
            if candidate and candidate.width >= 240 and candidate.height >= 350:
                if old and old.good and old.matches(candidate):
                    return None
                options.append((record.source, candidate))
    if not options:
        notes.append("No verified replacement cover available")
        return None
    # When stores show different artwork, use the embedded or library art
    # as a tie-breaker. When both agree on different versions, keep the library copy.
    for ref in (old, inside):
        same = [(src, pic) for src, pic in options if ref and ref.matches(pic)]
        if same:
            options = same
            break
    reference = options[0][1]
    if any(not reference.matches(pic) for _, pic in options):
        notes.append("Cover artwork differs across listings")
        return None
    if old and old.matches(reference):
        options = [
            (source, p)
            for source, p in options
            if p.width > old.width
            and p.height > old.height
            and p.edges >= old.edges * 0.85
        ]
        if not options:
            return None
    elif old or (inside and not inside.matches(reference)):
        corroborated = (inside and inside.matches(reference)) or len(
            {s for s, _ in options}
        ) >= 2
        options = [(source, p) for source, p in options if p.good]
        if not corroborated or not options:
            notes.append("Existing artwork differs; replacement unconfirmed")
            return None
    _, best = max(
        options,
        key=lambda item: (
            item[1].good,
            -SOURCE_ORDER.index(item[0]),
            item[1].width * item[1].height,
        ),
    )
    return best.data
