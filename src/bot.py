# import utils as ut
from src import utils as ut
import contextlib
import glob
import json
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
import yt_dlp
from src.download_errors import (
    DownloadErrorKind,
    classify_download_error,
    clean_error_text,
    is_retriable_error,
    ERROR_USER_MESSAGES,
)
import os
import asyncio
import time
from aiogram.filters.callback_data import CallbackData

from aiogram import types

LIMIT_SIZE_UPL_VIDEO = 49
_PHOTO_EXTS = (".jpg", ".jpeg", ".png", ".webp")

# (link, outtmpl) pairs being downloaded right now; one event loop, so a set is enough.
_IN_FLIGHT: set[tuple] = set()

# How many times to retry a download when a *transient* error happens
# (e.g. TikTok "rehydration" extraction flakiness — the same link often
# succeeds on the next attempt). Backoff grows: RETRY_BASE_DELAY * attempt.
MAX_DOWNLOAD_ATTEMPTS = 4
RETRY_BASE_DELAY = 1.5


# Network/extractor robustness defaults shared by every yt-dlp call.
_YDL_ROBUSTNESS_OPTS = {
    "retries": 5,
    "fragment_retries": 5,
    "extractor_retries": 3,
    "socket_timeout": 30,
}


def user_error_message(error: Exception, kind) -> str:
    """What the user sees for a failed download: the per-kind text, else the clean error."""
    return ERROR_USER_MESSAGES.get(kind, f"Не вдалося завантажити: {clean_error_text(str(error))}")


def _strip_outtmpl_vars(template: str) -> str:
    """Strip yt-dlp template vars (e.g. ".%(ext)s") to get the base path/prefix."""
    return re.sub(r"\.?%\([^)]+\)s", "", template)


def _cleanup_partial_downloads(base: str) -> None:
    """Remove ``.part``/``.ytdl`` artifacts left by an interrupted yt-dlp run."""
    if not base:
        return
    for leftover in glob.glob(glob.escape(base) + "*"):
        if leftover.endswith((".part", ".ytdl")):
            with contextlib.suppress(OSError):
                os.remove(leftover)


def _source_stream_dict(media_info: dict | None) -> dict:
    """The actually-downloaded stream dict. yt-dlp puts merged/remuxed stream
    data under ``requested_downloads[0]``; fall back to the top-level info."""
    if not media_info:
        return {}
    return (media_info.get("requested_downloads") or [{}])[0] or media_info


def _codecs_of(media_info: dict | None) -> tuple[str, str]:
    """Return (vcodec, acodec) of the actually-downloaded stream, lowercased."""
    if not media_info:
        return "", ""
    src = _source_stream_dict(media_info)
    vcodec = ((src.get("vcodec") or media_info.get("vcodec")) or "").lower()
    acodec = ((src.get("acodec") or media_info.get("acodec")) or "").lower()
    return vcodec, acodec


def _is_video_without_audio(media_info: dict | None) -> bool:
    """True only when we *know* it's a video stream with no audio track."""
    vcodec, acodec = _codecs_of(media_info)
    return vcodec not in ("", "none") and acodec == "none"


vid_format_dict = {
    "audio only": "🎧",
    "256x144": "144p",
    "426x240": "240p",
    "640x360": "360p",
    "854x480": "480p",
    "1280x720": "HD",
    "1920x1080": "Full HD",
    "2560x1440": "2K",
    "3840x2160": "4K",
    "7680x4320": "8K",
}


class CommonParamYouTube(CallbackData, prefix="vid"):
    # id: str
    title: str
    vid_data: str


class CommonParamInline(CallbackData, prefix="idl"):
    key: str


class Bot_Func:
    def __init__(self, log, root_prj):
        self.log = log
        self.root_prj = root_prj

    def _log_media_info(self, info: dict | None) -> str:
        """Log codec/resolution/bitrate and return the same text for sidecar writing."""
        if not info:
            return ""
        src = _source_stream_dict(info)
        vcodec = src.get("vcodec") or info.get("vcodec", "?")
        acodec = src.get("acodec") or info.get("acodec", "?")
        width = src.get("width") or info.get("width")
        height = src.get("height") or info.get("height")
        fps = src.get("fps") or info.get("fps")
        tbr = src.get("tbr") or info.get("tbr")  # total bitrate kbps
        ext = src.get("ext") or info.get("ext", "?")
        title = info.get("title", "")
        url = info.get("webpage_url") or info.get("original_url", "")

        res = f"{width}x{height}" if width and height else "?x?"
        fps_str = f" @ {fps:.0f}fps" if fps else ""
        tbr_str = f" | {tbr:.0f}kbps" if tbr else ""
        line = f"🎬 {title!r} | {ext} | {vcodec} / {acodec} | {res}{fps_str}{tbr_str}"
        self.log.info(line)
        return "\n".join([line, f"url: {url}", f"title: {title}"])

    # Codecs natively supported on Apple (iOS / macOS / Safari)
    _APPLE_VCODECS = (
        "avc",
        "h264",
        "hvc",
        "hevc",
        "h265",
        "av1",
    )  # av1 on newer devices

    async def _ensure_h264(self, path: str, media_info: dict | None, user_msg) -> str:
        """Transcode to H.264/AAC if the video codec is not Apple-compatible."""
        if not media_info:
            return path
        vcodec, _ = _codecs_of(media_info)
        # "none" == audio-only download (mp3 etc.): nothing to transcode.
        if not vcodec or vcodec == "none" or vcodec.startswith(self._APPLE_VCODECS):
            return path  # already fine

        self.log.warning(
            f"⚠️ Codec {vcodec!r} not Apple-compatible — transcoding to H.264"
        )
        try:
            await user_msg.answer("⚙️ Converting to H.264 for Apple compatibility…")
        except Exception:
            pass

        out_path = os.path.splitext(path)[0] + ".h264.mp4"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-i",
            path,
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            out_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            self.log.error(f"Transcode failed: {stderr.decode()[-500:]}")
            return path  # send original, let the caller deal with it
        os.remove(path)
        self.log.success(f"✅ Transcoded to H.264: {out_path}")
        return out_path

    def extract_video_info(self, url):
        """Extract video metadata (title, thumbnail, duration). Blocking."""
        try:
            opts = {"quiet": True, "skip_download": True, **_YDL_ROBUSTNESS_OPTS}
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                return {
                    "thumbnail": info.get("thumbnail", ""),
                    "title": info.get("title", "Video"),
                    "duration": info.get("duration", 0),
                }
        except Exception as e:
            self.log.error(f"Video info extraction error: {e}")
            return None

    def search_youtube(self, query, max_results=3):
        """Search YouTube via ytsearch. Blocking."""
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "extract_flat": True}) as ydl:
                result = ydl.extract_info(
                    f"ytsearch{max_results}:{query}", download=False
                )
                return result.get("entries", [])
        except Exception as e:
            self.log.error(f"YouTube search error: {e}")
            return []

    def _resolve_downloaded_file(self, outtmpl: str, finished_file: str) -> str:
        """Find the real downloaded file: hook result first, then glob fallback."""
        if finished_file and os.path.exists(finished_file):
            return finished_file
        base_path = _strip_outtmpl_vars(outtmpl)
        if base_path.endswith("/"):
            # Template was directory-only — pick newest non-part file in dir.
            candidates = [
                f
                for f in glob.glob(os.path.join(base_path, "*"))
                if not f.endswith(".part") and os.path.isfile(f)
            ]
            return max(candidates, key=os.path.getmtime) if candidates else ""
        if base_path:
            loc_match = glob.glob(os.path.join(".", glob.escape(base_path) + "*"))
            if loc_match:
                return loc_match[0]
        return ""

    def _record_download_issue(
        self,
        url,
        reason,
        media_info=None,
        error=None,
        chat_id=None,
        user_id=None,
        kind=None,
    ) -> None:
        """Append a JSONL record (logs/download_issues.jsonl) for a failed or
        audioless download, so the problem can be understood and reproduced.

        ``chat_id`` is where it happened (may be a group); ``user_id`` is who
        triggered it (the real person, passed in by the handler). ``kind`` is the
        pre-classified DownloadErrorKind; if omitted it's derived from ``error``."""
        try:
            if kind is None and error is not None:
                kind = classify_download_error(str(error))
            vcodec, acodec = _codecs_of(media_info)
            src = _source_stream_dict(media_info)
            record = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "reason": reason,
                "url": url,
                "error": str(error) if error else None,
                "kind": kind.value if kind else None,
                "user_id": user_id,
                "chat_id": chat_id,
                "yt_dlp": getattr(getattr(yt_dlp, "version", None), "__version__", "?"),
                "extractor": (media_info or {}).get("extractor_key"),
                "format_id": src.get("format_id"),
                "vcodec": vcodec or None,
                "acodec": acodec or None,
                "ext": src.get("ext"),
                "filesize": src.get("filesize") or src.get("filesize_approx"),
            }
            path = self.root_prj / "logs" / "download_issues.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            self.log.info(f"📝 Recorded download issue ({reason}) → {path}")
        except Exception as e:
            self.log.error(f"Failed to record download issue: {e}")

    def _download_photos(self, url: str, dest_dir: str) -> tuple[list[str], int]:
        """Photo post (TikTok slideshow) -> (image paths in post order, total bytes),
        in a fresh dir under dest_dir; ([], 0) if gallery-dl got no images.
        yt-dlp has no photo support. Raises on OS errors (e.g. disk full)."""
        out, result = None, ([], 0)
        try:
            os.makedirs(dest_dir, exist_ok=True)
            out = tempfile.mkdtemp(prefix="photos_", dir=dest_dir)
            r = subprocess.run(
                # tiktok.audio=false: skip the slideshow's music track; "--": url is never an option
                [sys.executable, "-m", "gallery_dl", "-D", out, "-f", "{num:>03}.{extension}",
                 "-o", "extractor.tiktok.audio=false", "--", url],
                capture_output=True, text=True, timeout=180,
            )
            # A non-zero exit can still leave good images (one 404 in a slideshow): keep them.
            photos = sorted(str(f) for f in Path(out).iterdir() if f.suffix.lower() in _PHOTO_EXTS)
            if r.returncode or not photos:
                self.log.warning(
                    f"gallery-dl exit {r.returncode}, {len(photos)} images for {url}: {r.stderr[-500:]}"
                )
            if photos:
                result = (photos, sum(map(os.path.getsize, photos)))
            return result
        finally:
            if out and not result[0]:
                shutil.rmtree(out, ignore_errors=True)

    async def send_photos(self, message, paths: list[str], caption: str) -> bool:
        """Send images as albums (Telegram: 2-10 per album), caption on the
        first one, then delete them. True if all were sent."""
        try:
            for i in range(0, len(paths), 10):
                chunk, cap = paths[i : i + 10], None if i else caption
                if len(chunk) == 1:
                    await message.answer_photo(types.FSInputFile(chunk[0]), caption=cap)
                    continue
                await message.answer_media_group([
                    types.InputMediaPhoto(media=types.FSInputFile(p), caption=None if j else cap)
                    for j, p in enumerate(chunk)
                ])
            return True
        except Exception as e:
            self.log.exception(f"Failed to send {len(paths)} photos")
            await message.reply(f"An error occurred while sending the photos: {e}")
            return False
        finally:
            shutil.rmtree(os.path.dirname(paths[0]), ignore_errors=True)

    async def get_dwn_media(self, ydl_opts, user_msg, youtubeLink="", user_id=None, photos_ok=False):
        """Download once per (link, output path) at a time.

        Two runs of the same link into the same file race on the ``.part`` rename
        (seen when Telegram redelivered queued messages after a restart). A duplicate
        request is told to wait instead of starting a second download."""
        key = (youtubeLink or ut.first_url(user_msg.text, ("instagram.com", "tiktok.com")), ydl_opts.get("outtmpl"))
        if key in _IN_FLIGHT:
            self.log.warning(f"Duplicate download skipped (already in progress): {key}")
            await user_msg.reply("⏳ Це посилання вже завантажується, зачекай трохи.")
            return None
        _IN_FLIGHT.add(key)
        try:
            return await self._get_dwn_media(ydl_opts, user_msg, youtubeLink, user_id, photos_ok)
        finally:
            _IN_FLIGHT.discard(key)

    async def _get_dwn_media(self, ydl_opts, user_msg, youtubeLink="", user_id=None, photos_ok=False):
        """photos_ok: the caller can send a TikTok photo post, returned as
        (list of image paths, total bytes) instead of (video path, bytes)."""
        med_url = youtubeLink if youtubeLink else ut.first_url(user_msg.text, ("instagram.com", "tiktok.com"))

        loc_video = ydl_opts["outtmpl"]
        # chat_id = where it happened (can be a group); user_id = who (passed by
        # the handler, since for bot-sent messages user_msg.from_user is the bot).
        chat_id = getattr(getattr(user_msg, "chat", None), "id", None)

        strt_dwn_msg = None
        finished_file: str = ""
        media_info: dict | None = None
        try:
            strt_dwn_msg = await user_msg.answer("Downloading... 0%\n⬜⬜⬜⬜⬜⬜⬜⬜")
            self.log.debug(f"Start download video {loc_video}")

            loop = asyncio.get_running_loop()
            last_update = [0.0]

            async def _edit_progress(text):
                try:
                    await strt_dwn_msg.edit_text(text)
                except Exception:
                    pass

            def pp_hook(d):
                nonlocal finished_file
                if d["status"] == "finished":
                    fp = d.get("info_dict", {}).get("filepath", "")
                    if fp:
                        finished_file = fp

            def progress_hook(d):
                nonlocal finished_file
                if d["status"] == "finished":
                    finished_file = d.get("filename", "")
                    return
                if d["status"] != "downloading":
                    return
                now = time.time()
                if now - last_update[0] < 2:
                    return
                last_update[0] = now

                total = d.get("total_bytes") or d.get("total_bytes_estimate", 0)
                downloaded = d.get("downloaded_bytes", 0)
                if total <= 0:
                    return

                pct = downloaded / total * 100
                filled = int(8 * downloaded // total)
                bar = "🟩" * filled + "⬜" * (8 - filled)
                speed = d.get("speed", 0)
                speed_str = f" | {speed / 1024 / 1024:.1f} MB/s" if speed else ""
                text = f"Downloading... {pct:.0f}%\n{bar}{speed_str}"

                try:
                    asyncio.run_coroutine_threadsafe(_edit_progress(text), loop)
                except Exception:
                    pass

            ydl_opts_with_hook = {
                # Robustness defaults — caller's ydl_opts may override via spread.
                **_YDL_ROBUSTNESS_OPTS,
                **ydl_opts,
                "progress_hooks": [progress_hook],
                "postprocessor_hooks": [pp_hook],
            }

            def download(opts):
                # Retry transient failures (TikTok rehydration flakiness, timeouts,
                # transient network errors). The same link that fails once usually
                # succeeds on the next attempt — see logs in the bug report. The
                # final attempt re-raises (attempt >= MAX), so the loop never falls
                # through.
                base = _strip_outtmpl_vars(loc_video)
                for attempt in range(1, MAX_DOWNLOAD_ATTEMPTS + 1):
                    try:
                        with yt_dlp.YoutubeDL(opts) as ydl:
                            return ydl.extract_info(med_url, download=True)
                    except yt_dlp.utils.DownloadError as e:
                        if attempt >= MAX_DOWNLOAD_ATTEMPTS or not is_retriable_error(
                            str(e)
                        ):
                            raise
                        self.log.warning(
                            f"⚠️ Download attempt {attempt}/{MAX_DOWNLOAD_ATTEMPTS} "
                            f"failed (retriable), retrying: {e}"
                        )
                        # Let the user know we're retrying (best-effort).
                        asyncio.run_coroutine_threadsafe(
                            _edit_progress(
                                f"⚠️ Спроба {attempt} не вдалась, пробую ще раз…"
                            ),
                            loop,
                        )
                        _cleanup_partial_downloads(base)
                        time.sleep(RETRY_BASE_DELAY * attempt)

            media_info = await asyncio.to_thread(download, ydl_opts_with_hook)

            # Some sites (notably TikTok) occasionally hand back a video-only
            # stream, so the result has no sound. Re-fetch once forcing a
            # combined audio+video format. (Bug report: "sometimes no audio".)
            if _is_video_without_audio(media_info):
                self.log.warning(
                    "⚠️ Downloaded video has no audio — refetching combined format"
                )
                self._record_download_issue(
                    med_url,
                    "video_without_audio",
                    media_info=media_info,
                    chat_id=chat_id,
                    user_id=user_id,
                )
                silent = self._resolve_downloaded_file(loc_video, finished_file)
                if silent:
                    ut.delete_video_file(silent)
                _cleanup_partial_downloads(_strip_outtmpl_vars(loc_video))
                finished_file = ""
                combined_opts = {
                    **ydl_opts_with_hook,
                    "format": "best[acodec!=none][vcodec!=none]/best",
                }
                media_info = await asyncio.to_thread(download, combined_opts)
                # If the combined refetch is *still* silent, don't let it pass
                # unnoticed — record it so the blind spot stays diagnosable.
                if _is_video_without_audio(media_info):
                    self.log.error(
                        "❌ Still no audio after combined-format refetch"
                    )
                    self._record_download_issue(
                        med_url,
                        "still_no_audio_after_recovery",
                        media_info=media_info,
                        chat_id=chat_id,
                        user_id=user_id,
                    )

            await strt_dwn_msg.delete()
            self.log.success(f"✅ Download successful! {loc_video}")
            self._log_media_info(media_info)
        except yt_dlp.utils.DownloadError as e:
            kind = classify_download_error(str(e))
            if (
                photos_ok
                and kind is DownloadErrorKind.NO_VIDEO
                and med_url.startswith(("http://", "https://"))
                and "tiktok.com" in med_url
            ):
                try:
                    photos, total = await asyncio.to_thread(
                        self._download_photos, med_url, os.path.dirname(loc_video)
                    )
                except Exception as photo_err:  # e.g. disk full: reply + record it below
                    photos, e, kind = [], photo_err, classify_download_error(str(photo_err))
                if photos:
                    self.log.info(f"📸 gallery-dl returned {len(photos)} photos ({ut.h_readable(total)}) for {med_url}")
                    if strt_dwn_msg:
                        await strt_dwn_msg.delete()
                    return photos, total
            self.log.error(f"❌ Download error [{kind.value}]: {e}")
            self._record_download_issue(
                med_url,
                "download_error",
                media_info=media_info,
                error=e,
                chat_id=chat_id,
                user_id=user_id,
                kind=kind,
            )
            if strt_dwn_msg:
                await strt_dwn_msg.delete()
            text = user_error_message(e, kind)
            if kind is DownloadErrorKind.NO_VIDEO and "instagram.com" in med_url:
                text += " Фото з Instagram потребують входу в акаунт — це додамо згодом."
            await user_msg.reply(text)
            return
        except Exception as e:
            # e.g. "[Errno 28] No space left on device" lands here, not in DownloadError
            kind = classify_download_error(str(e))
            self.log.error(f"❌ An error occurred [{kind.value}]: {e}")
            self._record_download_issue(
                med_url, "error", media_info=media_info, error=e,
                chat_id=chat_id, user_id=user_id, kind=kind,
            )
            if strt_dwn_msg:
                await strt_dwn_msg.delete()
            await user_msg.reply(user_error_message(e, kind))
            return

        # Resolve actual file path (hook result first, then glob fallback).
        resolved = self._resolve_downloaded_file(loc_video, finished_file)
        if not resolved:
            self.log.error(f"Download finished but file not found. {loc_video=}")
            self._record_download_issue(
                med_url,
                "file_not_found",
                media_info=media_info,
                chat_id=chat_id,
                user_id=user_id,
            )
            await user_msg.reply(f"Download finished but file not found. {loc_video=}")
            return
        loc_video = resolved
        if "tiktok.com" in med_url and (
            _codecs_of(media_info)[0] == "none" or loc_video.lower().endswith((".m4a", ".mp3"))
        ):
            self.log.warning(f"TikTok link returned audio only (photo slideshow?): {med_url}")

        # Transcode to H.264 if codec is not Apple-compatible (VP9, AV1, etc.)
        loc_video = await self._ensure_h264(loc_video, media_info, user_msg)

        # Write sidecar .txt named {title}__{date}.txt
        date_str = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        stem, _ = ut.parse_media_filename(loc_video)
        sidecar = f"{os.path.dirname(loc_video)}/{stem}__{date_str}.txt"
        file_size = os.path.getsize(loc_video)
        sidecar_text = self._log_media_info(media_info)
        Path(sidecar).write_text(
            sidecar_text + f"\nsize: {ut.h_readable(file_size)}\n", encoding="utf-8"
        )

        self.log.info(f"File size: {ut.h_readable(file_size)}")

        # TODO: show awailable limit for user
        # await message.answer(f'Твоє відео {tiktok_url}')

        return (loc_video, os.path.getsize(loc_video))

    def _list_formats(self, video_url):
        # video_url = ut.expand_url(video_url)

        # Options for yt-dlp
        # TODO: format not worl
        min_format = 420
        max_format = 1080
        ydl_opts = {
            "quiet": True,
            "format": f"bestvideo[height<={max_format}][height>={min_format}]"
            + f"+bestaudio/best[height<={max_format}][height>={min_format}]"
            # fallback: videos with no 420–1080p stream (e.g. 360p only) used to fail
            + "/best",
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            try:
                self.log.info("Скачується формати відео  .....")
                info_dict = ydl.extract_info(video_url, download=False)
                video_name = info_dict["title"]
                self.log.info(f"Скачали формати відео з назвою {video_name}")
                # pprint(json.dumps(ydl.sanitize_info(info_dict)))

                # formats = info_dict.get('formats', [])
                # return formats
                return info_dict
            except yt_dlp.utils.DownloadError as e:
                self.log.error(f"An error occurred: {e}")
                raise e
            except Exception as e:
                self.log.debug(f"An unexpected error occurred: {e}")
                raise e

    # TODO: log that start collect formats
    def get_keyboard(self, link):
        try:
            yt_info = self._list_formats(link)
        except Exception as e:
            self.log.error(f"Failed to download youtube format: {e}")
            raise  # the caller tells the user why, via classify_download_error

        # yt_info['id']
        # yt_info['title']
        formats = yt_info.get("formats", [])

        buttons = []
        all_audio_size = [0]
        self.log.info(f"Create buttond for video {yt_info['title']}")
        for fmt in formats:
            format_id = fmt.get("format_id")
            filesize = fmt.get("filesize")

            data = {}
            # data['id'] = yt_info['id']

            data["vid_data"] = f"vid_{format_id}"

            data["title"] = yt_info["title"].replace(":", "_")

            if not ut.is_ltn(data["title"]):
                data["title"] = ut.cr_2_ln(data["title"])

            data["title"] = ut.remove_non_ascii(data["title"])

            len_txt = 64 - 2 - len("vid") - len(data["vid_data"])
            data["title"] = data["title"][:len_txt]

            resolution = fmt.get("resolution")
            resolution = vid_format_dict.get(resolution, resolution)

            IsVideo = False
            ext = fmt["ext"]

            if ext == "webm" or not filesize:
                continue

            if ext == "m4a":
                all_audio_size.append(filesize)
                ext = ""

            if ext == "mp4":
                IsVideo = True
            cb1 = CommonParamYouTube(title=data["title"], vid_data=data["vid_data"])
            self.log.trace(f"Create buuton {cb1}")

            real_size = (filesize, filesize + max(all_audio_size))[IsVideo]

            if filesize and real_size < LIMIT_SIZE_UPL_VIDEO * 1024 * 1024:
                buttons.append(
                    (
                        fmt,
                        types.InlineKeyboardButton(
                            text=f"{resolution} {ext} {ut.h_readable(real_size)}",
                            callback_data=cb1.pack(),
                        ),
                    )
                )

        # Where a height has an H.264 button, drop its AV1/VP9 twins: _ensure_h264
        # would transcode them (~38 s on the ARM server). Other heights keep theirs.
        def is_avc1(f):
            return (f.get("vcodec") or "").startswith("avc1")

        avc1_heights = {f.get("height") for f, _ in buttons if is_avc1(f)}
        buttons = [
            b for f, b in buttons if is_avc1(f) or f.get("height") not in avc1_heights
        ]

        if not buttons:
            buttons.append(
                types.InlineKeyboardButton(
                    text="No formats with filesize available",
                    callback_data="no_formats",
                )
            )

        paired_buttons = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        keyboard = types.InlineKeyboardMarkup(inline_keyboard=paired_buttons)
        return (yt_info, keyboard)
