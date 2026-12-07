"""Classification of the real yt-dlp errors from logs/download_issues.jsonl and
the bot logs (14.10–05.12.2026). Each case is a message users actually hit."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from src.download_errors import (
    ERROR_USER_MESSAGES,
    classify_download_error,
    clean_error_text,
    is_retriable_error,
)
from src.download_errors import (
    DownloadErrorKind as K,
)

E = "\x1b[0;31mERROR:\x1b[0m "

REAL = [
    # photo posts: yt-dlp only knows video
    (E + "[Instagram] DdcWd9wgj2n: There is no video in this post", K.NO_VIDEO),
    (E + "[Instagram] DfUYHRcCKlt: No video formats found!; please report this issue on  https://github.com/yt-dlp/yt-dlp/issues", K.NO_VIDEO),
    (E + "Unsupported URL: https://www.tiktok.com/@ozon_9rik_real/photo/7706046236251409684?_r=1", K.NO_VIDEO),
    # was unknown
    (E + "unable to download video data: HTTP Error 403: Forbidden", K.EXTRACTION),
    (E + "Unable to create directory: [Errno 28] No space left on device: 'media/1097801819'", K.STORAGE_FULL),
    ("Unable to download video: [Errno 28] No space left on device", K.STORAGE_FULL),
    (E + "[Instagram] DeWKrS5NPqJ: This content isn't available to everyone: It can't be seen by certain audiences.", K.AGE_RESTRICTED),
    (E + "[download] Got error: 0 bytes read, 5230625 more expected. Giving up after 5 retries", K.NETWORK),
    (E + "[TikTok] 7711413135701298452: Video not available, status code 10240; please report this issue on  https://github.com/yt-dlp/yt-dlp/issues?q= ", K.UNAVAILABLE),
    (E + "[youtube] _4KO-pYuf_0: This video is not available", K.UNAVAILABLE),
    # was extraction ("try again in a minute") — a profile link never works
    (E + "[instagram:user] iryna_s_8792?xtok=MTl1cm94a2dreXFlbg==: Unable to extract data; please report this issue", K.UNSUPPORTED),
    # already right — must stay right
    (E + "[TikTok] 7714836945582427425: This post may not be comfortable for some audiences. Log in for access. Use --cookies-from-browser or --cookies for the authentication.", K.LOGIN_REQUIRED),
    (E + "[Instagram] De4idRwB5Kd: Instagram sent an empty media response. Check if this post is accessible in your browser without being logged-in. If it is not, then use --cookies-from-browser or --cookies for the authentication.", K.LOGIN_REQUIRED),
    (E + "[youtube] ctomzYsVCu8: Sign in to confirm your age. Use --cookies-from-browser or --cookies for the authentication.", K.AGE_RESTRICTED),
    (E + "Unsupported URL: https://example.com/x", K.UNSUPPORTED),
    # site-specific: "no video formats" is a photo post only on Instagram,
    # and /photo/ only in TikTok's "Unsupported URL" error
    (E + "[youtube] abc: No video formats found!; please report this issue on  https://github.com/yt-dlp/yt-dlp/issues", K.UNSUPPORTED),
    (E + "[TikTok] 123: Unable to download webpage: HTTP Error 429: Too Many Requests (caused by <HTTPError 429>) https://www.tiktok.com/@x/photo/123", K.RATE_LIMITED),
    (E + "[generic] 'The Golden One\nhttps://youtube.com/watch?v=_4KO-pYuf_0' is not a valid URL", K.UNSUPPORTED),
]


@pytest.mark.parametrize("msg, kind", REAL)
def test_real_log_errors_are_classified(msg, kind):
    assert classify_download_error(msg) == kind


def test_every_real_kind_has_a_user_message():
    for _, kind in REAL:
        assert kind in ERROR_USER_MESSAGES


def test_youtube_403_and_dropped_stream_are_retried():
    assert is_retriable_error(E + "unable to download video data: HTTP Error 403: Forbidden")
    assert is_retriable_error(E + "[download] Got error: 0 bytes read, 1 more expected. Giving up after 5 retries")


def test_requested_format_is_not_mistaken_for_unavailable_video():
    msg = E + "[youtube] M7mIX_0VK4g: Requested format is not available. Use --list-formats"
    assert classify_download_error(msg) != K.UNAVAILABLE


def test_clean_error_text_drops_colour_prefix_and_report_tail():
    raw = E + "[TikTok] 1: Video not available, status code 10240; please report this issue on  https://x"
    assert clean_error_text(raw) == "[TikTok] 1: Video not available, status code 10240"
