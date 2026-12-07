import os
from io import BytesIO

import httpx
from aiogram import Bot, F, Router, types
from src import utils as ut

router_stt = Router()

# Mac's LAN IP changes on every boot, so the default is its stable mDNS name.
STT_HOST = os.getenv("STT_HOST", "mac.local")
STT_PORT = os.getenv("STT_PORT", "8069")
STT_LANG = os.getenv("STT_LANG", "uk")
STT_MODEL = os.getenv("STT_MODEL", "large-v3-turbo")
STT_URL = f"https://{STT_HOST}:{STT_PORT}/transcribe"

STT_TIMEOUT = httpx.Timeout(connect=5, read=300, write=30, pool=5)
# Self-signed cert on STT host
STT_VERIFY = False

TG_MSG_LIMIT = 4096

# STT usage is charged against the monthly limit: MB per minute of audio.
STT_MB_PER_MIN = float(os.getenv("STT_MB_PER_MIN", "0.2"))


def _stt_cost_bytes(duration_sec: int) -> float:
    return duration_sec / 60 * STT_MB_PER_MIN * 1024 * 1024


def _charge(user_id: int, cost: float) -> None:
    user = ut.pandas2pydentic(ut.get_user_by_id(user_id))
    user.use_memory += cost
    ut.update_row(user)


STT_HEALTH_URL = f"https://{STT_HOST}:{STT_PORT}/health"


async def _check_health(logger) -> bool:
    """Check if STT service is alive."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5, connect=3), verify=STT_VERIFY) as client:
            resp = await client.get(STT_HEALTH_URL)
            logger.info(f"STT health: status={resp.status_code}, body={resp.text}")
            return resp.status_code == 200
    except Exception as e:
        logger.error(f"STT health check failed: {e}")
        return False


async def _transcribe(audio: bytes, suffix: str) -> httpx.Response:
    """Send audio to STT service."""
    async with httpx.AsyncClient(timeout=STT_TIMEOUT, verify=STT_VERIFY) as client:
        return await client.post(
            STT_URL,
            params={"language": STT_LANG, "model": STT_MODEL},
            files={"file": (f"audio{suffix}", audio)},
        )


@router_stt.message(F.voice | F.audio)
async def handle_voice(message: types.Message, bot: Bot, logger):
    """Download voice/audio from Telegram -> send to STT service -> reply with text."""

    if message.voice:
        file_id = message.voice.file_id
        suffix = ".ogg"
    else:
        file_id = message.audio.file_id
        suffix = f".{message.audio.file_name.rsplit('.', 1)[-1]}" if message.audio.file_name else ".mp3"

    logger.info(f"STT request from {message.from_user.id}, suffix={suffix}")

    # Mac is off -> stay silent: no reply, no error message to the user.
    if not await _check_health(logger):
        logger.warning(f"STT offline ({STT_URL}), voice from {message.from_user.id} skipped")
        return

    user_df = ut.get_user_by_id(message.from_user.id)
    if user_df.empty:
        await message.reply("Ти не зареганий натисни /start")
        return
    user = ut.pandas2pydentic(user_df)
    duration = message.voice.duration if message.voice else message.audio.duration
    cost = _stt_cost_bytes(duration)
    if user.level.value - user.use_memory < cost:
        await message.reply("Ви використали свій ліміт на цей місяць")
        return

    # Reserve the cost now (no await since the check), so parallel voice notes can't all pass it.
    _charge(message.from_user.id, cost)
    delivered = False
    try:
        wait_msg = await message.reply("Транскрибую аудіо...", disable_notification=True)
        try:
            tg_file = await bot.get_file(file_id)
            logger.info(f"TG file: {tg_file.file_path}, size={tg_file.file_size}")

            buf = BytesIO()
            await bot.download_file(tg_file.file_path, buf)
            audio_bytes = buf.getvalue()
            logger.info(f"Downloaded {len(audio_bytes)} bytes")

            logger.info(f"Sending to {STT_URL}?language={STT_LANG}&model={STT_MODEL}")
            resp = await _transcribe(audio_bytes, suffix)
            logger.info(f"STT response: status={resp.status_code}, content-length={len(resp.content)}")

            if resp.status_code != 200:
                logger.error(f"STT error {resp.status_code}: {resp.text}")
                await wait_msg.edit_text(f"STT error: {resp.status_code}")
                return

            data = resp.json()
            text = data.get("text", "").strip()
            proc_time = data.get("processing_time", "?")

            if not text:
                await wait_msg.edit_text("Не вдалося розпізнати текст.")
                return

            reply = f"{text}\n\n{proc_time}s"
            if len(reply) > TG_MSG_LIMIT:
                reply = reply[: TG_MSG_LIMIT - 3] + "..."
            await wait_msg.edit_text(reply)
            delivered = True
            logger.success(f"STT done for {message.from_user.id}: {proc_time}s, len={len(text)}")

        except httpx.ConnectError as e:
            # Mac went off after the health check: log it, drop the placeholder, no error to the user.
            logger.error(f"STT connect failed: {STT_URL} -> {e}")
            await wait_msg.delete()
        except (httpx.RemoteProtocolError, httpx.ReadError) as e:
            logger.exception(f"STT disconnect: url={STT_URL}, error={e}")
            await wait_msg.edit_text("STT сервер розірвав з'єднання. Спробуйте ще раз.")
        except Exception as e:
            logger.exception(f"STT failed: {e}")
            await wait_msg.edit_text(f"Помилка: {e}")
    finally:
        if not delivered:
            _charge(message.from_user.id, -cost)  # refund: no transcript reached the user
