import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request

import pytest
from fastapi.testclient import TestClient

from mediaforge import media
from mediaforge.app import create_app
from mediaforge.config import Config
from mediaforge.formats import FORMATS, build_command


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *map(str, args)], check=True)


@pytest.fixture(scope="session")
def samples(tmp_path_factory):
    d = tmp_path_factory.mktemp("samples")
    # nieparzyste wymiary i dźwięk 5.1: typowe źródła błędów enkoderów
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=321x241:rate=15:duration=2", "-f", "lavfi", "-i",
           "sine=duration=2", "-ac", "6", "-pix_fmt", "yuv444p", d / "film.mkv")
    ffmpeg("-f", "lavfi", "-i", "sine=duration=2", d / "ton.wav")
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=40", "-preset", "ultrafast", d / "long.mp4")
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=10:duration=1", d / "pion.mp4")
    return d


@pytest.fixture
def cfg(tmp_path):
    return Config(data_dir=tmp_path / "data", gpu="off", min_free_gb=0.01, cleanup_seconds=0.2)


@pytest.fixture
def client(cfg):
    with TestClient(create_app(cfg)) as c:
        yield c


def send(c, path, name=None, chunk=300_000):
    data = path.read_bytes()
    fid = c.post("/api/uploads", json={"name": name or path.name, "size": len(data)}).json()["id"]
    for i in range(0, len(data), chunk):
        r = c.patch(f"/api/uploads/{fid}?offset={i}", content=data[i:i + chunk])
        assert r.status_code == 200, r.text
    return fid


def file_state(c, fid):
    return next((f for f in c.get("/api/state").json()["files"] if f["id"] == fid), None)


def wait_job(c, fid, jid, statuses=("done", "failed"), timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        job = next(j for j in file_state(c, fid)["jobs"] if j["id"] == jid)
        if job["status"] in statuses:
            return job
        time.sleep(0.05)
    raise AssertionError(f"timeout, ostatni stan: {job}")


@pytest.mark.parametrize("fmt", FORMATS)
def test_every_format(client, samples, tmp_path, fmt):
    fid = send(client, samples / "film.mkv", "Zażółć film.mkv")
    jid = client.post(f"/api/files/{fid}/jobs", json={"format": fmt}).json()["id"]
    job = wait_job(client, fid, jid)
    assert job["status"] == "done", job["error"]
    assert 6.9 < (job["expires_at"] - time.time()) / 86400 <= 7
    r = client.get(f"/api/jobs/{jid}/download")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    out = tmp_path / f"o.{FORMATS[fmt].ext}"
    out.write_bytes(r.content)
    info = media.probe(str(out))
    assert info["video"] == (FORMATS[fmt].kind == "video")
    assert info["audio"] == (fmt != "gif")
    assert info["duration"] == pytest.approx(2, abs=0.3)


def test_portrait_resolution(client, samples):
    fid = send(client, samples / "pion.mp4")
    jid = client.post(f"/api/files/{fid}/jobs", json={"format": "mp4", "resolution": 480}).json()["id"]
    job = wait_job(client, fid, jid)
    info = media.probe(str(client.app.state.engine.output(job)))
    assert info["width"] == 480 and info["height"] in (852, 853, 854)


def test_audio_offers_only_audio(client, samples):
    fid = send(client, samples / "ton.wav")
    assert "mp3" in file_state(client, fid)["formats"] and "mp4" not in file_state(client, fid)["formats"]
    assert client.post(f"/api/files/{fid}/jobs", json={"format": "mp4"}).status_code == 422


def test_rejects_non_media_and_playlists(client, tmp_path, samples):
    evil = tmp_path / "x.m3u8"
    evil.write_text(f"#EXTM3U\n#EXTINF:2,\nfile://{samples}/film.mkv\n#EXT-X-ENDLIST\n")
    concat = tmp_path / "x.mp4"
    concat.write_text(f"ffconcat version 1.0\nfile '{samples}/film.mkv'\n")
    for p in (evil, concat):
        f = file_state(client, send(client, p))
        assert f["status"] == "invalid" and not client.app.state.engine.source(f["id"]).exists()


def test_upload_resumes_from_committed_offset(client, samples):
    data = (samples / "film.mkv").read_bytes()
    fid = client.post("/api/uploads", json={"name": "a.mkv", "size": len(data)}).json()["id"]
    client.patch(f"/api/uploads/{fid}?offset=0", content=data[:1000])
    with open(client.app.state.engine.source(fid), "ab") as f:
        f.write(b"smieci po awarii")
    r = client.patch(f"/api/uploads/{fid}?offset=0", content=data[:1000])
    assert r.status_code == 409 and r.json()["received"] == 1000
    client.patch(f"/api/uploads/{fid}?offset=1000", content=data[1000:])
    assert client.app.state.engine.source(fid).read_bytes() == data
    assert file_state(client, fid)["status"] == "ready"


def test_expiry(client, cfg, samples):
    fid = send(client, samples / "ton.wav")
    jid = client.post(f"/api/files/{fid}/jobs", json={"format": "mp3"}).json()["id"]
    job = wait_job(client, fid, jid)
    db, engine = client.app.state.db, client.app.state.engine
    db.run("UPDATE files SET expires_at=?", time.time() - 1)
    time.sleep(0.6)
    assert not engine.source(fid).exists()                              # oryginał wygasł
    assert client.get(f"/api/jobs/{jid}/download").status_code == 200   # wynik ma własne 7 dni
    db.run("UPDATE jobs SET expires_at=?", time.time() - 1)
    assert client.get(f"/api/jobs/{jid}/download").status_code == 410
    time.sleep(0.6)
    assert not engine.output(job).exists() and file_state(client, fid) is None


def test_cancel_running(client, samples):
    fid = send(client, samples / "long.mp4", chunk=8_000_000)
    jid = client.post(f"/api/files/{fid}/jobs", json={"format": "webm"}).json()["id"]
    wait_job(client, fid, jid, ("running",))
    time.sleep(0.5)
    assert client.delete(f"/api/files/{fid}").status_code == 204
    time.sleep(1)
    assert not any(client.app.state.engine.cfg.outputs.iterdir())
    assert not any(client.app.state.engine.cfg.uploads.iterdir())


def test_broken_gpu_falls_back_to_cpu(client, samples):
    client.app.state.engine.gpu = {"kind": "nvidia", "device": None, "label": "NVIDIA", "codecs": ["h264"]}
    fid = send(client, samples / "film.mkv")
    jid = client.post(f"/api/files/{fid}/jobs", json={"format": "mp4"}).json()["id"]
    job = wait_job(client, fid, jid)
    assert (job["status"], job["encoder"]) == ("done", "cpu")


def test_gpu_commands():
    info = {"video": True, "video_index": 0, "audio": False}
    gpu = {"device": "/dev/dri/renderD128"}
    nv = build_command("a", "b", FORMATS["mp4"], "medium", 0, info, "nvidia", gpu)
    va = build_command("a", "b", FORMATS["mp4-hevc"], "medium", 720, info, "vaapi", gpu)
    assert "h264_nvenc" in nv
    assert "hevc_vaapi" in va and va.index("-vaapi_device") < va.index("-i")


def test_full_disk_and_limits(cfg):
    cfg.min_free_gb = 10**9
    with TestClient(create_app(cfg)) as c:
        assert c.post("/api/uploads", json={"name": "a", "size": 5}).status_code == 507
        assert c.post("/api/uploads", json={"name": "a", "size": 10**14}).status_code == 413


# --- awarie: prawdziwy proces, prawdziwe SIGKILL ---
class Server:
    def __init__(self, data):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.env = {**os.environ, "DATA_DIR": str(data), "PORT": str(self.port), "GPU": "off", "MIN_FREE_GB": "0.01"}

    def start(self):
        self.proc = subprocess.Popen([sys.executable, "-m", "mediaforge"], env=self.env, start_new_session=True)
        for _ in range(100):
            try:
                return self.call("GET", "/healthz")
            except OSError:
                time.sleep(0.1)
        raise AssertionError("serwer nie wstał")

    def kill(self):     # cała grupa, tak jak przy śmierci kontenera
        os.killpg(self.proc.pid, signal.SIGKILL)
        self.proc.wait()

    def call(self, method, path, body=None, raw=None):
        data = raw if raw is not None else json.dumps(body).encode() if body else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data, method=method,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=20) as r:
            return json.loads(r.read() or b"null")

    def job(self):
        return self.call("GET", "/api/state")["files"][0]["jobs"][0]

    def wait(self, cond, timeout=90):
        end = time.time() + timeout
        while time.time() < end:
            j = self.job()
            if cond(j):
                return j
            time.sleep(0.1)
        raise AssertionError(j)


@pytest.fixture
def server(tmp_path, samples):
    s = Server(tmp_path / "data")
    s.start()
    data = (samples / "long.mp4").read_bytes()
    fid = s.call("POST", "/api/uploads", {"name": "long.mp4", "size": len(data)})["id"]
    half = len(data) // 2
    s.call("PATCH", f"/api/uploads/{fid}?offset=0", raw=data[:half])
    s.kill()                                                # awaria w połowie przesyłania
    s.start()
    assert s.call("GET", f"/api/uploads/{fid}")["received"] == half
    s.call("PATCH", f"/api/uploads/{fid}?offset={half}", raw=data[half:])
    s.call("POST", f"/api/files/{fid}/jobs", {"format": "mp4", "resolution": 480})
    s.wait(lambda j: j["status"] == "running" and j["progress"] > 0.02)
    yield s
    s.kill()


def test_crash_then_resume(server, tmp_path):
    server.kill()
    server.start()
    job = server.wait(lambda j: j["status"] in ("done", "failed"))
    assert job["status"] == "done" and job["attempts"] == 2
    assert [p.suffix for p in (tmp_path / "data/outputs").iterdir()] == [".mp4"]


def test_crash_loop_gives_up(server):
    for _ in range(2):
        server.kill()
        server.start()
        server.wait(lambda j: j["status"] == "running" and j["progress"] > 0.02)
    server.kill()
    server.start()
    assert "przerwana 3 razy" in server.wait(lambda j: j["status"] == "failed")["error"]


def test_clean_shutdown_does_not_use_attempt(server):
    server.proc.terminate()
    server.proc.wait(timeout=20)
    server.start()
    assert server.wait(lambda j: j["status"] == "done")["attempts"] == 1


def test_second_instance_refused(server, tmp_path):
    other = Server(tmp_path / "data")
    r = subprocess.run([sys.executable, "-m", "mediaforge"], env=other.env, capture_output=True, timeout=20)
    assert r.returncode and b"Inna instancja" in r.stderr
