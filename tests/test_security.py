"""Signed stream URLs, the feed host allowlist, connect-time address checks and
response headers: the controls that stop the proxy being an open relay."""

import base64
import http.server
import socket
import threading
import urllib.request
from unittest.mock import Mock, patch

import pytest
import requests
import urllib3.util.connection as urllib3_connection
from lxml import etree

from app.utils import (
    BlockedAddressError,
    guarded_create_connection,
    install_connection_guard,
    is_public_address,
    resolve_public,
    safe_media_type,
    sign_stream_url,
    stream_signature_valid,
)
import app as app_module
import app.utils.utils as utils_module

KEY = "test-signing-key"
EPISODE = "https://example.com/episode.mp3"

FEED = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>t</title>
<item><title>e</title><enclosure url="https://example.com/episode.mp3" type="audio/mpeg"/></item>
</channel></rss>"""


def encode(url):
    return base64.urlsafe_b64encode(url.encode()).decode()


@pytest.fixture
def signed_app(app):
    app.config["STREAM_SIGNING_KEY"] = KEY
    return app


@pytest.fixture
def signed_client(signed_app):
    return signed_app.test_client()


def addrinfo(*ips):
    return [
        (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))
        for ip in ips
    ]


# --- address checks -------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "169.254.169.254",  # cloud instance metadata
        "100.100.100.100",  # CGNAT: Tailscale addresses, missed by is_private
        "0.0.0.0",
        "::1",
        "::ffff:127.0.0.1",  # IPv4-mapped loopback
        "fe80::1%eth0",
        "fd7a:115c:a1e0::1",  # Tailscale IPv6 (ULA)
        "224.0.0.1",
    ],
)
def test_non_public_addresses_are_refused(address):
    assert not is_public_address(address)


@pytest.mark.parametrize("address", ["93.184.216.34", "1.1.1.1", "2606:4700:4700::1111"])
def test_public_addresses_are_allowed(address):
    assert is_public_address(address)


def test_resolve_public_refuses_a_name_with_any_internal_record(monkeypatch):
    """One public and one internal record must not pass on the first"""
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: addrinfo("93.184.216.34", "10.0.0.5"))
    with pytest.raises(ValueError, match="10.0.0.5"):
        resolve_public("mixed.example", 443)


def test_guard_refuses_internal_address_at_connect_time(monkeypatch):
    """DNS rebinding: the name now resolves internally, so no socket is opened"""
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: addrinfo("169.254.169.254"))
    unguarded = Mock()
    monkeypatch.setattr(utils_module, "_unguarded_create_connection", unguarded)

    with pytest.raises(BlockedAddressError):
        guarded_create_connection(("rebind.example", 80))
    unguarded.assert_not_called()


def test_guard_connects_to_the_vetted_ip_not_the_name(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: addrinfo("93.184.216.34"))
    unguarded = Mock(return_value="sock")
    monkeypatch.setattr(utils_module, "_unguarded_create_connection", unguarded)

    assert guarded_create_connection(("example.com", 443), 5) == "sock"
    unguarded.assert_called_once_with(("93.184.216.34", 443), 5)


def test_guard_lets_the_configured_proxy_through(monkeypatch):
    unguarded = Mock(return_value="sock")
    monkeypatch.setattr(utils_module, "_unguarded_create_connection", unguarded)
    monkeypatch.setattr(utils_module, "_trusted_connect_hosts", frozenset({"gluetun"}))

    assert guarded_create_connection(("gluetun", 8888)) == "sock"


def test_create_app_installs_the_guard(app):
    assert urllib3_connection.create_connection is guarded_create_connection


def test_rebinding_cannot_reach_a_real_local_server(app, monkeypatch):
    """End to end with real sockets: check_hostname is skipped entirely and the
    name points at a server on loopback, so only the connect-time guard stands
    between the request and that server."""
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    real_getaddrinfo = socket.getaddrinfo

    def rebinding_getaddrinfo(host, *args, **kwargs):
        if host == "rebind.example":
            return addrinfo("127.0.0.1")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", rebinding_getaddrinfo)
    try:
        with pytest.raises(requests.ConnectionError):
            requests.get(f"http://rebind.example:{port}/secret", timeout=5)
    finally:
        server.shutdown()

    assert hits == []


# --- signed stream URLs ---------------------------------------------------


def test_signature_round_trip():
    signature = sign_stream_url(KEY, EPISODE)
    assert stream_signature_valid(KEY, EPISODE, signature)
    assert not stream_signature_valid(KEY, EPISODE + "x", signature)
    assert not stream_signature_valid("other-key", EPISODE, signature)


def test_feed_hands_out_signed_stream_urls(signed_client):
    with patch("app.feed.routes.fetch_rss_feed", return_value=FEED.decode()):
        response = signed_client.get("/feed/example.com/rss", base_url="https://podcasts.example")

    url = etree.fromstring(response.data).find("channel/item/enclosure").get("url")
    signature = sign_stream_url(KEY, EPISODE)
    assert url == f"https://podcasts.example/stream/{signature}/{encode(EPISODE)}"


def test_signed_stream_url_is_served(signed_client):
    with patch("app.stream.routes.check_hostname"), patch(
        "app.stream.routes.generic_stream", return_value="streamed"
    ) as generic:
        response = signed_client.get(f"/stream/{sign_stream_url(KEY, EPISODE)}/{encode(EPISODE)}")

    assert response.status_code == 200
    generic.assert_called_once_with(EPISODE)


def test_signature_for_another_url_is_refused(signed_client):
    """A valid signature cannot be reused to fetch a different target"""
    with patch("app.stream.routes.generic_stream") as generic:
        response = signed_client.get(
            f"/stream/{sign_stream_url(KEY, EPISODE)}/{encode('https://attacker.example/page.html')}"
        )

    assert response.status_code == 403
    generic.assert_not_called()


def test_signed_youtube_url_with_bad_signature_is_refused(signed_client):
    with patch("app.stream.routes.youtube_stream") as youtube:
        response = signed_client.get(
            f"/stream/forged/{encode('https://www.youtube.com/watch?v=dQw4w9WgXcQ')}"
        )

    assert response.status_code == 403
    youtube.assert_not_called()


def test_unsigned_stream_url_is_refused_when_signing_is_on(signed_client):
    with patch("app.stream.routes.generic_stream") as generic:
        response = signed_client.get(f"/stream/{encode(EPISODE)}")

    assert response.status_code == 403
    generic.assert_not_called()


def test_unsigned_stream_url_still_works_when_signing_is_off(client):
    with patch("app.stream.routes.check_hostname"), patch(
        "app.stream.routes.generic_stream", return_value="streamed"
    ):
        response = client.get(f"/stream/{encode(EPISODE)}")

    assert response.status_code == 200


# --- feed host allowlist --------------------------------------------------


def test_feed_from_unlisted_host_is_refused(app):
    app.config["FEED_ALLOWED_HOSTS"] = frozenset({"feeds.megaphone.fm"})
    with patch("app.feed.routes.fetch_rss_feed") as fetch:
        response = app.test_client().get("/feed/attacker.example/evil.xml")

    assert response.status_code == 403
    fetch.assert_not_called()


def test_feed_from_listed_host_is_served(app):
    app.config["FEED_ALLOWED_HOSTS"] = frozenset({"feeds.megaphone.fm"})
    with patch("app.feed.routes.fetch_rss_feed", return_value=FEED.decode()) as fetch:
        response = app.test_client().get("/feed/feeds.megaphone.fm/ABC123")

    assert response.status_code == 200
    fetch.assert_called_once_with(
        "https://feeds.megaphone.fm/ABC123", frozenset({"feeds.megaphone.fm"})
    )


def test_feed_allowlist_is_not_fooled_by_userinfo(app):
    """example.com@attacker.example points at attacker.example"""
    app.config["FEED_ALLOWED_HOSTS"] = frozenset({"feeds.megaphone.fm"})
    with patch("app.feed.routes.fetch_rss_feed") as fetch:
        response = app.test_client().get("/feed/feeds.megaphone.fm@attacker.example/x")

    assert response.status_code == 403
    fetch.assert_not_called()


# --- response headers -----------------------------------------------------


def test_feed_responses_are_sandboxed(client):
    """A feed is attacker-influenced XML that browsers render, scripts included"""
    with patch("app.feed.routes.fetch_rss_feed", return_value=FEED.decode()):
        response = client.get("/feed/example.com/rss")

    assert "sandbox" in response.headers["Content-Security-Policy"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_web_ui_keeps_its_scripts(client):
    response = client.get("/")
    assert "Content-Security-Policy" not in response.headers


@pytest.mark.parametrize(
    "upstream_type, relayed",
    [
        ("audio/mpeg", "audio/mpeg"),
        ("audio/mp4; codecs=mp4a", "audio/mp4; codecs=mp4a"),
        ("video/mp4", "video/mp4"),
        ("text/html; charset=utf-8", "application/octet-stream"),
        ("image/svg+xml", "application/octet-stream"),
        ("application/xhtml+xml", "application/octet-stream"),
        (None, "application/octet-stream"),
    ],
)
def test_safe_media_type(upstream_type, relayed):
    assert safe_media_type(upstream_type) == relayed


def test_stream_never_relays_html(app):
    """Even with the safety check off, an HTML 'episode' is not served as HTML"""
    upstream = Mock(status_code=200, headers={"Content-Type": "text/html; charset=utf-8"})
    upstream.iter_content.return_value = iter([b"<script>alert(1)</script>"])

    with app.test_request_context("/stream/x"), patch(
        "app.stream.routes.safe_get", return_value=upstream
    ):
        from app.stream.routes import generic_stream

        response = generic_stream("https://example.com/page")

    assert response.headers["Content-Type"] == "application/octet-stream"


def test_install_connection_guard_lowercases_trusted_hosts(monkeypatch):
    monkeypatch.setattr(utils_module, "_trusted_connect_hosts", frozenset())
    install_connection_guard({"Gluetun"})
    assert utils_module._trusted_connect_hosts == frozenset({"gluetun"})


# --- configured proxies ---------------------------------------------------


PROXY_VARIABLES = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")


@pytest.fixture
def clean_proxy_env(monkeypatch):
    """No proxy configured, whatever the machine running the tests uses"""
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(app_module, "EXTERNAL_PROXY", None)
    # on macOS and Windows getproxies() otherwise falls back to system settings
    monkeypatch.setattr(
        app_module, "getproxies", urllib.request.getproxies_environment, raising=False
    )
    # create_app replaces the trusted hosts; restore them afterwards
    monkeypatch.setattr(utils_module, "_trusted_connect_hosts", frozenset())


@pytest.fixture
def local_proxy(monkeypatch):
    """A real HTTP proxy on loopback, recording the URLs it is asked for"""
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", "5")
            self.end_headers()
            self.wfile.write(b"audio")

        def log_message(self, *args):
            pass

    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, *args, **kwargs):
        if host == "episodes.example":
            return addrinfo("93.184.216.34")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{server.server_address[1]}", seen
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    "proxy, host",
    [
        ("http://gluetun:8888", "gluetun"),
        ("gluetun:8888", "gluetun"),
        ("192.168.1.5:8888", "192.168.1.5"),
        ("user:secret@gluetun:8888", "gluetun"),
        ("http://[fd00::5]:8888", "fd00::5"),
    ],
)
def test_external_proxy_host_is_trusted(clean_proxy_env, monkeypatch, proxy, host):
    monkeypatch.setattr(app_module, "EXTERNAL_PROXY", proxy)
    app_module.create_app()
    assert utils_module._trusted_connect_hosts == {host}


@pytest.mark.parametrize("variable", ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"])
def test_standard_proxy_variables_are_trusted(clean_proxy_env, monkeypatch, variable):
    monkeypatch.setenv(variable, "http://gluetun:8888")
    app_module.create_app()
    assert utils_module._trusted_connect_hosts == {"gluetun"}


def test_no_proxy_hosts_are_not_trusted(clean_proxy_env, monkeypatch):
    """NO_PROXY lists internal hosts: trusting them would open the SSRF hole"""
    monkeypatch.setenv("NO_PROXY", "localhost")
    app_module.create_app()
    assert utils_module._trusted_connect_hosts == frozenset()


@pytest.mark.parametrize("scheme", ["", "http://"])
def test_stream_goes_through_a_private_external_proxy(
    clean_proxy_env, monkeypatch, local_proxy, scheme
):
    """End to end with real sockets, from /stream/ to the proxy and back"""
    address, seen = local_proxy
    monkeypatch.setattr(app_module, "EXTERNAL_PROXY", scheme + address)
    client = app_module.create_app().test_client()

    response = client.get(f"/stream/{encode('http://episodes.example/ep.mp3')}")

    assert response.status_code == 200
    assert response.data == b"audio"
    assert seen == ["http://episodes.example/ep.mp3"]


def test_session_uses_a_private_proxy_from_the_environment(
    clean_proxy_env, monkeypatch, local_proxy
):
    """The route feeds and yt-dlp take, since neither is given EXTERNAL_PROXY"""
    address, seen = local_proxy
    monkeypatch.setenv("HTTP_PROXY", f"http://{address}")
    app_module.create_app()

    response = app_module.session.get("http://episodes.example/rss", timeout=5)

    assert response.content == b"audio"
    assert seen == ["http://episodes.example/rss"]


# --- allowlist on redirects -----------------------------------------------


def redirecting_session(*locations):
    """A session answering with each redirect in turn, then with FEED"""
    final = Mock(is_redirect=False, encoding="utf-8")
    final.iter_content.side_effect = lambda chunk_size: iter([FEED])
    session = Mock()
    session.get.side_effect = [
        *(Mock(is_redirect=True, headers={"Location": url}) for url in locations),
        final,
    ]
    return session


@pytest.fixture
def public_dns(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: addrinfo("93.184.216.34"))


@pytest.mark.parametrize(
    "locations",
    [
        ["https://attacker.example/evil.xml"],
        ["https://b.example/hop", "https://attacker.example/evil.xml"],
        ["//attacker.example/evil.xml"],
    ],
)
def test_feed_redirect_off_the_allowlist_is_refused(
    signed_app, monkeypatch, public_dns, locations
):
    """An open redirect on a listed host must not get an attacker's feed signed"""
    signed_app.config["FEED_ALLOWED_HOSTS"] = frozenset({"a.example", "b.example"})
    session = redirecting_session(*locations)
    monkeypatch.setattr(app_module, "session", session)

    response = signed_app.test_client().get("/feed/a.example/redirect")

    assert response.status_code == 500
    assert b"/stream/" not in response.data
    requested = [call.args[0] for call in session.get.call_args_list]
    assert not any("attacker.example" in url for url in requested)


@pytest.mark.parametrize(
    "allowed", [frozenset({"a.example", "b.example"}), frozenset()]
)
def test_permitted_feed_redirect_is_followed(app, monkeypatch, public_dns, allowed):
    """Between listed hosts (in any case), or anywhere when there is no list"""
    app.config["FEED_ALLOWED_HOSTS"] = allowed
    monkeypatch.setattr(app_module, "session", redirecting_session("https://B.example/rss"))

    response = app.test_client().get("/feed/a.example/rss")

    assert response.status_code == 200
    assert b"/stream/" in response.data


# --- startup warnings -----------------------------------------------------


@pytest.mark.parametrize(
    "key, hosts, warned",
    [
        (None, None, "STREAM_SIGNING_KEY is not set"),
        (KEY, None, "FEED_ALLOWED_HOSTS is not set"),
        (KEY, "feeds.megaphone.fm", None),
    ],
)
def test_startup_warns_while_the_relay_is_open(
    clean_proxy_env, monkeypatch, caplog, key, hosts, warned
):
    for name, value in (("STREAM_SIGNING_KEY", key), ("FEED_ALLOWED_HOSTS", hosts)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    app_module.create_app()

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    if warned is None:
        assert warnings == []
    else:
        assert len(warnings) == 1 and warned in warnings[0]


# --- addresses and types that hide another inside ---------------------------


@pytest.mark.parametrize(
    "address",
    [
        "64:ff9b::a9fe:a9fe",  # NAT64 form of 169.254.169.254
        "64:ff9b::a00:5",  # NAT64 form of 10.0.0.5
        "64:ff9b:1::a00:5",  # NAT64 local-use prefix
        "::127.0.0.1",  # deprecated IPv4-compatible form
        "2002:7f00:1::",  # 6to4 form of 127.0.0.1
    ],
)
def test_embedded_internal_ipv4_is_refused(address):
    assert not is_public_address(address)


def test_nat64_form_of_a_public_address_is_allowed():
    """On an IPv6-only network with DNS64, every IPv4 host resolves to one"""
    assert is_public_address("64:ff9b::5db8:d822")


@pytest.mark.parametrize(
    "upstream_type, relayed",
    [
        ("audio/mpeg, text/html", "application/octet-stream"),
        ("audio/mpeg; a=b, text/html", "audio/mpeg"),
        ('video/mp4; codecs="avc1, mp4a"', "video/mp4"),
        ("audio/", "application/octet-stream"),
        ("Audio/MPEG", "Audio/MPEG"),
        ("audio/x-m4a", "audio/x-m4a"),
    ],
)
def test_safe_media_type_never_relays_a_second_type(upstream_type, relayed):
    assert safe_media_type(upstream_type) == relayed
