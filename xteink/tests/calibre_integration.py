"""Install the plugin in a temporary Calibre profile and exercise the device driver."""

import os
import queue
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

root = Path(__file__).resolve().parents[1]
check = TestCase()


def check_wireless_setup(driver, manager):
    from calibre.devices.smart_device_app import driver as smart
    from calibre.gui2.ui import Main
    from calibre_plugins.xteink_calibre_plugin import settings

    wireless = smart.SMART_DEVICE_APP(None)
    wireless.startup()
    wireless.set_option("force_ip_address", "127.0.0.1")
    manager.dynamic_plugins["smartdevice"] = wireless
    gui = SimpleNamespace(device_manager=manager, iactions={"Connect Share": Mock()})
    gui.start_smartdevice = lambda: Main.start_smartdevice(gui)
    with (
        patch.object(settings, "get_gui", return_value=gui),
        patch.object(smart, "publish_zeroconf"),
        patch.object(smart, "unpublish_zeroconf"),
    ):
        try:
            widget = driver.config_widget()
            check.assertTrue(widget.wireless.isEnabled())
            check.assertFalse(widget.wireless.isChecked())
            widget.wireless.setChecked(True)
            check.assertFalse(wireless.is_running())
            driver.save_settings(widget)
            listener = wireless.listen_socket
            check.assertEqual(listener.getsockname()[0], "127.0.0.1")
            widget = driver.config_widget()
            check.assertTrue(widget.wireless.isChecked())
            driver.save_settings(widget)
            check.assertIs(wireless.listen_socket, listener)
            wireless.stop_plugin()
            driver.save_settings(widget)
            check.assertFalse(wireless.is_running())
            gui.start_smartdevice()
            check.assertTrue(wireless.is_running())
            widget.wireless.setChecked(False)
            driver.save_settings(widget)
            check.assertTrue(wireless.is_running())
            check.assertFalse(wireless.get_option("autostart"))
        finally:
            wireless.stop_plugin()
            del manager.dynamic_plugins["smartdevice"]


def exercise():
    from calibre.customize.ui import device_plugins
    from calibre.db.legacy import LibraryDatabase
    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.gui2 import Application
    from calibre.gui2.device import DeviceManager
    from calibre_plugins.xteink_calibre_plugin import prefs
    from calibre_plugins.xteink_calibre_plugin.settings import FilesDialog

    sys.path.insert(0, str(root / "tests"))
    from test_reader import simulated_reader

    app = Application([])
    work = Path(os.environ["CALIBRE_CONFIG_DIRECTORY"]).parent
    html = work / "book.html"
    html.write_text(
        "<html><body><p>A page for the transfer test.</p></body></html>",
        encoding="utf-8",
    )
    subprocess.run(
        ["ebook-convert", html, work / "book.epub"],
        stdout=subprocess.DEVNULL,
        check=True,
    )
    db = LibraryDatabase(str(work / "library")).new_api
    book_id = db.create_book_entry(Metadata("Hôtel", ["Cam Lee"]))
    db.add_format(book_id, "EPUB", str(work / "book.epub"))
    mi = db.get_metadata(book_id)
    source = str(work / "export.epub")
    db.copy_format_to(book_id, "EPUB", source)

    def wait(predicate, message):
        deadline = time.monotonic() + 15
        while not predicate():
            app.processEvents()
            if time.monotonic() > deadline:
                raise AssertionError(message)
            time.sleep(0.02)

    def result(job):
        wait(lambda: job.duration is not None, job.description)
        if job.exception:
            raise AssertionError(job.details) from job.exception
        return job.result

    def ignore(*args):
        pass

    jobs = SimpleNamespace(
        changed_queue=queue.Queue(), add_job=ignore, has_device_jobs=lambda: False
    )
    manager = DeviceManager(
        ignore, jobs, ignore, ignore, ignore, ignore, sleep_time=0.04
    )
    # Limit discovery to the simulated reader.
    (driver,) = [p for p in device_plugins() if p.name == "XTEINK Calibre plugin"]
    manager.devices = manager.unmanaged_devices = [driver]
    manager.managed_devices = []
    manager.scanner = SimpleNamespace(scan=ignore, devices=[])
    check_wireless_setup(driver, manager)
    with simulated_reader() as (endpoint, server):
        prefs["endpoint"] = endpoint
        prefs["directory"] = "/Shelf"
        server.identity.update(totalBytes=1_000_000, usedBytes=40)
        server.files["/Shelf/Previous.epub"] = b"already on the card"
        manager.start()
        try:
            wait(lambda: manager.device is driver, "device discovery")
            info, _, space = result(manager.get_device_information(ignore))
            check.assertEqual(info[0], "XTEINK")
            check.assertEqual(space[0], 999960)
            booklists = result(manager.books(ignore))
            check.assertEqual([b.title for b in booklists[0]], ["Previous"])
            locations = result(
                manager.upload_books(
                    ignore, [source], ["book.epub"], metadata=[mi], plugboards={}
                )
            )
            path = "/Shelf/Hôtel - Cam Lee.epub"
            check.assertEqual(server.files[path], Path(source).read_bytes())
            manager.add_books_to_metadata(locations, [mi], booklists)
            check.assertTrue(
                any(b.uuid == mi.uuid and b.path == path for b in booklists[0])
            )
            check.assertTrue(
                any(b.uuid == mi.uuid for b in result(manager.books(ignore))[0])
            )
            failed, saved = result(
                manager.prepare_addable_books(ignore, ["/missing.epub", path])
            )
            check.assertEqual(failed[0], "/missing.epub")
            check.assertIsInstance(failed[1], ValueError)
            check.assertEqual(Path(saved).read_bytes(), server.files[path])
            driver.catalog["/removed.epub"] = dict(driver.catalog[path])
            result(manager.books(ignore))
            check.assertNotIn("/removed.epub", driver.catalog)
            result(manager.delete_books(ignore, [path]))
            manager.remove_books_from_metadata([path], booklists)
            check.assertNotIn(path, server.files)
            check.assertEqual(len(booklists[0]), 1)
            check.assertTrue(driver.config_widget().validate())
            browser = FilesDialog(None, manager)
            browser.show()
            wait(lambda: not browser.busy, "browse root")
            browser.enter(browser.list.item(0))
            wait(lambda: not browser.busy, "browse folder")
            check.assertEqual(browser.directory, "/Shelf")
            check.assertEqual(browser.list.item(0).text(), "Previous.epub")
            browser.reject()
            manager.umount_device()
            wait(lambda: manager.device is None, "eject")
            wait(
                lambda: (
                    driver.ejected == "test-reader"
                    and driver.pending is None
                    and driver.next_probe > time.monotonic()
                ),
                "reader stays ejected",
            )
            check.assertIsNone(manager.device)
            server.identity["id"] = "second-reader"
            wait(
                lambda: manager.device is driver and driver.identity == "second-reader",
                "connect another reader",
            )
        finally:
            if hasattr(manager, "shutdown_event"):
                manager.shutdown_event.set()
            else:
                manager.keep_going = False
            manager.join(8)
            db.close()
    print(
        "Passed discovery, listing, upload, library matching, download, delete and eject."
    )


exercise()
