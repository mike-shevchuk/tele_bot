import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import utils as ut
from src.bot import user_error_message
from src.download_errors import DownloadErrorKind as K
from src.download_errors import classify_download_error

E = "\x1b[0;31mERROR:\x1b[0m "


def test_first_url_takes_the_link_out_of_a_shared_title():
    text = 'The Golden One (From "The Witcher")\nhttps://youtube.com/watch?v=_4KO-pYuf_0&feature=shared'
    assert ut.first_url(text) == "https://youtube.com/watch?v=_4KO-pYuf_0&feature=shared"


def test_first_url_keeps_a_bare_link():
    assert ut.first_url(" https://vt.tiktok.com/ZSpnuDe6g/ ") == "https://vt.tiktok.com/ZSpnuDe6g/"


def test_first_url_prefers_a_link_on_the_given_hosts():
    text = "Source https://t.me/c/1/2 video https://youtu.be/abc"
    assert ut.first_url(text, ("youtu.be", "youtube.com")) == "https://youtu.be/abc"


def test_first_url_drops_trailing_punctuation():
    assert ut.first_url("(https://vt.tiktok.com/ZSx/)") == "https://vt.tiktok.com/ZSx/"


def test_unknown_error_reaches_the_user_without_colour_codes():
    err = Exception(E + "Unable to rename file: [Errno 2] No such file or directory: 'a.part' -> 'a'")
    text = user_error_message(err, classify_download_error(str(err)))
    assert "\x1b" not in text and "ERROR:" not in text
    assert text.startswith("Не вдалося завантажити: Unable to rename file")


def test_known_kind_uses_its_ukrainian_message():
    err = Exception(E + "[Instagram] X: There is no video in this post")
    assert user_error_message(err, K.NO_VIDEO).startswith("📷")
