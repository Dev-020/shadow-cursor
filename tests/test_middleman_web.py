"""
Ollama-backed web fetch and search for the middle-man's tools (#094 Phase P2).
Run: python -m pytest tests/test_middleman_web.py
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace
from typing import Any

import pytest
import requests

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import src.config as config_mod
from src.config import ENGINE_CONFIG, ollama_api_key
from src.middleman import web
from src.middleman.access import ReadAccess
from src.middleman.files import Refused
from src.middleman.tools import InvalidArguments


FAKE_KEY = "sk-ollama-super-secret-key-998877"


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        json_data: Any = None,
        json_error: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self._json_error = json_error

    def json(self) -> Any:
        if self._json_error is not None:
            raise self._json_error
        return self._json_data


class FakeSessionRecorder:
    def __init__(self, responses: list[Any] | None = None, error: Exception | None = None) -> None:
        self.responses = list(responses or [])
        self.error = error
        self.calls: list[dict[str, Any]] = []
        self.closed_count = 0

    def __call__(self) -> "FakeSession":
        return FakeSession(self)


class FakeSession:
    def __init__(self, recorder: FakeSessionRecorder) -> None:
        self._recorder = recorder
        self.trust_env = True

    def post(
        self,
        url: str,
        *,
        json: Any = None,
        headers: dict[str, str] | None = None,
        timeout: Any = None,
    ) -> FakeResponse:
        self._recorder.calls.append(
            {
                "url": url,
                "json": json,
                "headers": dict(headers or {}),
                "timeout": timeout,
                "trust_env": self.trust_env,
            }
        )
        if self._recorder.error is not None:
            raise self._recorder.error
        if self._recorder.responses:
            item = self._recorder.responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return FakeResponse(
            200,
            {"title": "Example", "content": "Hello world", "links": ["https://example.com/a"]},
        )

    def close(self) -> None:
        self._recorder.closed_count += 1


# ---- Key selection helper -----------------------------------------------------------------------


def test_ollama_api_key_returns_literal_rotator_or_local_default(monkeypatch):
    # 1. Explicit literal key wins regardless of endpoint or rotator presence.
    monkeypatch.setattr(config_mod.os.path, "exists", lambda p: True)
    cfg_literal = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="https://ollama.com/v1",
        pi_ollama_api_key=FAKE_KEY,
    )
    assert ollama_api_key(cfg_literal) == FAKE_KEY

    # 2. Cloud endpoint without literal key uses the rotator when the script exists.
    cfg_rotator = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="https://ollama.com/v1",
        pi_ollama_api_key=None,
        ollama_key_script="C:/keys/get_key.js",
    )
    assert ollama_api_key(cfg_rotator) == "!node C:/keys/get_key.js"

    # 3. Cloud endpoint when rotator script does not exist falls back to "ollama".
    monkeypatch.setattr(config_mod.os.path, "exists", lambda p: False)
    assert ollama_api_key(cfg_rotator) == "ollama"

    # 4. Local endpoint without literal key returns "ollama" even if rotator exists.
    monkeypatch.setattr(config_mod.os.path, "exists", lambda p: True)
    cfg_local = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="http://127.0.0.1:11434/v1",
        pi_ollama_api_key=None,
    )
    assert ollama_api_key(cfg_local) == "ollama"


def test_web_module_does_not_import_engine_profiles():
    assert "src.engine_profiles" not in web.__dict__.values()
    with open(web.__file__, "r", encoding="utf-8") as fh:
        source = fh.read()
    assert "engine_profiles" not in source


# ---- Cloud vs local routes & rotator per-call execution -----------------------------------------


def test_cloud_route_posts_to_ollama_com_with_bearer_key(monkeypatch):
    recorder = FakeSessionRecorder(
        [
            FakeResponse(
                200,
                {
                    "title": "Example Title",
                    "content": "Page body text",
                    "links": ["https://example.com/1", "https://example.com/2"],
                },
            ),
            FakeResponse(
                200,
                {
                    "results": [
                        {
                            "title": "Result 1",
                            "url": "https://example.com/r1",
                            "content": "Snippet 1",
                        }
                    ]
                },
            ),
        ]
    )
    monkeypatch.setattr(web.requests, "Session", recorder)
    cfg = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="https://ollama.com/v1",
        pi_ollama_api_key=FAKE_KEY,
    )

    fetch_out = web.fetch_url(ReadAccess(), "https://example.com/doc", config=cfg)
    assert fetch_out == {
        "ok": True,
        "url": "https://example.com/doc",
        "title": "Example Title",
        "text": "Page body text",
        "truncated": False,
        "links": ["https://example.com/1", "https://example.com/2"],
    }

    search_out = web.web_search(ReadAccess(), "python asyncio", max_results=3, config=cfg)
    assert search_out == {
        "ok": True,
        "results": [
            {
                "title": "Result 1",
                "url": "https://example.com/r1",
                "content": "Snippet 1",
            }
        ],
    }

    assert len(recorder.calls) == 2
    assert recorder.calls[0]["url"] == "https://ollama.com/api/web_fetch"
    assert recorder.calls[0]["json"] == {"url": "https://example.com/doc"}
    assert recorder.calls[0]["headers"] == {"Authorization": f"Bearer {FAKE_KEY}"}
    assert recorder.calls[0]["timeout"] == (10, 35)
    assert recorder.calls[0]["trust_env"] is False

    assert recorder.calls[1]["url"] == "https://ollama.com/api/web_search"
    assert recorder.calls[1]["json"] == {"query": "python asyncio", "max_results": 3}
    assert recorder.calls[1]["headers"] == {"Authorization": f"Bearer {FAKE_KEY}"}
    assert recorder.calls[1]["timeout"] == (10, 35)
    assert recorder.calls[1]["trust_env"] is False


@pytest.mark.medium
def test_rotator_key_is_resolved_on_every_call(monkeypatch):
    recorder = FakeSessionRecorder(
        [
            FakeResponse(200, {"title": "A", "content": "Body A", "links": []}),
            FakeResponse(200, {"results": []}),
        ]
    )
    monkeypatch.setattr(web.requests, "Session", recorder)

    rotator_calls: list[str] = []
    keys = ["rotated-key-one", "rotated-key-two"]

    def fake_run(cmd, *, shell, capture_output, text, timeout):
        assert shell is True
        assert capture_output is True
        assert timeout == 15
        rotator_calls.append(cmd)
        key = keys[len(rotator_calls) - 1]
        return subprocess.CompletedProcess(cmd, 0, stdout=f"  {key}\n", stderr="")

    monkeypatch.setattr(web.subprocess, "run", fake_run)

    cfg = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="https://ollama.com/v1",
        pi_ollama_api_key="!node C:/fake/rotator.js",
    )

    web.fetch_url(ReadAccess(), "https://example.com/1", config=cfg)
    web.web_search(ReadAccess(), "second call", config=cfg)

    assert rotator_calls == ["node C:/fake/rotator.js", "node C:/fake/rotator.js"]
    assert recorder.calls[0]["headers"] == {"Authorization": "Bearer rotated-key-one"}
    assert recorder.calls[1]["headers"] == {"Authorization": "Bearer rotated-key-two"}


def test_local_route_strips_v1_and_sends_no_auth_header(monkeypatch):
    recorder = FakeSessionRecorder(
        [
            FakeResponse(200, {"title": "Local", "content": "Text", "links": []}),
            FakeResponse(200, {"results": []}),
        ]
    )
    monkeypatch.setattr(web.requests, "Session", recorder)

    cfg = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="http://127.0.0.1:11434/v1/",
        pi_ollama_api_key=FAKE_KEY,
    )

    web.fetch_url(ReadAccess(), "https://example.com/page", config=cfg)
    web.web_search(ReadAccess(), "local query", config=cfg)

    assert len(recorder.calls) == 2
    assert recorder.calls[0]["url"] == "http://127.0.0.1:11434/api/experimental/web_fetch"
    assert recorder.calls[0]["headers"] == {}
    assert recorder.calls[1]["url"] == "http://127.0.0.1:11434/api/experimental/web_search"
    assert recorder.calls[1]["headers"] == {}


# ---- Missing key / placeholder refusals on cloud route ------------------------------------------


@pytest.mark.parametrize("bad_key", [None, "", "   ", "ollama"])
def test_cloud_route_without_real_key_refuses_with_no_request_made(monkeypatch, bad_key):
    recorder = FakeSessionRecorder()
    monkeypatch.setattr(web.requests, "Session", recorder)
    monkeypatch.setattr(config_mod.os.path, "exists", lambda p: False)

    cfg = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="https://ollama.com/v1",
        pi_ollama_api_key=bad_key,
    )

    with pytest.raises(Refused) as fetch_exc:
        web.fetch_url(ReadAccess(), "https://example.com/", config=cfg)
    assert fetch_exc.value.path == "https://example.com/"
    assert "key" in fetch_exc.value.reason.lower()

    with pytest.raises(Refused) as search_exc:
        web.web_search(ReadAccess(), "some query", config=cfg)
    assert search_exc.value.path == "some query"
    assert "key" in search_exc.value.reason.lower()

    assert recorder.calls == []


@pytest.mark.medium
def test_cloud_route_with_failing_rotator_refuses_with_no_request_made(monkeypatch):
    recorder = FakeSessionRecorder()
    monkeypatch.setattr(web.requests, "Session", recorder)
    monkeypatch.setattr(
        web.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess("node", 1, stdout="", stderr=FAKE_KEY),
    )

    cfg = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="https://ollama.com/v1",
        pi_ollama_api_key=f"!node rotator --secret {FAKE_KEY}",
    )

    with pytest.raises(Refused) as exc_info:
        web.fetch_url(ReadAccess(), "https://example.com/", config=cfg)
    assert exc_info.value.path == "https://example.com/"
    assert FAKE_KEY not in exc_info.value.reason
    assert FAKE_KEY not in exc_info.value.path
    assert FAKE_KEY not in str(exc_info.value)
    assert recorder.calls == []


# ---- Upstream failures & key secrecy ------------------------------------------------------------


@pytest.mark.parametrize(
    ("response_or_error", "expected_snippet"),
    [
        (FakeResponse(401, {"error": f"invalid key {FAKE_KEY}"}), "401"),
        (FakeResponse(429, {"error": f"quota exceeded for {FAKE_KEY}"}), "429"),
        (FakeResponse(500, {"error": f"server error {FAKE_KEY}"}), "500"),
        (
            requests.Timeout(f"timed out with Authorization: Bearer {FAKE_KEY}"),
            "timed out",
        ),
        (
            FakeResponse(200, json_error=ValueError(f"bad json near {FAKE_KEY}")),
            "invalid json",
        ),
    ],
)
def test_upstream_failures_raise_refused_and_never_leak_the_key(
    monkeypatch, response_or_error, expected_snippet
):
    recorder = FakeSessionRecorder([response_or_error, response_or_error])
    monkeypatch.setattr(web.requests, "Session", recorder)
    cfg = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="https://ollama.com/v1",
        pi_ollama_api_key=FAKE_KEY,
    )

    target_url = "https://example.com/article"
    with pytest.raises(Refused) as fetch_exc:
        web.fetch_url(ReadAccess(), target_url, config=cfg)
    assert fetch_exc.value.path == target_url
    assert expected_snippet in fetch_exc.value.reason.lower()
    assert FAKE_KEY not in fetch_exc.value.reason
    assert FAKE_KEY not in fetch_exc.value.path
    assert FAKE_KEY not in str(fetch_exc.value)
    assert fetch_exc.value.__cause__ is None

    query = "test search query"
    with pytest.raises(Refused) as search_exc:
        web.web_search(ReadAccess(), query, config=cfg)
    assert search_exc.value.path == query
    assert expected_snippet in search_exc.value.reason.lower()
    assert FAKE_KEY not in search_exc.value.reason
    assert FAKE_KEY not in search_exc.value.path
    assert FAKE_KEY not in str(search_exc.value)
    assert search_exc.value.__cause__ is None


def test_401_and_429_reasons_explain_signin_and_quota(monkeypatch):
    recorder = FakeSessionRecorder([FakeResponse(401, {}), FakeResponse(429, {})])
    monkeypatch.setattr(web.requests, "Session", recorder)
    cfg = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="https://ollama.com/v1",
        pi_ollama_api_key=FAKE_KEY,
    )

    with pytest.raises(Refused) as exc_401:
        web.fetch_url(ReadAccess(), "https://example.com/", config=cfg)
    assert "ollama signin" in exc_401.value.reason

    with pytest.raises(Refused) as exc_429:
        web.fetch_url(ReadAccess(), "https://example.com/", config=cfg)
    assert "quota" in exc_429.value.reason.lower()


# ---- URL validation (local hosts, schemes, credentials) -----------------------------------------


@pytest.mark.parametrize(
    "refused_url",
    [
        "http://127.0.0.1:32123/",
        "http://localhost/",
        "http://foo.localhost/",
        "http://[::1]/",
        "http://10.0.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/",
        "http://[::ffff:127.0.0.1]/",
        "http://0.0.0.0/",
        "ftp://example.com/file.txt",
        "file:///C:/Windows/win.ini",
        "http://user:pw@host/",
        "https://user@example.com/",
        "http:///no-host",
    ],
)
def test_disallowed_urls_refuse_with_no_request_made(monkeypatch, refused_url):
    recorder = FakeSessionRecorder()
    monkeypatch.setattr(web.requests, "Session", recorder)
    cfg = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="https://ollama.com/v1",
        pi_ollama_api_key=FAKE_KEY,
    )

    with pytest.raises(Refused) as exc_info:
        web.fetch_url(ReadAccess(), refused_url, config=cfg)
    assert exc_info.value.path == refused_url
    assert FAKE_KEY not in exc_info.value.reason
    assert recorder.calls == []


# ---- Truncation, link cap, search snippet cap, and argument bounds ------------------------------


def test_max_chars_cuts_text_and_sets_truncated_flag(monkeypatch):
    long_body = "abcd" * 500  # 2,000 chars
    recorder = FakeSessionRecorder(
        [
            FakeResponse(200, {"title": "Long", "content": long_body, "links": []}),
            FakeResponse(200, {"title": "Fits", "content": long_body, "links": []}),
        ]
    )
    monkeypatch.setattr(web.requests, "Session", recorder)
    cfg = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="https://ollama.com/v1",
        pi_ollama_api_key=FAKE_KEY,
    )

    cut = web.fetch_url(ReadAccess(), "https://example.com/long", max_chars=1_200, config=cfg)
    assert cut["truncated"] is True
    assert len(cut["text"]) == 1_200
    assert cut["text"] == long_body[:1_200]

    exact = web.fetch_url(ReadAccess(), "https://example.com/fits", max_chars=2_000, config=cfg)
    assert exact["truncated"] is False
    assert exact["text"] == long_body


def test_links_are_capped_at_20(monkeypatch):
    many_links = [f"https://example.com/{i}" for i in range(30)]
    recorder = FakeSessionRecorder(
        [FakeResponse(200, {"title": "Links", "content": "body", "links": many_links})]
    )
    monkeypatch.setattr(web.requests, "Session", recorder)
    cfg = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="https://ollama.com/v1",
        pi_ollama_api_key=FAKE_KEY,
    )

    out = web.fetch_url(ReadAccess(), "https://example.com/links", config=cfg)
    assert out["links"] == many_links[:20]
    assert len(out["links"]) == 20


def test_search_results_are_cut_to_2000_chars_each(monkeypatch):
    long_snippet = "x" * 2_500
    recorder = FakeSessionRecorder(
        [
            FakeResponse(
                200,
                {
                    "results": [
                        {
                            "title": "First",
                            "url": "https://example.com/1",
                            "content": long_snippet,
                        },
                        {
                            "title": "Second",
                            "url": "https://example.com/2",
                            "content": "short",
                        },
                    ]
                },
            )
        ]
    )
    monkeypatch.setattr(web.requests, "Session", recorder)
    cfg = replace(
        ENGINE_CONFIG,
        pi_ollama_endpoint="https://ollama.com/v1",
        pi_ollama_api_key=FAKE_KEY,
    )

    out = web.web_search(ReadAccess(), "cap check", max_results=5, config=cfg)
    assert out == {
        "ok": True,
        "results": [
            {
                "title": "First",
                "url": "https://example.com/1",
                "content": "x" * 2_000,
            },
            {
                "title": "Second",
                "url": "https://example.com/2",
                "content": "short",
            },
        ],
    }


def test_out_of_range_arguments_raise_invalid_arguments(monkeypatch):
    recorder = FakeSessionRecorder()
    monkeypatch.setattr(web.requests, "Session", recorder)

    with pytest.raises(InvalidArguments):
        web.fetch_url(ReadAccess(), "")
    with pytest.raises(InvalidArguments):
        web.fetch_url(ReadAccess(), "https://example.com/" + "a" * 2_000)
    with pytest.raises(InvalidArguments):
        web.fetch_url(ReadAccess(), "https://example.com/", max_chars=999)
    with pytest.raises(InvalidArguments):
        web.fetch_url(ReadAccess(), "https://example.com/", max_chars=100_001)
    with pytest.raises(InvalidArguments):
        web.fetch_url(ReadAccess(), "https://example.com/", max_chars=True)

    with pytest.raises(InvalidArguments):
        web.web_search(ReadAccess(), "")
    with pytest.raises(InvalidArguments):
        web.web_search(ReadAccess(), "q" * 501)
    with pytest.raises(InvalidArguments):
        web.web_search(ReadAccess(), "valid", max_results=0)
    with pytest.raises(InvalidArguments):
        web.web_search(ReadAccess(), "valid", max_results=11)
    with pytest.raises(InvalidArguments):
        web.web_search(ReadAccess(), "valid", max_results=False)

    assert recorder.calls == []
