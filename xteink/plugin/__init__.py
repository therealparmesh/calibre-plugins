"""Calibre device driver for PC Transfer on the XTEINK X4."""

import hashlib
import posixpath
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from http.client import HTTPException
from time import monotonic
from types import SimpleNamespace

from calibre.devices.interface import DevicePlugin
from calibre.devices.usbms.books import Book, BookList
from calibre.ebooks.metadata.book.base import Metadata
from calibre.ptempfile import PersistentTemporaryFile
from calibre.utils.config import JSONConfig
from calibre_plugins.xteink_calibre_plugin import reader

prefs = JSONConfig("plugins/xteink_wifi")
prefs.defaults.update(endpoint="", directory="/")
connection_errors = (OSError, ValueError, HTTPException)


def remote_path(path):
    path = str(path).replace("\\", "/").removeprefix("/")
    if not all(reader.valid_name(part) for part in path.split("/")):
        raise reader.ReaderError("Invalid book path.")
    return "/" + path


class XteinkCalibrePlugin(DevicePlugin):
    name = "XTEINK Calibre plugin"
    gui_name = "XTEINK"
    description = (
        "Send EPUBs over Wi-Fi to an XTEINK X4 or X4 Pro running stock firmware."
    )
    author = "XTEINK Calibre plugin contributors"
    version = (1, 0, 0)
    minimum_calibre_version = (7, 0, 0)
    supported_platforms = ("windows", "osx", "linux")
    FORMATS = ("epub",)
    MANAGES_DEVICE_PRESENCE = True
    CAN_SET_METADATA = ()
    BACKLOADING_ERROR_MESSAGE = None
    path_sep = "/"

    def startup(self):
        self.reader = self.identity = self.ejected = self.pending = None
        self.next_probe = 0
        self.rescan = False
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.set_progress_reporter(None)

    def shutdown(self):
        self.pool.shutdown(wait=False, cancel_futures=True)

    def probe(self):
        endpoint = prefs["endpoint"].strip()
        return reader.find_reader(endpoint)

    def detect_managed_devices(self, devices_on_system, force_refresh=False):
        if self.reader:
            if self.ejected or self.rescan:
                return None
            if force_refresh or monotonic() >= self.next_probe:
                self.next_probe = monotonic() + 5
                try:
                    if self.reader.identify(timeout=1) != self.identity:
                        return None
                except connection_errors:
                    return None
            return self.reader, self.identity

        # A slow DNS lookup must not delay detection of other readers.
        if self.pending is None and (force_refresh or monotonic() >= self.next_probe):
            self.pending = self.pool.submit(self.probe)
        if self.pending is None or not self.pending.done():
            return None
        try:
            session = self.pending.result()
        except connection_errors:
            self.ejected = None
            return None
        finally:
            self.pending = None
            self.next_probe = monotonic() + 5
        if session[1] != self.ejected:
            self.ejected = None
            return session
        return None

    def debug_managed_device_detection(self, devices_on_system, output):
        try:
            reader, _ = self.probe()
        except connection_errors as exc:
            print(str(exc), file=output)
            return False
        print(f"Found XTEINK at {reader.host}:{reader.port}", file=output)
        return True

    def open(self, connected_device, library_uuid):
        self.reader, self.identity = connected_device
        key = hashlib.sha256(self.identity.encode()).hexdigest()
        self.catalog = JSONConfig(f"plugins/xteink_wifi_books/{key}")

    def eject(self):
        self.ejected = self.identity

    def post_yank_cleanup(self):
        self.rescan = False
        self.next_probe = 0
        self.reader = self.identity = None

    def reset(
        self, key="-1", log_packets=False, report_progress=None, detected_device=None
    ):
        self.set_progress_reporter(report_progress)

    def set_progress_reporter(self, report_progress):
        self.report = report_progress or (lambda fraction, message: None)

    def get_device_information(self, end_session=True):
        return (
            self.gui_name,
            "",
            str(self.reader.status.get("version", "")),
            "application/epub+zip",
        )

    def card_prefix(self, end_session=True):
        return None, None

    def total_space(self, end_session=True):
        return int(self.reader.status.get("totalBytes") or 0), 0, 0

    def free_space(self, end_session=True):
        total, _, _ = self.total_space()
        return max(0, total - int(self.reader.status.get("usedBytes") or 0)), -1, -1

    @classmethod
    def settings(cls):
        return SimpleNamespace(format_map=cls.FORMATS)

    def is_customizable(self):
        return True

    def config_widget(self):
        from calibre_plugins.xteink_calibre_plugin.settings import Settings

        return Settings(prefs)

    def save_settings(self, widget):
        with prefs:
            prefs["endpoint"] = widget.address.text().strip()
            prefs["directory"] = reader.folder_path(widget.directory.text())
        widget.save_wireless()

    def books(self, oncard=None, end_session=True):
        result = BookList(oncard, "/", self.settings())
        if oncard:
            return result
        directories = ["/"]
        while directories:
            directory = directories.pop()
            for entry in self.reader.files(directory):
                path = posixpath.join(directory, entry.name)
                if entry.folder:
                    if not entry.name.startswith(".") and path.casefold() not in {
                        "/xtcache",
                        "/system",
                        "/system volume information",
                    }:
                        directories.append(path)
                elif entry.name.lower().endswith((".epub", ".txt")):
                    title, _, authors = posixpath.splitext(entry.name)[0].partition(
                        " - "
                    )
                    mi = Metadata(title, authors.split(" & ") if authors else [])
                    saved = self.catalog.get(path)
                    if (
                        isinstance(saved, dict)
                        and saved.get("size") == entry.size
                        and {"title", "authors", "uuid"} <= saved.keys()
                    ):
                        mi = Metadata(saved["title"], saved["authors"])
                        mi.uuid = saved["uuid"]
                    result.append(self.book(path, mi, entry.size))
        missing = self.catalog.keys() - {book.path for book in result}
        if missing:
            with self.catalog:
                for path in missing:
                    del self.catalog[path]
        return result

    @staticmethod
    def book(path, metadata, size):
        book = Book("/", path.lstrip("/"), size=size or 0, other=metadata)
        book.path = path
        # Calibre can mistake a numeric filename suffix for a library ID.
        book.db_id = None
        return book

    def check_reader(self):
        if self.reader.identify() != self.identity:
            raise reader.ReaderError(
                "The reader at this address changed. Reconnect before continuing."
            )

    @contextmanager
    def modifying_card(self):
        try:
            yield
        except Exception:
            # Some files may already have changed on the card.
            self.rescan = True
            raise

    def upload_books(self, files, names, on_card=None, end_session=True, metadata=None):
        if on_card:
            raise reader.ReaderError("Choose the reader's main storage in Calibre.")
        directory = reader.folder_path(prefs["directory"])
        locations = []
        with self.modifying_card():
            for i, (source, name) in enumerate(zip(files, names, strict=True)):
                self.check_reader()
                mi = (
                    metadata[i]
                    if metadata
                    else Metadata(posixpath.splitext(name)[0], [])
                )
                if not name.lower().endswith(".epub"):
                    raise reader.ReaderError("Send an EPUB to this reader.")
                label = " - ".join(
                    filter(None, (mi.title, " & ".join(mi.authors or [])))
                )
                leaf = reader.filename(label, "epub")
                path = posixpath.join(directory, leaf)
                self.report(i / len(files), f"Sending {leaf}")
                try:
                    with (
                        nullcontext(source)
                        if hasattr(source, "read")
                        else open(source, "rb")
                    ) as stream:
                        size = self.reader.upload(directory, leaf, stream)
                except FileExistsError as exc:
                    raise reader.ReaderError(
                        f"{path} already exists. Remove the old copy in Device before replacing it."
                    ) from exc
                self.catalog[path] = {
                    "title": mi.title,
                    "authors": mi.authors,
                    "uuid": mi.uuid,
                    "size": size,
                }
                locations.append((path, size))
        self.report(1, "Books sent")
        return locations

    def add_books_to_metadata(self, locations, metadata, booklists):
        for (path, size), mi in zip(locations, metadata, strict=True):
            booklists[0].add_book(self.book(path, mi, size), replace_metadata=True)

    def delete_books(self, paths, end_session=True):
        with self.modifying_card():
            for path in map(remote_path, paths):
                self.check_reader()
                directory, name = posixpath.split(path)
                entry = self.reader.lookup(directory, name)
                if not entry or entry.folder:
                    raise reader.ReaderError(f"Book no longer present at {path}.")
                self.reader.delete(directory, entry)
                if path in self.catalog:
                    del self.catalog[path]

    def remove_books_from_metadata(self, paths, booklists):
        removed = set(map(remote_path, paths))
        for book in list(booklists[0]):
            if book.path in removed:
                booklists[0].remove_book(book)

    def sync_booklists(self, booklists, end_session=True):
        # The reader maintains its own book index.
        pass

    def get_file(self, path, outfile, end_session=True):
        self.check_reader()
        path = remote_path(path)
        entry = self.reader.lookup(*posixpath.split(path))
        if not entry or entry.folder:
            raise reader.ReaderError(f"Book no longer present at {path}.")
        self.reader.download(path, outfile, expected_size=entry.size)

    def prepare_addable_books(self, paths):
        copies = []
        for path in paths:
            try:
                with PersistentTemporaryFile(
                    suffix=posixpath.splitext(path)[1]
                ) as stream:
                    self.get_file(path, stream)
                copies.append(stream.name)
            except connection_errors as exc:
                copies.append((path, exc, traceback.format_exc()))
        return copies
