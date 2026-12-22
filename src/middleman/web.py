"""
Ollama-backed web fetch and search for the middle-man's tools (#094, internal notes).

Calls the same Ollama web API that Pi's `@ollama/pi-web-search` extension uses, from the app:
  - When `EngineConfig.pi_ollama_endpoint` targets `ollama.com`:
    `POST https://ollama.com/api/web_fetch` and `POST https://ollama.com/api/web_search`
    with `Authorization: Bearer <key>`, resolving a `!<command>` rotator key on every call.
  - For any other host:
    `POST <base>/api/experimental/web_fetch` and `POST <base>/api/experimental/web_search`
    with `/v1` stripped from `<base>` and no `Authorization` header.

All refusals and upstream failures raise `files.Refused(reason, detail)` where `detail` is the URL
(for `fetch_url`) or the query (for `web_search`), never the API key.
"""

from __future__ import annotations

import ipaddress
import subprocess
import urllib.parse
from typing import Any, Optional

import requests

from src import config as _config
from src.config import EngineConfig
from src.middleman.files import Refused
from src.middleman.tools import InvalidArguments


URL_MAX_CHARS = 2_000
FETCH_MIN_CHARS = 1_000
FETCH_MAX_CHARS = 100_000
FETCH_DEFAULT_CHARS = 20_000
FETCH_MAX_LINKS = 20

SEARCH_QUERY_MAX_CHARS = 500
SEARCH_MIN_RESULTS = 1
SEARCH_MAX_RESULTS = 10
SEARCH_DEFAULT_RESULTS = 5
SEARCH_CONTENT_MAX_CHARS = 2_000

CONNECT_TIMEOUT_SEC = 10
READ_TIMEOUT_SEC = 35
ROTATOR_TIMEOUT_SEC = 15

_NO_KEY = (
    "No Ollama key is set up for web tools. Set SHADOW_CURSOR_OLLAMA_KEY_SCRIPT (a Node script that "
    "prints a key) or SHADOW_CURSOR_PI_OLLAMA_API_KEY."
)


def _check_public_http_url(url: str) -> None:
    """Refuses anything that is not a plain http/https URL to a non-local host."""
    if url != url.strip() or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        raise Refused("The URL is not valid.", url)

    try:
        parsed = urllib.parse.urlsplit(url)
        _ = parsed.port
    except ValueError:
        raise Refused("The URL is not valid.", url) from None

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise Refused("Only http and https URLs may be fetched.", url)

    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise Refused("URLs with a username or password may not be fetched.", url)

    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise Refused("The URL has no host.", url)

    if host == "localhost" or host.endswith(".localhost"):
        raise Refused("Local addresses may not be fetched.", url)

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "[" in (parsed.netloc or "") or "]" in (parsed.netloc or ""):
            raise Refused("The URL has an invalid host.", url)
        return

    candidates = (ip, getattr(ip, "ipv4_mapped", None))
    for addr in candidates:
        if addr is None:
            continue
        if (
            addr.is_loopback
            or addr.is_private
            or addr.is_link_local
            or addr.is_reserved
            or addr.is_multicast
            or addr.is_unspecified
        ):
            raise Refused("Local and non-public IP addresses may not be fetched.", url)


def _resolve_endpoint_and_headers(
    action: str,
    *,
    detail: str,
    config: EngineConfig,
) -> tuple[str, dict[str, str]]:
    """Returns `(endpoint_url, headers)` for `action` (`'web_fetch'` or `'web_search'`)."""
    base = (config.pi_ollama_endpoint or "http://127.0.0.1:11434").strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3].rstrip("/")

    parsed_base = urllib.parse.urlsplit(base)
    base_host = (parsed_base.hostname or "").lower().rstrip(".")

    if base_host == "ollama.com":
        raw_key = (_config.ollama_api_key(config) or "").strip()
        if raw_key.startswith("!"):
            command = raw_key[1:].strip()
            if not command:
                raise Refused(_NO_KEY, detail)
            try:
                proc = subprocess.run(
                    command,
                    shell=True,
                    capture_output=True,
                    text=True,
                    timeout=ROTATOR_TIMEOUT_SEC,
                )
            except ( subprocess.SubprocessError, OSError):
                raise Refused(_NO_KEY, detail) from None
            if proc.returncode != 0:
                raise Refused(_NO_KEY, detail)
            key = (proc.stdout or "").strip()
        else:
            key = raw_key

        if not key or key == "ollama":
            raise Refused(_NO_KEY, detail)

        return f"https://ollama.com/api/{action}", {"Authorization": f"Bearer {key}"}

    return f"{base}/api/experimental/{action}", {}


def _post_ollama_web(
    action: str,
    payload: dict[str, Any],
    *,
    detail: str,
    config: Optional[EngineConfig] = None,
) -> dict[str, Any]:
    cfg = _config.ENGINE_CONFIG if config is None else config
    endpoint, headers = _resolve_endpoint_and_headers(action, detail=detail, config=cfg)

    session = requests.Session()
    session.trust_env = False
    try:
        resp = session.post(
            endpoint,
            json=payload,
            headers=headers,
            timeout=(CONNECT_TIMEOUT_SEC, READ_TIMEOUT_SEC),
        )
    except requests.Timeout:
        raise Refused(_config.with_ollama_hint("The Ollama web request timed out.", cfg), detail) from None
    except (requests.RequestException, OSError):
        raise Refused(_config.with_ollama_hint("Could not reach the Ollama web service.", cfg), detail) from None
    finally:
        session.close()

    if resp.status_code == 401:
        reason = "Ollama web request was unauthorized (HTTP 401). Check the Ollama API key or run `ollama signin`."
        raise Refused(_config.with_ollama_hint(reason, cfg), detail)
    if resp.status_code == 429:
        raise Refused("The Ollama web quota is used up (HTTP 429).", detail)
    if not (200 <= resp.status_code < 300):
        raise Refused(
            _config.with_ollama_hint(f"The Ollama web service returned HTTP {resp.status_code}.", cfg), detail
        )

    try:
        data = resp.json()
    except (ValueError, TypeError):
        raise Refused("The Ollama web service returned invalid JSON.", detail) from None

    if not isinstance(data, dict):
        raise Refused("The Ollama web service returned an unexpected reply.", detail)

    return data


def fetch_url(
    access: Any,
    url: str,
    max_chars: int = FETCH_DEFAULT_CHARS,
    *,
    config: Optional[EngineConfig] = None,
) -> dict[str, Any]:
    """Fetches a public http/https URL through the Ollama web service."""
    del access
    if not isinstance(url, str) or not (1 <= len(url) <= URL_MAX_CHARS):
        raise InvalidArguments(
            f"url must be a string of 1 to {URL_MAX_CHARS} characters",
            field="url",
        )
    if (
        isinstance(max_chars, bool)
        or not isinstance(max_chars, int)
        or not (FETCH_MIN_CHARS <= max_chars <= FETCH_MAX_CHARS)
    ):
        raise InvalidArguments(
            f"max_chars must be a whole number from {FETCH_MIN_CHARS} to {FETCH_MAX_CHARS}",
            field="max_chars",
        )

    _check_public_http_url(url)

    data = _post_ollama_web("web_fetch", {"url": url}, detail=url, config=config)

    content = data.get("content")
    if not isinstance(content, str):
        raise Refused("The Ollama web service returned an unexpected reply.", url)

    raw_title = data.get("title")
    if raw_title is not None and not isinstance(raw_title, str):
        raise Refused("The Ollama web service returned an unexpected reply.", url)
    title = raw_title or ""

    raw_links = data.get("links")
    if raw_links is not None:
        if not isinstance(raw_links, list) or not all(isinstance(link, str) for link in raw_links):
            raise Refused("The Ollama web service returned an unexpected reply.", url)
        links = list(raw_links[:FETCH_MAX_LINKS])
    else:
        links = []

    truncated = len(content) > max_chars
    text = content[:max_chars]

    return {
        "ok": True,
        "url": url,
        "title": title,
        "text": text,
        "truncated": truncated,
        "links": links,
    }


def web_search(
    access: Any,
    query: str,
    max_results: int = SEARCH_DEFAULT_RESULTS,
    *,
    config: Optional[EngineConfig] = None,
) -> dict[str, Any]:
    """Runs a web search through the Ollama web service."""
    del access
    if not isinstance(query, str) or not (1 <= len(query) <= SEARCH_QUERY_MAX_CHARS):
        raise InvalidArguments(
            f"query must be a string of 1 to {SEARCH_QUERY_MAX_CHARS} characters",
            field="query",
        )
    if (
        isinstance(max_results, bool)
        or not isinstance(max_results, int)
        or not (SEARCH_MIN_RESULTS <= max_results <= SEARCH_MAX_RESULTS)
    ):
        raise InvalidArguments(
            f"max_results must be a whole number from {SEARCH_MIN_RESULTS} to {SEARCH_MAX_RESULTS}",
            field="max_results",
        )

    data = _post_ollama_web(
        "web_search",
        {"query": query, "max_results": max_results},
        detail=query,
        config=config,
    )

    raw_results = data.get("results")
    if not isinstance(raw_results, list):
        raise Refused("The Ollama web service returned an unexpected reply.", query)

    results: list[dict[str, str]] = []
    for item in raw_results[:max_results]:
        if not isinstance(item, dict):
            raise Refused("The Ollama web service returned an unexpected reply.", query)
        title = item.get("title")
        url = item.get("url")
        content = item.get("content")
        if (
            (title is not None and not isinstance(title, str))
            or (url is not None and not isinstance(url, str))
            or (content is not None and not isinstance(content, str))
        ):
            raise Refused("The Ollama web service returned an unexpected reply.", query)
        results.append(
            {
                "title": title or "",
                "url": url or "",
                "content": (content or "")[:SEARCH_CONTENT_MAX_CHARS],
            }
        )

    return {"ok": True, "results": results}
