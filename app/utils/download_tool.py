import time
from urllib.parse import urlparse

import requests

from app.core.logger import logger

_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 10_3_1 like Mac OS X) "
    "AppleWebKit/603.1.30 (KHTML, like Gecko) Version/10.0 Mobile/14E304 Safari/602.1"
)


def is_valid_http_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    text = url.strip()
    if not text:
        return False
    try:
        parsed = urlparse(text)
        _ = parsed.port
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


class DownloadTools:
    @staticmethod
    def request_file(url, stringify=False, timeout=120, max_bytes: int | None = None):
        if not is_valid_http_url(url):
            logger.warning("download request skipped: invalid url")
            return None

        headers = {"User-Agent": _USER_AGENT}
        try:
            with requests.Session() as session:
                session.trust_env = False
                with session.get(url.strip(), headers=headers, stream=True, timeout=(10, 20)) as stream:
                    if stream.status_code != 200:
                        logger.warning("download request rejected: status={}", stream.status_code)
                        return None
                    declared = stream.headers.get("Content-Length")
                    if max_bytes is not None and declared and declared.isdigit() and int(declared) > max_bytes:
                        logger.warning("download request exceeded max_bytes: limit={}", max_bytes)
                        return None
                    start = time.monotonic()
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in stream.iter_content(chunk_size=65536):
                        if time.monotonic() - start > timeout:
                            logger.error("download request timed out: limit={}s", timeout)
                            return None
                        if chunk:
                            total += len(chunk)
                            if max_bytes is not None and total > max_bytes:
                                logger.warning("download stream exceeded max_bytes: limit={}", max_bytes)
                                return None
                            chunks.append(chunk)
                    payload = b"".join(chunks)
                    if stringify:
                        return payload.decode(encoding="utf-8")
                    return payload
        except Exception as exc:
            logger.error("download request failed: error_type={}", type(exc).__name__)
        return None
