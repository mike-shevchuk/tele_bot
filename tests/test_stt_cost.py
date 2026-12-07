"""STT usage is charged against the monthly limit (handlers/voice_stt.py)."""

import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from handlers import voice_stt

MB = 1024 * 1024


@pytest.fixture(autouse=True)
def _rate(monkeypatch):
    # The module reads STT_MB_PER_MIN from env at import; pin it so tests don't depend on .env.
    monkeypatch.setattr(voice_stt, "STT_MB_PER_MIN", 0.2)


@pytest.mark.parametrize("seconds, mb", [(60, 0.2), (30, 0.1), (300, 1.0), (0, 0.0)])
def test_cost_is_linear_in_duration(seconds, mb):
    assert voice_stt._stt_cost_bytes(seconds) == pytest.approx(mb * MB)


# --- handler: reserve before transcribing, refund when nothing was delivered ---


class _Msg:
    def __init__(self):
        self.texts = []

    async def edit_text(self, text):
        self.texts.append(text)

    async def delete(self):
        self.texts.append("<deleted>")


class _Message:
    def __init__(self, seconds):
        self.voice = SimpleNamespace(file_id="f", duration=seconds)
        self.audio = None
        self.from_user = SimpleNamespace(id=1)
        self.replies = []
        self.wait = _Msg()

    async def reply(self, text, **_):
        self.replies.append(text)
        return self.wait


class _Bot:
    async def get_file(self, _):
        return SimpleNamespace(file_path="p", file_size=3)

    async def download_file(self, _, buf):
        buf.write(b"abc")


class _Log:
    def __getattr__(self, _):
        return lambda *a, **k: None


def _setup(monkeypatch, limit_mb, stt_text):
    user = SimpleNamespace(empty=False, level=SimpleNamespace(value=limit_mb * MB), use_memory=0.0)
    monkeypatch.setattr(voice_stt.ut, "get_user_by_id", lambda _id: user)
    monkeypatch.setattr(voice_stt.ut, "pandas2pydentic", lambda u: u)
    monkeypatch.setattr(voice_stt.ut, "update_row", lambda u: None)

    async def healthy(_log):
        return True

    async def transcribe(_audio, _suffix):
        await asyncio.sleep(0.01)  # lets a parallel message run in between
        body = {"text": stt_text, "processing_time": 1}
        return SimpleNamespace(status_code=200, content=b"x", text="", json=lambda: body)

    monkeypatch.setattr(voice_stt, "_check_health", healthy)
    monkeypatch.setattr(voice_stt, "_transcribe", transcribe)
    return user


def _run(*messages):
    async def go():
        await asyncio.gather(*(voice_stt.handle_voice(m, _Bot(), _Log()) for m in messages))

    asyncio.run(go())


def test_delivered_transcript_is_charged_once(monkeypatch):
    user = _setup(monkeypatch, limit_mb=1, stt_text="привіт")
    msg = _Message(seconds=60)
    _run(msg)
    assert user.use_memory == pytest.approx(0.2 * MB)
    assert msg.wait.texts[-1].startswith("привіт")


def test_empty_transcript_is_refunded(monkeypatch):
    user = _setup(monkeypatch, limit_mb=1, stt_text="")
    msg = _Message(seconds=60)
    _run(msg)
    assert user.use_memory == 0
    assert msg.wait.texts == ["Не вдалося розпізнати текст."]


def test_parallel_notes_cannot_overrun_the_limit(monkeypatch):
    # Limit fits one 60 s note (0.2 MB), not two.
    user = _setup(monkeypatch, limit_mb=0.3, stt_text="ok")
    first, second = _Message(seconds=60), _Message(seconds=60)
    _run(first, second)
    assert user.use_memory == pytest.approx(0.2 * MB)
    assert second.replies == ["Ви використали свій ліміт на цей місяць"]
