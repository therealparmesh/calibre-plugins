"""Protocol tests for the stock XTEINK file manager."""

import json
import socket
import sys
import unittest
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from tempfile import TemporaryFile
from threading import Thread
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))
from reader import Entry, ReaderError, address, connect, filename, find_reader


@contextmanager
def simulated_reader():
    check = unittest.TestCase()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, data, status=200):
            if not isinstance(data, bytes):
                data = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            route = urlsplit(self.path)
            if route.path == "/status":
                self.reply(self.server.identity)
            elif route.path == "/Read_info":
                self.reply(self.server.info)
            elif route.path == "/list":
                (folder,) = parse_qs(route.query)["dir"]
                if (
                    not folder.endswith("/")
                    or self.server.files.get(folder.rstrip("/")) is not None
                ):
                    self.reply(b"Bad folder", 400)
                    return
                entries = []
                for path, data in self.server.files.items():
                    parent, _, name = path.rpartition("/")
                    if parent + "/" == folder:
                        entry = {
                            "name": name,
                            "type": "dir" if data is None else "file",
                        }
                        if data is not None and self.server.report_size:
                            entry["size"] = str(len(data))
                        entries.append(entry)
                self.reply(entries)
            else:
                data = self.server.files.get(unquote(route.path))
                self.reply(
                    data if data is not None else b"", 200 if data is not None else 404
                )

        def do_POST(self):
            check.assertEqual(self.path, "/edit")
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            self.server.posts += 1
            message = BytesParser(policy=policy.default).parsebytes(
                b"Content-Type: "
                + self.headers["Content-Type"].encode()
                + b"\r\n\r\n"
                + payload
            )
            (part,) = message.iter_parts()
            check.assertEqual(
                part.get_param("name", header="Content-Disposition"), "data"
            )
            data = part.get_payload(decode=True)
            if self.server.behavior == "drop connection":
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            if self.server.behavior == "error":
                self.reply(b"No space", 507)
                return
            if self.server.behavior != "silent failure":
                if self.server.behavior == "corrupt":
                    data = b"X" + data[1:]
                elif self.server.behavior == "short write":
                    data = data[:-5]
                self.server.files[part.get_filename()] = data
            self.reply(b"OK")

        def do_DELETE(self):
            route = urlsplit(self.path)
            check.assertEqual(route.path, "/edit")
            (path,) = parse_qs(route.query)["path"]
            if self.server.behavior == "ok":
                check.assertFalse(
                    any(k.startswith(path + "/") for k in self.server.files)
                )
                del self.server.files[path]
            self.reply(b"OK")

    class LoopbackServer(ThreadingHTTPServer):
        def server_bind(self):
            TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address

    with LoopbackServer(("127.0.0.1", 0), Handler) as server:
        server.identity = {"type": "SD", "isOk": "true", "id": "test-reader"}
        server.info = b""
        server.files = {"/Shelf": None}
        server.behavior = "ok"
        server.report_size = True
        server.posts = 0
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield f"127.0.0.1:{server.server_port}", server
        finally:
            server.shutdown()
            thread.join()


class StockTransfer(unittest.TestCase):
    def setUp(self):
        self.endpoint, self.server = self.enterContext(simulated_reader())
        self.reader, _ = connect(self.endpoint)

    def upload(self, name="Café #1 & 2.epub"):
        with TemporaryFile() as stream:
            stream.write(b"PK" + bytes(range(256)) * 1000)
            stream.seek(0)
            self.reader.upload("/Shelf", name, stream)

    def test_send_and_manage_folder(self):
        self.upload()
        self.assertEqual(
            self.server.files["/Shelf/Café #1 & 2.epub"],
            b"PK" + bytes(range(256)) * 1000,
        )
        self.upload()
        with self.assertRaises(FileExistsError):
            self.upload("CAFÉ #1 & 2.epub")
        self.assertEqual(self.server.posts, 1)
        self.reader.delete("/", self.reader.files("/")[0])
        self.assertEqual(self.server.files, {})

    def test_unacknowledged_or_partial_upload(self):
        for behavior in ("silent failure", "short write", "drop connection", "error"):
            with self.subTest(behavior=behavior):
                self.server.behavior = behavior
                with self.assertRaises(ReaderError):
                    self.upload(behavior + ".epub")
        self.assertEqual(self.server.posts, 4)

    def test_same_length_corruption(self):
        self.server.behavior = "corrupt"
        with self.assertRaisesRegex(ReaderError, "verify"):
            self.upload()

    def test_missing_destination_is_rejected_before_upload(self):
        self.server.files.clear()
        with self.assertRaisesRegex(ReaderError, "Destination folder"):
            self.upload()
        self.assertEqual(self.server.posts, 0)

    def test_unknown_size_requires_matching_bytes(self):
        self.server.report_size = False
        self.upload()
        self.server.behavior = "short write"
        with self.assertRaises(ReaderError):
            self.upload("Other.epub")

    def test_identity_and_unmounted_card(self):
        self.server.identity = {}
        with self.assertRaises(ReaderError):
            connect(self.endpoint)
        self.server.info = b"Version:XTOS 5<br>ID:abc123<br>STA-MAC:00<br>AP-MAC:11"
        self.assertEqual(connect(self.endpoint)[1], "abc123")
        self.server.identity = {"type": "SD", "isOk": False}
        with self.assertRaisesRegex(ReaderError, "storage"):
            connect(self.endpoint)

    def test_delete_rechecks_selection_and_result(self):
        self.server.files["/Shelf/book"] = b"content"
        with self.assertRaisesRegex(ReaderError, "changed"):
            self.reader.delete("/Shelf", Entry("book", False, 0))
        self.server.behavior = "silent failure"
        with self.assertRaisesRegex(ReaderError, "still lists"):
            self.reader.delete("/Shelf", self.reader.files("/Shelf")[0])
        self.assertIn("/Shelf/book", self.server.files)

    def test_path_validation(self):
        self.server.files["/.."] = None
        with self.assertRaises(ReaderError):
            self.reader.files("/")
        self.assertEqual(filename('A/B:"?', "epub"), "A_B___.epub")
        self.assertEqual(address("http://192.168.3.3/"), ("192.168.3.3", 80))
        with self.assertRaises(ReaderError):
            address("https://example.org/index.html")
        with self.assertRaises(ReaderError):
            address("192.168.3.3:0")

    def test_hotspot_discovery_stays_on_its_subnet(self):
        with (
            patch("reader.connect") as probe,
            patch("reader.socket.socket") as socket_factory,
        ):
            route = socket_factory.return_value.__enter__.return_value
            probe.side_effect = OSError("No reader")
            route.getsockname.return_value = ("10.0.0.34", 50000)
            with self.assertRaises(ReaderError):
                find_reader()
            probe.assert_called_once_with("e-paper.local")
            route.getsockname.return_value = ("192.168.3.4", 50000)
            probe.side_effect = [OSError("No mDNS"), (self.reader, "test-reader")]
            self.assertEqual(find_reader(), (self.reader, "test-reader"))
            probe.assert_called_with("192.168.3.3")


if __name__ == "__main__":
    unittest.main()
