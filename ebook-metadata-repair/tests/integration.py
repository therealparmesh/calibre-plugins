"""Run against the installed ZIP with calibre-debug in an isolated config."""

import json
import sqlite3
import subprocess
import tempfile
import unittest
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import ANY, Mock, patch
from zipfile import ZipFile

from calibre.customize.ui import initialized_plugins
from calibre.db.legacy import LibraryDatabase
from calibre.debug import get_debug_executable
from calibre.ebooks.metadata.book.base import Metadata
from calibre.gui2 import Application
from calibre_plugins.ebook_metadata_repair_calibre_plugin import (
    action,
    covers,
    repair,
    stores,
)
from calibre_plugins.ebook_metadata_repair_calibre_plugin.action import RepairAction
from calibre_plugins.ebook_metadata_repair_calibre_plugin.edition import Evidence
from PIL import Image, ImageDraw
from qt.core import QMainWindow, QTimer

ISBN = "9781736110591"
PRINT = "9781736110577"
ASIN = "B012345678"


def epub(title="Bitcoin Age", labelled=ISBN):
    data = BytesIO()
    with ZipFile(data, "w") as z:
        z.writestr(
            "META-INF/container.xml",
            '<container><rootfile full-path="book.opf"/></container>',
        )
        z.writestr(
            "book.opf",
            f"""<package><metadata><!-- Edition details --><title>{title}</title><creator>Nik Bhatia</creator>
            <identifier>{PRINT}</identifier></metadata><manifest><item id="c" href="copyright.xhtml"/>
            </manifest><spine><itemref idref="c"/></spine></package>""",
        )
        z.writestr(
            "copyright.xhtml",
            f"<html><p>Hardcover ISBN: {PRINT}</p><p>eBook ISBN: {labelled}</p></html>",
        )
    data.seek(0)
    return data


def artwork(color, side):
    im = Image.new("RGB", (side, side * 3 // 2), color)
    d = ImageDraw.Draw(im)
    for i in range(0, side, max(1, side // 42)):
        d.line((i, 0, 0, (side - i) * 1.5), fill="white", width=max(2, side // 90))
    out = BytesIO()
    im.save(out, format="JPEG")
    return out.getvalue()


class RepairTest(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.legacy = LibraryDatabase(self.tmp)
        self.db = self.legacy.new_api
        self.addCleanup(self.db.close)
        mi = Metadata("Imported Title", ["N. Bhatia"])
        mi.set_identifiers({"isbn": PRINT, "amazon": ASIN, "custom": "123"})
        mi.comments, mi.tags, mi.rating = "my note", ["mine"], 6
        self.book = self.db.create_book_entry(mi)
        self.db.add_format(self.book, "EPUB", epub())
        self.row = stores.Record(
            "Barnes & Noble",
            "Bitcoin Age",
            ("Nik Bhatia",),
            "The Bitcoin Layer",
            "2025-03-17",
            "eng",
        )
        self.bn = self.enterContext(
            patch.object(stores, "barnes", return_value=[self.row])
        )
        self.google = self.enterContext(patch.object(stores, "google", return_value=[]))
        self.amazon = self.enterContext(patch.object(stores, "amazon", return_value=[]))
        self.stop = Event()
        self.sources = stores.BatchSources()

    def prepare(self, mode):
        original, evidence = repair.prepare(self.db, self.book)
        notes = []
        change = repair.plan(original, evidence, mode, self.stop, notes, self.sources)
        return original, change

    def run_repair(self, mode):
        original, change = self.prepare(mode)
        return repair.apply(self.db, self.book, original, *change)

    def test_install_merge_repeat_and_file_integrity(self):
        self.assertTrue(any(p.name == RepairAction.name for p in initialized_plugins()))
        old = self.db.format_hash(self.book, "EPUB")
        timestamp = self.db.field_for("timestamp", self.book)
        self.run_repair("merge")
        self.bn.assert_called_once_with(ISBN, ANY)
        self.google.assert_called_once_with(ISBN, ANY)
        self.amazon.assert_called_once_with(ISBN, by_isbn=True)
        mi = self.db.get_metadata(self.book)
        self.assertEqual(
            (mi.title, mi.authors, mi.author_sort, mi.title_sort),
            ("Bitcoin Age", ["Nik Bhatia"], "Bhatia, Nik", "Bitcoin Age"),
        )
        self.assertEqual(mi.get_identifiers(), {"isbn": ISBN, "custom": "123"})
        self.assertEqual((mi.comments, mi.tags, mi.rating), ("my note", ["mine"], 6))
        self.assertEqual(
            (mi.publisher, str(mi.pubdate.date()), mi.languages),
            ("The Bitcoin Layer", "2025-03-17", ["eng"]),
        )
        self.assertEqual(self.run_repair("merge"), [])
        self.assertEqual(old, self.db.format_hash(self.book, "EPUB"))
        self.assertEqual(timestamp, self.db.field_for("timestamp", self.book))

    def test_wipe_idempotent(self):
        self.db.set_field("series", {self.book: "Old series"})
        self.run_repair("wipe")
        mi = self.db.get_metadata(self.book)
        self.assertFalse(mi.comments or mi.rating or mi.tags or mi.series)
        self.assertEqual(mi.get_identifiers(), {"isbn": ISBN})
        self.assertEqual(self.run_repair("wipe"), [])

    def test_wipe_rejected_when_unverified(self):
        self.bn.return_value = []
        before = repair.state(self.db, self.book)
        with self.assertRaisesRegex(ValueError, "no verified"):
            self.run_repair("wipe")
        self.assertEqual(before, repair.state(self.db, self.book))

    def test_concurrent_edit(self):
        original, change = self.prepare("wipe")
        self.db.set_field("comments", {self.book: "typed during lookup"})
        with self.assertRaisesRegex(ValueError, "changed"):
            repair.apply(self.db, self.book, original, *change)
        self.assertEqual(
            self.db.field_for("comments", self.book), "typed during lookup"
        )

    def test_concurrent_cover_and_removal(self):
        original, change = self.prepare("merge")
        self.db.set_cover({self.book: artwork("navy", 700)})
        with self.assertRaisesRegex(ValueError, "changed"):
            repair.apply(self.db, self.book, original, *change)
        self.db.remove_books({self.book})
        with self.assertRaisesRegex(ValueError, "removed"):
            repair.apply(self.db, self.book, original, *change)

    def test_rollback_after_write(self):
        original, change = self.prepare("wipe")
        old_hash = self.db.format_hash(self.book, "EPUB")
        setter = self.db._set_field

        def failing(key, values, **kwargs):
            result = setter(key, values, **kwargs)
            if key == "tags" and not values[self.book]:
                raise OSError("simulated write failure")
            return result

        with (
            patch.object(self.db, "_set_field", side_effect=failing),
            self.assertRaisesRegex(RuntimeError, "restored"),
        ):
            repair.apply(self.db, self.book, original, *change)
        after = repair.state(self.db, self.book)
        for key in original.keys() - {"last_modified"}:
            self.assertEqual(after[key], original[key], key)
        self.assertEqual(old_hash, self.db.format_hash(self.book, "EPUB"))
        self.run_repair("wipe")

    def test_wipe_transaction_survives_process_exit(self):
        # Kill a separate calibre process inside its field transaction, then
        # reopen the library in a fresh cache and inspect the actual files.
        folder = self.enterContext(tempfile.TemporaryDirectory())
        library = LibraryDatabase(folder)
        db = library.new_api
        mi = Metadata("Crash fixture", ["Fixture Author"])
        mi.comments, mi.tags, mi.rating = "Private note", ["Mine"], 8
        mi.set_identifiers({"custom": "saved"})
        book = db.create_book_entry(mi)
        db.add_format(book, "EPUB", epub())
        old_hash = db.format_hash(book, "EPUB")
        db.close()
        script = f"""
import os
from calibre.customize.ui import initialized_plugins
from calibre.db.legacy import LibraryDatabase
from calibre_plugins.ebook_metadata_repair_calibre_plugin import repair
db = LibraryDatabase({folder!r}).new_api
before = repair.state(db, {book})
setter = db._set_field
def stop_after_clear(name, values, setter=setter, exit_process=os._exit, **kwargs):
    changed = setter(name, values, **kwargs)
    if name == 'comments':
        exit_process(73)
    return changed
db._set_field = stop_after_clear
repair.apply(db, {book}, before, dict(rating=None, tags=(), comments=None, identifiers={{'isbn': {ISBN!r}}}), None)
"""
        process = subprocess.run(
            [*get_debug_executable(), "-c", script],
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            process.returncode, 73, process.stderr.decode(errors="replace")
        )
        reopened = LibraryDatabase(folder)
        db = reopened.new_api
        self.addCleanup(db.close)
        result = db.get_metadata(book)
        self.assertEqual(
            (result.comments, result.tags, result.rating), ("Private note", ["Mine"], 8)
        )
        self.assertEqual(result.get_identifiers(), {"custom": "saved"})
        self.assertEqual(db.format_hash(book, "EPUB"), old_hash)
        con = sqlite3.connect(
            (Path(folder) / "metadata.db").as_uri() + "?mode=ro", uri=True
        )
        try:
            self.assertEqual(
                con.execute("PRAGMA integrity_check").fetchall(), [("ok",)]
            )
        finally:
            con.close()

    def test_source_failure_preserves_unresolved_field(self):
        self.db.set_field("series", {self.book: "Existing"})
        self.google.side_effect = OSError("quota")
        self.run_repair("wipe")
        self.assertEqual(self.db.field_for("series", self.book), "Existing")

    def test_google_publisher_preferred(self):
        self.db.set_field("publisher", {self.book: "Existing"})
        self.google.return_value = [
            stores.Record("Google Books", "Bitcoin Age", publisher="Different")
        ]
        self.run_repair("wipe")
        self.assertEqual(self.db.field_for("publisher", self.book), "Different")

    def test_kindle_preferred_over_bn_date_and_series(self):
        self.row.series, self.row.number = "Craft Sequence Series", 1.0
        self.amazon.return_value = [
            stores.Record(
                "Amazon Kindle",
                "Bitcoin Age",
                series="Craft Sequence",
                number=1.0,
                pubdate="2025-03-11",
            )
        ]
        self.run_repair("merge")
        self.assertEqual(
            self.db.field_for("pubdate", self.book).date().isoformat(), "2025-03-11"
        )
        self.assertEqual(self.db.field_for("series", self.book), "Craft Sequence")
        self.assertEqual(self.db.field_for("series_index", self.book), 1.0)

    def test_unlabelled_id_with_google_feed_only(self):
        self.bn.return_value = []
        self.row.needs_ebook_evidence = True
        self.google.return_value = [self.row]
        with self.assertRaisesRegex(ValueError, "no verified"):
            repair.resolve(
                {"authors": ["Nik Bhatia"]},
                Evidence(title="Bitcoin Age", isbns={ISBN}),
                self.stop,
                [],
                self.sources,
            )

    def test_asin_only(self):
        evidence = Evidence(title="Bitcoin Age", asins={ASIN})
        self.amazon.return_value = [self.row]
        ids, _, _ = repair.resolve(
            {"authors": ["Nik Bhatia"]}, evidence, self.stop, [], self.sources
        )
        self.assertEqual(ids, {"amazon": ASIN})
        self.bn.assert_not_called()
        self.google.assert_not_called()
        self.amazon.assert_called_once_with(ASIN, by_isbn=False)

    def test_asin_reveals_verified_ebook_isbn(self):
        self.amazon.return_value = [
            stores.Record("Amazon Kindle", "Bitcoin Age", listed_isbn=ISBN)
        ]
        evidence = Evidence(title="Bitcoin Age", asins={ASIN})
        ids, _, _ = repair.resolve(
            {"authors": ["Nik Bhatia"]}, evidence, self.stop, [], self.sources
        )
        self.assertEqual(ids, {"isbn": ISBN})
        self.bn.assert_called_once_with(ISBN, ANY)
        self.google.assert_called_once_with(ISBN, ANY)

    def test_contradictory_subtitles(self):
        record = stores.Record("Google Books", "Chronicles: Winter", ("A. Writer",))
        for title, expected in [
            ("Chronicles: Summer", False),
            ("Chronicles", True),
            ("Chronicles — Winter", True),
        ]:
            with self.subTest(title=title):
                self.assertEqual(
                    repair.identity_agrees(record, title, ["A. Writer"]), expected
                )

    def test_second_format_conflicts(self):
        self.db.add_format(self.book, "KEPUB", epub("Different Title", PRINT))
        before = repair.state(self.db, self.book)
        with self.assertRaisesRegex(ValueError, "conflict|multiple"):
            self.run_repair("wipe")
        self.assertEqual(repair.state(self.db, self.book), before)
        self.bn.assert_not_called()

    def test_invalid_store_date_is_field_local(self):
        self.row.pubdate = "2025-02-30"
        before = self.db.field_for("pubdate", self.book)
        self.run_repair("wipe")
        self.assertEqual(self.db.field_for("pubdate", self.book), before)
        self.assertEqual(self.db.field_for("publisher", self.book), "The Bitcoin Layer")

    def test_unknown_embedded_metadata_uses_library_identity(self):
        self.bn.return_value = [
            stores.Record("Barnes & Noble", "Elsewhere", ("Someone",))
        ]
        with self.assertRaisesRegex(ValueError, "no verified"):
            repair.resolve(
                {"title": "Bitcoin Age", "authors": ["Nik Bhatia"]},
                Evidence(title="Unknown", authors=["Unknown"], labelled={ISBN}),
                self.stop,
                [],
                self.sources,
            )

    def test_partial_listing_protects_unresolved_fields(self):
        self.db.set_field("publisher", {self.book: "Existing publisher"})
        self.bn.return_value = [stores.Record("Barnes & Noble", "Bitcoin Age")]
        self.run_repair("wipe")
        self.assertEqual(
            self.db.field_for("publisher", self.book), "Existing publisher"
        )
        self.assertFalse(self.db.field_for("comments", self.book))

    def test_conflict_within_highest_source_falls_back(self):
        self.google.return_value = [
            stores.Record("Google Books", "Bitcoin Age", publisher=p)
            for p in ("A", "B")
        ]
        self.amazon.return_value = [
            stores.Record("Amazon Kindle", "Bitcoin Age", publisher="Kindle imprint")
        ]
        self.run_repair("merge")
        self.assertEqual(self.db.field_for("publisher", self.book), "Kindle imprint")

    def test_compatible_partial_publication_dates(self):
        self.row.pubdate = "2025-03"
        self.amazon.return_value = [
            stores.Record("Amazon Kindle", "Bitcoin Age", pubdate="2025-03-17")
        ]
        self.run_repair("merge")
        self.assertEqual(
            self.db.field_for("pubdate", self.book).date().isoformat(), "2025-03-17"
        )

    def test_failed_cover_transfer_preserves_metadata_repair(self):
        self.row.covers = ["https://example.invalid/image"]
        with patch.object(stores, "fetch", side_effect=IncompleteRead(b"partial")):
            self.assertIn("publisher", self.run_repair("merge"))

    def test_unrelated_listing_does_not_veto_verified_sources(self):
        self.google.return_value = [
            stores.Record("Google Books", "Another book", publisher="Wrong")
        ]
        self.run_repair("merge")
        self.assertEqual(self.db.field_for("publisher", self.book), "The Bitcoin Layer")

    def test_conflicting_identity(self):
        self.row.title = "A different book"
        with self.assertRaisesRegex(ValueError, "no verified"):
            self.run_repair("wipe")

    def toolbar(self):
        global qt_app
        qt_app = Application.instance() or Application([], headless=True)
        gui = QMainWindow()
        gui.current_db = self.legacy
        gui.library_view = Mock()
        gui.library_view.get_selected_ids.return_value = [self.book]
        gui.current_view = lambda: gui.library_view
        button = RepairAction(gui, None)
        button.do_genesis()
        report = self.enterContext(patch.object(action, "info_dialog"))
        return gui, button, report

    def choose_mode(self, action_button, label):
        def click_choice():
            dialog = qt_app.activeModalWidget()
            if label == "Cancel":
                dialog.reject()
                return
            for button in dialog.buttons():
                if button.text().replace("&", "") == label:
                    button.click()
                    return
            dialog.reject()

        QTimer.singleShot(0, click_choice)
        action_button.qaction.trigger()

    def wait_for_report(self, report):
        limit = monotonic() + 8
        while not report.called and monotonic() < limit:
            qt_app.processEvents()
            Event().wait(0.005)
        self.assertTrue(report.called)

    def test_dismiss_then_choose_wipe(self):
        _gui, button, report = self.toolbar()
        self.choose_mode(button, "Cancel")
        self.google.assert_not_called()
        self.assertIsNone(button.stop)
        self.assertEqual(self.db.field_for("comments", self.book), "my note")
        self.choose_mode(button, "Wipe and rebuild")
        self.wait_for_report(report)
        self.assertIn("1 updated", report.call_args.args[2])
        self.assertFalse(self.db.field_for("comments", self.book))

    def test_toolbar_merge_and_duplicate_click(self):
        gui, button, report = self.toolbar()
        self.choose_mode(button, "Merge")
        button.qaction.trigger()
        self.wait_for_report(report)
        self.assertIn("1 updated", report.call_args.args[2])
        self.bn.assert_called_once()
        self.assertEqual(self.db.field_for("comments", self.book), "my note")
        gui.library_view.model().refresh_ids.assert_called_once_with([self.book])

    def test_refresh_error_after_commit(self):
        gui, button, report = self.toolbar()
        gui.library_view.model().refresh_ids.side_effect = RuntimeError("view closed")
        self.choose_mode(button, "Merge")
        self.wait_for_report(report)
        self.assertIn("1 updated", report.call_args.args[2])
        self.assertIn("refresh failed", report.call_args.kwargs["det_msg"])

    def test_toolbar_cancel_wipe(self):
        _gui, button, report = self.toolbar()
        self.choose_mode(button, "Wipe and rebuild")
        self.assertEqual(button.mode, "wipe")
        button.progress.canceled.emit()
        self.wait_for_report(report)
        self.assertIn("1 canceled", report.call_args.args[2])
        self.assertEqual(self.db.field_for("comments", self.book), "my note")

    def test_library_switch_with_overlapping_ids(self):
        gui, button, report = self.toolbar()
        other = LibraryDatabase(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(other.new_api.close)
        other_id = other.new_api.create_book_entry(
            Metadata("Other library", ["Another Author"])
        )
        self.assertEqual(self.book, other_id)
        self.choose_mode(button, "Merge")
        gui.current_db = other
        button.library_changed(other)
        self.wait_for_report(report)
        self.assertIn("1 canceled", report.call_args.args[2])
        self.assertEqual(other.new_api.field_for("title", other_id), "Other library")
        self.assertEqual(self.db.field_for("title", self.book), "Imported Title")


class SourcesTest(unittest.TestCase):
    def test_store_parsers(self):
        opts = {
            "industryIdentifiers": [{"type": "ISBN_13", "identifier": ISBN}],
            "title": "Bitcoin Age",
            "publisher": "Correct",
        }
        volumes = {
            "items": [
                {"volumeInfo": opts, "saleInfo": {"isEbook": False}},
                {"volumeInfo": opts, "saleInfo": {"isEbook": True}},
            ]
        }
        with (
            patch.object(stores, "preferences", return_value={"google_key": "fixture"}),
            patch.object(stores, "fetch", return_value=json.dumps(volumes).encode()),
        ):
            self.assertEqual(len(stores.google(ISBN)), 1)
            self.assertEqual(stores.google(PRINT), [])
        page = f'''<html><input id="ASIN" value="{ASIN}"><span id="binding">Kindle Edition</span>
        <h1 id="productTitle">Bitcoin Age</h1><div id="detailBullets_feature_div"><li>
        <b>ISBN-13:</b><span>{ISBN}</span></li></div></html>'''.encode()
        self.assertEqual(stores.amazon_detail(page, ASIN, ISBN)[0].title, "Bitcoin Age")
        self.assertFalse(stores.amazon_detail(page, ASIN, PRINT))
        self.assertFalse(
            stores.amazon_detail(
                page.replace(b"Kindle Edition", b"Hardcover"), ASIN, ISBN
            )
        )
        self.assertFalse(stores.amazon_detail(page, "B999999999", ""))

    def test_default_feed_and_keyed_backoff(self):
        feed = b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>'
        with (
            patch.object(stores, "preferences", return_value={}),
            patch.object(stores, "fetch", return_value=feed) as get,
        ):
            batch = stores.BatchSources()
            for _ in range(2):
                self.assertEqual(batch.lookup("Google Books", ISBN, True), [])
            self.assertEqual(get.call_count, 1)
            self.assertTrue(
                get.call_args.args[0].startswith(
                    "https://books.google.com/books/feeds/"
                )
            )
        limited = stores.HTTPError(
            "https://www.googleapis.com/", 429, "quota", {}, None
        )
        with (
            patch.object(stores, "preferences", return_value={"google_key": "fixture"}),
            patch.object(stores, "fetch", side_effect=[limited, feed, feed]) as get,
        ):
            batch = stores.BatchSources()
            for key in (ISBN, PRINT):
                self.assertEqual(batch.lookup("Google Books", key, True), [])
            self.assertEqual(
                sum("googleapis.com" in c.args[0] for c in get.call_args_list), 1
            )

    def test_cover_priority(self):
        google, kindle, bn = (artwork("navy", n) for n in (700, 800, 900))
        images = {"google": google, "kindle": kindle, "bn": bn}
        rows = [
            stores.Record(name, "Title", covers=[key])
            for name, key in [
                ("Barnes & Noble", "bn"),
                ("Amazon Kindle", "kindle"),
                ("Google Books", "google"),
            ]
        ]
        with patch.object(covers, "fetch", side_effect=lambda url, limit: images[url]):
            self.assertEqual(covers.choose_cover(None, None, rows, Event(), []), google)
            self.assertEqual(
                covers.choose_cover(None, None, rows[:2], Event(), []), kindle
            )
            self.assertIsNone(covers.choose_cover(bn, None, rows, Event(), []))

    def test_missing_library_cover_with_conflicting_embedded_art(self):
        record = stores.Record("Google Books", "Book", covers=["google"])
        inside, remote = artwork("red", 800), artwork("navy", 800)
        with patch.object(covers, "fetch", return_value=remote):
            self.assertIsNone(covers.choose_cover(None, inside, [record], Event(), []))
            other = stores.Record("Barnes & Noble", "Book", covers=["bn"])
            self.assertEqual(
                covers.choose_cover(None, inside, [record, other], Event(), []), remote
            )

    def test_kindle_unavailability_pauses_batch(self):
        from calibre.web.automate import metadata

        for result in (
            metadata.BrowserFailed("timed out"),
            {"error": "blocked", "kind": "captcha"},
        ):
            with (
                self.subTest(result=result),
                patch.object(metadata, "run_in_browser", side_effect=[result]) as run,
            ):
                batch = stores.BatchSources()
                for key in (ISBN, PRINT):
                    with self.assertRaises(stores.StoreBusy):
                        batch.lookup("Amazon Kindle", key, True)
                run.assert_called_once()

    def test_kindle_unselected_does_not_validate_print(self):
        page = f'''<input name="ASIN" value="{ASIN}"><div id="tmmSwatches">
        <span class="unselected">Kindle</span><span class="selected">Paperback</span></div>
        <h1 id="productTitle">Wrong format</h1>'''
        self.assertEqual(stores.amazon_detail(page, ASIN, ""), [])

    def test_protect_existing_cover_outside_analysis_limits(self):
        im = Image.new("RGB", (5200, 5200), "navy")
        out = BytesIO()
        im.save(out, format="JPEG")
        record = stores.Record("Google Books", "Book", covers=["cover"])
        with patch.object(covers, "fetch", return_value=artwork("red", 800)):
            self.assertIsNone(
                covers.choose_cover(out.getvalue(), b"", [record], Event(), [])
            )

    def test_bn_mixed_format(self):
        variants = [
            {
                "sku": PRINT,
                "bookFormat": "Hardcover",
                "name": "print",
                "image": "print",
            },
            {"sku": ISBN, "bookFormat": "EBook", "name": "ebook", "image": "ebook"},
        ]
        data = json.dumps(
            {"@graph": [{"hasVariant": variants, "publisher": "work-level publisher"}]}
        )
        with patch.object(
            stores,
            "fetch",
            return_value=f'<script type="application/ld+json">{data}</script>'.encode(),
        ):
            result = stores.barnes(ISBN)[0]
            self.assertEqual(
                (result.title, result.publisher, result.covers),
                ("ebook", "", ["ebook"]),
            )
            self.assertFalse(stores.barnes(PRINT))
        with (
            patch.object(
                stores, "fetch", return_value=b"<html>Temporarily unavailable</html>"
            ),
            self.assertRaisesRegex(ValueError, "edition listing"),
        ):
            stores.barnes(ISBN)

    def test_covers(self):
        old, better = artwork("navy", 700), artwork("navy", 1200)
        different = artwork("red", 900)
        source = stores.Record("Amazon Kindle", "Book", covers=["url"])
        with patch.object(covers, "fetch", return_value=better):
            self.assertIsNone(covers.choose_cover(old, b"", [source], Event(), []))
            self.assertEqual(
                covers.choose_cover(b"", b"", [source], Event(), []), better
            )
            self.assertIsNone(
                covers.choose_cover(different, b"", [source], Event(), [])
            )
            self.assertEqual(
                covers.choose_cover(artwork("navy", 250), b"", [source], Event(), []),
                better,
            )
        with patch.object(covers, "fetch", side_effect=[different, better]):
            self.assertIsNone(
                covers.choose_cover(b"", b"", [source, source], Event(), [])
            )


if __name__ == "__main__":
    suite = unittest.TestSuite(
        unittest.defaultTestLoader.loadTestsFromTestCase(cls)
        for cls in (RepairTest, SourcesTest)
    )
    raise SystemExit(
        not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()
    )
