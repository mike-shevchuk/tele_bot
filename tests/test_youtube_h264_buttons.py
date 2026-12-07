"""YouTube quality buttons prefer H.264 (avc1) at each height, so the button
download needs no AV1/VP9 -> H.264 transcode; heights without avc1 keep theirs.
No network: _list_formats is mocked."""

import os
import sys
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import bot as bot_mod

MB = 1024 * 1024
FORMATS = [
    {"format_id": "140", "ext": "m4a", "vcodec": "none", "filesize": 2 * MB, "resolution": "audio only"},
    {"format_id": "135", "ext": "mp4", "vcodec": "avc1.4D401E", "height": 480, "filesize": 17 * MB, "resolution": "854x480"},
    {"format_id": "397", "ext": "mp4", "vcodec": "av01.0.04M.08", "height": 480, "filesize": 11 * MB, "resolution": "854x480"},
    {"format_id": "400", "ext": "mp4", "vcodec": "vp09.00.50.08", "height": 1440, "filesize": 40 * MB, "resolution": "2560x1440"},
]


def _button_format_ids(formats):
    bf = bot_mod.Bot_Func(MagicMock(), ".")
    bf._list_formats = lambda link: {"title": "Trailer", "formats": formats}
    _, kb = bf.get_keyboard("https://www.youtube.com/watch?v=x")
    return [b.callback_data.rsplit("vid_", 1)[-1] for row in kb.inline_keyboard for b in row]


def test_avc1_preferred_at_480_vp9_kept_at_1440():
    ids = _button_format_ids(FORMATS)
    assert "135" in ids  # H.264 480p offered
    assert "397" not in ids  # its AV1 twin dropped: no transcode on the button path
    assert "400" in ids  # 1440p has only VP9 -> still offered (_ensure_h264 is the fallback)
    assert "140" in ids  # audio button untouched


def test_av01_kept_when_avc1_has_no_filesize():
    # an avc1 format that can't become a button must not hide the AV1 one
    formats = [dict(f) for f in FORMATS]
    formats[1]["filesize"] = None
    ids = _button_format_ids(formats)
    assert "135" not in ids and "397" in ids
