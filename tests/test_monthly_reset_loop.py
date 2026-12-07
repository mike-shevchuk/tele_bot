"""One iteration of monthly_reset_loop against a real CSV written by src.utils."""

import asyncio

import pandas as pd
import pytest
from src import monthly_limits as ml
from src import utils as ut


class _Stop(Exception):
    pass


async def _stop_instead_of_sleep(*_):
    raise _Stop


class _Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text):
        self.sent.append(chat_id)


class _Log:
    def __getattr__(self, _name):
        return lambda *a, **k: None


def _run_once(tmp_path, monkeypatch, marker_text):
    monkeypatch.setattr(ut, "root_prj", tmp_path)
    (tmp_path / "data").mkdir()
    users = pd.DataFrame({"id": [1, 2], "level": ["Level.chel"] * 2, "use_memory": [0.0, 5.0]})
    ut.save_reg_user(users.set_index("id"))
    marker = tmp_path / ml.MARKER_NAME
    if marker_text is not None:
        marker.write_text(marker_text)
    monkeypatch.setattr(ml.asyncio, "sleep", _stop_instead_of_sleep)
    bot = _Bot()
    with pytest.raises(_Stop):
        asyncio.run(ml.monthly_reset_loop(bot, _Log(), skip_zero=True))
    return bot, marker


def test_new_month_resets_csv_and_notifies_only_users_with_usage(tmp_path, monkeypatch):
    bot, marker = _run_once(tmp_path, monkeypatch, "2000-01")
    assert bot.sent == [2]
    assert (ut.get_reg_users()["use_memory"] == 0).all()
    assert marker.read_text() != "2000-01"


def test_first_run_only_writes_marker(tmp_path, monkeypatch):
    bot, marker = _run_once(tmp_path, monkeypatch, None)
    assert bot.sent == []
    assert ut.get_reg_users()["use_memory"].tolist() == [0.0, 5.0]
    assert marker.is_file()
