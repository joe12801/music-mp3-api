"""视频接口测试：mock 掉真实下载，只验证契约与缓存行为。"""
from __future__ import annotations

import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.cache import CacheEntry
from app.video import VideoResult, parse_rate, normalize_height, video_format_selector

VID = "dQw4w9WgXcQ"
FAKE_INFO = {
    "id": VID,
    "title": "测试视频 - Test Video",
    "channel": "Test Channel",
    "duration": 213,
    "thumbnail": None,
    "webpage_url": f"https://www.youtube.com/watch?v={VID}",
    "description": "",
    "view_count": None,
    "upload_date": None,
}


def fake_video(tmp_path, *, height: int = 720, hit: bool = False) -> VideoResult:
    path = tmp_path / "fake.mp4"
    path.write_bytes(bytes(4096))
    entry = CacheEntry(
        key="fake-video-key",
        video_id=VID,
        bitrate=height,
        codec="mp4",
        filename="fake.mp4",
        size=path.stat().st_size,
        created_at=time.time(),
        last_access=time.time(),
        meta=dict(FAKE_INFO),
        kind="video",
    )
    return VideoResult(entry, dict(FAKE_INFO), hit, height, path)


@pytest.fixture
def client(tmp_path, monkeypatch):
    result = fake_video(tmp_path)
    monkeypatch.setattr(
        main.video_downloader,
        "get_video",
        lambda target, height=None, cb=None, ratelimit=None: replace(
            result, height=height or 720
        ),
    )
    monkeypatch.setattr(main, "probe", lambda target, settings: dict(FAKE_INFO))
    return TestClient(main.app)


def test_video_returns_mp4(client):
    r = client.get("/api/video", params={"video_id": VID})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("video/mp4")
    assert r.headers["x-cache"] == "MISS"
    assert r.headers["x-video-height"] == "720"
    assert r.headers["x-video-id"] == VID
    assert "video/" in r.headers["content-disposition"] or "inline" in r.headers["content-disposition"]
    assert len(r.content) == 4096


def test_video_supports_range(client):
    r = client.get("/api/video", params={"video_id": VID}, headers={"Range": "bytes=0-99"})
    assert r.status_code == 206
    assert len(r.content) == 100
    assert r.headers["content-range"].startswith("bytes 0-99/")


def test_video_attachment(client):
    r = client.get("/api/video", params={"video_id": VID, "download": "true"})
    assert r.status_code == 200
    assert r.headers["content-disposition"].startswith("attachment")


def test_video_info(client):
    r = client.get("/api/video/info", params={"video_id": VID, "height": 480})
    assert r.status_code == 200
    body = r.json()
    assert body["video"]["title"] == FAKE_INFO["title"]
    assert body["height"] == 480
    assert body["video_url"] == f"/api/video?video_id={VID}&height=480"
    assert body["download_url"].endswith("download=true")
    assert body["cache"]["hit"] is False
    assert 720 in body["qualities"]


def test_video_lookup_miss(client):
    r = client.get("/api/video/lookup", params={"video_id": "aaaaaaaaaaa", "height": 720})
    assert r.status_code == 200
    assert r.json()["hit"] is False


@pytest.mark.parametrize(
    "params,status",
    [
        ({}, 422),
        ({"height": 4320}, 422),
        ({"height": -1}, 422),
        ({"url": "https://evil.example.com/x"}, 422),
    ],
)
def test_video_invalid_requests(client, params, status):
    assert client.get("/api/video", params=params).status_code == status


def test_video_delete_cache(client):
    r = client.delete("/api/video/cache")
    assert r.status_code == 200
    assert "removed" in r.json()


def test_video_disabled(monkeypatch):
    monkeypatch.setattr(main, "settings", replace(main.settings, video_enabled=False))
    c = TestClient(main.app)
    r = c.get("/api/video", params={"video_id": VID})
    assert r.status_code == 404


def test_health_contains_video(client):
    body = client.get("/api/health").json()
    assert body["video"]["enabled"] is True
    assert body["video"]["codec"] == "mp4"
    assert "video_cache" in body
    assert body["config"]["video_max_height"] >= 360


def test_cache_stats_contains_video_block(client):
    body = client.get("/api/cache").json()
    assert "video" in body
    assert "video_entries" in body
    assert isinstance(body["video_entries"], list)


def test_video_job_flow(client):
    created = client.post("/api/video/jobs", json={"video_id": VID, "height": 480})
    assert created.status_code == 202
    job_id = created.json()["job_id"]

    detail = None
    for _ in range(80):
        detail = client.get(f"/api/video/jobs/{job_id}").json()
        if detail["status"] in {"done", "error"}:
            break
        time.sleep(0.05)
    assert detail["status"] == "done", detail
    assert detail["result"]["type"] == "video"
    assert detail["result"]["video_url"] == f"/api/video?video_id={VID}&height=480"
    assert detail["result"]["download_url"].endswith("download=true")

    r = client.get(f"/api/jobs/{job_id}/download")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("video/mp4")
    assert r.headers["content-disposition"].startswith("attachment")


def test_format_selector_prefers_h264():
    sel = video_format_selector(720)
    assert sel.split("/")[0] == "bv*[height<=720][ext=mp4][vcodec^=avc1]+ba[ext=m4a]"
    assert sel.endswith("/b")
    assert "[height<=720]" in video_format_selector(720)


def test_normalize_height():
    settings = main.settings
    assert normalize_height(None, settings) == settings.video_default_height
    assert normalize_height(480, settings) == 480
    assert normalize_height(1, settings) == 144
    assert normalize_height(99999, settings) == 2160


def test_parse_rate():
    assert parse_rate("4M") == 4 * 1024 * 1024
    assert parse_rate("500K") == 500 * 1024
    assert parse_rate("1G") == 1024 ** 3
    assert parse_rate("0") == 0
    assert parse_rate("") == 0
    assert parse_rate(None) == 0
    assert parse_rate("off") == 0
    assert parse_rate("abc") == 0


def test_background_job_carries_ratelimit(client):
    """后台预缓存任务要带上限速参数，普通任务不带。"""
    bg = client.post("/api/video/jobs", json={"video_id": VID, "height": 360, "background": True})
    assert bg.status_code == 202
    params = bg.json()["params"]
    assert params["type"] == "video"
    assert params["height"] == 360
    assert parse_rate(main.settings.video_bg_ratelimit) > 0
    assert params.get("ratelimit") == parse_rate(main.settings.video_bg_ratelimit)

    plain = client.post("/api/video/jobs", json={"video_id": VID, "height": 360})
    assert plain.status_code == 202
    assert "ratelimit" not in plain.json()["params"]
