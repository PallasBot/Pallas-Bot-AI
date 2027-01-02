from __future__ import annotations

import asyncio
import os
import threading
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from weakref import WeakValueDictionary

import httpx

from app.core.logger import logger
from app.media.services.ncm_login import ncm_request_session
from app.utils.download_tool import DownloadTools, is_valid_http_url
from pyncm_async import apis as ncm

MAX_AUDIO_BYTES = 100_000_000
_DOWNLOAD_HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 10_3_1 like Mac OS X) "
    "AppleWebKit/603.1.30 (KHTML, like Gecko) Version/10.0 Mobile/14E304 Safari/602.1"
}
_SONG_LOCK_GUARD = threading.Lock()
_SONG_LOCKS: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()


def _song_lock(song_id: object) -> threading.Lock:
    key = str(song_id)
    with _SONG_LOCK_GUARD:
        lock = _SONG_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SONG_LOCKS[key] = lock
        return lock


@asynccontextmanager
async def _acquire_song_lock(lock: threading.Lock):
    state_lock = threading.Lock()
    state = {"cancelled": False, "acquired": False}

    def _acquire() -> bool:
        lock.acquire()
        with state_lock:
            if state["cancelled"]:
                lock.release()
                return False
            state["acquired"] = True
            return True

    try:
        acquired = await asyncio.to_thread(_acquire)
    except BaseException:
        with state_lock:
            state["cancelled"] = True
            need_release = state["acquired"]
            state["acquired"] = False
        if need_release:
            lock.release()
        raise
    if not acquired:
        raise asyncio.CancelledError
    try:
        yield
    finally:
        lock.release()


def touch_cache_path(path: Path) -> None:
    with suppress(OSError):
        os.utime(path, None)


def _cached_audio_ready(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp{path.suffix}")
    try:
        with tmp_path.open("wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)  # noqa: PTH105
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


async def _fetch_audio_async(url: str, *, max_seconds: float = 120.0, max_bytes: int = MAX_AUDIO_BYTES) -> bytes | None:
    if not is_valid_http_url(url):
        return None
    try:
        async with (
            asyncio.timeout(max_seconds),
            httpx.AsyncClient(
                trust_env=False,
                follow_redirects=True,
                timeout=httpx.Timeout(10.0, read=20.0),
            ) as client,
            client.stream("GET", url.strip(), headers=_DOWNLOAD_HEADERS) as response,
        ):
            if response.status_code != 200:
                logger.warning("ncm audio download rejected: status={}", response.status_code)
                return None
            declared = response.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                logger.warning("ncm audio download exceeded size limit: limit={}", max_bytes)
                return None
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if chunk:
                    total += len(chunk)
                    if total > max_bytes:
                        logger.warning("ncm audio stream exceeded size limit: limit={}", max_bytes)
                        return None
                    chunks.append(chunk)
            return b"".join(chunks)
    except TimeoutError:
        logger.error("ncm audio download timed out: limit={}s", max_seconds)
        return None
    except Exception as exc:
        logger.error("ncm audio download failed: error_type={}", type(exc).__name__)
        return None


def _extract_track_audio_info(response: object) -> tuple[str | None, str | None]:
    if not isinstance(response, dict):
        return None, "invalid_response"
    data = response.get("data")
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        return None, "invalid_response"
    entry = data[0]
    size = entry.get("size")
    if isinstance(size, int) and not isinstance(size, bool) and size > MAX_AUDIO_BYTES:
        return None, "file_too_large"
    url = entry.get("url")
    if not is_valid_http_url(url):
        return None, "url_unavailable"
    return str(url).strip(), None


async def download_with_reason(song_id, *, folder: Path | None = None) -> tuple[Path | None, str | None]:
    target_dir = folder or Path("resource/sing/ncm")
    path = target_dir / f"{song_id}.mp3"
    if _cached_audio_ready(path):
        touch_cache_path(path)
        return path, None

    lock = _song_lock(song_id)
    async with _acquire_song_lock(lock):
        if _cached_audio_ready(path):
            touch_cache_path(path)
            return path, None

        last_reason: str | None = None
        last_url: str | None = None
        for _ in range(3):
            async with ncm_request_session():
                response = await ncm.track.GetTrackAudio(song_id)
            url, info_error = _extract_track_audio_info(response)
            if info_error == "file_too_large":
                logger.warning("ncm download skipped (file too large): song_id={}", song_id)
                return None, "file_too_large"
            if info_error == "url_unavailable":
                logger.warning("ncm download skipped (url unavailable): song_id={}", song_id)
                return None, "url_unavailable"
            if info_error is not None or not url:
                last_reason = info_error or "invalid_response"
                continue

            last_url = url
            if request_file is not _default_request_file:
                content = await asyncio.to_thread(request_file, url)
            else:
                content = await _fetch_audio_async(url)
            if not content:
                last_reason = "download_failed"
                continue

            # 校验确实是可播放的音频：网易 CDN 不稳时可能返回错误体/失效链接
            if not _looks_like_audio(content):
                last_reason = "invalid_audio"
                continue

            await asyncio.to_thread(_atomic_write_bytes, path, content)
            return path, None

        if last_url:
            logger.error("ncm download failed after retries: song_id={} reason={}", song_id, last_reason or "unknown")
        return None, last_reason or "download_failed"


async def download(song_id):
    path, _reason = await download_with_reason(song_id)
    return path


def _looks_like_audio(content: bytes) -> bool:
    magic = content[:4]
    return (
        magic.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"fLaC", b"OggS", b"RIFF"))
        or content[:10] == b"\x00\x00\x00\x18ftyp"  # m4a
        or content[4:8] == b"ftyp"  # mp4/m4a with arbitrary box size
    )


def _default_request_file(url):
    return DownloadTools.request_file(url, max_bytes=MAX_AUDIO_BYTES)


request_file = _default_request_file


async def get_song_detail(song_id):
    async with ncm_request_session():
        response = await ncm.track.GetTrackDetail(song_id)
    songs = response.get("songs") if isinstance(response, dict) else None
    if not isinstance(songs, list) or not songs or not isinstance(songs[0], dict):
        return None

    song = songs[0]
    name = str(song.get("name") or "").strip()
    if not name:
        return None
    raw_artists = song.get("ar")
    artists = (
        [
            str(artist.get("name") or "").strip()
            for artist in raw_artists
            if isinstance(artist, dict) and str(artist.get("name") or "").strip()
        ]
        if isinstance(raw_artists, list)
        else []
    )
    return {"name": name, "artists": artists}


async def get_song_title(song_id):
    detail = await get_song_detail(song_id)
    return detail["name"] if detail else None


async def get_song_id(song_name: str, *, exclude_vip: bool = True):
    if not song_name:
        return None

    async with ncm_request_session():
        res = await ncm.cloudsearch.GetSearchResult(song_name, 1, 10)

    result = res.get("result") if isinstance(res, dict) else None
    if not isinstance(result, dict) or not result.get("songCount"):
        return None

    songs = result.get("songs")
    if not isinstance(songs, list):
        return None

    for song in songs:
        if not isinstance(song, dict):
            continue
        if exclude_vip:
            privilege = song.get("privilege")
            charge_info_list = privilege.get("chargeInfoList") if isinstance(privilege, dict) else None
            if not isinstance(charge_info_list, list) or not charge_info_list:
                continue
            if not isinstance(charge_info_list[0], dict) or charge_info_list[0].get("chargeType") == 1:
                continue
        if song.get("id") is not None:
            return song["id"]

    return None
