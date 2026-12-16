"""Safe HTTP web fetching and readable-text extraction with SSRF protection."""

import asyncio
import ipaddress
import logging
import socket
from urllib.parse import urljoin, urlparse

import httpx
import trafilatura

logger = logging.getLogger(__name__)

MAX_WEB_FETCH_BYTES = 5 * 1024 * 1024  # 5 MB streamed cap
WEB_FETCH_TIMEOUT_SECONDS = 10.0
MAX_WEB_REDIRECTS = 3

_BINARY_CONTENT_PREFIXES = (
    "application/pdf",
    "application/octet-stream",
    "application/zip",
    "image/",
    "audio/",
    "video/",
)


class SSRFBlockedError(ValueError):
    """Raised when a URL fails scheme, hostname, or IP-range SSRF checks."""


def _is_disallowed_ip(ip_obj: ipaddress._BaseAddress) -> bool:
    """Return True if an IP is private, loopback, link-local, multicast, reserved, or non-global."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        if _is_disallowed_ip(ip_obj.ipv4_mapped):
            return True
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def validate_public_url(url: str) -> str:
    """Validate http/https URL and refuse localhost, private, loopback, link-local, multicast, and reserved IPs."""
    if not url or not isinstance(url, str):
        raise SSRFBlockedError("Empty URL")

    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SSRFBlockedError(f"Unsupported URL scheme: {scheme!r}")

    host = parsed.hostname
    if not host:
        raise SSRFBlockedError("URL missing hostname")

    if "%" in host:
        raise SSRFBlockedError(f"Zone-scoped host rejected: {host!r}")

    norm_host = host.rstrip(".").lower()
    if (
        norm_host == "localhost"
        or norm_host.endswith(".localhost")
        or norm_host.endswith(".local")
        or norm_host.endswith(".internal")
    ):
        raise SSRFBlockedError(f"Local hostname blocked: {host!r}")

    # Direct IP literal check
    try:
        literal_ip = ipaddress.ip_address(norm_host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            raise SSRFBlockedError(f"Disallowed IP literal: {norm_host}")
        return url

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        addr_infos = socket.getaddrinfo(norm_host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SSRFBlockedError(f"DNS resolution failed for {norm_host!r}: {exc}") from exc

    if not addr_infos:
        raise SSRFBlockedError(f"No DNS addresses resolved for {norm_host!r}")

    for _, _, _, _, sockaddr in addr_infos:
        ip_str = str(sockaddr[0]).split("%")[0]
        try:
            resolved_ip = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise SSRFBlockedError(f"Invalid resolved IP {ip_str!r} for {norm_host!r}") from exc
        if _is_disallowed_ip(resolved_ip):
            raise SSRFBlockedError(f"Hostname {norm_host!r} resolved to disallowed IP {ip_str}")

    return url


async def fetch_readable_web_text(
    url: str,
    max_bytes: int = MAX_WEB_FETCH_BYTES,
    timeout_seconds: float = WEB_FETCH_TIMEOUT_SECONDS,
    max_redirects: int = MAX_WEB_REDIRECTS,
    user_agent: str = "SentinelARC/2.0 (+https://github.com/Ashishparmar265/SentinelARC)",
) -> str | None:
    """
    Fetch an http(s) web page via httpx with SSRF validation on every hop,
    5 MB streamed cap, 10s timeout, at most 3 redirects, and extract readable text via trafilatura.
    """
    current_url = url
    headers = {"User-Agent": user_agent}

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
        ) as client:
            for hop in range(max_redirects + 1):
                await asyncio.to_thread(validate_public_url, current_url)

                async with client.stream("GET", current_url, headers=headers) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if not location or hop >= max_redirects:
                            logger.debug(
                                f"[WebFetch] Redirect aborted (hop={hop}, location={location!r}) for {current_url}"
                            )
                            return None
                        current_url = urljoin(current_url, location)
                        continue

                    if resp.status_code != 200:
                        logger.debug(f"[WebFetch] HTTP {resp.status_code} for {current_url}")
                        return None

                    content_type = (resp.headers.get("content-type") or "").lower()
                    if any(content_type.startswith(prefix) for prefix in _BINARY_CONTENT_PREFIXES):
                        logger.debug(f"[WebFetch] Skipping binary content-type {content_type!r} for {current_url}")
                        return None

                    content_length = resp.headers.get("content-length")
                    if content_length is not None:
                        try:
                            if int(content_length) > max_bytes:
                                logger.warning(
                                    f"[WebFetch] Aborting download ({content_length} > {max_bytes}): "
                                    f"{current_url}"
                                )
                                return None
                        except (TypeError, ValueError):
                            pass

                    chunks = []
                    total = 0
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > max_bytes:
                            logger.warning(
                                f"[WebFetch] Aborting stream exceeding {max_bytes} bytes: {current_url}"
                            )
                            return None
                        chunks.append(chunk)

                    raw_html = b"".join(chunks).decode("utf-8", errors="replace")
                    if not raw_html.strip():
                        return None

                    extracted = await asyncio.to_thread(trafilatura.extract, raw_html)
                    if extracted and extracted.strip():
                        return extracted.strip()
                    return None
    except SSRFBlockedError as ssrf_err:
        logger.warning(f"[WebFetch] SSRF guard blocked {current_url}: {ssrf_err}")
        return None
    except Exception as exc:
        logger.debug(f"[WebFetch] Failed to fetch {current_url}: {exc}")
        return None

    return None
