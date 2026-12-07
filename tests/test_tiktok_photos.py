"""TikTok photo posts: yt-dlp fails with NO_VIDEO, gallery-dl fetches the images,
the bot sends them as albums, charges their total size and deletes them.
No network: yt-dlp, gallery-dl (subprocess) and Telegram are mocked."""

import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("TOKEN", "123456:TEST")  # main.py builds a Bot at import

import main
import yt_dlp
from src import bot as bot_mod
from src.download_errors import ERROR_USER_MESSAGES
from src.download_errors import DownloadErrorKind as K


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


def _fake_gallery_dl(n_photos, calls):
    def run(cmd, **kw):
        calls.append(cmd)
        out = cmd[cmd.index("-D") + 1]
        for i in range(1, n_photos + 1):
            with open(os.path.join(out, f"{i:03}.jpg"), "wb") as f:
                f.write(b"x" * (100 * i))

    return run


def _user_msg():
    status = SimpleNamespace(delete=AsyncMock(), edit_text=AsyncMock())
    return SimpleNamespace(
        text="", chat=SimpleNamespace(id=1), answer=AsyncMock(return_value=status), reply=AsyncMock()
    )


def _download(monkeypatch, tmp_path, url, ytdlp_error, n_photos=3):
    calls = []
    monkeypatch.setattr(bot_mod.yt_dlp, "YoutubeDL", _ytdlp_failing_with(ytdlp_error))
    monkeypatch.setattr(bot_mod.subprocess, "run", _fake_gallery_dl(n_photos, calls))
    bf = bot_mod.Bot_Func(log=MagicMock(), root_prj=tmp_path)
    msg = _user_msg()
    opts = {"outtmpl": str(tmp_path / "media" / "7" / "%(title)s.%(ext)s")}
    res = asyncio.run(bf.get_dwn_media(opts, msg, youtubeLink=url, user_id=7))
    return res, calls, msg


def test_tiktok_photo_link_goes_to_photo_path(monkeypatch, tmp_path):
    err = "ERROR: Unsupported URL: https://www.tiktok.com/@ozon_9rik_real/photo/7706046236251409684"
    res, calls, msg = _download(monkeypatch, tmp_path, "https://vt.tiktok.com/ZSpnuDe6g/", err)

    paths, total = res
    assert [os.path.basename(p) for p in paths] == ["001.jpg", "002.jpg", "003.jpg"]
    assert total == 100 + 200 + 300  # quota charge = sum of the image sizes
    assert len(calls) == 1 and "gallery_dl" in calls[0]
    msg.reply.assert_not_called()


def test_tiktok_video_failure_does_not_use_photo_path(monkeypatch, tmp_path):
    err = "ERROR: [TikTok] 123: Video not available"
    res, calls, msg = _download(monkeypatch, tmp_path, "https://www.tiktok.com/@u/video/123", err)

    assert res is None and calls == []
    assert msg.reply.call_args.args[0] == ERROR_USER_MESSAGES[K.UNAVAILABLE]


def test_instagram_photo_post_is_not_downloaded(monkeypatch, tmp_path):
    err = "ERROR: [Instagram] DXyz: There is no video in this post"
    res, calls, msg = _download(monkeypatch, tmp_path, "https://www.instagram.com/p/DXyz/", err)

    assert res is None and calls == []
    assert "Instagram" in msg.reply.call_args.args[0]


def test_gallery_dl_failure_tells_user_and_leaves_no_dir(monkeypatch, tmp_path):
    err = "ERROR: Unsupported URL: https://www.tiktok.com/@u/photo/1"
    res, calls, msg = _download(monkeypatch, tmp_path, "https://vt.tiktok.com/x/", err, n_photos=0)

    assert res is None and len(calls) == 1
    assert msg.reply.call_args.args[0] == ERROR_USER_MESSAGES[K.NO_VIDEO]
    assert os.listdir(tmp_path / "media" / "7") == []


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
    asyncio.run(bf.send_photos(msg, paths, "cap"))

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
    asyncio.run(bot_mod.Bot_Func(log=MagicMock(), root_prj=tmp_path).send_photos(msg, paths, "cap"))

    assert "telegram down" in msg.reply.call_args.args[0]
    assert not os.path.exists(os.path.dirname(paths[0]))


def test_handle_inst_tick_sends_photos_and_charges_their_total_size(monkeypatch):
    user = SimpleNamespace(id=7, level=SimpleNamespace(value=10**9), use_memory=1000)
    saved = []
    monkeypatch.setattr(main.ut, "get_user_by_id", lambda uid: SimpleNamespace(empty=False))
    monkeypatch.setattr(main.ut, "pandas2pydentic", lambda df: user)
    monkeypatch.setattr(main.ut, "get_name_from_pydantic", lambda u: "u")
    monkeypatch.setattr(main.ut, "update_row", saved.append)
    monkeypatch.setattr(main, "logger", MagicMock(), raising=False)
    bot_func = SimpleNamespace(
        get_dwn_media=AsyncMock(return_value=(["a/001.jpg", "a/002.jpg"], 600)), send_photos=AsyncMock()
    )
    monkeypatch.setattr(main, "bot_func", bot_func, raising=False)
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=7), text="https://vt.tiktok.com/ZSpnuDe6g/", answer_video=AsyncMock()
    )
    cfg = SimpleNamespace(shared_vars=SimpleNamespace(bot_name="bot"))

    asyncio.run(main.handle_inst_tick(message, cfg))

    assert bot_func.send_photos.call_args.args[1] == ["a/001.jpg", "a/002.jpg"]
    message.answer_video.assert_not_called()
    assert user.use_memory == 1600 and saved == [user]
