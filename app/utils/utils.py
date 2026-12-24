import base64
import hashlib
import hmac
import magic
import re
import requests
import validators
import ipaddress
import socket
import urllib3.util.connection as urllib3_connection
from collections.abc import Collection, Iterable, Mapping
from typing import Any
from urllib.parse import urljoin, urlparse

MAX_REDIRECTS = 5

# Response headers safe to relay to the client. Notably excludes Set-Cookie (an
# arbitrary upstream must not set cookies on the proxy's own domain) and
# Content-Encoding (iter_content has already decompressed the body, so it lies).
ALLOWED_RESPONSE_HEADERS = {
    "content-type",
    "accept-ranges",
    "content-range",
    "last-modified",
    "etag",
    "cache-control",
    "expires",
    "age",
    "date",
}


# DNS64 resolvers on IPv6-only networks return IPv4 hosts inside this prefix
NAT64_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")


def is_public_address(address: str) -> bool:
    """True only for globally routable unicast addresses.

    is_global rather than a list of private ranges, so CGNAT (100.64.0.0/10,
    where Tailscale lives), benchmarking and other special ranges are refused too.
    IPv4-mapped (::ffff:127.0.0.1) and NAT64 (64:ff9b::7f00:1) IPv6 addresses are
    judged as the IPv4 address they carry. Other reserved IPv6 ranges are refused,
    including the deprecated IPv4-compatible form (::127.0.0.1).
    """
    ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop any IPv6 zone
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in NAT64_PREFIX:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def resolve_public(host: str, port: int | None) -> list[tuple]:
    """Resolve host to every address it has, refusing if any is not public.

    Every record is checked, IPv6 included: a name with one public and one
    internal address must not be allowed through on the strength of the first.
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise ValueError(f"Could not resolve host: {host}") from e

    addresses = {str(info[4][0]) for info in infos}
    blocked = sorted(a for a in addresses if not is_public_address(a))
    if blocked:
        raise ValueError(f"Attempted to use bad host: {host} {', '.join(blocked)}")
    return infos


def check_hostname(url: str) -> None:
    """Checks if URL is safe to stream from"""
    if not validators.url(url):
        raise ValueError(f"URL could not be validated: {url}")

    parsed_url = urlparse(url)
    if parsed_url.scheme not in ("http", "https"):
        raise ValueError(f"Only http and https URLs are allowed: {url}")

    hostname = parsed_url.hostname
    if hostname is None:
        raise ValueError(f"URL has no hostname: {url}")

    resolve_public(hostname, parsed_url.port)


class BlockedAddressError(OSError):
    """Raised at connect time for an address check_hostname would refuse.

    An OSError so urllib3 reports it like any other failed connection.
    """


_unguarded_create_connection = urllib3_connection.create_connection
_trusted_connect_hosts: frozenset[str] = frozenset()


def guarded_create_connection(
    address: tuple[str, int], *args: Any, **kwargs: Any
) -> socket.socket:
    """urllib3's create_connection, restricted to vetted public addresses.

    check_hostname resolves a name, then urllib3 used to resolve it again to
    connect. A DNS server answering a public IP the first time and an internal
    one the second (DNS rebinding) got straight past the check. Here the name is
    resolved once, every address is vetted, and the socket connects to those
    exact addresses. TLS still verifies the original hostname, which urllib3
    passes to the handshake separately.
    """
    host, port = address
    host = host.strip("[]")
    if host in _trusted_connect_hosts:
        return _unguarded_create_connection(address, *args, **kwargs)

    try:
        infos = resolve_public(host, port)
    except ValueError as e:
        raise BlockedAddressError(str(e)) from e

    last_error: OSError | None = None
    for info in infos:
        try:
            # an IP literal: urllib3 connects to it without another lookup
            return _unguarded_create_connection((str(info[4][0]), port), *args, **kwargs)
        except OSError as e:
            last_error = e
    raise last_error or BlockedAddressError(f"No address to connect to: {host}")


def install_connection_guard(trusted_hosts: Iterable[str] = ()) -> None:
    """Route every urllib3 connection in this process through the guard.

    Covers the shared requests session and yt-dlp (which uses requests when it
    is installed). trusted_hosts is for configured upstream proxies only.
    """
    global _trusted_connect_hosts
    _trusted_connect_hosts = frozenset(h.lower() for h in trusted_hosts)
    urllib3_connection.create_connection = guarded_create_connection


def sign_stream_url(key: str, url: str) -> str:
    """Short HMAC tying a /stream/ link to the exact URL it fetches"""
    mac = hmac.new(key.encode(), b"stream:" + url.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac[:16]).rstrip(b"=").decode()


def stream_signature_valid(key: str, url: str, signature: str) -> bool:
    return hmac.compare_digest(sign_stream_url(key, url), signature)


# Media types relayed as-is. Anything else (text/html, image/svg+xml, XML...)
# could render in a browser as a page on our domain, so it is downgraded.
SAFE_MEDIA_TYPE_PATTERN = re.compile(r"(?:audio|video)/[a-z0-9!#$&^_.+-]+")


def safe_media_type(content_type: str | None) -> str:
    """The upstream Content-Type if it is audio or video, else octet-stream.

    Repeated headers arrive joined by commas, and a browser may act on the last
    type listed, so nothing after a comma is ever relayed.
    """
    main_type = (content_type or "").split(";", 1)[0].strip().lower()
    if not content_type or not SAFE_MEDIA_TYPE_PATTERN.fullmatch(main_type):
        return "application/octet-stream"
    return main_type if "," in content_type else content_type


def safe_get(
    session: requests.Session,
    url: str,
    allowed_hosts: Collection[str] = (),
    **kwargs: Any,
) -> requests.Response:
    """GET a URL, re-checking the host on every redirect hop.

    check_hostname only vets the URL it is handed. Redirects are followed as normal
    (podcast CDNs rely on them heavily) but a permitted host is not allowed to
    bounce us to an internal address. When allowed_hosts is given, every hop must
    be on it, so an open redirect on a listed host cannot lead off the list.
    """
    for _ in range(MAX_REDIRECTS):
        host = (urlparse(url).hostname or "").lower()
        if allowed_hosts and host not in allowed_hosts:
            raise ValueError(f"Host is not on the allowed list: {host}")
        check_hostname(url)
        response = session.get(url, allow_redirects=False, **kwargs)

        if not response.is_redirect:
            return response

        # Location may be relative, so resolve it against the URL we just fetched
        url = urljoin(url, response.headers["Location"])
        response.close()  # discard the redirect body before following

    raise ValueError(f"Exceeded {MAX_REDIRECTS} redirects, last: {url}")


def filter_headers(headers: Iterable[tuple[str, str]]) -> dict[str, str]:
    """If server is run behind Cloudflare, many other headers are added which can prevent streaming from external server, so only keep a few"""
    # Lowercased because HTTP header names are case-insensitive
    allowed_headers = {
        "user-agent",
        "accept-encoding",
        "accept",
        "connection",
        "range",
        "icy-metadata",
    }
    return {
        header: value for header, value in headers if header.lower() in allowed_headers
    }


def filter_response_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Only relay upstream response headers that a media client actually needs"""
    filtered = {
        header: value
        for header, value in headers.items()
        # icy-* carry shoutcast stream metadata, which clients request via Icy-Metadata
        if header.lower() in ALLOWED_RESPONSE_HEADERS or header.lower().startswith("icy-")
    }

    # Content-Length is only still accurate if the body was not decompressed in
    # transit; without it clients lose seeking, so keep it when it is trustworthy
    was_decompressed = any(h.lower() == "content-encoding" for h in headers)
    content_length = headers.get("Content-Length")
    if content_length is not None and not was_decompressed:
        filtered["Content-Length"] = content_length

    return filtered


def read_capped(response: requests.Response, max_bytes: int) -> bytes:
    """Read a response body into memory, refusing to buffer more than max_bytes.

    Content-Length is not trusted, since an upstream can omit or understate it.
    """
    chunks = []
    total = 0

    for chunk in response.iter_content(chunk_size=8192):
        total += len(chunk)
        if total > max_bytes:
            response.close()
            raise ValueError(f"Response body exceeds {max_bytes} byte limit")
        chunks.append(chunk)

    return b"".join(chunks)


def check_file_mime(file_bytes: bytes, allowed_mime_types: set[str]) -> None:
    """Checks given bytes are of an approved MIME type"""
    detected_mime = magic.from_buffer(file_bytes[:1024], mime=True)

    if detected_mime not in allowed_mime_types:
        raise ValueError(f"Detected MIME type is not allowed: {detected_mime}")
