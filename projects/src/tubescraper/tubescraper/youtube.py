import io
import os
import re
import tempfile
from typing import Any, cast

import structlog
import yt_dlp
from scraper_common import proxy_config
from structlog.contextvars import bind_contextvars
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential
from yt_dlp.networking.impersonate import ImpersonateTarget

logger: structlog.BoundLogger = structlog.get_logger(__name__)

POT_PROVIDER_URL = os.environ.get("POT_PROVIDER_URL", "")

# A blocked proxy is benched for PROXY_BLOCK_BASE seconds, doubling with each
# further block in a row up to PROXY_BLOCK_MAX. Some of YouTube's flags on our
# proxies have cleared within an hour, so retrying every few minutes wastes requests.
PROXY_BLOCK_BASE = 30 * 60
PROXY_BLOCK_MAX = 6 * 60 * 60

# Substrings of yt-dlp errors that mean YouTube has flagged the requesting IP,
# rather than there being a problem with the video itself.
BLOCK_SIGNATURES = (
    # The bot check is "Sign in to confirm you're not a bot" or "... you're human".
    # Don't match on "Sign in to confirm": age-restricted videos say that too.
    "not a bot",
    "re human",
    "HTTP Error 403",
    "HTTP Error 429",
    "try again later",
    "rate-limited",
    "captcha",
    # Also comes without "try again later". Most videos that fail with it download
    # through another proxy.
    "This content isn’t available",
    "This content isn't available",
)

GEO_BLOCK_SIGNATURE = "not made this video available in your country"

# Substrings of yt-dlp errors that mean we can't get the video through any proxy,
# because it has been deleted, removed, made private or age-restricted.
VIDEO_ERROR_SIGNATURES = (
    "This video is unavailable",
    "Video unavailable",
    "Private video",
    "This video has been removed",
    "confirm your age",
)

# Substrings of yt-dlp errors that mean we can't list a channel through any proxy
CHANNEL_ERROR_SIGNATURES = (
    "HTTP Error 404",
    "does not have a shorts tab",
    "This channel does not exist",
    "This account has been terminated",
)

CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
HANDLE_IN_URL = re.compile(r"youtube\.com/(@[^\s/?#]+)", re.IGNORECASE)
# YouTube handles are 3 to 30 characters and can use most alphabets
HANDLE_WITHOUT_AT = re.compile(r"[^\s/?#]{3,30}")


def is_proxy_block(ex: BaseException) -> bool:
    """Whether the error looks like YouTube blocking the proxy's IP."""
    message = str(ex)
    return any(signature in message for signature in BLOCK_SIGNATURES)


def is_video_error(ex: BaseException) -> bool:
    """Whether the error is about the video itself, so another proxy won't help."""
    message = str(ex)
    # Blocks and geo-blocks can come with "Video unavailable"
    if is_proxy_block(ex) or GEO_BLOCK_SIGNATURE in message:
        return False
    return any(signature in message for signature in VIDEO_ERROR_SIGNATURES)


def should_retry_video(ex: BaseException) -> bool:
    return isinstance(ex, Exception) and not is_video_error(ex)


def is_channel_error(ex: BaseException) -> bool:
    """Whether the error is about the channel itself, so another proxy won't help."""
    message = str(ex)
    return any(signature in message for signature in CHANNEL_ERROR_SIGNATURES)


def should_retry_channel(ex: BaseException) -> bool:
    return isinstance(ex, Exception) and not is_channel_error(ex)


def bench_proxy_if_blocked(ex: Exception, proxy_id: int) -> None:
    """Deactivate the proxy for a while if the error looks like an IP block."""
    if is_proxy_block(ex):
        logger.warning(
            "proxy appears blocked by youtube, deactivating",
            event_metric="proxy_blocked",
            proxy_id=proxy_id,
        )
        proxy_config.bench_proxy(proxy_id, PROXY_BLOCK_BASE, PROXY_BLOCK_MAX)


def channel_url(channel: str) -> str | None:
    """Build the shorts listing URL for a channel.

    Some channels are saved as a handle without its @, a link or a display name.

    Returns:
        The URL, or None if the name can't be a handle or an ID."""
    if CHANNEL_ID.fullmatch(channel):
        return f"https://youtube.com/channel/{channel}/shorts"
    if match := HANDLE_IN_URL.search(channel):
        channel = match.group(1)
    elif HANDLE_WITHOUT_AT.fullmatch(channel) and not channel.startswith("@"):
        channel = f"@{channel}"
    if not channel.startswith("@"):
        return None
    return f"https://youtube.com/{channel}/shorts"


@retry(
    reraise=True,
    retry=retry_if_exception(should_retry_channel),
    stop=stop_after_attempt(3),
    wait=wait_exponential(min=30, max=120),
)
def channel_shorts(url: str, num: int = 200) -> list[dict[Any, Any]]:
    """fetch channel video entries"""

    proxy_addr, proxy_id = proxy_config.get_proxy_details()
    bind_contextvars(proxy_id=proxy_id)

    opts = {
        "playlist_items": f"1:{num}",
        "retries": 5,
        "sleep_interval": 10.0,
        "max_sleep_interval": 20.0,
        "sleep_interval_requests": 1.0,
        "impersonate": ImpersonateTarget(client="chrome"),
        "logtostderr": True,
        "proxy": proxy_addr,
        "lazy_playlist": True,
        "extract_flat": True,
        "extractor_args": {
            "youtubepot-bgutilhttp": {"base_url": [POT_PROVIDER_URL]},
        },
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            logger.info(f"fetching entries for {url}")
            info = ydl.extract_info(url, download=False)
            proxy_config.proxy_succeeded(proxy_id)

            if not info:
                raise ValueError("Empty info dict")

            entries = info.get("entries")
            if not isinstance(entries, list):
                raise ValueError("No or malformed entries")
    except yt_dlp.utils.DownloadError as ex:
        bench_proxy_if_blocked(ex, proxy_id)
        raise

    filtered = list(filter(None, entries))
    filtered = [x for x in filtered if "/shorts/" in x.get("url", "")]

    return filtered


@retry(reraise=True, stop=stop_after_attempt(3), wait=wait_exponential(min=30, max=120))
def keyword_shorts(keyword, num: int = 200) -> list[dict[Any, Any]]:
    proxy_addr, proxy_id = proxy_config.get_proxy_details()
    bind_contextvars(proxy_id=proxy_id)

    opts = {
        "playlist_items": f"1:{num}",
        "retries": 5,
        "sleep_interval": 10.0,
        "max_sleep_interval": 20.0,
        "sleep_interval_requests": 1.0,
        "impersonate": ImpersonateTarget(client="chrome"),
        "ignoreerrors": "only_download",
        "logtostderr": True,
        "proxy": proxy_addr,
        "lazy_playlist": True,
        "extract_flat": True,
        "extractor_args": {
            "youtubepot-bgutilhttp": {"base_url": [POT_PROVIDER_URL]},
        },
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            logger.info(f"downloading entries for {keyword}")
            info = ydl.extract_info(
                # the sp parameter is a pre-computed search query that only matches
                # shorts uploaded in the last week
                f'https://www.youtube.com/results?search_query="{keyword}"&sp=CAISBggDEAkYAQ%253D%253D',
                download=False,
            )
            proxy_config.proxy_succeeded(proxy_id)

            if not info:
                raise ValueError("Empty info dict")

            entries = info.get("entries")
            if not isinstance(entries, list):
                raise ValueError("No or malformed entries")
    except yt_dlp.utils.DownloadError as ex:
        bench_proxy_if_blocked(ex, proxy_id)
        raise

    filtered = list(filter(None, entries))
    return filtered


@retry(
    reraise=True,
    retry=retry_if_exception(should_retry_video),
    stop=stop_after_attempt(3),
    wait=wait_exponential(min=30, max=120),
)
def video_details(entry_id: str, buf: io.BytesIO | None = None) -> dict[Any, Any]:
    """Get details about a video. If buf is specified, download the video file
    into the buffer."""
    proxy_addr, proxy_id = proxy_config.get_proxy_details()
    bind_contextvars(proxy_id=proxy_id)

    download = buf is not None

    with tempfile.TemporaryDirectory() as tmpdir:
        # YouTube no longer serves format 18 (progressive mp4) to most clients,
        # so video and audio are fetched separately and ffmpeg-merged, which
        # needs a real output file rather than stdout.
        ctx = {
            "outtmpl": os.path.join(tmpdir, "%(id)s.%(ext)s"),
            "logtostderr": True,
            "format": "18/bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
            # Prefer the format closest to 480p over the highest resolution,
            # to keep file sizes near what format 18 (360p) used to give us.
            "format_sort": ["res:480"],
            "merge_output_format": "mp4",
            "proxy": proxy_addr,
            "impersonate": ImpersonateTarget(client="chrome"),
            "extractor_args": {
                "youtube": {
                    "player_skip": ["configs", "initial_data"],
                    "skip": ["dash", "hls", "translated_subs", "subs"],
                    "player_js_version": ["actual"],
                },
                "youtubepot-bgutilhttp": {"base_url": [POT_PROVIDER_URL]},
            },
        }
        try:
            with yt_dlp.YoutubeDL(ctx) as video:
                details = video.extract_info(entry_id, download=download)
                proxy_config.proxy_succeeded(proxy_id)
                details = cast(dict[Any, Any], details)
        except yt_dlp.utils.DownloadError as ex:
            bench_proxy_if_blocked(ex, proxy_id)
            raise

        if buf is not None:
            filepath = details["requested_downloads"][0]["filepath"]
            buf.seek(0)
            with open(filepath, "rb") as f:
                buf.write(f.read())
            logger.debug(f"downloaded bytes: {buf.tell()}")
            buf.seek(0)

    return details
