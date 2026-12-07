"""TikTok photo posts: yt-dlp fails with NO_VIDEO, gallery-dl fetches the images,
the bot sends them as albums, charges their total size and deletes them.
No network: yt-dlp, gallery-dl (subprocess) and Telegram are mocked."""

import asyncio
import errno
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("TOKEN", "123456:TEST")  # main.py builds a Bot at import

import main
import yt_dlp
from src import bot as bot_mod
from src.download_errors import ERROR_USER_MESSAGES
from src.download_errors import DownloadErrorKind as K

PHOTO_ERR = "ERROR: Unsupported URL: https://www.tiktok.com/@ozon_9rik_real/photo/7706046236251409684"
SHORT_LINK = "https://vt.tiktok.com/ZSpnuDe6g/"
THREE_JPGS = [("001.jpg", 100), ("002.jpg", 200), ("003.jpg", 300)]


def _ytdlp_failing_with(msg):
    class FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download):
            raise yt_dlp.utils.DownloadError(msg)

    return FakeYDL


def _fake_gallery_dl(files, calls, returncode=0, raises=None):
    """Writes `files` [(name, size)] into the -D dir, like gallery-dl would."""

    def run(cmd, **kw):
        calls.append(cmd)
        if raises:
            raise raises
        out = cmd[cmd.index("-D") + 1]
        for name, size in files:
            with open(os.path.join(out, name), "wb") as f:
                f.write(b"x" * size)
        return SimpleNamespace(returncode=returncode, stderr="some gallery-dl error")

    return run


def _user_msg():
    status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    return SimpleNamespace(
        text="", chat=SimpleNamespace(id=1), answer=AsyncMock(return_value=status), reply=AsyncMock()
    )


def _download(monkeypatch, tmp_path, url, ytdlp_error, files=THREE_JPGS, photos_ok=True, **gdl):
    calls = []
    monkeypatch.setattr(bot_mod.yt_dlp, "YoutubeDL", _ytdlp_failing_with(ytdlp_error))
    monkeypatch.setattr(bot_mod.subprocess, "run", _fake_gallery_dl(files, calls, **gdl))
    bf = bot_mod.Bot_Func(log=MagicMock(), root_prj=tmp_path)
    msg = _user_msg()
    opts = {"outtmpl": str(tmp_path / "media" / "7" / "%(title)s.%(ext)s")}
    res = asyncio.run(bf.get_dwn_media(opts, msg, youtubeLink=url, user_id=7, photos_ok=photos_ok))
    return res, calls, msg


def _media_dir_contents(tmp_path):
    d = tmp_path / "media" / "7"
    return os.listdir(d) if d.exists() else []


def test_tiktok_photo_link_goes_to_photo_path(monkeypatch, tmp_path):
    res, calls, msg = _download(monkeypatch, tmp_path, SHORT_LINK, PHOTO_ERR)

    paths, total = res
    assert [os.path.basename(p) for p in paths] == ["001.jpg", "002.jpg", "003.jpg"]
    assert total == 100 + 200 + 300  # quota charge = sum of the image sizes
    assert len(calls) == 1 and "gallery_dl" in calls[0]
    assert calls[0][-2:] == ["--", SHORT_LINK]
    msg.reply.assert_not_called()


def test_photo_fallback_is_opt_in(monkeypatch, tmp_path):
    # inline / YouTube-format callers can't send photos: they keep the NO_VIDEO reply
    res, calls, msg = _download(monkeypatch, tmp_path, SHORT_LINK, PHOTO_ERR, photos_ok=False)

    assert res is None and calls == []
    assert msg.reply.call_args.args[0] == ERROR_USER_MESSAGES[K.NO_VIDEO]


def test_tiktok_video_failure_does_not_use_photo_path(monkeypatch, tmp_path):
    err = "ERROR: [TikTok] 123: Video not available"
    res, calls, msg = _download(monkeypatch, tmp_path, "https://www.tiktok.com/@u/video/123", err)

    assert res is None and calls == []
    assert msg.reply.call_args.args[0] == ERROR_USER_MESSAGES[K.UNAVAILABLE]


def test_non_url_text_never_reaches_gallery_dl(monkeypatch, tmp_path):
    # first_url() falls back to the raw message text when it holds no link
    res, calls, msg = _download(monkeypatch, tmp_path, "--exec=touch_pwned tiktok.com/x/photo/1", PHOTO_ERR)

    assert res is None and calls == []


def test_instagram_photo_post_says_login_is_needed(monkeypatch, tmp_path):
    err = "ERROR: [Instagram] DXyz: There is no video in this post"
    res, calls, msg = _download(monkeypatch, tmp_path, "https://www.instagram.com/p/DXyz/", err)

    assert res is None and calls == []
    assert msg.reply.call_args.args[0].startswith(ERROR_USER_MESSAGES[K.NO_VIDEO])
    assert "Instagram" in msg.reply.call_args.args[0]


def test_gallery_dl_without_images_tells_user_and_leaves_no_dir(monkeypatch, tmp_path):
    res, calls, msg = _download(monkeypatch, tmp_path, SHORT_LINK, PHOTO_ERR, files=[], returncode=1)

    assert res is None and len(calls) == 1
    assert msg.reply.call_args.args[0] == ERROR_USER_MESSAGES[K.NO_VIDEO]  # no Instagram talk
    assert _media_dir_contents(tmp_path) == []


def test_partial_gallery_dl_failure_keeps_the_good_photos(monkeypatch, tmp_path):
    res, calls, msg = _download(monkeypatch, tmp_path, SHORT_LINK, PHOTO_ERR, returncode=4)

    paths, total = res
    assert len(paths) == 3 and total == 600
    msg.reply.assert_not_called()


def test_only_image_files_are_returned_and_charged(monkeypatch, tmp_path):
    files = [("001.jpg", 100), ("002.webp", 200), ("003.mp3", 5000), ("004.jpg.part", 50), ("005.json", 7)]
    res, calls, msg = _download(monkeypatch, tmp_path, SHORT_LINK, PHOTO_ERR, files=files)

    paths, total = res
    assert [os.path.basename(p) for p in paths] == ["001.jpg", "002.webp"]
    assert total == 300


@pytest.mark.parametrize("where", ["gallery-dl", "mkdtemp"])
def test_disk_full_during_photo_download_is_reported(monkeypatch, tmp_path, where):
    full = OSError(errno.ENOSPC, "No space left on device")
    if where == "mkdtemp":
        monkeypatch.setattr(bot_mod.tempfile, "mkdtemp", MagicMock(side_effect=full))
        res, calls, msg = _download(monkeypatch, tmp_path, SHORT_LINK, PHOTO_ERR)
    else:
        res, calls, msg = _download(monkeypatch, tmp_path, SHORT_LINK, PHOTO_ERR, raises=full)

    assert res is None
    assert msg.reply.call_args.args[0] == ERROR_USER_MESSAGES[K.STORAGE_FULL]
    msg.answer.return_value.delete.assert_awaited()  # progress message removed
    issue = json.loads((tmp_path / "logs" / "download_issues.jsonl").read_text().splitlines()[-1])
    assert issue["kind"] == K.STORAGE_FULL.value
    assert _media_dir_contents(tmp_path) == []


def test_gallery_dl_audio_option_is_scoped_to_tiktok(monkeypatch, tmp_path):
    _, calls, _ = _download(monkeypatch, tmp_path, SHORT_LINK, PHOTO_ERR)
    assert "extractor.tiktok.audio=false" in calls[0]


def _photos(tmp_path, n):
    d = tmp_path / "photos_x"
    d.mkdir()
    paths = []
    for i in range(1, n + 1):
        (d / f"{i:03}.jpg").write_bytes(b"x")
        paths.append(str(d / f"{i:03}.jpg"))
    return paths


def _tg_msg():
    return SimpleNamespace(answer_media_group=AsyncMock(), answer_photo=AsyncMock(), reply=AsyncMock())


def test_send_photos_chunks_into_albums_of_10_and_deletes(tmp_path):
    paths = _photos(tmp_path, 21)
    msg = _tg_msg()
    bf = bot_mod.Bot_Func(log=MagicMock(), root_prj=tmp_path)
    assert asyncio.run(bf.send_photos(msg, paths, "cap")) is True

    groups = [c.args[0] for c in msg.answer_media_group.call_args_list]
    assert [len(g) for g in groups] == [10, 10]
    msg.answer_photo.assert_called_once()  # a 1-item album is invalid in Telegram
    captions = [m.caption for g in groups for m in g] + [msg.answer_photo.call_args.kwargs["caption"]]
    assert captions == ["cap"] + [None] * 20
    assert not os.path.exists(os.path.dirname(paths[0]))
    msg.reply.assert_not_called()


def test_send_single_photo_uses_answer_photo_with_caption(tmp_path):
    paths = _photos(tmp_path, 1)
    msg = _tg_msg()
    asyncio.run(bot_mod.Bot_Func(log=MagicMock(), root_prj=tmp_path).send_photos(msg, paths, "cap"))

    msg.answer_media_group.assert_not_called()
    assert msg.answer_photo.call_args.kwargs["caption"] == "cap"
    assert not os.path.exists(os.path.dirname(paths[0]))


def test_send_failure_still_deletes_photos(tmp_path):
    paths = _photos(tmp_path, 3)
    msg = _tg_msg()
    msg.answer_media_group.side_effect = RuntimeError("telegram down")
    bf = bot_mod.Bot_Func(log=MagicMock(), root_prj=tmp_path)
    assert asyncio.run(bf.send_photos(msg, paths, "cap")) is False

    assert "telegram down" in msg.reply.call_args.args[0]
    bf.log.exception.assert_called_once()
    assert not os.path.exists(os.path.dirname(paths[0]))


@pytest.mark.parametrize("sent, charged", [(True, 1600), (False, 1000)])
def test_handle_inst_tick_charges_photos_only_when_sent(monkeypatch, sent, charged):
    user = SimpleNamespace(id=7, level=SimpleNamespace(value=10**9), use_memory=1000)
    saved = []
    monkeypatch.setattr(main.ut, "get_user_by_id", lambda uid: SimpleNamespace(empty=False))
    monkeypatch.setattr(main.ut, "pandas2pydentic", lambda df: user)
    monkeypatch.setattr(main.ut, "get_name_from_pydantic", lambda u: "u")
    monkeypatch.setattr(main.ut, "update_row", saved.append)
    monkeypatch.setattr(main, "logger", MagicMock(), raising=False)
    bot_func = SimpleNamespace(
        get_dwn_media=AsyncMock(return_value=(["a/001.jpg", "a/002.jpg"], 600)),
        send_photos=AsyncMock(return_value=sent),
    )
    monkeypatch.setattr(main, "bot_func", bot_func, raising=False)
    message = SimpleNamespace(from_user=SimpleNamespace(id=7), text=SHORT_LINK, answer_video=AsyncMock())
    cfg = SimpleNamespace(shared_vars=SimpleNamespace(bot_name="bot"))

    asyncio.run(main.handle_inst_tick(message, cfg))

    assert bot_func.get_dwn_media.call_args.kwargs["photos_ok"] is True
    assert bot_func.send_photos.call_args.args[1] == ["a/001.jpg", "a/002.jpg"]
    message.answer_video.assert_not_called()
    assert user.use_memory == charged and saved == ([user] if sent else [])
