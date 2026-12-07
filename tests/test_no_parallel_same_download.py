"""The same link into the same file must not download twice at once (.part race)."""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.bot import Bot_Func


class _Log:
    def __getattr__(self, _):
        return lambda *a, **k: None


class _Msg:
    def __init__(self, text):
        self.text = text
        self.replies = []

    async def reply(self, text, **_):
        self.replies.append(text)


def _bot(monkeypatch, calls):
    bf = Bot_Func(log=_Log(), root_prj=".")

    async def slow_download(ydl_opts, user_msg, youtubeLink="", user_id=None, photos_ok=False):
        calls.append(user_msg.text)
        await asyncio.sleep(0.02)
        return ("file.mp4", 1)

    monkeypatch.setattr(bf, "_get_dwn_media", slow_download)
    return bf


def _run(bf, *pairs):
    async def go():
        return await asyncio.gather(*(bf.get_dwn_media({"outtmpl": o}, m) for m, o in pairs))

    return asyncio.run(go())


def test_redelivered_duplicates_download_once(monkeypatch):
    calls = []
    bf = _bot(monkeypatch, calls)
    msgs = [_Msg("https://vm.tiktok.com/ZN8mTcmPt") for _ in range(3)]
    results = _run(bf, *[(m, "media/1/%(title)s.%(ext)s") for m in msgs])
    assert len(calls) == 1
    assert results.count(("file.mp4", 1)) == 1
    assert sum(1 for m in msgs if m.replies == ["⏳ Це посилання вже завантажується, зачекай трохи."]) == 2


def test_different_links_still_run_in_parallel(monkeypatch):
    calls = []
    bf = _bot(monkeypatch, calls)
    _run(bf, (_Msg("https://a"), "media/1/%(title)s.%(ext)s"), (_Msg("https://b"), "media/1/%(title)s.%(ext)s"))
    assert len(calls) == 2


def test_same_link_can_be_downloaded_again_after_the_first_finishes(monkeypatch):
    calls = []
    bf = _bot(monkeypatch, calls)
    _run(bf, (_Msg("https://a"), "media/1/x"))
    _run(bf, (_Msg("https://a"), "media/1/x"))
    assert len(calls) == 2


def test_shared_title_and_bare_link_count_as_the_same_link(monkeypatch):
    calls = []
    bf = _bot(monkeypatch, calls)
    url = "https://vm.tiktok.com/ZN8mTcmPt/"
    _run(bf, (_Msg("Funny cat\n" + url), "media/1/x"), (_Msg(url), "media/1/x"))
    assert len(calls) == 1
