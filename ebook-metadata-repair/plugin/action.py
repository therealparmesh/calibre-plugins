from collections import deque
from threading import Event, Thread

from calibre.gui2 import info_dialog
from calibre.gui2.actions import InterfaceAction
from calibre_plugins.ebook_metadata_repair_calibre_plugin.repair import (
    RecoveryError,
    apply,
    plan,
    prepare,
)
from calibre_plugins.ebook_metadata_repair_calibre_plugin.stores import BatchSources
from qt.core import QMessageBox, QProgressDialog, Qt, QTimer, pyqtSignal


class RepairAction(InterfaceAction):
    name = "Ebook Metadata Repair"
    action_spec = (
        "Repair ebooks",
        "metadata.png",
        "Repair selected ebook editions",
        None,
    )
    dont_add_to = frozenset(("context-menu-device", "toolbar-device"))
    ready = pyqtSignal(object, object, object, object)

    def genesis(self):
        self.stop = None
        self.closing = False
        self.qaction.triggered.connect(self.start)
        self.ready.connect(self.result, type=Qt.ConnectionType.QueuedConnection)

    def start(self):
        if (
            self.stop is not None
            or self.closing
            or self.gui.current_view() is not self.gui.library_view
        ):
            return
        selected_db = self.gui.current_db.new_api
        ids = list(self.gui.library_view.get_selected_ids())
        if not ids:
            info_dialog(
                self.gui,
                "Repair ebooks",
                "Select one or more library books.",
                show=True,
            )
            return
        dialog = QMessageBox(self.gui)
        dialog.setWindowTitle("Repair ebooks")
        count = len(ids)
        dialog.setText(
            f"Choose a mode for {count} selected {'book' if count == 1 else 'books'}."
        )
        dialog.setInformativeText(
            "Merge updates verified metadata and keeps your comments, tags, ratings, and other identifiers.\n\n"
            "Wipe and rebuild clears those fields on verified books. It can also clear unconfirmed "
            "publisher, date, language, or series information after completed lookups."
        )
        merge = dialog.addButton("Merge", QMessageBox.ButtonRole.AcceptRole)
        wipe = dialog.addButton(
            "Wipe and rebuild", QMessageBox.ButtonRole.DestructiveRole
        )
        cancel = dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        choice = dialog.clickedButton()
        dialog.deleteLater()
        if choice is not merge and choice is not wipe:
            return
        if (
            self.stop is not None
            or self.closing
            or self.gui.current_db.new_api is not selected_db
        ):
            return
        self.db = selected_db
        self.mode = "merge" if choice is merge else "wipe"
        self.sources = BatchSources()
        self.stop = Event()
        self.pending = deque(ids)
        self.lines = []
        self.changed = self.skipped = self.unchanged = 0
        self.total = len(ids)
        self.progress = QProgressDialog(
            "Checking selected books…", "Cancel", 0, self.total, self.gui
        )
        self.progress.setWindowTitle("Repair ebooks")
        self.progress.setAutoClose(False)
        self.progress.setAutoReset(False)
        self.progress.canceled.connect(self.stop.set)
        self.progress.show()
        self.next_book()

    def active(self):
        return (
            not self.closing
            and not self.stop.is_set()
            and self.gui.current_db.new_api is self.db
        )

    def next_book(self):
        if self.stop is None or self.closing:
            return
        if not self.pending or not self.active():
            self.finish()
            return
        self.book = self.pending.popleft()
        self.label = f"Book {self.book}"
        try:
            self.original, evidence = prepare(self.db, self.book)
            self.label = self.original["title"]
        except Exception as err:  # noqa: BLE001 - report per-book errors at the Qt boundary
            self.skipped += 1
            self.lines.append(f"{self.label} — skipped ({err})")
            self.advance()
            return
        self.progress.setLabelText(f"Checking {self.label}…")
        Thread(
            target=self.lookup,
            args=(self.stop, self.original, evidence, self.mode),
            daemon=True,
        ).start()

    def lookup(self, token, original, evidence, mode):
        notes = []
        try:
            change = plan(original, evidence, mode, token, notes, self.sources)
            error = None
        except Exception as err:  # noqa: BLE001 - report per-book errors at the Qt boundary
            change, error = None, str(err)
        if not self.closing:
            self.ready.emit(token, change, error, notes)

    def result(self, token, change, error, notes):
        if token is not self.stop or self.closing:
            return
        if not self.active():
            self.finish()
            return
        try:
            if error:
                raise ValueError(error)
            fields = apply(self.db, self.book, self.original, *change)
        except RecoveryError as err:
            self.skipped += 1
            self.stop.set()
            outcome = f"Storage error; batch stopped. Check this book ({err})"
        except Exception as err:  # noqa: BLE001 - report per-book errors at the Qt boundary
            self.skipped += 1
            outcome = f"Skipped ({err})"
        else:
            if fields:
                self.changed += 1
                outcome = "Updated " + ", ".join(fields)
                try:
                    self.gui.library_view.model().refresh_ids([self.book])
                except Exception as err:  # noqa: BLE001 - the database write already succeeded
                    notes.append(f"Library view refresh failed ({err})")
            else:
                self.unchanged += 1
                outcome = "Kept existing metadata and cover"
        self.lines.append(
            f"{self.label} — {outcome}"
            + "".join(f"\n  {n}" for n in dict.fromkeys(notes))
        )
        self.advance()

    def advance(self):
        self.progress.setValue(self.total - len(self.pending))
        QTimer.singleShot(0, self.next_book)

    def finish(self):
        canceled = not self.active()
        self.progress.close()
        self.progress.deleteLater()
        for host, code in self.sources.paused_hosts.items():
            self.lines.append(
                f"{host} returned HTTP {code}; further requests to that host were paused for this batch."
            )
        self.stop = self.db = self.original = self.sources = None
        summary = f"{self.changed} updated · {self.unchanged} unchanged · {self.skipped} skipped"
        if canceled:
            summary += f" · {self.total - self.changed - self.skipped - self.unchanged} canceled"
        info_dialog(
            self.gui,
            "Repair ebooks",
            summary,
            det_msg="\n\n".join(self.lines),
            show=True,
        )

    def library_changed(self, db):
        if getattr(self, "stop", None) is not None:
            self.stop.set()

    def shutting_down(self):
        self.closing = True
        if self.stop is not None:
            self.stop.set()
