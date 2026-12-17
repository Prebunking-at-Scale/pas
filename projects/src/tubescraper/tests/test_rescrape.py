from unittest.mock import patch

import pytest
from tubescraper.__main__ import (
    RESCRAPE_INTERVAL_SECONDS,
    UNAVAILABLE_INTERVAL_SECONDS,
    rescrape_pass,
)
from tubescraper.scrape import rescrape_short
from yt_dlp.utils import DownloadError

VIDEO = {"id": "db-1", "source_url": "https://www.youtube.com/watch?v=abc123"}


@pytest.mark.parametrize(
    "message, available",
    [
        ("ERROR: [youtube] abc123: This video is unavailable", False),
        ("ERROR: [youtube] abc123: Video unavailable", False),
        ("ERROR: [youtube] abc123: Private video", False),
        ("ERROR: [youtube] abc123: Sign in to confirm your age.", False),
        (
            "ERROR: [youtube] abc123: This video has been removed for violating "
            "YouTube's policy on nudity or sexual content",
            False,
        ),
        ("ERROR: [youtube] abc123: Sign in to confirm you’re not a bot.", True),
        ("ERROR: unable to download video data: HTTP Error 403: Forbidden", True),
        (
            "ERROR: [youtube] abc123: Video unavailable. This content isn’t "
            "available, try again later.",
            True,
        ),
        (
            "ERROR: [youtube] abc123: Video unavailable. The uploader has not made "
            "this video available in your country",
            True,
        ),
        ("ERROR: [youtube] abc123: This page is currently unavailable", True),
    ],
)
@patch("tubescraper.scrape.update_video_stats")
def test_rescrape_short_reports_unavailable_videos(update_stats, message, available):
    with patch("tubescraper.scrape.video_details", side_effect=DownloadError(message)):
        assert rescrape_short(VIDEO) is available
    update_stats.assert_called_once_with({}, "db-1")


@patch("tubescraper.scrape.update_video_stats")
def test_rescrape_short_updates_stats(update_stats):
    details = {"id": "abc123", "view_count": 10}
    with patch("tubescraper.scrape.video_details", return_value=details):
        assert rescrape_short(VIDEO) is True
    update_stats.assert_called_once_with(details, "db-1")


@patch("tubescraper.__main__.time")
@patch("tubescraper.__main__.api_client")
def test_rescrape_pass_waits_before_trying_a_video_again(api_client, time):
    api_client.get_rescrape_targets.return_value = [
        {"id": "gone"},
        {"id": "live"},
        {"id": "broken"},
    ]
    skip_until: dict[str, float] = {}

    def rescrape_short(video):
        if video["id"] == "broken":
            raise ValueError("no")
        return video["id"] != "gone"

    with patch(
        "tubescraper.__main__.rescrape_short", side_effect=rescrape_short
    ) as rescrape:

        def rescraped_after(seconds):
            rescrape.reset_mock()
            time.monotonic.return_value = 1000 + seconds
            attempted = rescrape_pass(skip_until)
            ids = [c.args[0]["id"] for c in rescrape.call_args_list]
            assert attempted == len(ids)
            return ids

        assert rescraped_after(0) == ["gone", "live", "broken"]
        assert rescraped_after(RESCRAPE_INTERVAL_SECONDS - 1) == []
        assert rescraped_after(RESCRAPE_INTERVAL_SECONDS) == ["live", "broken"]
        assert rescraped_after(UNAVAILABLE_INTERVAL_SECONDS) == [
            "gone",
            "live",
            "broken",
        ]
