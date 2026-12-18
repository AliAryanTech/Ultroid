# Ultroid - UserBot
# Copyright (C) 2021-2025 TeamUltroid
#
# This file is a part of < https://github.com/TeamUltroid/Ultroid/ >
# PLease read the GNU Affero General Public License in
# <https://www.github.com/TeamUltroid/Ultroid/blob/main/LICENSE/>.
"""
✘ Auto X / Twitter & YouPorn Downloader (Groups)

Automatically detects X / Twitter status links and YouPorn video links in groups,
fetches available video qualities (with file sizes in KB/MB/GB) and an MP3
audio option, and sends inline buttons to download & upload the selected media.

• `{i}twauto <on/off>`
   Enable or disable auto downloader in groups (default: on).
"""

import asyncio
import json
import os
import random
import re
import shutil
import time
import uuid
from collections import OrderedDict
from html import unescape
from random import choice
from urllib.parse import parse_qs, quote, urlparse

import aiohttp
from telethon import Button, events

try:
    from yt_dlp import YoutubeDL
except ImportError:
    YoutubeDL = None

try:
    from scrapling.fetchers import FetcherSession
except ImportError:
    FetcherSession = None

from . import (
    LOGS,
    NOSPAM_CHAT,
    ULTConfig,
    ULTROID_IMAGES,
    asst,
    callback,
    progress,
    set_attributes,
    udB,
    ultroid_bot,
    ultroid_cmd,
)
from ._inline import something

TW_URL_RE = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:twitter\.com|x\.com|fxtwitter\.com|vxtwitter\.com|fixupx\.com)/([A-Za-z0-9_]+)/status/(\d+)",
    re.IGNORECASE,
)
YP_URL_RE = re.compile(
    r"https?://(?:[\w-]+\.)?youporn\.com/(?:watch|embed)/(\d+)(?:/[^\s]*)?",
    re.IGNORECASE,
)
_YP_HEADERS = {
    "Referer": "https://www.youporn.com/",
    "Origin": "https://www.youporn.com",
}
_YP_COOKIES = {"age_verified": "1", "platform": "pc"}
_YP_PROXY_PATHS = (
    "yp_proxies.txt",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "yp_proxies.txt"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "yp_proxies.txt"),
)

DOWNLOAD_DIR = os.path.join("resources", "downloads")
MAX_CACHE_SIZE = 100
_TW_CACHE: OrderedDict[str, dict] = OrderedDict()
_LAST_GOOD_YP_PROXY: str | None = None

_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}


def _format_size(num_bytes: int | float | None) -> str:
    if not num_bytes or num_bytes <= 0:
        return "Unknown size"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return "Unknown size"


def _normalize_tw_url(match: re.Match) -> str:
    user, status_id = match.group(1), match.group(2)
    return f"https://x.com/{user}/status/{status_id}"


def _normalize_yp_url(match: re.Match) -> str:
    return f"https://www.youporn.com/watch/{match.group(1)}/"


def _detect_media_url(text: str) -> tuple[str, str] | None:
    if m := TW_URL_RE.search(text):
        return "twitter", _normalize_tw_url(m)
    if m := YP_URL_RE.search(text):
        return "youporn", _normalize_yp_url(m)
    return None


def _safe_filename(title: str, quality: str, token: str) -> str:
    clean = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(title or "")).strip()
    clean = re.sub(r"\s+", "_", clean).strip("._")
    if len(clean) > 64:
        clean = clean[:64].rstrip("._")
    q_tag = re.sub(r"[^A-Za-z0-9]+", "", str(quality or ""))
    parts = [p for p in (clean or "media", q_tag, token[:4]) if p]
    return "_".join(parts)


def _parse_proxy_entry(raw: str) -> str | None:
    s = raw.strip()
    if not s or s.startswith("#"):
        return None
    if "://" in s:
        return s
    parts = s.split(":")
    if len(parts) == 4 and parts[1].isdigit():
        ip, port, user, pw = parts
        return f"http://{user}:{pw}@{ip}:{port}"
    return f"http://{s}"


def _get_youporn_proxies() -> list[str]:
    for path in _YP_PROXY_PATHS:
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    items = [p for l in f if (p := _parse_proxy_entry(l))]
                if items:
                    return items
            except OSError:
                pass
    return []


def _cache_put(token: str, data: dict) -> None:
    _TW_CACHE[token] = data
    _TW_CACHE.move_to_end(token)
    while len(_TW_CACHE) > MAX_CACHE_SIZE:
        _TW_CACHE.popitem(last=False)


async def _head_size(
    session: aiohttp.ClientSession, url: str, headers: dict | None = None
) -> int | None:
    if not url or ".m3u8" in url:
        return None
    try:
        async with session.head(url, headers=headers, allow_redirects=True) as resp:
            if resp.status < 400:
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit():
                    return int(cl)
    except Exception:
        pass
    return None


def _extract_ytdlp_sync(url: str, proxy: str | None = None) -> dict | None:
    if YoutubeDL is None:
        return None
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
    }
    if proxy:
        ydl_opts["proxy"] = proxy
    with YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        return None
    if "entries" in info and info["entries"]:
        info = next((e for e in info["entries"] if e), None)
        if not info:
            return None
    return info


async def _finalize_fallback_options(
    session: aiohttp.ClientSession,
    options: list[dict],
    mp3_url: str | None = None,
    title: str = "X / Twitter Video",
    uploader: str = "",
    thumbnail: str | None = None,
    headers: dict | None = None,
) -> dict:
    sizes = await asyncio.gather(
        *[_head_size(session, opt["direct_url"], headers=headers) for opt in options]
    )
    for opt, sz in zip(options, sizes):
        opt["size"] = sz
        opt["size_str"] = _format_size(sz)

    mp3_size = await _head_size(session, mp3_url, headers=headers) if mp3_url else None
    options.append(
        {
            "height": 0,
            "quality": "MP3",
            "direct_url": mp3_url,
            "format_id": "bestaudio/best",
            "size": mp3_size,
            "size_str": _format_size(mp3_size) if mp3_size else "Audio",
            "is_audio": True,
            "ext": "mp3",
        }
    )

    clean_title = re.sub(r"<[^>]+>", "", title).strip() or "X / Twitter Video"
    if len(clean_title) > 120:
        clean_title = clean_title[:117] + "..."

    return {
        "title": clean_title,
        "uploader": uploader,
        "thumbnail": thumbnail,
        "options": options,
    }


async def _extract_twitterdown_fallback(
    session: aiohttp.ClientSession, url: str
) -> dict | None:
    try:
        async with session.post(
            "https://twitterdown.com/api/twitter",
            json={"url": url},
            headers={
                **_HTTP_HEADERS,
                "Origin": "https://twitterdown.com",
                "Referer": "https://twitterdown.com/",
            },
        ) as resp:
            if resp.status != 200:
                return None
            init_data = await resp.json(content_type=None)
        token = ((init_data or {}).get("data") or {}).get("token")
        if not token:
            return None

        async with session.get(
            f"https://twitterdown.com/download-result?token={quote(token, safe='')}",
            headers={**_HTTP_HEADERS, "Referer": "https://twitterdown.com/"},
        ) as res_page:
            if res_page.status != 200:
                return None
            html = await res_page.text()
    except Exception as ex:
        LOGS.debug(f"twitterdown fallback error: {ex}")
        return None

    escaped = html.replace('\\"', '"')
    m = re.search(
        r'"downloadData":(\{"thumbnail".*?"videos":\[[^\]]+\][^}]*\})',
        escaped,
        flags=re.S,
    )
    if not m:
        return None

    try:
        download_data = json.loads(m.group(1))
    except Exception:
        return None

    videos = download_data.get("videos") or []
    if not videos:
        return None

    username = download_data.get("username") or ""
    status_id = download_data.get("statusId") or ""
    original_url = (
        f"https://x.com/{username}/status/{status_id}"
        if username and status_id
        else url
    )

    async def _resolve_item(item: dict) -> dict | None:
        dl_path = item.get("downloadUrl") or ""
        q_token = parse_qs(urlparse(dl_path).query).get("token", [None])[0]
        if not q_token:
            return None
        try:
            async with session.post(
                "https://twitterdown.com/api/twitter/get-download-details",
                json={
                    "token": q_token,
                    "original_url": original_url,
                    "username": username,
                    "status_id": status_id,
                },
                headers={
                    **_HTTP_HEADERS,
                    "Origin": "https://twitterdown.com",
                    "Referer": "https://twitterdown.com/",
                },
            ) as det:
                if det.status != 200:
                    return None
                det_json = await det.json(content_type=None)
            video_url = ((det_json or {}).get("data") or {}).get("videoUrl")
            if not video_url:
                return None
        except Exception:
            return None

        res_str = str(item.get("resolution") or "")
        q_match = re.search(r"(\d{3,4})p", res_str, flags=re.I)
        height = int(q_match.group(1)) if q_match else 0
        return {
            "height": height,
            "quality": f"{height}p" if height else (item.get("quality") or "HD"),
            "direct_url": video_url,
            "format_id": None,
            "size": None,
            "is_audio": False,
            "ext": "mp4",
        }

    resolved = await asyncio.gather(*[_resolve_item(v) for v in videos])
    seen_q: dict[int, dict] = {}
    for opt in resolved:
        if opt and opt["height"] not in seen_q:
            seen_q[opt["height"]] = opt

    if not seen_q:
        return None

    options = [seen_q[h] for h in sorted(seen_q.keys(), reverse=True)]
    title = download_data.get("text") or "X / Twitter Video"
    return await _finalize_fallback_options(
        session,
        options,
        None,
        title,
        uploader=username,
        thumbnail=download_data.get("thumbnail"),
    )


async def _extract_savetwitter_fallback(
    session: aiohttp.ClientSession, url: str
) -> dict | None:
    try:
        async with session.post(
            "https://savetwitter.net/api/ajaxSearch",
            data={"q": url, "lang": "en"},
            headers={
                "Accept": "*/*",
                "User-Agent": "PostmanRuntime/7.32.2",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        ) as resp:
            if resp.status != 200:
                return None
            payload = await resp.json(content_type=None)
    except Exception as ex:
        LOGS.debug(f"savetwitter fallback error: {ex}")
        return None

    html = (payload or {}).get("data") or ""
    if not html:
        return None

    title_m = re.search(
        r'<div[^>]*class="[^"]*tw-middle[^"]*"[^>]*>.*?<h3[^>]*>(.*?)</h3>',
        html,
        flags=re.S | re.I,
    )
    title = unescape(title_m.group(1)) if title_m else "X / Twitter Video"
    thumb_m = re.search(
        r'<img[^>]*src="(https?://[^"]+)"', html, flags=re.I
    )
    thumb = unescape(thumb_m.group(1)) if thumb_m else None

    seen_q: dict[int, dict] = {}
    mp3_url = None
    for href, label in re.findall(
        r'<a[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>',
        html,
        flags=re.S | re.I,
    ):
        clean_href = unescape(href)
        clean_label = re.sub(r"<[^>]+>", " ", unescape(label)).strip()
        upper_label = clean_label.upper()

        if "MP3" in upper_label and not mp3_url:
            mp3_url = clean_href
            continue

        if "MP4" not in upper_label and "dl.snapcdn.app" not in clean_href:
            continue

        q_match = re.search(r"(\d{3,4})p", clean_label, flags=re.I)
        height = int(q_match.group(1)) if q_match else 0
        if height not in seen_q:
            seen_q[height] = {
                "height": height,
                "quality": f"{height}p" if height else "HD",
                "direct_url": clean_href,
                "format_id": None,
                "size": None,
                "is_audio": False,
                "ext": "mp4",
            }

    if not seen_q:
        return None

    options = [seen_q[h] for h in sorted(seen_q.keys(), reverse=True)]
    return await _finalize_fallback_options(
        session, options, mp3_url, title, thumbnail=thumb
    )


async def _extract_twdown_fallback(
    session: aiohttp.ClientSession, url: str
) -> dict | None:
    try:
        async with session.post(
            "https://twdown.net/download.php",
            data={"URL": url},
            headers={**_HTTP_HEADERS, "Referer": "https://twdown.net/"},
        ) as resp:
            if resp.status != 200:
                return None
            html = await resp.text()
    except Exception as ex:
        LOGS.debug(f"twdown fallback error: {ex}")
        return None

    mp4_links = re.findall(
        r'href="(https?://[^"]+\.mp4[^"]*)"', html, flags=re.IGNORECASE
    )
    if not mp4_links:
        return None

    mp3_match = re.search(
        r'href="(https?://[^"]+\.mp3[^"]*)"', html, flags=re.IGNORECASE
    )

    seen_q: dict[int, dict] = {}
    for link in mp4_links:
        clean_link = unescape(link)
        res_m = re.search(r"/(\d+)x(\d+)/", clean_link)
        height = min(int(res_m.group(1)), int(res_m.group(2))) if res_m else 0
        if height not in seen_q:
            seen_q[height] = {
                "height": height,
                "quality": f"{height}p" if height else "Video",
                "direct_url": clean_link,
                "format_id": None,
                "size": None,
                "is_audio": False,
                "ext": "mp4",
            }

    options = [seen_q[h] for h in sorted(seen_q.keys(), reverse=True)]
    mp3_url = unescape(mp3_match.group(1)) if mp3_match else None
    thumb_m = re.search(
        r'<img[^>]*class="[^"]*img-thumbnail[^"]*"[^>]*src="(https?://[^"]+)"',
        html,
        flags=re.I,
    )
    thumb = unescape(thumb_m.group(1)) if thumb_m else None
    return await _finalize_fallback_options(
        session, options, mp3_url, thumbnail=thumb
    )


def _extract_json_array_after_key(html: str, key: str) -> list[dict]:
    for m in re.finditer(rf'"{re.escape(key)}"\s*:\s*\[', html):
        start = html.find("[", m.start())
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(html)):
            ch = html[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    try:
                        parsed = json.loads(html[start : i + 1])
                        if isinstance(parsed, list):
                            return parsed
                    except Exception:
                        break
    return []


def _parse_youporn_metadata(html: str) -> tuple[str, str, str | None, float | None]:
    title = "YouPorn Video"
    uploader = ""
    thumb = None
    duration_sec = None
    ld_m = re.search(
        r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
        html,
        flags=re.S | re.I,
    )
    if ld_m:
        try:
            ld = json.loads(ld_m.group(1))
            graph = ld.get("@graph") if isinstance(ld, dict) else None
            items = graph if isinstance(graph, list) else ([ld] if isinstance(ld, dict) else [])
            for obj in items:
                if not isinstance(obj, dict):
                    continue
                if obj.get("@type") == "VideoObject":
                    title = obj.get("name") or title
                    thumb = (obj.get("thumbnailUrl") or thumb or "").replace("\\/", "/") or None
                    dur_raw = str(obj.get("duration") or "")
                    dm = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", dur_raw, re.I)
                    if dm:
                        h, m, s = (int(x or 0) for x in dm.groups())
                        duration_sec = float(h * 3600 + m * 60 + s) or None
                if obj.get("author") and not uploader:
                    uploader = obj["author"] if isinstance(obj["author"], str) else obj["author"].get("name", "")
        except Exception:
            pass
    if title == "YouPorn Video":
        t_m = re.search(r"<title>(.*?)</title>", html, flags=re.S | re.I)
        if t_m:
            title = (
                unescape(
                    re.sub(r"\s*-\s*Free Porn Videos\s*-\s*YouPorn.*$", "", t_m.group(1), flags=re.I)
                ).strip()
                or title
            )
    return title, uploader, thumb, duration_sec


def _extract_youporn_scrapling_sync(url: str, proxies: list[str]) -> dict:
    global _LAST_GOOD_YP_PROXY
    if FetcherSession is None:
        raise RuntimeError("scrapling is not installed")
    vid_m = YP_URL_RE.search(url)
    if not vid_m:
        raise RuntimeError("Invalid YouPorn URL")
    video_id = vid_m.group(1)
    targets = [
        f"https://www.youporn.com/watch/{video_id}/",
        f"https://www.youporn.com/embed/{video_id}/",
    ]
    candidates: list[str | None] = list(proxies) if proxies else [None]
    random.shuffle(candidates)
    if _LAST_GOOD_YP_PROXY and _LAST_GOOD_YP_PROXY in candidates:
        candidates = [_LAST_GOOD_YP_PROXY] + [p for p in candidates if p != _LAST_GOOD_YP_PROXY]
    candidates = candidates[:20]

    html = ""
    expanded_defs: list[dict] = []
    reasons: dict[str, str] = {}

    for proxy in candidates:
        sess_kwargs = {
            "impersonate": ["chrome", "firefox", "safari"],
            "timeout": 15,
            "retries": 2,
        }
        if proxy:
            sess_kwargs["proxy"] = proxy
        tag = proxy.split("@")[-1] if proxy else "direct"
        try:
            with FetcherSession(**sess_kwargs) as sess:
                page_html = ""
                geo_or_dead = False
                for target in targets:
                    for attempt in range(2):
                        try:
                            resp = sess.get(target, cookies=_YP_COOKIES, headers=_YP_HEADERS)
                            if resp.status != 200:
                                reasons[tag] = f"HTTP {resp.status}"
                                continue
                            body = resp.body.decode("utf-8", errors="ignore")
                            if "not available in your area" in body.lower() and "mediaDefinitions" not in body:
                                reasons[tag] = "geo-blocked (not available in your area)"
                                geo_or_dead = True
                                break
                            if "mediaDefinitions" in body or "page_params.video_player_setup" in body:
                                page_html = body
                                break
                            reasons[tag] = f"missing mediaDefinitions (len={len(body)})"
                        except Exception as ex:
                            msg = str(ex).splitlines()[0][:100]
                            reasons[tag] = msg
                            if "curl: (7)" in msg or "Could not connect" in msg:
                                geo_or_dead = True
                                break
                            time.sleep(0.4 * (attempt + 1))
                    if page_html or geo_or_dead:
                        break
                if not page_html:
                    continue

                defs = _extract_json_array_after_key(page_html, "mediaDefinitions")
                if not defs and "page_params.video_player_setup" in page_html:
                    setup_chunk = page_html.split("page_params.video_player_setup", 1)[1].split(
                        "page_params.video.playerParams", 1
                    )[0]
                    for raw_json in re.findall(r"(\{(?:[^{}\"\\]|\\.)*\}|\[.*?\])", setup_chunk, flags=re.S):
                        try:
                            parsed = json.loads(raw_json)
                            if isinstance(parsed, list):
                                defs.extend(parsed)
                            elif isinstance(parsed, dict) and isinstance(parsed.get("mediaDefinitions"), list):
                                defs.extend(parsed["mediaDefinitions"])
                        except Exception:
                            continue

                resolved_defs: list[dict] = []
                for item in defs:
                    if not isinstance(item, dict):
                        continue
                    vurl = str(item.get("videoUrl") or "").replace("\\/", "/")
                    if not vurl:
                        continue
                    if item.get("remote") or "/media/" in vurl or "media_definitions" in vurl:
                        for _ in range(2):
                            try:
                                jr = sess.get(vurl, headers=_YP_HEADERS)
                                if jr.status == 200:
                                    extra = json.loads(jr.body.decode("utf-8", errors="ignore"))
                                    if isinstance(extra, list):
                                        resolved_defs.extend(extra)
                                        vurl = ""
                                        break
                            except Exception:
                                time.sleep(0.4)
                        if not vurl:
                            continue
                    resolved_defs.append(item)

                if resolved_defs:
                    html = page_html
                    _LAST_GOOD_YP_PROXY = proxy
                    expanded_defs = resolved_defs
                    break
                reasons[tag] = "no resolved mediaDefinitions"
        except Exception as ex:
            reasons[tag] = str(ex).splitlines()[0][:100]
            LOGS.debug(f"Scrapling YouPorn error ({tag}): {ex}")

    if not html or not expanded_defs:
        summary = "; ".join(f"{k}: {v}" for k, v in reasons.items())
        raise RuntimeError(summary[:350] or "Scrapling failed to extract YouPorn page")

    title, uploader, thumb, duration_sec = _parse_youporn_metadata(html)
    by_height: dict[int, dict] = {}
    for item in expanded_defs:
        if not isinstance(item, dict):
            continue
        v_url = str(item.get("videoUrl") or "").replace("\\/", "/")
        if not v_url.startswith("http"):
            continue
        fmt = str(item.get("format") or ("hls" if ".m3u8" in v_url else "mp4")).lower()
        is_hls = fmt == "hls" or ".m3u8" in v_url
        q_val = item.get("quality")
        if isinstance(q_val, list):
            q_val = q_val[0] if q_val else 0
        q_m = re.search(r"(\d{3,4})", str(q_val or ""))
        height = int(q_m.group(1)) if q_m else 0
        if not height:
            continue
        entry = by_height.setdefault(
            height,
            {
                "height": height,
                "quality": f"{height}p",
                "direct_url": None,
                "probe_url": None,
                "hls_url": None,
                "format_id": None,
                "size": item.get("videoSize"),
                "duration": duration_sec,
                "is_audio": False,
                "ext": "mp4",
            },
        )
        if is_hls and not entry["hls_url"]:
            entry["hls_url"] = v_url
        elif not is_hls and not entry["direct_url"]:
            entry["direct_url"] = v_url
            entry["probe_url"] = v_url
            if item.get("videoSize"):
                entry["size"] = item.get("videoSize")

    if not by_height:
        raise RuntimeError("No playable MP4/HLS qualities found in mediaDefinitions")

    options = [by_height[h] for h in sorted(by_height.keys(), reverse=True)]
    return {
        "title": title,
        "uploader": uploader,
        "thumbnail": thumb,
        "options": options,
    }


async def _extract_youporn_web_fallback(
    session: aiohttp.ClientSession, url: str
) -> dict | None:
    proxies = _get_youporn_proxies()
    errors: list[str] = []
    try:
        sc_res = await asyncio.to_thread(_extract_youporn_scrapling_sync, url, proxies)
        if sc_res and sc_res.get("options"):
            headers = {**_HTTP_HEADERS, **_YP_HEADERS}
            return await _finalize_fallback_options(
                session,
                sc_res["options"],
                None,
                sc_res["title"],
                uploader=sc_res.get("uploader", ""),
                thumbnail=sc_res.get("thumbnail"),
                headers=headers,
            )
    except Exception as ex:
        errors.append(f"scrapling: {ex}")

    vid_m = YP_URL_RE.search(url)
    if not vid_m:
        raise RuntimeError("; ".join(errors) or "Invalid YouPorn URL")
    video_id = vid_m.group(1)
    yp_headers = {**_HTTP_HEADERS, **_YP_HEADERS, "Cookie": "age_verified=1; platform=pc"}
    fetch_targets = [
        f"https://www.youporn.com/watch/{video_id}/",
        f"https://www.youporn.com/embed/{video_id}/",
    ]
    aio_proxy = next((p for p in proxies if p.startswith(("http://", "https://"))), None)
    html = ""
    for target in fetch_targets:
        try:
            async with session.get(
                target, headers=yp_headers, proxy=aio_proxy, allow_redirects=True
            ) as resp:
                if resp.status != 200:
                    errors.append(f"aiohttp: HTTP {resp.status}")
                    continue
                body = await resp.text()
                if "not available in your area" in body.lower() and "mediaDefinitions" not in body:
                    errors.append("aiohttp: geo-blocked (not available in your area)")
                    continue
                if "mediaDefinitions" in body or "page_params.video_player_setup" in body:
                    html = body
                    break
                errors.append("aiohttp: missing mediaDefinitions")
        except Exception as ex:
            errors.append(f"aiohttp: {str(ex).splitlines()[0][:80]}")

    if not html:
        raise RuntimeError(" | ".join(dict.fromkeys(errors))[:400])

    defs = _extract_json_array_after_key(html, "mediaDefinitions")
    if not defs:
        raise RuntimeError("No mediaDefinitions JSON found in page")

    expanded_defs: list[dict] = []
    for item in defs:
        vurl = str(item.get("videoUrl") or "").replace("\\/", "/")
        if not vurl:
            continue
        if item.get("remote") or "/media/" in vurl or "media_definitions" in vurl:
            try:
                async with session.get(vurl, headers=yp_headers, proxy=aio_proxy) as api_resp:
                    if api_resp.status == 200:
                        extra = await api_resp.json(content_type=None)
                        if isinstance(extra, list):
                            expanded_defs.extend(extra)
                            continue
            except Exception:
                pass
        expanded_defs.append(item)

    title, uploader, thumb, duration_sec = _parse_youporn_metadata(html)
    by_height: dict[int, dict] = {}
    for item in expanded_defs:
        if not isinstance(item, dict):
            continue
        v_url = str(item.get("videoUrl") or "").replace("\\/", "/")
        if not v_url.startswith("http"):
            continue
        fmt = str(item.get("format") or ("hls" if ".m3u8" in v_url else "mp4")).lower()
        is_hls = fmt == "hls" or ".m3u8" in v_url
        q_val = item.get("quality")
        if isinstance(q_val, list):
            q_val = q_val[0] if q_val else 0
        q_m = re.search(r"(\d{3,4})", str(q_val or ""))
        height = int(q_m.group(1)) if q_m else 0
        if not height:
            continue
        entry = by_height.setdefault(
            height,
            {
                "height": height,
                "quality": f"{height}p",
                "direct_url": None,
                "probe_url": None,
                "hls_url": None,
                "format_id": None,
                "size": item.get("videoSize"),
                "duration": duration_sec,
                "is_audio": False,
                "ext": "mp4",
            },
        )
        if is_hls and not entry["hls_url"]:
            entry["hls_url"] = v_url
        elif not is_hls and not entry["direct_url"]:
            entry["direct_url"] = v_url
            entry["probe_url"] = v_url

    if not by_height:
        raise RuntimeError("No playable MP4/HLS qualities found in fallback")
    options = [by_height[h] for h in sorted(by_height.keys(), reverse=True)]
    return await _finalize_fallback_options(
        session, options, None, title, uploader=uploader, thumbnail=thumb, headers=yp_headers
    )


async def _extract_web_fallback(
    session: aiohttp.ClientSession, url: str, platform: str = "twitter"
) -> dict | None:
    if platform == "youporn":
        return await _extract_youporn_web_fallback(session, url)
    return (
        await _extract_twitterdown_fallback(session, url)
        or await _extract_savetwitter_fallback(session, url)
        or await _extract_twdown_fallback(session, url)
    )


async def _fetch_twitter_media(url: str, platform: str = "twitter") -> dict | None:
    timeout = aiohttp.ClientTimeout(total=15)
    yp_proxies = _get_youporn_proxies() if platform == "youporn" else []
    yp_proxy = _LAST_GOOD_YP_PROXY or (yp_proxies[0] if yp_proxies else None)
    yp_err = None
    async with aiohttp.ClientSession(headers=_HTTP_HEADERS, timeout=timeout) as session:
        if platform == "youporn":
            try:
                sc_res = await _extract_youporn_web_fallback(session, url)
                if sc_res:
                    return sc_res
            except Exception as ex:
                yp_err = str(ex)

        info = None
        if YoutubeDL is not None:
            try:
                info = await asyncio.to_thread(_extract_ytdlp_sync, url, yp_proxy)
            except Exception as ex:
                LOGS.debug(f"yt-dlp {platform} extract failed: {ex}")
                if platform == "youporn":
                    yp_err = f"{yp_err} | yt-dlp: {ex}" if yp_err else f"yt-dlp: {ex}"

        if not info:
            if platform == "youporn":
                raise RuntimeError(yp_err or "YouPorn extraction failed (no formats found)")
            return await _extract_web_fallback(session, url, platform)

        formats = info.get("formats") or []
        by_height: dict[int, dict] = {}
        best_audio = None

        for fmt in formats:
            vcodec = fmt.get("vcodec")
            acodec = fmt.get("acodec")
            ext = (fmt.get("ext") or "").lower()
            height = fmt.get("height") or 0
            f_url = fmt.get("url") or ""
            protocol = fmt.get("protocol") or ""

            if vcodec == "none" and acodec != "none":
                if not best_audio or (fmt.get("abr") or 0) > (
                    best_audio.get("abr") or 0
                ):
                    best_audio = fmt
                continue

            if not height or vcodec == "none":
                continue

            is_direct_mp4 = ext == "mp4" and protocol in ("https", "http")
            has_audio = acodec not in (None, "none")
            size = fmt.get("filesize") or fmt.get("filesize_approx")
            score = (
                1 if is_direct_mp4 else 0,
                1 if has_audio else 0,
                1 if size else 0,
                fmt.get("tbr") or 0,
            )

            prev = by_height.get(height)
            if not prev or score > prev["score"]:
                by_height[height] = {
                    "score": score,
                    "height": height,
                    "quality": f"{height}p",
                    "format_id": fmt.get("format_id"),
                    "direct_url": f_url if (is_direct_mp4 and has_audio) else None,
                    "probe_url": f_url if is_direct_mp4 else None,
                    "size": size,
                    "is_audio": False,
                    "ext": "mp4",
                }

        if not by_height:
            return await _extract_web_fallback(session, url, platform)

        options = [by_height[h] for h in sorted(by_height.keys(), reverse=True)]

        # Probe Content-Length via HEAD when yt-dlp doesn't include filesize
        probe_indices = [
            i
            for i, opt in enumerate(options)
            if not opt["size"] and opt.get("probe_url")
        ]
        if probe_indices:
            probed = await asyncio.gather(
                *[_head_size(session, options[i]["probe_url"]) for i in probe_indices]
            )
            for i, sz in zip(probe_indices, probed):
                if sz:
                    options[i]["size"] = sz

        for opt in options:
            opt["size_str"] = _format_size(opt.get("size"))

        # Add MP3 option
        audio_size = None
        if best_audio:
            audio_size = best_audio.get("filesize") or best_audio.get(
                "filesize_approx"
            )
            if not audio_size and best_audio.get("url"):
                audio_size = await _head_size(session, best_audio["url"])
        if not audio_size and info.get("duration"):
            # Rough 192kbps MP3 estimate when source has no audio size
            audio_size = int(float(info["duration"]) * 192 * 1024 / 8)
            mp3_size_str = f"~{_format_size(audio_size)}"
        else:
            mp3_size_str = _format_size(audio_size) if audio_size else "Audio"

        options.append(
            {
                "height": 0,
                "quality": "MP3",
                "format_id": "bestaudio/best",
                "direct_url": None,
                "size": audio_size,
                "size_str": mp3_size_str,
                "is_audio": True,
                "ext": "mp3",
            }
        )

        default_title = "YouPorn Video" if platform == "youporn" else "X / Twitter Media"
        title = (info.get("title") or default_title).strip()
        if len(title) > 120:
            title = title[:117] + "..."

        return {
            "title": title,
            "uploader": info.get("uploader") or info.get("uploader_id") or "",
            "thumbnail": info.get("thumbnail"),
            "options": options,
        }


class _ProgressTarget:
    """Adapter exposing chat_id/id/edit so Telethon inline CallbackQuery works with progress() and fast_uploader()."""

    def __init__(self, cb_event, chat_id: int, msg_id: int):
        self._cb = cb_event
        self.chat_id = chat_id
        self.id = msg_id
        self._last_edit = 0.0

    async def edit(self, *args, **kwargs):
        try:
            return await self._cb.edit(*args, **kwargs)
        except Exception:
            return None

    def make_callback(self, label: str, start_time: float):
        """Non-blocking progress callback throttled to >= 3s intervals for send_file."""

        def _cb(current: int, total: int):
            if total <= 0:
                return
            now = time.time()
            if current < total and (now - self._last_edit) < 3.0:
                return
            self._last_edit = now
            pct = (current * 100) / total
            elapsed = max(now - start_time, 0.1)
            speed = current / elapsed
            text = (
                f"📤 **{label}**\n"
                f"`{pct:.1f}%` • `{_format_size(current)} / {_format_size(total)}` • `{_format_size(speed)}/s`"
            )
            asyncio.create_task(self.edit(text))

        return _cb


async def _download_direct(
    url: str,
    dest_path: str,
    prog_event=None,
    label: str = "",
    timeout_sec: int = 1200,
    headers: dict | None = None,
) -> str:
    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    start_time = time.time()
    downloaded = 0
    last_edit = 0.0
    last_log = 0.0
    req_headers = {**_HTTP_HEADERS, **(headers or {})}
    if prog_event:
        LOGS.info(f"[{label or 'DL'}] Starting direct download: {url} -> {os.path.basename(dest_path)}")
    async with aiohttp.ClientSession(headers=req_headers, timeout=timeout) as session:
        async with session.get(url, allow_redirects=True) as resp:
            resp.raise_for_status()
            total = resp.content_length or 0
            with open(dest_path, "wb") as f:
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    f.write(chunk)
                    downloaded += len(chunk)
                    now = time.time()
                    if prog_event and total > 0 and (downloaded == total or (now - last_log) >= 5.0):
                        last_log = now
                        pct = (downloaded * 100) / total
                        speed = downloaded / max(now - start_time, 0.1)
                        LOGS.info(
                            f"[{label}] {pct:.1f}% ({_format_size(downloaded)} / {_format_size(total)}) @ {_format_size(speed)}/s"
                        )
                    if prog_event and total > 0:
                        if downloaded == total or (now - last_edit) >= 3.0:
                            last_edit = now
                            asyncio.create_task(
                                progress(
                                    downloaded,
                                    total,
                                    prog_event,
                                    start_time,
                                    f"Downloading {label}",
                                    os.path.basename(dest_path),
                                )
                            )
    if prog_event:
        LOGS.info(f"[{label or 'DL'}] Direct download complete: {os.path.basename(dest_path)} ({_format_size(downloaded)})")
    return dest_path


async def _extract_random_thumb(filepath: str) -> str | None:
    """Extract a random frame from a video file as a JPEG thumbnail, falling back to 1s / 0s."""
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    duration = 0.0
    try:
        probe = await asyncio.create_subprocess_exec(
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            filepath,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await probe.communicate()
        duration = float(stdout.decode().strip() or 0)
    except Exception:
        duration = 0.0

    seeks: list[float] = []
    if duration > 0:
        margin = duration * 0.05
        seeks.append(random.uniform(margin, max(margin, duration - margin)))
    seeks.extend([1.0, 0.0])

    thumb_path = f"{filepath}_rthumb.jpg"
    for seek_time in seeks:
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg,
                "-y",
                "-ss",
                f"{seek_time:.3f}",
                "-i",
                filepath,
                "-vframes",
                "1",
                "-q:v",
                "2",
                thumb_path,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.communicate()
            if os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 0:
                return thumb_path
        except Exception:
            pass
    try:
        if os.path.exists(thumb_path):
            os.remove(thumb_path)
    except OSError:
        pass
    return None


async def _prepare_thumb(
    thumb_url: str | None,
    out_base: str,
    video_path: str | None = None,
    fallback_random: bool = False,
    headers: dict | None = None,
) -> tuple[str | None, bool]:
    """Return (thumb_path, should_cleanup) from API thumbnail, random video frame fallback, or ULTConfig/random Ultroid image."""
    if thumb_url and str(thumb_url).startswith("http") and "/bl:" not in str(thumb_url):
        thumb_path = f"{out_base}_thumb.jpg"
        try:
            await _download_direct(str(thumb_url), thumb_path, timeout_sec=8, headers=headers)
            if os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 0:
                return thumb_path, True
        except Exception as ex:
            LOGS.debug(f"Thumbnail download failed ({thumb_url}): {ex}")
            if os.path.exists(thumb_path):
                try:
                    os.remove(thumb_path)
                except OSError:
                    pass

    if fallback_random and video_path:
        rthumb = await _extract_random_thumb(video_path)
        if rthumb:
            return rthumb, True

    candidates = []
    cfg_thumb = getattr(ULTConfig, "thumb", None)
    if cfg_thumb:
        if os.path.exists(str(cfg_thumb)):
            if not thumb_url:
                return str(cfg_thumb), False
        else:
            candidates.append(str(cfg_thumb))
    if ULTROID_IMAGES:
        candidates.append(choice(ULTROID_IMAGES))

    for url in candidates:
        if not str(url).startswith("http"):
            continue
        thumb_path = f"{out_base}_thumb.jpg"
        try:
            await _download_direct(str(url), thumb_path, timeout_sec=5)
            if os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 0:
                return thumb_path, True
        except Exception as ex:
            LOGS.debug(f"Thumbnail download failed ({url}): {ex}")
            if os.path.exists(thumb_path):
                try:
                    os.remove(thumb_path)
                except OSError:
                    pass

    if cfg_thumb and os.path.exists(str(cfg_thumb)):
        return str(cfg_thumb), False
    return None, False


def _download_ytdlp_sync(
    url: str,
    opt: dict,
    out_base: str,
    prog_event=None,
    loop=None,
    proxy: str | None = None,
) -> str:
    if YoutubeDL is None:
        raise RuntimeError("yt-dlp is not installed.")

    start_time = time.time()

    last_log = [0.0]

    def _hook(d: dict):
        if d.get("status") != "downloading":
            return
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        downloaded = d.get("downloaded_bytes") or 0
        now = time.time()
        if total > 0 and (downloaded == total or (now - last_log[0]) >= 5.0):
            last_log[0] = now
            pct = (downloaded * 100) / total
            speed = d.get("speed") or (downloaded / max(now - start_time, 0.1))
            LOGS.info(
                f"[{opt['quality']}] yt-dlp {pct:.1f}% ({_format_size(downloaded)} / {_format_size(total)}) @ {_format_size(speed)}/s"
            )
        if not prog_event or not loop:
            return
        if total > 0:
            asyncio.run_coroutine_threadsafe(
                progress(
                    downloaded,
                    total,
                    prog_event,
                    start_time,
                    f"Downloading {opt['quality']}",
                    os.path.basename(d.get("filename") or out_base),
                ),
                loop,
            )
    if opt["is_audio"]:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "format": "bestaudio/best",
            "outtmpl": f"{out_base}.%(ext)s",
            "progress_hooks": [_hook],
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }
        expected = f"{out_base}.mp3"
    else:
        height = opt.get("height") or 720
        fmt_sel = opt.get("format_id")
        fmt = (
            f"{fmt_sel}+bestaudio/{fmt_sel}/bestvideo[height<={height}]+bestaudio/best[height<={height}]/best"
            if fmt_sel
            else f"bestvideo[height<={height}]+bestaudio/best[height<={height}]/best"
        )
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "format": fmt,
            "merge_output_format": "mp4",
            "outtmpl": f"{out_base}.%(ext)s",
            "progress_hooks": [_hook],
        }
        expected = f"{out_base}.mp4"

    if proxy:
        ydl_opts["proxy"] = proxy

    with YoutubeDL(ydl_opts) as ydl:
        ydl.download([url])

    if os.path.exists(expected):
        return expected

    # Fallback if yt-dlp wrote a different extension
    parent = os.path.dirname(out_base) or "."
    prefix = os.path.basename(out_base)
    for name in os.listdir(parent):
        if name.startswith(prefix):
            return os.path.join(parent, name)
    raise FileNotFoundError("Downloaded file was not created by yt-dlp.")


async def _download_hls_ffmpeg(
    hls_url: str,
    dest_mp4: str,
    referer: str | None = None,
    prog_event=None,
    label: str = "HLS",
    duration_sec: float | None = None,
    expected_size: int | None = None,
) -> str:
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    cmd = [ffmpeg, "-y"]
    if referer:
        cmd.extend(["-headers", f"Referer: {referer}\r\nUser-Agent: {_HTTP_HEADERS['User-Agent']}\r\n"])
    cmd.extend(["-i", hls_url, "-c", "copy", "-bsf:a", "aac_adtstoasc", "-progress", "pipe:1", "-nostats", dest_mp4])
    LOGS.info(f"[{label}] Starting HLS download: {hls_url} -> {os.path.basename(dest_mp4)}")
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    start_time = time.time()
    last_edit = 0.0
    last_log = 0.0
    cur_bytes = 0
    out_sec = 0.0
    if proc.stdout:
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="ignore").strip()
            if line.startswith("total_size="):
                try:
                    cur_bytes = int(line.split("=", 1)[1])
                except ValueError:
                    pass
            elif line.startswith("out_time_us="):
                try:
                    out_sec = int(line.split("=", 1)[1]) / 1_000_000.0
                except ValueError:
                    pass
            elif line.startswith("progress="):
                now = time.time()
                pct = None
                if duration_sec and duration_sec > 0 and out_sec > 0:
                    pct = min(99.9, (out_sec * 100.0) / duration_sec)
                elif expected_size and expected_size > 0 and cur_bytes > 0:
                    pct = min(99.9, (cur_bytes * 100.0) / expected_size)
                speed = cur_bytes / max(now - start_time, 0.1)
                if (now - last_log) >= 5.0 or line == "progress=end":
                    last_log = now
                    pct_txt = f"{pct:.1f}% " if pct is not None else ""
                    LOGS.info(
                        f"[{label}] HLS {pct_txt}{_format_size(cur_bytes)} ({out_sec:.0f}s) @ {_format_size(speed)}/s"
                    )
                if prog_event and (now - last_edit) >= 3.0:
                    last_edit = now
                    if expected_size and expected_size > 0:
                        asyncio.create_task(
                            progress(
                                min(cur_bytes, expected_size),
                                expected_size,
                                prog_event,
                                start_time,
                                f"Downloading {label}",
                                os.path.basename(dest_mp4),
                            )
                        )
                    elif pct is not None:
                        asyncio.create_task(
                            prog_event.edit(
                                f"⏳ **Downloading {label}**\n"
                                f"`{pct:.1f}%` • `{_format_size(cur_bytes)}` • `{_format_size(speed)}/s`"
                            )
                        )
    rc = await proc.wait()
    if rc != 0 or not os.path.exists(dest_mp4):
        err_tail = ""
        if proc.stderr:
            err_tail = (await proc.stderr.read()).decode("utf-8", errors="ignore").strip()[-300:]
        raise RuntimeError(f"ffmpeg HLS download failed: {err_tail or rc}")
    LOGS.info(f"[{label}] HLS download complete: {os.path.basename(dest_mp4)} ({_format_size(os.path.getsize(dest_mp4))})")
    return dest_mp4


async def _convert_to_mp3(src_path: str, dest_mp3: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-i",
        src_path,
        "-vn",
        "-ab",
        "192k",
        dest_mp3,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    rc = await proc.wait()
    if rc != 0 or not os.path.exists(dest_mp3):
        raise RuntimeError("ffmpeg MP3 conversion failed.")
    return dest_mp3


@ultroid_cmd(pattern="twauto( (on|off))?$")
async def _toggle_twauto(event):
    arg = (event.pattern_match.group(2) or "").lower()
    if not arg:
        cur = udB.get_key("TWITTER_AUTO")
        state = "ON" if cur is not False else "OFF"
        return await event.eor(f"• Auto X/Twitter group downloader is currently **{state}**.")
    enabled = arg == "on"
    udB.set_key("TWITTER_AUTO", enabled)
    await event.eor(f"• Auto X/Twitter group downloader turned **{'ON' if enabled else 'OFF'}**.")


@ultroid_bot.on(events.NewMessage(func=lambda e: e.is_group and bool(e.raw_text)))
async def _auto_twitter_group(event):
    if event.chat_id in NOSPAM_CHAT:
        return
    if udB.get_key("TWITTER_AUTO") is False:
        return
    if asst.me and getattr(event, "via_bot_id", None) == asst.me.id:
        return

    detected = _detect_media_url(event.raw_text)
    if not detected:
        return

    platform, clean_url = detected
    try:
        media = await _fetch_twitter_media(clean_url, platform=platform)
    except Exception as ex:
        LOGS.debug(f"Auto {platform} fetch failed: {ex}")
        if platform == "youporn":
            try:
                await event.reply(f"❌ **YouPorn fetch failed:**\n`{ex}`")
            except Exception:
                pass
        return

    if not media or not media.get("options"):
        if platform == "youporn":
            try:
                await event.reply("❌ **YouPorn fetch failed:** `No downloadable video formats found.`")
            except Exception:
                pass
        return

    token = uuid.uuid4().hex[:8]
    cache_entry = {
        "platform": platform,
        "url": clean_url,
        "title": media["title"],
        "uploader": media.get("uploader", ""),
        "thumbnail": media.get("thumbnail"),
        "chat_id": event.chat_id,
        "reply_to": event.id,
        "options": media["options"],
        "btn_msg": None,
        "busy": False,
    }
    _cache_put(token, cache_entry)

    video_btns = []
    audio_btns = []
    for idx, opt in enumerate(media["options"]):
        data = f"twdl_{token}_{idx}".encode("utf-8")
        if opt["is_audio"]:
            audio_btns.append(Button.inline(f"🎵 MP3 ({opt['size_str']})", data=data))
        else:
            video_btns.append(
                Button.inline(f"🎬 {opt['quality']} ({opt['size_str']})", data=data)
            )

    rows = [video_btns[i : i + 2] for i in range(0, len(video_btns), 2)]
    if audio_btns:
        rows.append(audio_btns)

    header_label = "🔞 YouPorn Media" if platform == "youporn" else "🎬 X / Twitter Media"
    uploader_line = f"**By:** `{media['uploader']}`\n" if media.get("uploader") else ""
    text = (
        f"**{header_label}**\n"
        f"{uploader_line}"
        f"**Title:** `{media['title']}`\n\n"
        f"Select a quality to download:"
    )

    try:
        cache_entry["btn_msg"] = await something(event, text, None, rows)
    except Exception as ex:
        LOGS.exception(ex)


@callback(data=re.compile(rb"^twdl_([a-f0-9]+)_(\d+)$"))
async def _twdl_callback(event):
    token = event.pattern_match.group(1).decode("utf-8")
    idx = int(event.pattern_match.group(2).decode("utf-8"))

    entry = _TW_CACHE.get(token)
    if not entry or idx >= len(entry["options"]):
        return await event.answer(
            "This selection has expired. Please resend the X/Twitter link.",
            alert=True,
        )

    if entry.get("busy"):
        return await event.answer("A download is already in progress...", alert=True)

    entry["busy"] = True
    opt = entry["options"][idx]
    await event.answer(f"Downloading {opt['quality']}...")

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    safe_name = _safe_filename(entry.get("title") or "", opt["quality"], token)
    out_base = os.path.join(DOWNLOAD_DIR, safe_name)
    file_path = None
    temp_extra = None
    thumb_path = None
    cleanup_thumb = False
    prog_event = _ProgressTarget(event, entry["chat_id"], entry["reply_to"])
    loop = asyncio.get_running_loop()

    try:
        await event.edit(
            f"⏳ **Downloading {opt['quality']} ({opt['size_str']})...**"
        )
        is_yp = entry.get("platform") == "youporn"
        req_headers = _YP_HEADERS if is_yp else None
        yp_proxies = _get_youporn_proxies() if is_yp else []
        yp_proxy = _LAST_GOOD_YP_PROXY or (yp_proxies[0] if yp_proxies else None)
        # YouPorn MP4 URLs with rate=200k are server-throttled (~200KB/s); prefer unthrottled HLS when available
        prefer_hls = bool(
            is_yp
            and opt.get("hls_url")
            and (not opt.get("direct_url") or "rate=200k" in (opt.get("direct_url") or ""))
        )
        selected_url = (opt.get("hls_url") if prefer_hls else opt.get("direct_url")) or opt.get("hls_url") or entry["url"]
        LOGS.info(
            f"[{entry.get('platform', 'media')}:{opt['quality']}] Selected URL: {selected_url} -> {out_base}"
        )

        if prefer_hls:
            try:
                file_path = await _download_hls_ffmpeg(
                    opt["hls_url"],
                    f"{out_base}.mp4",
                    referer="https://www.youporn.com/",
                    prog_event=prog_event,
                    label=opt["quality"],
                    duration_sec=opt.get("duration"),
                    expected_size=opt.get("size"),
                )
            except Exception as hls_ex:
                LOGS.debug(f"HLS failed, falling back to direct MP4: {hls_ex}")
                if opt.get("direct_url"):
                    file_path = await _download_direct(
                        opt["direct_url"],
                        f"{out_base}.mp4",
                        prog_event=prog_event,
                        label=opt["quality"],
                        headers=req_headers,
                    )
                else:
                    raise
        elif opt.get("direct_url"):
            ext = "mp3" if opt["is_audio"] else "mp4"
            try:
                file_path = await _download_direct(
                    opt["direct_url"],
                    f"{out_base}.{ext}",
                    prog_event=prog_event,
                    label=opt["quality"],
                    headers=req_headers,
                )
            except Exception as direct_ex:
                if opt.get("hls_url") and not opt["is_audio"]:
                    file_path = await _download_hls_ffmpeg(
                        opt["hls_url"],
                        f"{out_base}.mp4",
                        referer="https://www.youporn.com/" if is_yp else None,
                        prog_event=prog_event,
                        label=opt["quality"],
                        duration_sec=opt.get("duration"),
                        expected_size=opt.get("size"),
                    )
                elif YoutubeDL is not None:
                    file_path = await asyncio.to_thread(
                        _download_ytdlp_sync, entry["url"], opt, out_base, prog_event, loop, yp_proxy
                    )
                else:
                    raise direct_ex
        elif opt.get("hls_url"):
            file_path = await _download_hls_ffmpeg(
                opt["hls_url"],
                f"{out_base}.mp4",
                referer="https://www.youporn.com/" if is_yp else None,
                prog_event=prog_event,
                label=opt["quality"],
                duration_sec=opt.get("duration"),
                expected_size=opt.get("size"),
            )
        elif opt["is_audio"]:
            fallback_vid = next(
                (o for o in entry["options"] if not o["is_audio"] and (o.get("hls_url") or o.get("direct_url"))),
                None,
            )
            if YoutubeDL is not None and not fallback_vid:
                file_path = await asyncio.to_thread(
                    _download_ytdlp_sync, entry["url"], opt, out_base, prog_event, loop, yp_proxy
                )
            elif fallback_vid and fallback_vid.get("hls_url") and is_yp:
                LOGS.info(f"[MP3] Extracting source via HLS: {fallback_vid['hls_url']}")
                temp_extra = await _download_hls_ffmpeg(
                    fallback_vid["hls_url"],
                    f"{out_base}_src.mp4",
                    referer="https://www.youporn.com/",
                    prog_event=prog_event,
                    label="MP3 Source",
                    duration_sec=fallback_vid.get("duration"),
                    expected_size=fallback_vid.get("size"),
                )
                await prog_event.edit("🎵 **Extracting MP3 audio...**")
                file_path = await _convert_to_mp3(temp_extra, f"{out_base}.mp3")
            elif fallback_vid and fallback_vid.get("direct_url"):
                LOGS.info(f"[MP3] Extracting source via direct URL: {fallback_vid['direct_url']}")
                temp_extra = await _download_direct(
                    fallback_vid["direct_url"],
                    f"{out_base}_src.mp4",
                    prog_event=prog_event,
                    label="MP3 Source",
                    headers=req_headers,
                )
                await prog_event.edit("🎵 **Extracting MP3 audio...**")
                file_path = await _convert_to_mp3(temp_extra, f"{out_base}.mp3")
            elif fallback_vid and fallback_vid.get("hls_url"):
                temp_extra = await _download_hls_ffmpeg(
                    fallback_vid["hls_url"],
                    f"{out_base}_src.mp4",
                    referer="https://www.youporn.com/" if is_yp else None,
                    prog_event=prog_event,
                    label="MP3 Source",
                    duration_sec=fallback_vid.get("duration"),
                    expected_size=fallback_vid.get("size"),
                )
                await prog_event.edit("🎵 **Extracting MP3 audio...**")
                file_path = await _convert_to_mp3(temp_extra, f"{out_base}.mp3")
            else:
                raise RuntimeError("No downloadable audio/video source available.")
        else:
            file_path = await asyncio.to_thread(
                _download_ytdlp_sync, entry["url"], opt, out_base, prog_event, loop, yp_proxy
            )

        file_size = os.path.getsize(file_path)
        await prog_event.edit(
            f"📤 **Uploading {opt['quality']} ({_format_size(file_size)})...**"
        )

        thumb_res, attr_res = await asyncio.gather(
            _prepare_thumb(
                entry.get("thumbnail"),
                out_base,
                video_path=file_path,
                fallback_random=bool(is_yp and not opt["is_audio"]),
                headers=req_headers,
            ),
            set_attributes(file_path),
            return_exceptions=True,
        )
        if isinstance(thumb_res, tuple):
            thumb_path, cleanup_thumb = thumb_res
        else:
            thumb_path, cleanup_thumb = None, False
        attributes = None if isinstance(attr_res, Exception) else attr_res

        caption = (
            f"**{entry['title']}**\n"
            f"• **Quality:** `{opt['quality']}` | **Size:** `{_format_size(file_size)}`"
        )

        # Avoid FastTelethon multi-connection handshake overhead on low-CPU hosts for <= 15 MB files
        use_fast = hasattr(ultroid_bot, "fast_uploader") and file_size > 15 * 1024 * 1024
        if use_fast:
            uploaded, _ = await ultroid_bot.fast_uploader(
                file_path, show_progress=True, event=prog_event, to_delete=False
            )
            await ultroid_bot.send_file(
                entry["chat_id"],
                uploaded,
                caption=caption,
                thumb=thumb_path,
                force_document=False,
                supports_streaming=not opt["is_audio"],
                attributes=attributes,
                mime_type="audio/mpeg" if opt["is_audio"] else "video/mp4",
                reply_to=entry.get("reply_to"),
            )
        else:
            await ultroid_bot.send_file(
                entry["chat_id"],
                file_path,
                caption=caption,
                thumb=thumb_path,
                force_document=False,
                supports_streaming=not opt["is_audio"],
                attributes=attributes,
                progress_callback=prog_event.make_callback(
                    f"Uploading {opt['quality']}", time.time()
                ),
                reply_to=entry.get("reply_to"),
            )

        # Inline messages cannot be deleted by asst; delete via ultroid_bot's message handle
        btn_msg = entry.get("btn_msg")
        if btn_msg:
            try:
                await btn_msg.delete()
            except Exception:
                await prog_event.edit(
                    f"✅ **Uploaded {opt['quality']} ({_format_size(file_size)})!**"
                )
        else:
            await prog_event.edit(
                f"✅ **Uploaded {opt['quality']} ({_format_size(file_size)})!**"
            )
    except Exception as ex:
        LOGS.exception(ex)
        entry["busy"] = False
        await prog_event.edit(f"❌ **Download failed:** `{ex}`")
    finally:
        cleanup_paths = [file_path, temp_extra]
        if cleanup_thumb and thumb_path:
            cleanup_paths.append(thumb_path)
        for path in cleanup_paths:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

