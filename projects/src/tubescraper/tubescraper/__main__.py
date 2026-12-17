import logging
import os
import random
import time
from typing import Iterable
from uuid import UUID

import click
import structlog
from pas_log import pas_setup_structlog
from scraper_common import ChannelFeed, KeywordFeed
from scraper_common.storage import (
    DiskStorageClient,
    GoogleCloudStorageClient,
    StorageClient,
)
from structlog.contextvars import bind_contextvars

from tubescraper.coreapi import PLATFORM, api_client, fetch_cursor, update_cursor
from tubescraper.scrape import rescrape_short, scrape_shorts
from tubescraper.youtube import channel_shorts, channel_url, keyword_shorts

type TargetOrgMapping = dict[str, list[UUID]]

SHORTS_PER_TARGET = 100
STORAGE_BUCKET_NAME = os.environ["STORAGE_BUCKET_NAME"]
STORAGE_PATH_PREFIX = "tubescraper"

# How long the rescraper leaves a video alone after trying it, and after finding
# it's unavailable or age-restricted
RESCRAPE_INTERVAL_SECONDS = 60 * 60
UNAVAILABLE_INTERVAL_SECONDS = 24 * 60 * 60
RESCRAPE_COOLDOWN_SECONDS = 60
# Used when every target was skipped, so we don't ask the API for the same list
# every minute
RESCRAPE_IDLE_COOLDOWN_SECONDS = 30 * 60

log_level = pas_setup_structlog()
logging.getLogger(__name__).setLevel(log_level)
logger: structlog.BoundLogger = structlog.get_logger(__name__)


def get_storage_client() -> StorageClient:
    if STORAGE_BUCKET_NAME == "local":
        return DiskStorageClient("youtube")
    return GoogleCloudStorageClient(STORAGE_BUCKET_NAME, STORAGE_PATH_PREFIX)


def preprocess_keyword_feeds(feeds: list[KeywordFeed]) -> TargetOrgMapping:
    """Deduplicates organisation ids from the feeds. We should probably do this in the
    api.
    """
    result: TargetOrgMapping = {}
    for feed in feeds:
        for keyword in feed.keywords:
            result[keyword] = result.get(keyword, []) + [feed.organisation_id]

    return result


def preprocess_channel_feeds(feeds: Iterable[ChannelFeed]) -> TargetOrgMapping:
    result: TargetOrgMapping = {}
    for feed in feeds:
        if feed.platform != "youtube":
            continue
        result[feed.channel] = result.get(feed.channel, []) + [feed.organisation_id]

    return result


def channels_downloader(
    channel_feeds: list[ChannelFeed], storage_client: StorageClient
) -> None:
    log = logger.bind()
    channels = preprocess_channel_feeds(channel_feeds)
    for i, (channel, orgs) in enumerate(channels.items()):
        _ = bind_contextvars(channel_name=channel)
        url = channel_url(channel)
        if not url:
            log.warning(
                "channel is not a youtube handle or id, skipping",
                event_metric="channel_invalid",
                media_feed=channel,
            )
            continue

        if i > 0:
            sleep_for = random.uniform(10, 20)
            log.info(f"sleeping {sleep_for:.1f}s between channels")
            time.sleep(sleep_for)

        log.info(f"archiving a new channel: {channel}")

        try:
            entries = channel_shorts(url, SHORTS_PER_TARGET)
        except Exception as ex:
            # yt-dlp can raise anything, and one bad channel mustn't end the run
            log.error(
                "youtube error or media feed probably does not exist, skipping",
                media_feed=channel,
                exc_info=ex,
            )
            continue

        try:
            cursor = fetch_cursor(channel)
            next_cursor = scrape_shorts(entries, cursor, storage_client, channel, orgs)
            if next_cursor:
                update_cursor(channel, next_cursor)
        except ValueError as ex:
            log.error(
                "failed to scrape channel, skipping",
                media_feed=channel,
                exc_info=ex,
            )
            continue


def keywords_downloader(
    keyword_feeds: list[KeywordFeed], storage_client: StorageClient
) -> None:
    log = logger.new()

    processed_keywords = preprocess_keyword_feeds(keyword_feeds)

    # Process keywords in a random order to avoid always scraping the same ones
    keywords = list(processed_keywords.keys())
    random.shuffle(keywords)

    for i, keyword in enumerate(keywords):
        if i > 0:
            sleep_for = random.uniform(10, 20)
            log.info(f"sleeping {sleep_for:.1f}s between keywords")
            time.sleep(sleep_for)

        org_ids = processed_keywords[keyword]

        bind_contextvars(keyword=keyword)
        log.info(f"archiving a new keyword: {keyword}")

        try:
            cursor = fetch_cursor(keyword)
            entries = keyword_shorts(keyword, SHORTS_PER_TARGET)
            next_cursor = scrape_shorts(entries, cursor, storage_client, keyword, org_ids)
            if next_cursor:
                update_cursor(keyword, next_cursor)
        except ValueError as ex:
            log.error(
                "youtube error or search failed for keyword, skipping",
                keyword=keyword,
                exc_info=ex,
            )
            continue


def rescrape_pass(skip_until: dict[str, float]) -> int:
    """Rescrape the current targets once.

    The API picks targets by how long ago their stats last changed, so a video that
    is unavailable or whose stats stay the same is returned on every pass. skip_until
    holds the time.monotonic() value at which each video can be tried again.

    Returns:
        The number of videos we tried to rescrape."""
    log = logger.bind()
    attempted = 0
    skipped = 0
    for target in api_client.get_rescrape_targets(PLATFORM, min_age_hours=1, limit=100):
        video_id = target["id"]
        if time.monotonic() < skip_until.get(video_id, 0):
            skipped += 1
            continue

        attempted += 1
        skip_until[video_id] = time.monotonic() + RESCRAPE_INTERVAL_SECONDS
        try:
            log.info(f"rescraping {video_id}")
            if not rescrape_short(target):
                skip_until[video_id] = time.monotonic() + UNAVAILABLE_INTERVAL_SECONDS
        except ValueError as ex:
            log.error(
                "youtube error or rescrape failed",
                exc_info=ex,
            )
            continue
        time.sleep(random.uniform(5, 15))
    log.info(
        "re-scrape pass complete, cooling down", attempted=attempted, skipped=skipped
    )
    return attempted


def rescrape_shorts() -> None:
    skip_until: dict[str, float] = {}
    while True:
        logger.info("starting new re-scrape pass")
        attempted = rescrape_pass(skip_until)
        time.sleep(
            RESCRAPE_COOLDOWN_SECONDS if attempted else RESCRAPE_IDLE_COOLDOWN_SECONDS
        )


@click.group()
def cli() -> None:
    """Scrape YouTube shorts from channels or keywords."""
    pass


@cli.command()
def channels() -> None:
    """Scrape YouTube shorts from channels."""
    log = logger.new()
    log.info("Tubescraper starting up...", mode="channels")

    storage_client = get_storage_client()
    channel_feeds = api_client.fetch_channel_feeds()
    channels_downloader(channel_feeds, storage_client)


@cli.command()
def keywords() -> None:
    """Scrape YouTube shorts from keywords."""
    log = logger.new()
    log.info("Tubescraper starting up...", mode="keywords")

    storage_client = get_storage_client()
    keyword_feeds = api_client.fetch_keyword_feeds()
    keywords_downloader(keyword_feeds, storage_client)


@cli.command()
def rescrape() -> None:
    """Rescrape YouTube shorts"""
    log = logger.new()
    log.info("Tubescraper starting up...", mode="rescrape")
    rescrape_shorts()


if __name__ == "__main__":
    cli()
