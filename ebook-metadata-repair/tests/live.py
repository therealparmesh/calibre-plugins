"""Network acceptance checks. Run with calibre-debug -e after installing the ZIP."""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase

from calibre.customize.ui import initialized_plugins
from calibre.db.legacy import LibraryDatabase
from calibre.ebooks.metadata.book.base import Metadata
from calibre_plugins.ebook_metadata_repair_calibre_plugin import repair, stores
from calibre_plugins.ebook_metadata_repair_calibre_plugin.covers import (
    choose_cover,
    picture,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from integration import epub

check = TestCase()


def check_store(rows, title, author):
    check.assertTrue(rows, f"No live record for {title}")
    record = next(r for r in rows if r.title == title and author in r.authors)
    check.assertTrue(record.pubdate and record.publisher, record)
    notes = []
    cover = picture(choose_cover(None, None, [record], Event(), notes))
    check.assertIsNotNone(cover, f"{record.source}: {notes}")
    print(
        f"{record.source} | {title} | {record.pubdate} | {record.publisher} | {cover.width} × {cover.height}",
        flush=True,
    )


check.assertTrue(any(p.name == "Ebook Metadata Repair" for p in initialized_plugins()))
check_store(stores.google("9781101658055"), "Dune", "Frank Herbert")
check_store(stores.barnes("9781736110591"), "Bitcoin Age", "Nik Bhatia")
check_store(stores.amazon("9781466802032"), "Three Parts Dead", "Max Gladstone")
check_store(
    stores.amazon("B0085UEQDO", by_isbn=False), "Three Parts Dead", "Max Gladstone"
)

with TemporaryDirectory() as folder:
    library = LibraryDatabase(folder)
    db = library.new_api
    try:
        mi = Metadata("Bitcoin Age", ["Nik Bhatia"])
        mi.set_identifiers({"isbn": "9781736110591"})
        book = db.create_book_entry(mi)
        db.add_format(book, "EPUB", epub())
        for pass_number in (1, 2):
            original, evidence = repair.prepare(db, book)
            notes = []
            changes = repair.plan(original, evidence, "merge", Event(), notes)
            fields = repair.apply(db, book, original, *changes)
            print(f"Live repair pass {pass_number}: {fields}, {notes}", flush=True)
            check.assertEqual(bool(fields), pass_number == 1, fields)
        check.assertEqual(db.field_for("publisher", book), "The Bitcoin Layer")
        check.assertEqual(
            db.field_for("pubdate", book).date().isoformat(), "2025-03-09"
        )
        check.assertIsNotNone(picture(db.cover(book)))
    finally:
        db.close()
