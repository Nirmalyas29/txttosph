"""End-to-end through the HTTP API with the three external services mocked."""
import io
import json
import struct
import time
import wave

import httpx
import pytest
from fastapi.testclient import TestClient

import main
import providers

PASS = {"x-passcode": "test-pass"}


def _tone_wav(ms=1500, freq=200):
    import math
    sr = 24000
    n = int(sr * ms / 1000)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(b"".join(struct.pack("<h", int(9000 * math.sin(2 * math.pi * freq * i / sr))) for i in range(n)))
    return buf.getvalue()


def _png():
    import subprocess, tempfile, os
    p = tempfile.mktemp(suffix=".jpg")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=720x1280:d=1", "-frames:v", "1", p], check=True)
    data = open(p, "rb").read()
    os.remove(p)
    return data


class FakeBackend:
    def __init__(self, fail_images=False):
        self.fail_images = fail_images
        self.tts_calls = []
        self.image_calls = 0
        self.jpeg = _png()

    def post(self, url, headers=None, json=None, timeout=None):
        if "bodhan.ai/v1/audio/speech" in url:
            self.tts_calls.append((json["voice"], json["input"]))
            return httpx.Response(200, content=_tone_wav(), request=httpx.Request("POST", url))
        if "generativelanguage" in url:
            prompt = json["contents"][0]["parts"][0]["text"]
            if "creative director" in prompt:
                body = {"tone": "comedy", "characters": "Raju: tall boy, red shirt. Monu: short boy, blue cap.", "setting": "Kolkata tea stall"}
            else:
                body = {"romanized_text": "Arre bhai kya hua", "emotion": "excited", "sfx_cue": "rimshot",
                        "scene_prompts": ["wide shot of two boys at a tea stall", "close up of Raju laughing", "Monu shrugging"]}
            payload = {"candidates": [{"content": {"parts": [{"text": __import__("json").dumps(body)}]}}]}
            return httpx.Response(200, json=payload, request=httpx.Request("POST", url))
        raise AssertionError(f"unexpected POST {url}")

    def get(self, url, headers=None, timeout=None):
        assert "pollinations" in url
        self.image_calls += 1
        if self.fail_images:
            return httpx.Response(500, request=httpx.Request("GET", url))
        return httpx.Response(200, content=self.jpeg, request=httpx.Request("GET", url))


@pytest.fixture(autouse=True)
def fast_env(monkeypatch):
    monkeypatch.setattr(providers, "GEMINI_API_KEY", "k")
    monkeypatch.setattr(time, "sleep", lambda *_: None)


@pytest.fixture
def api():
    with TestClient(main.app) as c:
        yield c


def _install(monkeypatch, backend):
    import pipeline
    real = httpx.Client

    class Wrapper:
        def __init__(self, *a, **k): pass
        def __enter__(self): return backend
        def __exit__(self, *a): return False
    monkeypatch.setattr(pipeline.httpx, "Client", Wrapper)


def _wait(api, job_id, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        s = api.get(f"/api/status/{job_id}").json()
        if s["status"] in ("completed", "failed"):
            return s
        real_sleep(0.2)
    raise AssertionError("job timed out")


real_sleep = time.sleep.__wrapped__ if hasattr(time.sleep, "__wrapped__") else None
import threading
_ev = threading.Event()
real_sleep = lambda s: _ev.wait(s)


SCRIPT = "Raju: Arre bhai kya hua?\nMonu: Kuch nahi yaar.\nRaju: Phir ro kyun raha hai?\nMonu: Pyaaz kat raha tha.".encode()


def _post(api, **form):
    data = {"target_lang": "hi", "voice": "Amit", "mode": "already_translated", "preview": "true", "reel_tone": "comedy"}
    data.update(form)
    return api.post("/api/create-job", headers=PASS, data=data, files={"book": ("script.txt", SCRIPT, "text/plain")})


def test_health_and_presets(api):
    assert api.get("/").json()["status"] == "ok"
    p = api.get("/api/presets").json()
    assert {"gasp", "sad_trombone"} <= set(p["sfx_cues"]) and "lofi" in p["music_presets"] and p["tones"][0]["id"] == "auto"


def test_auth_required_and_unconfigured_is_503(api, monkeypatch):
    r = api.post("/api/create-job", headers={"x-passcode": "wrong"}, files={"book": ("a.txt", b"hi", "text/plain")})
    assert r.status_code == 401
    monkeypatch.setattr(main, "TEAM_PASSCODE", "")
    r = api.post("/api/create-job", headers=PASS, files={"book": ("a.txt", b"hi", "text/plain")})
    assert r.status_code == 503


def test_bad_upload_rejected(api):
    r = api.post("/api/create-job", headers=PASS, files={"book": ("evil.exe", b"MZ", "application/octet-stream")})
    assert r.status_code == 400
    r = api.post("/api/create-job", headers=PASS, files={"book": ("empty.txt", b"", "text/plain")})
    assert r.status_code == 400


def test_audio_job_full_flow_without_uploaded_bgm(api, monkeypatch):
    be = FakeBackend(); _install(monkeypatch, be)
    r = _post(api)  # no bgm file at all: built-in royalty-free music is used
    assert r.status_code == 200
    s = _wait(api, r.json()["job_id"])
    assert s["status"] == "completed", s
    assert s["tone"] == "comedy" and s["music"] == "uplift" and s["has_srt"] and s["output_format"] == "audio"
    assert set(s["speakers"]) == {"Raju", "Monu"}
    assert "file" not in s and "srt_file" not in s and "input_paths" not in s  # no server paths leak
    # dialogue: the two speakers got different voices, the chosen voice is first
    assert [v for v, _ in be.tts_calls][:2] == ["Amit", "Kavya"]
    dl = api.get(f"/api/download/{r.json()['job_id']}")
    assert dl.status_code == 200 and dl.headers["content-type"] == "audio/mpeg" and len(dl.content) > 5000
    srt = api.get(f"/api/download-srt/{r.json()['job_id']}")
    assert srt.status_code == 200 and "Arre bhai" in srt.text


def test_video_job_survives_every_image_failing(api, monkeypatch):
    be = FakeBackend(fail_images=True); _install(monkeypatch, be)
    r = _post(api, output_format="video")
    s = _wait(api, r.json()["job_id"], timeout=240)
    assert s["status"] == "completed", s
    assert s["output_format"] == "video" and s["warnings"] and "reused an earlier frame" in s["warnings"][0]
    dl = api.get(f"/api/download/{r.json()['job_id']}")
    assert dl.headers["content-type"] == "video/mp4" and len(dl.content) > 20000


def test_video_job_with_images_and_uploaded_bgm(api, monkeypatch):
    be = FakeBackend(); _install(monkeypatch, be)
    import sound, io as _io
    from pydub.generators import Sine
    buf = _io.BytesIO(); Sine(220).to_audio_segment(3000).export(buf, format="mp3")
    r = api.post("/api/create-job", headers=PASS,
                 data={"target_lang": "hi", "voice": "Amit", "preview": "true", "output_format": "video", "reel_tone": "auto"},
                 files={"book": ("s.txt", SCRIPT, "text/plain"), "bgm": ("m.mp3", buf.getvalue(), "audio/mpeg")})
    s = _wait(api, r.json()["job_id"], timeout=240)
    assert s["status"] == "completed", s
    assert s["music"] == "uploaded" and s["tone"] == "comedy" and not s.get("warnings") and be.image_calls >= 2


def test_cancel_and_delete(api, monkeypatch):
    be = FakeBackend(); _install(monkeypatch, be)
    r = _post(api, preview="false")
    jid = r.json()["job_id"]
    assert api.delete(f"/api/jobs/{jid}", headers=PASS).status_code == 200
    s = _wait(api, jid)
    assert s["status"] in ("failed", "completed")
    if s["status"] == "failed":
        assert "Cancelled" in s["error"]
    assert api.delete(f"/api/jobs/{jid}", headers=PASS).json() == {"deleted": True}
    assert api.get(f"/api/status/{jid}").status_code == 404
    assert api.delete(f"/api/jobs/{jid}").status_code in (401, 422)


def test_provider_failure_gives_readable_error(api, monkeypatch):
    be = FakeBackend(); _install(monkeypatch, be)
    orig = be.post
    def boom(url, **kw):
        if "audio/speech" in url:
            return httpx.Response(401, request=httpx.Request("POST", url))
        return orig(url, **kw)
    be.post = boom
    r = _post(api)
    s = _wait(api, r.json()["job_id"])
    assert s["status"] == "failed" and "api.bodhan.ai" in s["error"] and "401" in s["error"]
