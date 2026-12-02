from calibre.customize import InterfaceActionBase


class EbookRepair(InterfaceActionBase):
    name = "Ebook Metadata Repair"
    description = "Repair selected books using verified ebook editions."
    supported_platforms = ("windows", "osx", "linux")
    author = "Parmesh"
    version = (1, 0, 0)
    minimum_calibre_version = (9, 19, 0)
    actual_plugin = (
        "calibre_plugins.ebook_metadata_repair_calibre_plugin.action:RepairAction"
    )

    def is_customizable(self):
        return True

    def config_widget(self):
        from calibre_plugins.ebook_metadata_repair_calibre_plugin.stores import (
            preferences,
        )
        from qt.core import QFormLayout, QLineEdit, QWidget

        widget = QWidget()
        layout = QFormLayout(widget)
        widget.key = QLineEdit(preferences().get("google_key", ""))
        widget.key.setEchoMode(QLineEdit.EchoMode.Password)
        layout.addRow("Google Books API key (optional)", widget.key)
        return widget

    def save_settings(self, widget):
        from calibre_plugins.ebook_metadata_repair_calibre_plugin.stores import (
            preferences,
        )

        preferences()["google_key"] = widget.key.text().strip()
