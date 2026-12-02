"""HTTP client for PC Transfer on stock XTEINK firmware."""

import hashlib
import http.client
import json
import posixpath
import re
import socket
import time
import unicodedata
import uuid
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from urllib.parse import quote, urlencode, urlsplit


class ReaderError(ValueError):
    pass


def address(text):
    text = text.strip()
    url = urlsplit(text if "://" in text else "http://" + text)
    if (
        url.scheme != "http"
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or not re.fullmatch(r"[\w.:-]+", url.hostname, re.ASCII)
    ):
        raise ReaderError(
            "Enter the local address shown on the reader, for example 192.168.3.3."
        )
    if url.port == 0:
        raise ReaderError("Use a port between 1 and 65535.")
    return url.hostname, url.port or 80


def valid_name(name):
    return (
        isinstance(name, str)
        and name not in ("", ".", "..")
        and not re.search(r"[/\\\x00-\x1f\x7f]", name)
    )


def folder_path(text):
    path = text.strip().rstrip("/")
    if path and (
        not path.startswith("/")
        or not all(valid_name(part) and '"' not in part for part in path[1:].split("/"))
    ):
        raise ReaderError("Use an absolute folder path, for example /Books.")
    return path or "/"


def filename(title, fmt):
    name = unicodedata.normalize("NFC", title or "Untitled")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", name)
    name = (
        name.encode("utf-8")[:180].decode("utf-8", "ignore").strip().rstrip(". ")
        or "Untitled"
    )
    if re.fullmatch(r"(CON|PRN|AUX|NUL|COM\d|LPT\d)(\..*)?", name, re.IGNORECASE):
        name = "_" + name
    return name + "." + fmt.lower()


@dataclass(frozen=True)
class Entry:
    name: str
    folder: bool
    size: int | None


class Reader:
    def __init__(self, endpoint):
        self.host, self.port = address(endpoint)
        self.status = {}

    def connection(self, timeout):
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    @staticmethod
    def check(response):
        if not 200 <= response.status < 300:
            raise ReaderError(
                f"Reader returned HTTP {response.status} {response.reason}."
            )

    def request(self, method, path, timeout=12):
        with closing(self.connection(timeout)) as conn:
            conn.request(method, path)
            response = conn.getresponse()
            self.check(response)
            data = response.read(4 * 1024 * 1024 + 1)
            if len(data) > 4 * 1024 * 1024:
                raise ReaderError("Reader response exceeds 4 MiB.")
            return data

    def identify(self, timeout=3):
        try:
            status = json.loads(self.request("GET", "/status", timeout=timeout))
        except ValueError:
            status = {}
        self.status = status if isinstance(status, dict) else {}
        if {"type", "isOk"} <= self.status.keys():
            if str(status["isOk"]).lower() != "true":
                raise ReaderError("The reader reports that its storage is unavailable.")
            if status.get("id"):
                return str(status["id"])
        # Older firmware returns the reader ID in an HTML fragment.
        info = self.request("GET", "/Read_info", timeout=timeout).decode(
            "utf-8", "replace"
        )
        match = re.search(
            r"\bID:\s*([^<\s]+?)(?=STA-MAC:|AP-MAC:|Version:|<|\s|$)", info
        )
        if match and "Version:" in info and "STA-MAC:" in info:
            return match[1]
        raise ReaderError("This address did not identify a stock XTEINK file manager.")

    def files(self, directory):
        query = urlencode({"dir": directory.rstrip("/") + "/"}, quote_via=quote)
        result = json.loads(self.request("GET", "/list?" + query))
        if not isinstance(result, list):
            raise ReaderError("The reader did not return a directory listing.")
        entries = []
        for row in result:
            if (
                not isinstance(row, dict)
                or row.get("type") not in ("dir", "file")
                or not valid_name(row.get("name"))
            ):
                raise ReaderError(
                    "The reader returned an unrecognized directory entry."
                )
            size = str(row.get("size", ""))
            entries.append(
                Entry(
                    row["name"],
                    row["type"] == "dir",
                    int(size) if size.isascii() and size.isdecimal() else None,
                )
            )
        return entries

    def lookup(self, directory, name):
        return next(
            (e for e in self.files(directory) if e.name.casefold() == name.casefold()),
            None,
        )

    def upload(self, directory, name, stream):
        directory = folder_path(directory)
        if not valid_name(name) or '"' in name:
            raise ReaderError("Invalid destination filename.")
        path = posixpath.join(directory, name)
        size = stream.seek(0, 2)
        stream.seek(0)
        if size == 0:
            raise ReaderError("The library file is empty.")
        if directory != "/":
            folder = self.lookup(*posixpath.split(directory))
            if not folder or not folder.folder:
                raise ReaderError(
                    f"Destination folder does not exist on the reader: {directory}"
                )
        existing = self.lookup(directory, name)
        if existing:
            if not existing.folder and existing.size in (size, None):
                digest = hashlib.sha256()
                for chunk in iter(partial(stream.read, 65536), b""):
                    digest.update(chunk)
                existing_path = posixpath.join(directory, existing.name)
                if (
                    existing.name == name
                    and self.download(existing_path) == digest.digest()
                ):
                    return size
            raise FileExistsError(path)
        boundary = uuid.uuid4().hex
        head = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="data"; filename="{path}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        digest = hashlib.sha256()
        try:
            with closing(self.connection(90)) as conn:
                conn.putrequest("POST", "/edit")
                conn.putheader(
                    "Content-Type", "multipart/form-data; boundary=" + boundary
                )
                conn.putheader("Content-Length", str(len(head) + size + len(tail)))
                conn.endheaders(head)
                for chunk in iter(partial(stream.read, 65536), b""):
                    digest.update(chunk)
                    conn.send(chunk)
                conn.send(tail)
                response = conn.getresponse()
                self.check(response)
        except (OSError, http.client.HTTPException) as exc:
            raise ReaderError(
                f"Transfer interrupted. Check {path} on the reader before retrying. {exc}"
            ) from exc
        for delay in (0, 0.3, 0.8):
            if delay:
                time.sleep(delay)
            entry = self.lookup(directory, name)
            if entry and not entry.folder and entry.size in (size, None):
                if self.download(path, expected_size=size) != digest.digest():
                    break
                return size
        raise ReaderError(
            f"Could not verify {path} on the reader. Check it before retrying."
        )

    def download(self, path, outfile=None, expected_size=None):
        digest = hashlib.sha256()
        received = 0
        with closing(self.connection(30)) as conn:
            conn.request("GET", quote(path))
            response = conn.getresponse()
            self.check(response)
            for chunk in iter(partial(response.read, 65536), b""):
                received += len(chunk)
                digest.update(chunk)
                if outfile is not None:
                    outfile.write(chunk)
            length = response.getheader("Content-Length")
        if (length is not None and received != int(length)) or (
            expected_size is not None and received != expected_size
        ):
            raise ReaderError(f"Incomplete read of {path}.")
        return digest.digest()

    def delete(self, directory, entry):
        # The card may have changed since the folder was opened.
        current = self.lookup(directory, entry.name)
        if current != entry:
            raise ReaderError(
                f"{entry.name} has changed. Refresh the folder and try again."
            )
        path = posixpath.join(directory, entry.name)
        if entry.folder:
            for child in self.files(path):
                self.delete(path, child)
        self.request("DELETE", "/edit?" + urlencode({"path": path}, quote_via=quote))
        if self.lookup(directory, entry.name):
            raise ReaderError(f"The reader still lists {path}. Deletion stopped.")


def connect(endpoint):
    # Keep the connection on the reader that answered discovery.
    reader = Reader(endpoint)
    error = ReaderError(f"No address found for {reader.host}.")
    for _, _, _, _, peer in socket.getaddrinfo(
        reader.host, reader.port, type=socket.SOCK_STREAM
    ):
        reader.host = peer[0]
        try:
            return reader, reader.identify()
        except (OSError, ReaderError, http.client.HTTPException) as exc:
            error = exc
    raise error


def find_reader(endpoint=""):
    if endpoint:
        return connect(endpoint)
    try:
        return connect("e-paper.local")
    except (OSError, ValueError, http.client.HTTPException):
        pass
    # A UDP route lookup picks the local interface without sending a packet.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect(("192.168.3.3", 80))
        if route.getsockname()[0].startswith("192.168.3."):
            return connect("192.168.3.3")
    raise ReaderError(
        "Open PC Transfer on the X4. If discovery fails, enter the reader’s address in the plugin settings."
    )
