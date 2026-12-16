"""Immutable local image snapshots and bounded HTTPS imports."""
import hashlib
import http.client
import io
import ipaddress
import os
import re
import socket
import ssl
import tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from PIL import Image, UnidentifiedImageError

MAX_BYTES = 16 * 1024 * 1024
SUFFIXES = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
ASSET_ID = re.compile(r"asset_[0-9a-f]{64}")


def snapshot(root, content):
    if len(content) > MAX_BYTES:
        raise ValueError("image exceeds 16 MiB")
    try:
        with Image.open(io.BytesIO(content)) as image:
            suffix = SUFFIXES.get(image.format)
            if not suffix or image.width * image.height > 40_000_000:
                raise ValueError("expected a JPEG, PNG or WebP of at most 40 megapixels")
            image.verify()
        with Image.open(io.BytesIO(content)) as image:
            image.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("invalid image") from exc
    key = "asset_" + hashlib.sha256(content).hexdigest()
    directory = Path(root) / "assets"
    directory.mkdir(exist_ok=True, parents=True)
    path = directory / (key + suffix)
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
            try:
                tmp.write(content)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    return key


def asset_path(root, key):
    if not isinstance(key, str) or not ASSET_ID.fullmatch(key):
        raise ValueError("expected a frozen asset_id")
    for suffix in SUFFIXES.values():
        path = Path(root) / "assets" / (key + suffix)
        if path.is_file():
            return path
    raise ValueError(f"unknown asset: {key}")


def download_image(url):
    for _ in range(4):
        parts = urlsplit(url)
        if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
                or parts.port not in {443, None}):
            raise ValueError("expected a public HTTPS image URL")
        # Pin the resolved address for this connection, retaining hostname verification and SNI.
        addresses = socket.getaddrinfo(parts.hostname, 443, type=socket.SOCK_STREAM)
        ips = [entry[4][0] for entry in addresses]
        if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
            raise ValueError("image URL must resolve to a public address")
        conn = http.client.HTTPSConnection(parts.hostname, timeout=12)
        try:
            with socket.create_connection((ips[0], 443), timeout=12) as raw:
                conn.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=parts.hostname)
                path = parts.path or "/"
                conn.request("GET", path + ("?" + parts.query if parts.query else ""))
                response = conn.getresponse()
                if response.status in {301, 302, 303, 307, 308} and response.getheader("Location"):
                    url = urljoin(url, response.getheader("Location"))
                    continue
                if response.status != 200:
                    raise ValueError(f"image server returned HTTP {response.status}")
                return response.read(MAX_BYTES + 1)
        finally:
            conn.close()
    raise ValueError("too many image redirects")
