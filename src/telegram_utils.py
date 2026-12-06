# src/telegram_utils.py
"""Telegram helper utilities: typing indicators, image sending."""

import asyncio
import json
import os
import shutil
import subprocess
from contextlib import asynccontextmanager
from telegram import InputFile, InputMediaPhoto
from telegram.constants import ChatAction

from auth import is_group_chat


def probe_video_metadata(path: str) -> dict:
    """Probe a video file for sendVideo metadata with ffprobe.

    Returns {"duration": int, "width": int, "height": int} on success, or {}
    on any failure (ffprobe missing, timeout, bad file). Callers splat the
    result into reply_video/sendVideo, so {} simply omits the fields — the
    send must never break because probing failed.

    Why this matters: Telegram only auto-probes small files (~<10MB). Above
    that, if the bot does not supply duration/width/height, the server stores
    0/0/0 — the client then shows a 0:00 download tile and Android will not
    stream the video even though the file itself is faststart H.264.
    """
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {}

    try:
        result = subprocess.run(
            [
                ffprobe, "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height:format=duration",
                "-of", "json",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError):
        return {}

    if result.returncode != 0:
        return {}

    try:
        data = json.loads(result.stdout or "{}")
    except ValueError:
        return {}

    streams = data.get("streams") or []
    stream = streams[0] if streams else {}
    fmt = data.get("format") or {}

    meta = {}
    if stream.get("width") is not None:
        meta["width"] = int(stream["width"])
    if stream.get("height") is not None:
        meta["height"] = int(stream["height"])
    if fmt.get("duration") is not None:
        try:
            meta["duration"] = int(float(fmt["duration"]))
        except (ValueError, TypeError):
            pass
    return meta


# Bot API thumbnail: JPEG, both sides <=320 px, <200 kB (guard 195 000).
# cover: no documented pixel limit — cap 1280 px, guard 900 000 B. Over-guard
# drops that image rather than risk an API rejection; the send never breaks.
_PREVIEW_SPECS = (
    ("thumbnail", 320, 195_000),
    ("cover", 1280, 900_000),
)


def _extract_jpeg_frame(path: str, max_side: int) -> bytes | None:
    """One ffmpeg frame fitted into max_side x max_side, as JPEG bytes."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    vf = f"scale={max_side}:{max_side}:force_original_aspect_ratio=decrease"
    for seek in ("1", "0"):
        try:
            result = subprocess.run(
                [ffmpeg, "-v", "error", "-ss", seek, "-i", path,
                 "-frames:v", "1", "-vf", vf, "-q:v", "6", "-f", "mjpeg", "-"],
                capture_output=True,
                timeout=10,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        if result.returncode == 0 and result.stdout:
            return result.stdout
    return None


def extract_video_preview(path: str) -> dict[str, bytes]:
    """Extract thumbnail (<=320px, <195kB) and cover (<=1280px, <900kB) JPEG
    frames via ffmpeg. Returns only the keys that succeeded; {} on any failure.
    Never raises — callers omit preview kwargs when a key is missing."""
    out: dict[str, bytes] = {}
    for key, max_side, max_bytes in _PREVIEW_SPECS:
        jpeg = _extract_jpeg_frame(path, max_side)
        if jpeg is not None and len(jpeg) <= max_bytes:
            out[key] = jpeg
    return out


def preview_inputs(path: str) -> dict[str, InputFile]:
    """extract_video_preview() bytes wrapped as InputFile for PTB send sites."""
    return {k: InputFile(v, f"{k}.jpg") for k, v in extract_video_preview(path).items()}


def source_reply_parameters(message_id: int, update) -> dict:
    """Reply parameters for responding to a user's message.

    In groups the reply requires the source message to still exist: if the
    user deleted it (e.g. a pasted URL they changed their mind about),
    Telegram rejects the reply and the bot stays silent — deleting the
    message cancels the request. In private chats the reply is allowed
    standalone (existing behavior).
    """
    return {
        "message_id": message_id,
        "allow_sending_without_reply": not is_group_chat(update),
    }


@asynccontextmanager
async def typing_indicator(chat_id: int, bot):
    """Async context manager that shows typing indicator while active.

    Usage:
        async with typing_indicator(chat_id, bot):
            # do work
            pass
    """
    await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

    async def _loop():
        try:
            while True:
                await asyncio.sleep(4)
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass  # Silently ignore typing errors (e.g. bot kicked from chat)

    task = asyncio.create_task(_loop())
    try:
        yield task
    finally:
        task.cancel()


async def send_images(message, images: list[str], reply_params: dict) -> int:
    """Send images to Telegram, handling single photo vs media group batching.

    Args:
        message: Telegram message object to reply to
        images: List of file paths to send
        reply_params: reply_parameters dict for the reply

    Returns:
        Total size of images in bytes
    """
    total_size = 0

    if len(images) == 1:
        with open(images[0], "rb") as f:
            await message.reply_photo(
                photo=f,
                reply_parameters=reply_params,
            )
        if os.path.isfile(images[0]):
            total_size = os.path.getsize(images[0])
    else:
        for i in range(0, len(images), 10):
            batch = images[i:i+10]
            handles = [open(img, "rb") for img in batch]
            try:
                media = [InputMediaPhoto(h) for h in handles]
                await message.reply_media_group(
                    media=media,
                    reply_parameters=reply_params,
                )
            finally:
                for h in handles:
                    h.close()
        for img in images:
            if os.path.isfile(img):
                total_size += os.path.getsize(img)

    return total_size
