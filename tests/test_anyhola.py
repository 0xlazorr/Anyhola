"""Unit and API tests for Anyhola."""

from __future__ import annotations

from pathlib import Path
import re
from unittest.mock import MagicMock, patch

import pytest

import api.index as app_mod
from api.index import ExtractionFSM, ExtractionState, app, is_safe_url, select_formats


def test_extraction_fsm_valid_and_invalid_transitions() -> None:
    fsm = ExtractionFSM()
    assert fsm.state == ExtractionState.RECEIVED
    assert fsm.transition_to(ExtractionState.VALIDATING_URL) == ExtractionState.VALIDATING_URL
    assert fsm.transition_to(ExtractionState.EXTRACTING_METADATA) == ExtractionState.EXTRACTING_METADATA
    assert fsm.transition_to(ExtractionState.PARSING_FORMATS) == ExtractionState.PARSING_FORMATS
    assert fsm.transition_to(ExtractionState.COMPLETED) == ExtractionState.COMPLETED

    with pytest.raises(ValueError):
        fsm.transition_to(ExtractionState.FAILED)

    fsm2 = ExtractionFSM()
    with pytest.raises(ValueError):
        fsm2.transition_to(ExtractionState.COMPLETED)
    fsm2.fail()
    assert fsm2.state == ExtractionState.FAILED


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "not-a-url",
        "file:///etc/passwd",
        "ftp://example.com/video.mp4",
        "http://user:pass@example.com/v",
        "http://localhost/video",
        "http://127.0.0.1:5000/api",
        "http://[::1]/video",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://192.168.1.1/admin",
        "http://100.64.0.1/cgnat",
        "http://[::ffff:127.0.0.1]/v",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://service.local/stream",
        "https://example.com/" + "a" * 3000,
    ],
)
def test_ssrf_guard_rejects_disallowed_urls(bad_url: str) -> None:
    assert is_safe_url(bad_url) is False


def test_ssrf_guard_accepts_public_ip_literal() -> None:
    assert is_safe_url("https://93.184.216.34/video.mp4") is True


def test_select_formats_ranks_combined_first_and_keeps_sizeless_streams() -> None:
    raw = {
        "formats": [
            {"format_id": "sb0", "ext": "mhtml", "vcodec": "none", "acodec": "none", "url": "https://cdn.example.com/sb"},
            {"format_id": "139", "ext": "m4a", "vcodec": "none", "acodec": "mp4a", "abr": 48, "filesize": 120000, "url": "https://cdn.example.com/a48"},
            {"format_id": "137", "ext": "mp4", "vcodec": "avc1", "acodec": "none", "height": 1080, "tbr": 2500, "url": "https://cdn.example.com/v1080"},
            {"format_id": "18", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a", "height": 360, "tbr": 500, "url": "https://cdn.example.com/av360"},
            {"format_id": "22", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a", "height": 720, "tbr": 1200, "url": "https://cdn.example.com/av720"},
        ]
    }
    selected = select_formats(raw)
    assert all(f["ext"] != "mhtml" for f in selected)
    # Video+Audio 720p must come first, then 360p, then Video-only, then Audio
    assert [f["format_id"] for f in selected] == ["22", "18", "137", "139"]
    assert selected[0]["kind"] == "video+audio"
    assert selected[0]["filesize"] is None  # Sizeless streams preserved!


def test_routes_index_health_and_security_headers() -> None:
    client = app.test_client()

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert b"Anyhola" in r_home.data
    assert r_home.headers["X-Content-Type-Options"] == "nosniff"
    assert r_home.headers["X-Frame-Options"] == "DENY"

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.get_json()["status"] == "ok"


def test_download_endpoint_single_video_and_playlist() -> None:
    client = app.test_client()

    # Invalid JSON / SSRF URL
    assert client.post("/api/download", data="not-json", content_type="application/json").status_code == 400
    assert client.post("/api/download", json={"videoUrl": "http://100.64.0.10/x"}).status_code == 400

    # Mocked single video response (verifies single extract_info call!)
    fake_single = {
        "title": "Sample Clip",
        "thumbnail": "https://cdn.example.com/thumb.jpg",
        "duration": 42,
        "extractor_key": "ExampleSite",
        "formats": [
            {
                "format_id": "22",
                "ext": "mp4",
                "vcodec": "avc1",
                "acodec": "mp4a",
                "height": 720,
                "url": "https://cdn.example.com/clip.mp4",
            }
        ],
    }
    mock_ydl = MagicMock()
    mock_ydl.__enter__.return_value.extract_info.return_value = fake_single

    with patch.object(app_mod, "is_safe_url", return_value=True), patch.object(
        app_mod.yt_dlp, "YoutubeDL", return_value=mock_ydl
    ):
        resp = client.post("/api/download", json={"videoUrl": "https://example.com/watch?v=1"})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["is_playlist"] is False
        assert body["title"] == "Sample Clip"
        assert len(body["formats"]) == 1
        assert body["formats"][0]["kind"] == "video+audio"
        assert mock_ydl.__enter__.return_value.extract_info.call_count == 1

    # Mocked playlist response
    fake_playlist = {
        "_type": "playlist",
        "title": "Demo Playlist",
        "extractor_key": "ExampleList",
        "entries": [
            {"title": "Item 1", "url": "https://example.com/v1", "duration": 120},
        ],
    }
    mock_ydl_pl = MagicMock()
    mock_ydl_pl.__enter__.return_value.extract_info.return_value = fake_playlist
    with patch.object(app_mod, "is_safe_url", return_value=True), patch.object(
        app_mod.yt_dlp, "YoutubeDL", return_value=mock_ydl_pl
    ):
        resp = client.post("/api/download", json={"videoUrl": "https://example.com/playlist?list=1"})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["is_playlist"] is True
        assert len(body["videos"]) == 1


def test_repo_hygiene_no_personal_leaks() -> None:
    root = Path(__file__).resolve().parent.parent
    skip = {".git", ".venv", "__pycache__", ".pytest_cache"}
    forbidden = [re.compile(r"/home/[a-zA-Z0-9._-]+/"), re.compile(r"@gmail\.com", re.I)]
    for path in root.rglob("*"):
        if any(p in skip for p in path.parts) or path.is_dir() or path.name == "test_anyhola.py":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for pat in forbidden:
            assert not pat.search(text), f"Personal leak {pat.pattern} in {path}"
