# Ultroid - UserBot
# Copyright (C) 2021-2026 TeamUltroid
#
# This file is a part of < https://github.com/TeamUltroid/Ultroid/ >
# PLease read the GNU Affero General Public License in
# <https://www.github.com/TeamUltroid/Ultroid/blob/main/LICENSE/>.

from . import get_help

__doc__ = get_help("help_downloadupload")

import asyncio
import glob
import mimetypes
import os
import random
import time
from datetime import datetime as dt

from aiohttp.client_exceptions import InvalidURL
from telethon.errors.rpcerrorlist import MessageNotModifiedError

from pyUltroid.fns.helper import time_formatter
from pyUltroid.fns.tools import get_chat_and_msgid, set_attributes

from . import (
    LOGS,
    ULTConfig,
    downloader,
    eor,
    fast_download,
    get_all_files,
    get_string,
    progress,
    time_formatter,
    ultroid_cmd,
)


def _safe_remove(path):
    """Delete a file without raising if it's missing."""
    try:
        os.remove(path)
    except OSError:
        pass


async def _extract_random_thumb(filepath: str):
    """
    Extract a random frame from a video file as a JPEG thumbnail.
    Returns the thumbnail path on success, None if ffmpeg fails or
    the file is not a video.
    """
    mime, _ = mimetypes.guess_type(filepath)
    if not mime or not mime.startswith("video"):
        return None

    # Get video duration via ffprobe
    try:
        probe = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            filepath,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await probe.communicate()
        duration = float(stdout.decode().strip())
    except Exception:
        return None

    if duration <= 0:
        return None

    # Pick a random timestamp (avoid the very first/last 5% of the video)
    margin = duration * 0.05
    seek_time = random.uniform(margin, duration - margin)

    thumb_path = filepath + "_rthumb.jpg"
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-ss", str(seek_time),
            "-i", filepath,
            "-vframes", "1",
            "-q:v", "2",
            thumb_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.communicate()
        if os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 0:
            return thumb_path
    except Exception:
        pass

    _safe_remove(thumb_path)
    return None


def _pick_custom_thumb(source: str):
    """
    Given a path that is either:
      - a single image file  → return it directly
      - a directory          → return a random .jpg/.jpeg/.png from it
    Returns None if nothing usable is found.
    """
    if not source:
        return None
    if os.path.isfile(source):
        return source
    if os.path.isdir(source):
        images = [
            os.path.join(source, f)
            for f in os.listdir(source)
            if f.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
        ]
        if images:
            return random.choice(images)
    return None


@ultroid_cmd(
    pattern="download( (.*)|$)",
)
async def down(event):
    matched = event.pattern_match.group(1).strip()
    msg = await event.eor(get_string("udl_4"))
    if not matched:
        return await eor(msg, get_string("udl_5"), time=5)
    try:
        splited = matched.split(" | ")
        link = splited[0]
        filename = splited[1]
    except IndexError:
        filename = None
    s_time = time.time()
    try:
        filename, d = await fast_download(
            link,
            filename,
            progress_callback=lambda d, t: asyncio.get_event_loop().create_task(
                progress(
                    d,
                    t,
                    msg,
                    s_time,
                    f"Downloading from {link}",
                )
            ),
        )
    except InvalidURL:
        return await msg.eor("`Invalid URL provided :(`", time=5)
    await msg.eor(f"`{filename}` `downloaded in {time_formatter(d*1000)}.`")


@ultroid_cmd(
    pattern="dl( (.*)|$)",
)
async def download(event):
    match = event.pattern_match.group(1).strip()
    if match and "t.me/" in match:
        chat, msg = get_chat_and_msgid(match)
        if not (chat and msg):
            return await event.eor(get_string("gms_1"))
        match = ""
        ok = await event.client.get_messages(chat, ids=msg)
    elif event.reply_to_msg_id:
        ok = await event.get_reply_message()
    else:
        return await event.eor(get_string("cvt_3"), time=8)
    xx = await event.eor(get_string("com_1"))
    if not (ok and ok.media):
        return await xx.eor(get_string("udl_1"), time=5)
    s = dt.now()
    k = time.time()
    if hasattr(ok.media, "document"):
        file = ok.media.document
        mime_type = file.mime_type
        filename = match or ok.file.name
        if not filename:
            if "audio" in mime_type:
                filename = "audio_" + dt.now().isoformat("_", "seconds") + ".ogg"
            elif "video" in mime_type:
                filename = "video_" + dt.now().isoformat("_", "seconds") + ".mp4"
        try:
            result = await downloader(
                f"resources/downloads/{filename}",
                file,
                xx,
                k,
                f"Downloading {filename}...",
            )

        except MessageNotModifiedError as err:
            return await xx.edit(str(err))
        file_name = result.name
    else:
        d = "resources/downloads/"
        file_name = await event.client.download_media(
            ok,
            d,
            progress_callback=lambda d, t: asyncio.get_event_loop().create_task(
                progress(
                    d,
                    t,
                    xx,
                    k,
                    get_string("com_5"),
                ),
            ),
        )
    e = dt.now()
    t = time_formatter(((e - s).seconds) * 1000)
    await xx.eor(get_string("udl_2").format(file_name, t))


@ultroid_cmd(
    pattern="ul( (.*)|$)",
)
async def _(event):
    msg = await event.eor(get_string("com_1"))
    match = event.pattern_match.group(1)
    if match:
        match = match.strip()
    if not event.out and match == ".env":
        return await event.reply("`You can't do this...`")

    # Stream is ON by default; use --no-stream to disable
    stream, force_doc, delete, thumb = (
        True,
        False,
        False,
        ULTConfig.thumb,
    )
    # Custom thumbnail directory: --thumb /path/to/thumbs
    # A random .jpg/.jpeg/.png from that directory will be picked per upload.
    # If a single image file is given it is used directly for every upload.
    custom_thumb_source = None
    if "--thumb" in match:
        import re as _re
        _m = _re.search(r"--thumb\s+(\S+)", match)
        if _m:
            custom_thumb_source = _m.group(1)
            match = match[: _m.start()] + match[_m.end() :]
            match = match.strip()

    if "--no-stream" in match:
        stream = False
        force_doc = True
    if "--delete" in match:
        delete = True
    if "--no-thumb" in match:
        thumb = None
        custom_thumb_source = None  # --no-thumb wins over --thumb

    arguments = ["--no-stream", "--delete", "--no-thumb"]
    if any(item in match for item in arguments):
        match = (
            match.replace("--no-stream", "")
            .replace("--delete", "")
            .replace("--no-thumb", "")
            .strip()
        )

    if match.endswith("/"):
        match += "*"
    results = glob.glob(match)
    if not results and os.path.exists(match):
        results = [match]
    if not results:
        try:
            await event.reply(file=match)
            return await event.try_delete()
        except Exception as er:
            LOGS.exception(er)
        return await msg.eor(get_string("ls1"))

    for result in results:
        if os.path.isdir(result):
            c, s = 0, 0
            for files in get_all_files(result):
                attributes = None
                file_thumb = thumb
                if stream:
                    try:
                        attributes = await set_attributes(files)
                    except KeyError as er:
                        LOGS.exception(er)
                    # Custom thumb dir/file takes priority; fall back to random video frame
                    if custom_thumb_source:
                        file_thumb = _pick_custom_thumb(custom_thumb_source) or thumb
                    elif thumb is not None:
                        file_thumb = await _extract_random_thumb(files) or thumb
                try:
                    file, _ = await event.client.fast_uploader(
                        files, show_progress=True, event=msg, to_delete=delete
                    )
                    await event.client.send_file(
                        event.chat_id,
                        file,
                        supports_streaming=stream,
                        force_document=force_doc,
                        thumb=file_thumb,
                        attributes=attributes,
                        caption=f"`Uploaded` `{files}` `in {time_formatter(_*1000)}`",
                        reply_to=event.reply_to_msg_id or event,
                    )
                    s += 1
                    # Clean up the temporarily extracted thumbnail
                    if file_thumb and file_thumb != thumb:
                        _safe_remove(file_thumb)
                except (ValueError, IsADirectoryError):
                    c += 1
            break

        attributes = None
        file_thumb = thumb
        if stream:
            try:
                attributes = await set_attributes(result)
            except KeyError as er:
                LOGS.exception(er)
            # Custom thumb dir/file takes priority; fall back to random video frame
            if custom_thumb_source:
                file_thumb = _pick_custom_thumb(custom_thumb_source) or thumb
            elif thumb is not None:
                file_thumb = await _extract_random_thumb(result) or thumb

        file, _ = await event.client.fast_uploader(
            result, show_progress=True, event=msg, to_delete=delete
        )
        await event.client.send_file(
            event.chat_id,
            file,
            supports_streaming=stream,
            force_document=force_doc,
            thumb=file_thumb,
            attributes=attributes,
            caption=f"`Uploaded` `{result}` `in {time_formatter(_*1000)}`",
        )
        # Clean up the temporarily extracted thumbnail
        if file_thumb and file_thumb != thumb:
            _safe_remove(file_thumb)

    await msg.try_delete()
