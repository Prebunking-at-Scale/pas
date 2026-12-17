from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from scraper_common import ChannelFeed
from tubescraper.__main__ import channels_downloader
from tubescraper.youtube import channel_shorts, channel_url
from yt_dlp.utils import DownloadError

CHANNEL_ID = "UCabcdefghijklmnopqrstuv"


@pytest.mark.parametrize(
    "channel, path",
    [
        ("@example", "@example"),
        ("@Příklad.Kanál", "@Příklad.Kanál"),
        ("@Espa%C3%B1a", "@Espa%C3%B1a"),
        (CHANNEL_ID, f"channel/{CHANNEL_ID}"),
        ("example", "@example"),
        ("EjemploEspaña", "@EjemploEspaña"),
        ("https://www.youtube.com/@Dr.Example/shorts?x=1", "@Dr.Example"),
    ],
)
def test_channel_url(channel, path):
    assert channel_url(channel) == f"https://youtube.com/{path}/shorts"


@pytest.mark.parametrize(
    "channel", ["Example News TV", "-", "", "https://www.tiktok.com/@example"]
)
def test_channel_url_rejects_names_that_cannot_be_channels(channel):
    assert channel_url(channel) is None


@pytest.mark.parametrize(
    "message, attempts",
    [
        (
            "ERROR: [youtube:tab] @example/shorts: Unable to download API page: "
            "HTTP Error 404: Not Found (caused by <HTTPError 404: Not Found>)",
            1,
        ),
        (
            "ERROR: [youtube:tab] @example: This channel does not have a shorts tab",
            1,
        ),
        (
            "ERROR: [youtube:tab] @example/shorts: This account has been terminated "
            "for a violation of YouTube's Terms of Service.",
            1,
        ),
        (
            "ERROR: [youtube:tab] @example/shorts: Unable to download API page: "
            "HTTP Error 429: Too Many Requests",
            3,
        ),
        (
            "ERROR: [youtube:tab] @example/shorts: Unable to download API page: "
            "CONNECT tunnel failed, response 502",
            3,
        ),
    ],
)
def test_channel_shorts_only_retries_when_another_proxy_could_help(message, attempts):
    def report_error(*args, **kwargs):
        # What YoutubeDL does with an error: ignoreerrors makes it return None
        if ydl.call_args.args[0].get("ignoreerrors"):
            return None
        raise DownloadError(message)

    with (
        patch("tubescraper.youtube.proxy_config") as proxy_config,
        patch("tubescraper.youtube.yt_dlp.YoutubeDL") as ydl,
        patch.object(channel_shorts.retry, "sleep"),
    ):
        proxy_config.get_proxy_details.return_value = ("http://proxy", 7)
        extract_info = ydl.return_value.__enter__.return_value.extract_info
        extract_info.side_effect = report_error
        with pytest.raises(DownloadError):
            channel_shorts("https://youtube.com/@example/shorts")
    assert extract_info.call_count == attempts
    proxy_config.proxy_succeeded.assert_not_called()


@patch("tubescraper.__main__.time")
@patch("tubescraper.__main__.update_cursor")
@patch("tubescraper.__main__.fetch_cursor")
@patch("tubescraper.__main__.scrape_shorts")
@patch("tubescraper.__main__.channel_shorts")
def test_channels_downloader_carries_on_after_bad_channels(
    channel_shorts, scrape_shorts, fetch_cursor, update_cursor, time
):
    org_id = uuid4()
    storage_client = MagicMock()
    feeds = [
        ChannelFeed(
            id=uuid4(), organisation_id=org_id, channel=name, platform="youtube"
        )
        for name in ("Example News TV", "@gone", "@broken", "example")
    ]
    entries = [{"id": "abc123"}]
    channel_shorts.side_effect = [
        DownloadError("HTTP Error 404: Not Found"),
        TypeError("yt-dlp bug"),
        entries,
    ]

    channels_downloader(feeds, storage_client)

    assert [c.args[0] for c in channel_shorts.call_args_list] == [
        "https://youtube.com/@gone/shorts",
        "https://youtube.com/@broken/shorts",
        "https://youtube.com/@example/shorts",
    ]
    # The cursor is still stored under the saved name
    scrape_shorts.assert_called_once_with(
        entries, fetch_cursor.return_value, storage_client, "example", [org_id]
    )
    update_cursor.assert_called_once_with("example", scrape_shorts.return_value)
