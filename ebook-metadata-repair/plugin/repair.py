import re
from datetime import UTC, date, datetime
from itertools import groupby
from operator import attrgetter
from pathlib import Path

from calibre.ebooks.metadata import title_sort
from calibre.ebooks.metadata.book.base import Metadata
from calibre.ebooks.metadata.mobi import get_metadata as kindle_metadata
from calibre.utils.date import UNDEFINED_DATE
from calibre_plugins.ebook_metadata_repair_calibre_plugin import stores
from calibre_plugins.ebook_metadata_repair_calibre_plugin.covers import choose_cover
from calibre_plugins.ebook_metadata_repair_calibre_plugin.edition import (
    Evidence,
    epub_evidence,
    kindle_key,
    norm,
)

FIELDS = (
    "uuid",
    "last_modified",
    "title",
    "authors",
    "sort",
    "author_sort",
    "publisher",
    "pubdate",
    "languages",
    "series",
    "series_index",
    "identifiers",
    "comments",
    "tags",
    "rating",
)


def state(db, book):
    if not db.has_id(book):
        raise ValueError("book was removed")
    values = {f: db.field_for(f, book) for f in FIELDS}
    values["cover"] = db.cover(book) or b""
    files = {}
    for fmt in db.formats(book):
        meta = db.format_metadata(book, fmt, allow_cache=False)
        files[fmt] = (meta.get("size"), meta.get("mtime"))
    values["files"] = files
    return values


def prepare(db, book):
    with db.read_lock:
        original = state(db, book)
        evidence = Evidence()
        for fmt in ("EPUB", "KEPUB", "AZW3", "AZW", "MOBI"):
            if fmt not in original["files"]:
                continue
            part = Evidence()
            with Path(db.format_abspath(book, fmt)).open("rb") as stream:
                if fmt in ("EPUB", "KEPUB"):
                    epub_evidence(stream, part)
                else:
                    mi = kindle_metadata(stream)
                    part.cover = mi.cover_data[1] or b""
                    part.add_ids(mi.get_identifiers())
                    part.title, part.authors = mi.title, mi.authors
            if not identity_agrees(part, evidence.title, evidence.authors):
                raise ValueError(f"{fmt} conflicts with another library format")
            if known(part.title) and (
                not known(evidence.title) or len(part.title) > len(evidence.title)
            ):
                evidence.title = part.title
            if not any(known(a) for a in evidence.authors):
                evidence.authors = part.authors or []
            evidence.cover = evidence.cover or part.cover
            evidence.labelled.update(part.labelled)
            evidence.isbns.update(part.isbns)
            evidence.asins.update(part.asins)
        evidence.add_ids(original["identifiers"])
    return original, evidence


def known(value):
    return bool(value and norm(value) not in ("", "unknown"))


def identity_agrees(record, title, authors):
    if known(title) and known(record.title) and norm(title) != norm(record.title):
        # A retailer can omit the subtitle. Two different explicit subtitles
        # can identify different books by the same author.
        left = re.split(r":|\s[–—]\s", title, maxsplit=1)
        right = re.split(r":|\s[–—]\s", record.title, maxsplit=1)
        if norm(left[0]) != norm(right[0]):
            return False
        if len(left) == len(right) == 2 and norm(left[1]) != norm(right[1]):
            return False

    def names(values):
        return {tuple(sorted(norm(a).split())) for a in values or () if known(a)}

    local, store = names(authors), names(record.authors)
    return not local or not store or not local.isdisjoint(store)


def resolve(original, evidence, stop, notes, sources):
    if len(evidence.labelled) > 1:
        raise ValueError("multiple ebook ISBNs on the copyright pages")
    candidates = evidence.labelled or evidence.isbns
    if len(candidates) > 3:
        raise ValueError("too many possible ISBNs")
    complete = True
    title = evidence.title if known(evidence.title) else original["title"]
    authors = [a for a in evidence.authors if known(a)] or original["authors"]

    def query(key, names, by_isbn=True):
        nonlocal complete
        matches = []
        for name in names:
            if stop.is_set():
                return []
            try:
                rows = sources.lookup(name, key, by_isbn)
            except Exception as err:  # noqa: BLE001 - a broken source must not stop the others
                complete = False
                notes.append(f"{name} unavailable ({err})")
                continue
            verified = [
                r for r in rows if known(r.title) and identity_agrees(r, title, authors)
            ]
            if len(verified) != len(rows):
                complete = False
                notes.append(f"{name} edition conflicts with the book title or authors")
            if not rows:
                notes.append(f"{name}: no exact ebook match")
            matches.extend(verified)
        return matches

    found = []
    for key in sorted(candidates):
        rows = query(key, stores.SOURCE_ORDER)
        if rows and (
            key in evidence.labelled or any(not r.needs_ebook_evidence for r in rows)
        ):
            found.append(({"isbn": key}, rows))
    if len(found) > 1 or (found and len(candidates) > 1 and not complete):
        raise ValueError("ambiguous ebook ISBNs")
    if (
        not found
        and not evidence.labelled
        and len(evidence.asins) == 1
        and (not candidates or complete)
    ):
        key = next(iter(evidence.asins))
        rows = query(key, ["Amazon Kindle"], by_isbn=False)
        if rows:
            identifier = {"amazon": key}
            linked = {r.listed_isbn for r in rows if r.listed_isbn}
            if len(linked) == 1:
                candidate = next(iter(linked))
                confirmations = query(candidate, ["Google Books", "Barnes & Noble"])
                if confirmations:
                    identifier = {"isbn": candidate}
                    rows.extend(confirmations)
            found.append((identifier, rows))
    if not found:
        raise ValueError("no verified ebook edition")
    identifier, rows = found[0]
    rows.sort(key=lambda r: stores.SOURCE_ORDER.index(r.source))
    return identifier, rows, complete and all(r.publisher or r.pubdate for r in rows)


def field_key(field, value):
    if isinstance(value, tuple):
        return tuple(norm(a) for a in value)
    if field == "series":
        return norm(value).removesuffix(" series")
    return norm(str(value))


def preferred(rows, field, notes):
    """Choose the first source with one unambiguous value, in priority order."""
    candidates = [r for r in rows if getattr(r, field) not in (None, "", ())]
    for source, group in groupby(candidates, key=attrgetter("source")):
        values = [getattr(r, field) for r in group]
        keys = {field_key(field, v) for v in values}
        if len(keys) != 1:
            notes.append(f"{source} has conflicting {field} values")
            continue
        if any(field_key(field, getattr(r, field)) not in keys for r in candidates):
            notes.append(f"Listings disagree on {field}; used {source}")
        return values[0], False
    return None, bool(candidates)


def publication_day(rows, notes):
    # A less precise date can be refined by a lower-ranked source.
    prefix = ""
    for source, group in groupby(rows, key=attrgetter("source")):
        dates = {r.pubdate for r in group}
        full = max(dates, key=len)
        if not re.fullmatch(r"\d{4}(?:-\d{2})?(?:-\d{2})?", full):
            notes.append(f"{source} supplied an invalid ebook publication date")
            continue
        try:
            day = date.fromisoformat((full + "-01-01")[:10])
        except ValueError:
            notes.append(f"{source} supplied an invalid ebook publication date")
            continue
        if not all(v in (full, full[:7], full[:4]) for v in dates):
            notes.append(f"{source} has conflicting ebook publication dates")
            continue
        if prefix.startswith(full):
            continue
        if not full.startswith(prefix):
            notes.append(f"{source} date disagrees with the higher-ranked listing")
            continue
        if len(full) == 10:
            if any(r.pubdate and not full.startswith(r.pubdate) for r in rows):
                notes.append(f"Store publication dates differ; used {source} ({full})")
            return day
        prefix = full
    notes.append("Ebook publication day unresolved")
    return None


def plan(original, evidence, mode, stop, notes, sources=None):
    sources = sources or stores.BatchSources()
    identifier, rows, complete = resolve(original, evidence, stop, notes, sources)
    updates = {}
    wipe = mode == "wipe"
    for column, field, empty in [
        ("title", "title", None),
        ("authors", "authors", None),
        ("publisher", "publisher", None),
        ("languages", "language", ()),
        ("series", "series", None),
    ]:
        value, conflict = preferred(rows, field, notes)
        if value:
            updates[column] = (value,) if column == "languages" else value
        elif wipe and complete and not conflict and column not in ("title", "authors"):
            updates[column] = empty
    if updates.get("series"):
        same_series = [
            r
            for r in rows
            if r.series
            and field_key("series", r.series) == field_key("series", updates["series"])
        ]
        number, _ = preferred(same_series, "number", notes)
        if number is not None:
            updates["series_index"] = number
        elif updates["series"] != original["series"]:
            updates.pop("series")
            notes.append("Series position unconfirmed; calibre requires a number")
    if "series" in updates and not updates["series"]:
        updates["series_index"] = 1.0
    dated = [r for r in rows if r.pubdate]
    if dated:
        day = publication_day(dated, notes)
        if day and (not original["pubdate"] or day != original["pubdate"].date()):
            updates["pubdate"] = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
    elif wipe and complete:
        updates["pubdate"] = UNDEFINED_DATE
    ids = (
        {}
        if wipe
        else {
            k: v
            for k, v in original["identifiers"].items()
            if k != "isbn" and not kindle_key(k)
        }
    )
    updates["identifiers"] = {**ids, **identifier}
    if wipe:
        updates.update(comments=None, rating=None, tags=())
    language = updates.get("languages", original["languages"])
    updates["sort"] = title_sort(
        updates.get("title", original["title"]), lang=next(iter(language or ()), None)
    )
    cover = choose_cover(
        original["cover"], evidence.cover, rows, stop, notes, sources.download
    )
    return {k: v for k, v in updates.items() if original[k] != v}, cover


class RecoveryError(RuntimeError):
    """An underlying storage error prevented restoration of a book."""


def apply(db, book, original, updates, cover):
    # The comparison and writes share calibre's reentrant writer lock. Network
    # work never holds this lock. Case changes must not rename shared entities.
    with db.write_lock:
        if state(db, book) != original:
            raise ValueError("book changed during lookup; skipped")
        updates = dict(updates)
        author_sort = db.author_sort_from_authors(
            updates.get("authors", original["authors"])
        )
        if author_sort != original["author_sort"] or "authors" in updates:
            updates["author_sort"] = author_sort
        if "title" in updates:
            updates.setdefault("sort", original["sort"])
        if not updates and not cover:
            return []
        attempted = []
        try:
            # Title/author writes may move files. Finish the filesystem work
            # before committing destructive metadata clears in one transaction.
            for key in ("title", "authors"):
                if key in updates:
                    attempted.append(key)
                    db.set_field(key, {book: updates[key]}, allow_case_change=False)
            if cover:
                attempted.append("cover")
                db.set_cover({book: cover})
            fields = updates.keys() - {"title", "authors"}
            if fields:
                patch = Metadata(None)
                # With force_changes, calibre also writes these default fields.
                # Supply their actual values even when the user chose Merge.
                values = original | updates
                patch.set_identifiers(values["identifiers"])
                patch.tags = values["tags"]
                patch.languages = values["languages"]
                patch.author_sort = values["author_sort"]
                for key in fields - {"tags", "identifiers", "languages", "author_sort"}:
                    value = values[key]
                    if value is None:
                        value = 0 if key == "rating" else ""
                    setattr(patch, "title_sort" if key == "sort" else key, value)
                attempted.extend(fields)
                db.set_metadata(
                    book, patch, force_changes=True, set_title=False, set_authors=False
                )
        except Exception as err:
            # Title, authors and series setters can also update dependent fields.
            restore = list(dict.fromkeys(attempted))
            for key, dependent in [
                ("title", "sort"),
                ("authors", "author_sort"),
                ("series", "series_index"),
            ]:
                if key in attempted:
                    if dependent in restore:
                        restore.remove(dependent)
                    restore.append(dependent)
            failures = []
            for key in restore:
                try:
                    if key == "cover":
                        if (db.cover(book) or b"") != original[key]:
                            db.set_cover({book: original[key] or None})
                    elif (
                        key in ("title", "authors")
                        or db.field_for(key, book) != original[key]
                    ):
                        db.set_field(
                            key, {book: original[key]}, allow_case_change=False
                        )
                except Exception as rollback_error:  # noqa: BLE001 - attempt every remaining field
                    failures.append(f"{key}: {rollback_error}")
            if failures:
                raise RecoveryError(
                    f"{err}. Could not restore " + ", ".join(failures)
                ) from err
            raise RuntimeError(
                f"write failed; previous values restored ({err})"
            ) from err
        changed = [key for key in updates if db.field_for(key, book) != original[key]]
    return changed + (["cover"] if cover else [])
