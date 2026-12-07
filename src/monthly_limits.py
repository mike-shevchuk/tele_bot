"""Monthly reset of every user's used-memory counter (use_memory)."""

import asyncio
from datetime import date

import pandas as pd

MARKER_NAME = "data/last_monthly_reset.txt"  # holds "YYYY-MM" of the last reset


def apply_monthly_reset(df: pd.DataFrame, skip_zero: bool) -> tuple[pd.DataFrame, list[int]]:
    """Zero use_memory for everyone. Returns (new frame, user ids to notify).

    skip_zero=True: users who used nothing this month get no notification.
    skip_zero=False: every user gets one.
    """
    if skip_zero:
        notify_mask = df["use_memory"] > 0
    else:
        notify_mask = pd.Series(True, index=df.index)
    # get_reg_users() indexes the frame by user id
    notify_ids = [int(uid) for uid in df.index[notify_mask]]
    out = df.copy()
    out["use_memory"] = 0
    return out, notify_ids


def _month(today: date) -> str:
    return today.strftime("%Y-%m")


async def monthly_reset_loop(bot, logger, skip_zero: bool, check_every: int = 3600) -> None:
    """Check hourly; reset once per calendar month and notify the users."""
    from src import (
        utils as ut,  # imported here so the pure helper stays dependency-light
    )

    marker = ut.root_prj / MARKER_NAME  # same root as data/reg_user.csv, not cwd
    marker.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            today = date.today()
            if not marker.is_file():
                # First run: remember the month, don't zero everyone on deploy.
                marker.write_text(_month(today))
            elif marker.read_text().strip() != _month(today):
                df = ut.get_reg_users()
                new_df, notify_ids = apply_monthly_reset(df, skip_zero)
                ut.save_reg_user(new_df)
                marker.write_text(_month(today))
                logger.info(f"Monthly reset: {len(df)} users, notifying {len(notify_ids)}")
                for uid in notify_ids:
                    try:
                        await bot.send_message(
                            chat_id=uid,
                            text="Твій ліміт на новий місяць оновлено 🎉 Качай знову!",
                        )
                    except Exception as e:  # user blocked the bot, etc.
                        logger.warning(f"Monthly reset notice to {uid} failed: {e}")
        except Exception as e:
            logger.exception(f"Monthly reset check failed: {e}")
        await asyncio.sleep(check_every)
