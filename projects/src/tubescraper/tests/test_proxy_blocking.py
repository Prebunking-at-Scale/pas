from unittest.mock import patch

import pytest
from tubescraper.youtube import (
    PROXY_BLOCK_BASE,
    PROXY_BLOCK_MAX,
    bench_proxy_if_blocked,
    video_details,
)
from yt_dlp.utils import DownloadError


@pytest.mark.parametrize(
    "message",
    [
        "ERROR: [youtube] abc123: Sign in to confirm you’re not a bot.",
        "ERROR: [youtube] abc123: Sign in to confirm you’re human.",
        "ERROR: [youtube] abc123: Video unavailable. This content isn’t available",
        "ERROR: unable to download video data: HTTP Error 403: Forbidden",
        "ERROR: [youtube] abc123: HTTP Error 429: Too Many Requests",
    ],
)
def test_blocked_errors_bench_proxy(message):
    with patch("tubescraper.youtube.proxy_config") as proxy_config:
        bench_proxy_if_blocked(DownloadError(message), proxy_id=7)
    proxy_config.bench_proxy.assert_called_once_with(
        7, PROXY_BLOCK_BASE, PROXY_BLOCK_MAX
    )


@pytest.mark.parametrize(
    "message",
    [
        "ERROR: [youtube] abc123: Video unavailable",
        "ERROR: [youtube] abc123: Requested format is not available",
        "ERROR: [youtube] abc123: This video is private",
        "ERROR: [youtube] abc123: Sign in to confirm your age.",
        "ERROR: [youtube] abc123: The uploader has not made this video available in "
        "your country",
    ],
)
def test_other_errors_keep_proxy_active(message):
    with patch("tubescraper.youtube.proxy_config") as proxy_config:
        bench_proxy_if_blocked(DownloadError(message), proxy_id=7)
    proxy_config.bench_proxy.assert_not_called()


@pytest.mark.parametrize(
    "message, attempts",
    [
        ("ERROR: [youtube] abc123: Video unavailable", 1),
        ("ERROR: [youtube] abc123: Sign in to confirm your age.", 1),
        ("ERROR: [youtube] abc123: Sign in to confirm you’re not a bot.", 3),
        ("ERROR: [youtube] abc123: This video is not available", 3),
    ],
)
def test_video_details_only_retries_when_another_proxy_could_help(message, attempts):
    with (
        patch("tubescraper.youtube.proxy_config") as proxy_config,
        patch("tubescraper.youtube.yt_dlp.YoutubeDL") as ydl,
        patch.object(video_details.retry, "sleep"),
    ):
        proxy_config.get_proxy_details.return_value = ("http://proxy", 7)
        extract_info = ydl.return_value.__enter__.return_value.extract_info
        extract_info.side_effect = DownloadError(message)
        with pytest.raises(DownloadError):
            video_details("abc123")
    assert extract_info.call_count == attempts
