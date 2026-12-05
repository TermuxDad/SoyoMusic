import asyncio
import os
import re
from pathlib import Path
from typing import Union
from urllib.parse import parse_qs, urlparse

import aiohttp
import yt_dlp
from pyrogram import Client
from pyrogram.enums import MessageEntityType
from pyrogram.types import Message
from py_yt import VideosSearch, Playlist


# Foxy API configuration
API_URL = os.environ.get("FOXY_API_URL", "https://api.foxry.in").rstrip("/")
API_KEY = os.environ.get("FOXY_API_KEY", "dm_3sOKQeFjlqhhNg0ajFcdNQZZHPM").strip()

# Each user's own bot account reads the shared Telegram vault directly.
# The API never streams media bytes, so repeat playback does not use Foxy VPS bandwidth.
try:
    TG_API_ID = int(os.environ.get("API_ID") or os.environ.get("TELEGRAM_API_ID") or 0)
except (TypeError, ValueError):
    TG_API_ID = 0
TG_API_HASH = (os.environ.get("API_HASH") or os.environ.get("TELEGRAM_API_HASH") or "").strip()
TG_BOT_TOKEN = (os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
MEDIA_CACHE_DIR = Path(os.environ.get("FOXY_MEDIA_CACHE_DIR", "downloads/foxy_media")).expanduser()

_telegram_client: Client | None = None
_telegram_client_lock = asyncio.Lock()
DOWNLOAD_DIR = "downloads"


def _env_dir(name: str) -> str:
    value = os.environ.get(name, "").strip()
    return os.path.abspath(os.path.expanduser(value)) if value else ""


AUDIO_DOWNLOAD_PATH = _env_dir("AUDIO_DOWNLOAD_PATH")
VIDEO_DOWNLOAD_PATH = _env_dir("VIDEO_DOWNLOAD_PATH")
AUDIO_EXTENSIONS = ("webm", "m4a", "mp3", "ogg")
VIDEO_EXTENSIONS = ("mp4", "mkv", "webm")


def is_external_path(path) -> bool:
    if not path:
        return False
    full = os.path.abspath(str(path))
    for base in (AUDIO_DOWNLOAD_PATH, VIDEO_DOWNLOAD_PATH):
        if base and full.startswith(base + os.sep):
            return True
    return False


def _find_external(directory: str, video_id: str, extensions, resp=None):
    names = []
    if resp is not None:
        disposition = resp.content_disposition
        if disposition and disposition.filename:
            name = os.path.basename(disposition.filename)
            if name.startswith(video_id + "."):
                names.append(name)

    names.extend(f"{video_id}.{ext}" for ext in extensions)

    for name in names:
        path = os.path.join(directory, name)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return path

    return None


def time_to_seconds(time):
    stringt = str(time)
    return sum(
        int(x) * 60 ** i
        for i, x in enumerate(reversed(stringt.split(":")))
    )


def _extract_video_id(link: str) -> str:
    """Get a safe filename identifier without changing the URL sent to Foxy API."""
    try:
        parsed = urlparse(link)

        if parsed.hostname in {"youtu.be", "www.youtu.be"}:
            return parsed.path.strip("/").split("/")[0] or "media"

        query_id = parse_qs(parsed.query).get("v")
        if query_id:
            return query_id[0]

        parts = [part for part in parsed.path.split("/") if part]
        if parts:
            return parts[-1][:80]

    except Exception:
        pass

    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", str(link))
    return cleaned[:80] or "media"


def _response_extension(resp, is_audio: bool) -> str:
    """Prefer the filename extension returned by Foxy API."""
    try:
        disposition = resp.content_disposition
        filename = disposition.filename if disposition else None

        if filename:
            ext = os.path.splitext(filename)[1].lower().lstrip(".")
            allowed = AUDIO_EXTENSIONS if is_audio else VIDEO_EXTENSIONS

            if ext in allowed:
                return ext

    except Exception:
        pass

    return "m4a" if is_audio else "mp4"


async def _get_telegram_client() -> Client:
    global _telegram_client
    if _telegram_client is not None and _telegram_client.is_connected:
        return _telegram_client
    async with _telegram_client_lock:
        if _telegram_client is not None and _telegram_client.is_connected:
            return _telegram_client
        if not (TG_API_ID and TG_API_HASH and TG_BOT_TOKEN):
            raise RuntimeError(
                "Set API_ID, API_HASH and BOT_TOKEN in this bot's environment to read saved Telegram media"
            )
        client = Client(
            "foxy_shared_media",
            api_id=TG_API_ID,
            api_hash=TG_API_HASH,
            bot_token=TG_BOT_TOKEN,
            in_memory=True,
        )
        await client.start()
        _telegram_client = client
        return client


async def _download_media(link: str, kind: str, timeout: int) -> str | None:
    """Resolve the permanent Telegram vault entry and download it on the user's bot host.

    The Foxy API returns only chat/message identifiers. Telegram media bytes travel
    from Telegram to the user's bot host, never through the Foxy API VPS.
    """
    if not link or not isinstance(link, str) or not API_KEY:
        return None

    params = {"query": link, "video": "true" if kind == "video" else "false"}
    headers = {"X-API-Key": API_KEY, "Accept": "application/json"}
    timeout_config = aiohttp.ClientTimeout(total=timeout)

    try:
        async with aiohttp.ClientSession(timeout=timeout_config) as session:
            async with session.get(f"{API_URL}/api/play", params=params, headers=headers) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)

        if not isinstance(data, dict):
            return None
        video_id = str(data.get("id") or "").strip()
        chat_id = data.get("chat_id")
        message_id = data.get("message_id")
        if not video_id or not isinstance(chat_id, int) or not isinstance(message_id, int):
            return None

        ext = "mp4" if kind == "video" else "mp3"
        MEDIA_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        target = MEDIA_CACHE_DIR / f"{video_id}.{ext}"
        if target.is_file() and target.stat().st_size > 0:
            return str(target.resolve())

        client = await _get_telegram_client()
        message = await client.get_messages(chat_id, message_id)
        if not message or getattr(message, "empty", False):
            raise RuntimeError(
                "Saved media could not be read. Add this bot to the Foxy Telegram storage channel."
            )
        media = message.document or message.audio or message.video
        if not media:
            raise RuntimeError("The saved Telegram channel post has no playable media")

        # Download directly from Telegram to this bot's own host; no Foxy VPS proxy.
        downloaded = await client.download_media(message, file_name=str(target))
        if not downloaded or not os.path.isfile(downloaded) or os.path.getsize(downloaded) <= 0:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        return os.path.abspath(downloaded)

    except (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError, ValueError) as exc:
        print(f"Foxy API media lookup failed: {exc}")
        return None
    except Exception as exc:
        print(f"Foxy Telegram media fetch failed: {exc}")
        return None


async def download_song(link: str) -> str | None:
    return await _download_media(link, "audio", 300)


async def download_video(link: str) -> str | None:
    return await _download_media(link, "video", 600)


async def get_autoplay(
    video_id: str,
    timeout: int = 20,
    retries: int = 3,
    seed_id: str = None,
) -> list:
    """
    Foxy API currently has no /autoplay endpoint.
    Keep this function signature for callers, but do not call the old provider.
    """
    return []


class YouTubeAPI:

    def __init__(self):
        self.base = "https://www.youtube.com/watch?v="
        self.regex = r"(?:youtube\.com|youtu\.be)"
        self.status = "https://www.youtube.com/oembed?url="
        self.listbase = "https://youtube.com/playlist?list="
        self.reg = re.compile(
            r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])"
        )

    async def exists(
        self,
        link: str,
        videoid: Union[bool, str] = None,
    ):
        if videoid:
            link = self.base + link

        return bool(re.search(self.regex, link))

    async def url(self, message_1: Message) -> Union[str, None]:
        messages = [message_1]

        if message_1.reply_to_message:
            messages.append(message_1.reply_to_message)

        for message in messages:
            if message.entities:
                for entity in message.entities:
                    if entity.type == MessageEntityType.URL:
                        text = message.text or message.caption
                        return text[
                            entity.offset:entity.offset + entity.length
                        ]

            elif message.caption_entities:
                for entity in message.caption_entities:
                    if entity.type == MessageEntityType.TEXT_LINK:
                        return entity.url

        return None

    async def details(
        self,
        link: str,
        videoid: Union[bool, str] = None,
    ):
        if videoid:
            link = self.base + link

        if "&" in link:
            link = link.split("&")[0]

        results = VideosSearch(link, limit=1)
        response = await results.next()
        items = response.get("result") if isinstance(response, dict) else None

        if not items:
            raise ValueError("No YouTube search results found")

        result = items[0]
        title = result.get("title")
        duration_min = result.get("duration")
        thumbnails = result.get("thumbnails") or []
        thumbnail = thumbnails[0].get("url", "").split("?")[0] if thumbnails else ""
        vidid = result.get("id")

        if not title or not vidid:
            raise ValueError("YouTube returned incomplete track details")

        duration_sec = int(time_to_seconds(duration_min)) if duration_min else 0
        return title, duration_min, duration_sec, thumbnail, vidid

    async def title(
        self,
        link: str,
        videoid: Union[bool, str] = None,
    ):
        if videoid:
            link = self.base + link

        if "&" in link:
            link = link.split("&")[0]

        results = VideosSearch(link, limit=1)

        for result in (await results.next())["result"]:
            return result["title"]

    async def duration(
        self,
        link: str,
        videoid: Union[bool, str] = None,
    ):
        if videoid:
            link = self.base + link

        if "&" in link:
            link = link.split("&")[0]

        results = VideosSearch(link, limit=1)

        for result in (await results.next())["result"]:
            return result["duration"]

    async def thumbnail(
        self,
        link: str,
        videoid: Union[bool, str] = None,
    ):
        if videoid:
            link = self.base + link

        if "&" in link:
            link = link.split("&")[0]

        results = VideosSearch(link, limit=1)

        for result in (await results.next())["result"]:
            return result["thumbnails"][0]["url"].split("?")[0]

    async def video(
        self,
        link: str,
        videoid: Union[bool, str] = None,
    ):
        if videoid:
            link = self.base + link

        if "&" in link:
            link = link.split("&")[0]

        try:
            downloaded_file = await download_video(link)

            if downloaded_file:
                return 1, downloaded_file

            return 0, "Video download failed"

        except Exception as e:
            return 0, f"Video download error: {e}"

    async def playlist(
        self,
        link,
        limit,
        user_id,
        videoid: Union[bool, str] = None,
    ):
        if videoid:
            link = self.listbase + link

        if "&" in link:
            link = link.split("&")[0]

        try:
            plist = await Playlist.get(link)
        except Exception:
            return []

        videos = plist.get("videos") or []
        ids = []

        for data in videos[:limit]:
            if not data:
                continue

            vid = data.get("id")

            if not vid:
                continue

            ids.append(vid)

        return ids

    async def track(
        self,
        link: str,
        videoid: Union[bool, str] = None,
    ):
        if videoid:
            link = self.base + link

        if "&" in link:
            link = link.split("&")[0]

        results = VideosSearch(link, limit=1)
        response = await results.next()
        items = response.get("result") if isinstance(response, dict) else None

        if not items:
            raise ValueError("No YouTube search results found")

        result = items[0]
        title = result.get("title")
        duration_min = result.get("duration")
        vidid = result.get("id")
        yturl = result.get("link")
        thumbnails = result.get("thumbnails") or []
        thumbnail = thumbnails[0].get("url", "").split("?")[0] if thumbnails else ""

        if not title or not vidid or not yturl:
            raise ValueError("YouTube returned incomplete track details")

        track_details = {
            "title": title,
            "link": yturl,
            "vidid": vidid,
            "duration_min": duration_min,
            "thumb": thumbnail,
        }

        return track_details, vidid

    async def formats(
        self,
        link: str,
        videoid: Union[bool, str] = None,
    ):
        if videoid:
            link = self.base + link

        if "&" in link:
            link = link.split("&")[0]

        ytdl_opts = {"quiet": True}
        ydl = yt_dlp.YoutubeDL(ytdl_opts)

        with ydl:
            formats_available = []
            r = ydl.extract_info(link, download=False)

            for format in r["formats"]:
                try:
                    if "dash" not in str(format["format"]).lower():
                        formats_available.append(
                            {
                                "format": format["format"],
                                "filesize": format.get("filesize"),
                                "format_id": format["format_id"],
                                "ext": format["ext"],
                                "format_note": format["format_note"],
                                "yturl": link,
                            }
                        )

                except Exception:
                    continue

        return formats_available, link

    async def slider(
        self,
        link: str,
        query_type: int,
        videoid: Union[bool, str] = None,
    ):
        if videoid:
            link = self.base + link

        if "&" in link:
            link = link.split("&")[0]

        a = VideosSearch(link, limit=10)
        result = (await a.next()).get("result")

        title = result[query_type]["title"]
        duration_min = result[query_type]["duration"]
        vidid = result[query_type]["id"]
        thumbnail = result[query_type]["thumbnails"][0]["url"].split("?")[0]

        return title, duration_min, thumbnail, vidid

    async def download(
        self,
        link: str,
        mystic,
        video: Union[bool, str] = None,
        videoid: Union[bool, str] = None,
        songaudio: Union[bool, str] = None,
        songvideo: Union[bool, str] = None,
        format_id: Union[bool, str] = None,
        title: Union[bool, str] = None,
    ) -> str:

        if videoid:
            link = self.base + link

        try:
            if video:
                downloaded_file = await download_video(link)
            else:
                downloaded_file = await download_song(link)

            if downloaded_file:
                return downloaded_file, True

            return None, False

        except Exception:
            return None, False


YouTube = YouTubeAPI()
