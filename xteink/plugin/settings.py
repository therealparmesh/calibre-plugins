import posixpath
from html import escape

from calibre.gui2 import error_dialog, question_dialog
from calibre.gui2.ui import get_gui
from calibre_plugins.xteink_calibre_plugin.reader import address, folder_path
from qt.core import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    Qt,
    QVBoxLayout,
    QWidget,
)


class Settings(QWidget):
    validate_before_accept = True

    def __init__(self, prefs):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("X4 reader address"))
        self.address = QLineEdit(prefs["endpoint"])
        self.address.setPlaceholderText("Automatic discovery")
        layout.addWidget(self.address)
        layout.addWidget(QLabel("X4 destination folder"))
        self.directory = QLineEdit(prefs["directory"])
        layout.addWidget(self.directory)
        gui = get_gui()
        manager = getattr(gui, "device_manager", None)
        from calibre_plugins.xteink_calibre_plugin import XteinkCalibrePlugin

        if manager and isinstance(manager.connected_device, XteinkCalibrePlugin):
            files = QPushButton("Browse files…")
            files.clicked.connect(lambda: FilesDialog(self, manager).exec())
            layout.addWidget(files)

        self.wireless = QCheckBox("Start Calibre’s wireless connection at launch")
        self.wireless.setEnabled(bool(manager and manager.is_enabled("smartdevice")))
        layout.addSpacing(12)
        layout.addWidget(QLabel("X4 Pro · Calibre Transfer"))
        layout.addWidget(self.wireless)
        if self.wireless.isEnabled():
            self.wireless.setChecked(manager.get_option("smartdevice", "autostart"))
            hint = "On the reader, choose Calibre Transfer → Search and select this computer."
        else:
            hint = "Enable Calibre’s wireless device driver to use Calibre Transfer."
        layout.addWidget(QLabel(hint))

    def save_wireless(self):
        if self.wireless.isEnabled():
            gui = get_gui()
            manager = gui.device_manager
            enabled = self.wireless.isChecked()
            if enabled != manager.get_option("smartdevice", "autostart"):
                manager.set_option("smartdevice", "autostart", enabled)
                if enabled and not manager.is_running("smartdevice"):
                    gui.start_smartdevice()

    def validate(self):
        try:
            endpoint = self.address.text().strip()
            if endpoint:
                address(endpoint)
            folder_path(self.directory.text())
        except ValueError as exc:
            error_dialog(self, "XTEINK Calibre plugin", str(exc), show=True)
            return False
        return True


class FilesDialog(QDialog):
    def __init__(self, parent, manager):
        super().__init__(parent)
        self.setWindowTitle("Files on XTEINK")
        self.resize(480, 360)
        self.manager = manager
        self.driver = manager.connected_device
        self.identity = self.driver.identity
        self.directory = "/"
        self.busy = self.changed = False

        box = QVBoxLayout(self)
        nav = QHBoxLayout()
        box.addLayout(nav)
        self.up = self.button(
            nav, "Up", lambda: self.load(posixpath.dirname(self.directory))
        )
        self.path = QLabel("/")
        self.path.setTextFormat(Qt.TextFormat.PlainText)
        nav.addWidget(self.path, 1)
        self.button(nav, "Refresh", lambda: self.load(self.directory))
        self.list = QListWidget()
        self.list.itemActivated.connect(self.enter)
        self.list.itemSelectionChanged.connect(self.update_buttons)
        box.addWidget(self.list, 1)
        row = QHBoxLayout()
        box.addLayout(row)
        self.remove = self.button(row, "Delete…", self.delete)
        row.addStretch()
        self.button(row, "Close", self.reject)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        box.addWidget(self.status)
        self.update_buttons()
        self.load("/")

    @staticmethod
    def button(layout, label, action):
        button = QPushButton(label)
        button.setAutoDefault(False)
        button.clicked.connect(action)
        layout.addWidget(button)
        return button

    def update_buttons(self):
        self.up.setEnabled(self.directory != "/")
        self.remove.setEnabled(self.list.currentItem() is not None)

    def run(self, label, work, done):
        def on_device():
            if (
                self.manager.connected_device is not self.driver
                or self.driver.identity != self.identity
            ):
                raise ValueError("The reader disconnected. Reopen the file browser.")
            self.driver.check_reader()
            return work()

        def finished(job):
            self.busy = False
            self.setEnabled(True)
            if job.exception:
                self.status.setText(str(job.exception))
            else:
                done(job.result)

        self.status.setText(label)
        self.setEnabled(False)
        self.busy = True
        self.manager.create_job(on_device, finished, label)

    def reject(self):
        if not self.busy:
            if self.changed:
                self.driver.rescan = True
            super().reject()

    def display(self, directory, entries):
        self.directory = directory
        self.path.setText(directory)
        self.list.clear()
        for entry in sorted(entries, key=lambda e: (not e.folder, e.name.casefold())):
            item = QListWidgetItem(entry.name + ("/" if entry.folder else ""))
            item.setData(Qt.ItemDataRole.UserRole, entry)
            self.list.addItem(item)
        self.update_buttons()

    def load(self, directory, message=""):
        def loaded(entries):
            self.display(directory, entries)
            self.status.setText(message or f"{len(entries)} items")

        self.run("Reading folder…", lambda: self.driver.reader.files(directory), loaded)

    def enter(self, item):
        entry = item.data(Qt.ItemDataRole.UserRole)
        if entry.folder:
            self.load(posixpath.join(self.directory, entry.name))

    def delete(self):
        entry = self.list.currentItem().data(Qt.ItemDataRole.UserRole)
        path = posixpath.join(self.directory, entry.name)
        suffix = " and everything inside it" if entry.folder else ""
        if not question_dialog(
            self,
            "Delete from reader",
            f"Permanently delete <b>{escape(path)}</b>{suffix} from the reader?",
            default_yes=False,
        ):
            return

        self.changed = True
        self.run(
            "Deleting…",
            lambda: self.driver.reader.delete(self.directory, entry),
            lambda _: self.load(self.directory, f"Deleted {path}."),
        )
