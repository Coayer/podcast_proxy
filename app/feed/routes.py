import hashlib
import requests
import base64
import logging
from collections.abc import Collection
from datetime import datetime
import app
from app.utils import read_capped, safe_get, sign_stream_url
from flask import Response, current_app, url_for, request
from urllib.parse import urlparse
from lxml import etree

from app.feed import bp

MAX_FEED_BYTES = 10_000_000  # generous: even long-running shows sit well under this

XML_NAMESPACES: dict[str, str] = {
    "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
    "media": "http://search.yahoo.com/mrss/",
    "atom": "http://www.w3.org/2005/Atom",
}


def create_proxied_stream_url(original_url: str) -> str:
    """Create encoded URL to stream file at a given URL through the proxy server"""
    encoded_url = base64.urlsafe_b64encode(original_url.encode()).decode()
    key = current_app.config["STREAM_SIGNING_KEY"]
    if key:
        return url_for(
            "stream.proxy_signed_media",
            signature=sign_stream_url(key, original_url),
            encoded_url=encoded_url,
            _external=True,
            _scheme=request.scheme,
        )
    return url_for(
        "stream.proxy_media",
        encoded_url=encoded_url,
        _external=True,
        _scheme=request.scheme,
    )


def is_feed_xml(content: bytes) -> bool:
    """True if content is well-formed XML whose root element is RSS, Atom or RDF"""
    try:
        parser = etree.XMLParser(resolve_entities=False, no_network=True)
        root = etree.fromstring(content, parser=parser)
    except etree.XMLSyntaxError:
        return False
    return etree.QName(root).localname in {"rss", "feed", "RDF"}


def fetch_rss_feed(feed_url: str, allowed_hosts: Collection[str] = ()) -> str | None:
    """Get RSS feed XML, following redirects only to allowed_hosts if any are given"""
    try:
        response = safe_get(
            app.session, feed_url, allowed_hosts=allowed_hosts, stream=True
        )
        response.raise_for_status()

        content = read_capped(response, MAX_FEED_BYTES)

        # Parse rather than sniff: libmagic reads only the first 1KB and calls
        # declaration-less feeds with HTML in their show notes (e.g. The Guardian) HTML
        if not is_feed_xml(content):
            raise ValueError("Content is not an RSS, Atom or RDF feed")

        # XML defaults to UTF-8 when the response declares no charset
        return content.decode(response.encoding or "utf-8", errors="replace")
    except requests.RequestException as e:
        logging.error(f"Error fetching feed: {e}")
        return None
    except ValueError as e:
        logging.error(f"Requested feed was unsafe: {e}")
        return None


def rewrite_rss_enclosure_urls(feed_content: str, proxy_feed_url: str) -> bytes | None:
    """Rewrite media enclosure URLs and self-referencing elements to proxy through server's address"""
    try:
        root = etree.fromstring(
            feed_content.encode(), parser=etree.XMLParser(strip_cdata=False)
        )

        channel = root.find("channel")

        # Rewrite <atom:link rel="self"> to point to proxy
        atom_self = channel.find('atom:link[@rel="self"]', namespaces=XML_NAMESPACES)
        if atom_self is not None:
            atom_self.set("href", proxy_feed_url)

        # Remove <itunes:new-feed-url> to prevent clients from migrating away
        new_feed_url = channel.find("itunes:new-feed-url", namespaces=XML_NAMESPACES)
        if new_feed_url is not None:
            channel.remove(new_feed_url)

        # Rewrite feed-level <link> to proxy URL
        link = channel.find("link")
        if link is not None:
            link.text = proxy_feed_url

        for item in root.findall("channel/item"):  # items = episodes
            enclosure = item.find("enclosure")
            if enclosure is None:
                continue  # e.g. trailer or show-notes items carrying no media

            original_url = enclosure.get("url")
            if not original_url:
                continue

            enclosure.set("url", create_proxied_stream_url(original_url))

        return etree.tostring(root)
    except Exception as e:
        logging.error(f"Error rewriting feed: {e}")
        return None


def rewrite_youtube_feed(feed_content: str) -> bytes | None:
    """Create an RSS feed from a YouTube channel XML feed"""
    try:
        youtube_channel_feed = etree.fromstring(
            feed_content.encode(),
            parser=etree.XMLParser(strip_cdata=False, remove_blank_text=True),
        )

        podcast_feed = etree.parse("./app/feed/feed_skeleton.xml")
        channel = podcast_feed.find(
            "channel"
        )  # will contain all episode objects in final RSS feed

        for entry in youtube_channel_feed.findall(
            "atom:entry", namespaces=XML_NAMESPACES
        ):
            channel.append(convert_yt_entry_to_rss_item(entry))

        # use latest video thumbnail as podcast image, otherwise need YT API
        latest_image = channel.find("item/itunes:image", namespaces=XML_NAMESPACES)
        latest_thumbnail = (
            latest_image.get("href") if latest_image is not None else None
        )  # a channel with no videos yields no thumbnail

        convert_yt_channel_to_podcast_channel(
            youtube_channel_feed, channel, image_url=latest_thumbnail
        )

        return etree.tostring(podcast_feed, pretty_print=True)
    except Exception as e:
        logging.error(f"Error rewriting YouTube channel feed: {e}")
        return None


def convert_yt_channel_to_podcast_channel(
    youtube_feed: etree._Element, channel: etree._Element, image_url: str | None
) -> etree._Element:
    """Convert YouTube XML channel metadata into RSS podcast metadata"""
    link = youtube_feed.find(
        'atom:link[@rel="alternate"]', namespaces=XML_NAMESPACES
    ).get("href")
    title = youtube_feed.findtext("atom:title", namespaces=XML_NAMESPACES)
    description = f"Podcast feed for {title}"
    author = youtube_feed.findtext("atom:author/atom:name", namespaces=XML_NAMESPACES)

    channel.find("title").text = title
    channel.find("description").text = description
    channel.find("atom:link", namespaces=XML_NAMESPACES).set("href", link)
    channel.find("link").text = link
    channel.find("itunes:author", namespaces=XML_NAMESPACES).text = author
    if image_url is not None:
        channel.find("itunes:image", namespaces=XML_NAMESPACES).set("href", image_url)

    return channel


def convert_yt_entry_to_rss_item(entry: etree._Element) -> etree._Element:
    """Convert a YouTube XML feed <entry> into an RSS <item>"""
    item = etree.Element("item")  # new item to populate

    title = entry.findtext("atom:title", namespaces=XML_NAMESPACES)
    link = entry.find("atom:link[@rel='alternate']", namespaces=XML_NAMESPACES).get(
        "href"
    )
    description = entry.findtext(
        "media:group/media:description", namespaces=XML_NAMESPACES
    )

    pub_date = entry.findtext("atom:published", namespaces=XML_NAMESPACES)
    pub_date = datetime.fromisoformat(pub_date).strftime("%a, %d %b %Y %H:%M:%S +0000")

    def create_etree_element(element_name: str, element_text: str) -> etree._Element:
        element = etree.Element(element_name)
        element.text = element_text
        return element

    for name, text in [
        ("title", title),
        ("description", description),
        ("pubDate", pub_date),
        ("link", link),
    ]:
        item.append(create_etree_element(name, text))

    image_url = entry.find(
        "media:group/media:thumbnail", namespaces=XML_NAMESPACES
    ).get("url")
    item.append(etree.Element(f"{{{XML_NAMESPACES['itunes']}}}image", href=image_url))

    guid = etree.Element("guid", isPermaLink="false")
    video_id = entry.findtext(
        "yt:videoId", namespaces={"yt": "http://www.youtube.com/xml/schemas/2015"}
    )
    guid.text = hashlib.sha256(video_id.encode("utf-8")).hexdigest()[:32]
    item.append(guid)

    proxied_url = create_proxied_stream_url(link)
    item.append(
        etree.Element("enclosure", length="0", type="audio/mp4", url=proxied_url)
    )

    return item


@bp.route("/<path:feed_path>")
def proxy_feed(feed_path: str) -> Response | tuple[str, int]:
    """Create a proxied RSS feed for a podcast or YouTube channel"""
    youtube = feed_path.startswith("youtube/")
    if youtube:
        feed_path = (
            f"www.youtube.com/feeds/videos.xml?channel_id={feed_path.split('/')[1]}"
        )

    original_feed_url = f"https://{feed_path}"

    allowed_hosts = current_app.config["FEED_ALLOWED_HOSTS"]
    feed_host = (urlparse(original_feed_url).hostname or "").lower()
    if allowed_hosts and feed_host not in allowed_hosts:
        logging.warning(f"[{request.user_agent}] Refused feed host: {feed_host}")
        return "Feed host not allowed", 403

    logging.info(f"[{request.user_agent}] Creating feed: {original_feed_url}")

    feed_content = fetch_rss_feed(original_feed_url, allowed_hosts)
    if not feed_content:
        return "Failed to fetch feed", 500

    proxy_feed_url = f"https://{request.host}/feed/{feed_path}"

    if youtube:
        rewritten_feed = rewrite_youtube_feed(feed_content)
    else:
        rewritten_feed = rewrite_rss_enclosure_urls(feed_content, proxy_feed_url)

    if not rewritten_feed:
        return "Failed to rewrite feed", 500

    return Response(
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        + rewritten_feed,  # Apple podcasts requires the XML declaration
        mimetype="application/rss+xml",
    )
