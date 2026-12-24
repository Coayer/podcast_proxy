import logging
import os
import requests
from http import cookiejar
from urllib.parse import urlparse
from urllib.request import getproxies
from flask import Flask, Response, request
from werkzeug.middleware.proxy_fix import ProxyFix

EXTERNAL_PROXY: str | None = os.getenv("EXTERNAL_PROXY")
ENABLE_STREAMING_SAFETY_CHECK: bool = (
    os.getenv("ENABLE_STREAMING_SAFETY_CHECK", "false").lower() == "true"
)
TRUSTED_PROXY_COUNT: int = int(os.getenv("TRUSTED_PROXY_COUNT", "0"))

# Responses that relay upstream content get no script, plugin or same-origin
# rights, so a crafted feed or "episode" cannot run as podcasts.<your domain>
UNTRUSTED_CONTENT_CSP = "default-src 'none'; sandbox"


def parse_host_list(value: str | None) -> frozenset[str]:
    """Split a comma-separated host list, ignoring blanks and case"""
    return frozenset(
        host.strip().lower() for host in (value or "").split(",") if host.strip()
    )


def configured_proxy_hosts() -> set[str]:
    """Hosts of the proxies this process is configured to connect through.

    EXTERNAL_PROXY carries streams; feeds and yt-dlp use the standard HTTP_PROXY,
    HTTPS_PROXY and ALL_PROXY variables. Only those keys are read: getproxies()
    also returns NO_PROXY, which lists internal hosts that must stay blocked.
    """
    environment = getproxies()
    proxies = [EXTERNAL_PROXY, *(environment.get(k) for k in ("http", "https", "all"))]
    hosts = set()
    for proxy in proxies:
        if not proxy:
            continue
        # requests accepts a bare host:port, which urlparse finds no hostname in
        host = urlparse(proxy if "://" in proxy else f"http://{proxy}").hostname
        if host:
            hosts.add(host)
    return hosts


class BlockAllCookies(cookiejar.DefaultCookiePolicy):
    """Refuse to store or send cookies.

    One Session is shared by every request, so a cookie set by one upstream would
    otherwise be replayed on another user's request to that same host. Client
    cookies are already stripped by filter_headers, so nothing here relies on them.
    """

    def set_ok(self, cookie, request) -> bool:
        return False

    def return_ok(self, cookie, request) -> bool:
        return False


session: requests.Session = requests.Session()
session.cookies.set_policy(BlockAllCookies())


def create_app() -> Flask:
    app = Flask(__name__)

    # Stream URLs in generated feeds carry an HMAC of their target, so /stream/
    # only fetches what one of our feeds handed out instead of any URL at all
    app.config["STREAM_SIGNING_KEY"] = os.getenv("STREAM_SIGNING_KEY") or None
    # Upstream feed hosts /feed/ may fetch; empty allows any host
    app.config["FEED_ALLOWED_HOSTS"] = parse_host_list(os.getenv("FEED_ALLOWED_HOSTS"))

    from app.utils import install_connection_guard

    # A configured proxy is usually a private address (a VPN container), and
    # is the only internal host outgoing connections may reach
    install_connection_guard(trusted_hosts=configured_proxy_hosts())

    @app.after_request
    def add_security_headers(response: Response) -> Response:
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        # the web UI needs its own scripts; everything else relays upstream bytes
        if request.blueprint != "main":
            response.headers["Content-Security-Policy"] = UNTRUSTED_CONTENT_CSP
        return response

    logging.basicConfig(
        level=logging.INFO, format="[%(asctime)s] [%(levelname)s] %(message)s"
    )

    logging.info(f"Using proxy server: {EXTERNAL_PROXY}")
    logging.info(f"Streaming safety check enabled: {ENABLE_STREAMING_SAFETY_CHECK}")
    logging.info(f"Trusted reverse proxy count: {TRUSTED_PROXY_COUNT}")

    if TRUSTED_PROXY_COUNT > 0:
        # Trust X-Forwarded-Proto/Host/For from this many reverse proxy hops so
        # request.scheme/host reflect the client-facing address, not the
        # (typically plain HTTP) hop from the reverse proxy to this app.
        app.wsgi_app = ProxyFix(  # type: ignore[method-assign]
            app.wsgi_app,
            x_for=TRUSTED_PROXY_COUNT,
            x_proto=TRUSTED_PROXY_COUNT,
            x_host=TRUSTED_PROXY_COUNT,
        )

    if not app.config["STREAM_SIGNING_KEY"]:
        logging.warning(
            "STREAM_SIGNING_KEY is not set: /stream/ will fetch any URL it is given"
        )
    elif not app.config["FEED_ALLOWED_HOSTS"]:
        logging.warning(
            "FEED_ALLOWED_HOSTS is not set: /feed/ will sign the stream URLs of any "
            "feed it is given, so STREAM_SIGNING_KEY alone does not stop open relaying"
        )
    logging.info(
        f"Feed hosts allowed: {sorted(app.config['FEED_ALLOWED_HOSTS']) or 'any'}"
    )

    from app.main import bp as main_bp

    app.register_blueprint(main_bp)

    from app.feed import bp as feed_bp

    app.register_blueprint(feed_bp, url_prefix="/feed")

    from app.stream import bp as stream_bp

    app.register_blueprint(stream_bp, url_prefix="/stream")

    return app
