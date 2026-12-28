"""Test gotowego obrazu: python tests/smoke_container.py OBRAZ (wymaga Dockera, tylko biblioteka standardowa)."""
import json
import subprocess
import sys
import tempfile
import time
import urllib.request

IMAGE, NAME, URL = sys.argv[1], "mediaforge-smoke", "http://127.0.0.1:18080"


def docker(*args, **kw):
    return subprocess.run(["docker", *args], check=True, capture_output=True, **kw).stdout


def call(method, path, body=None, raw=None):
    data = raw if raw is not None else json.dumps(body).encode() if body else None
    req = urllib.request.Request(URL + path, data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        content = r.read()
        return content if path.endswith("/download") else json.loads(content or b"null")


def until(cond, what, timeout=180):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if value := cond():
                return value
        except OSError:
            pass
        time.sleep(0.3)
    raise SystemExit(f"TIMEOUT: {what}\n{subprocess.run(['docker', 'logs', NAME], capture_output=True)}")


job = lambda: call("GET", "/api/state")["files"][0]["jobs"][0]
subprocess.run(["docker", "rm", "-f", NAME], capture_output=True)
host = tempfile.mkdtemp()
try:
    encoders = docker("run", "--rm", IMAGE, "ffmpeg", "-hide_banner", "-encoders").decode()
    for name in ("h264_nvenc", "hevc_nvenc", "h264_vaapi", "libx264", "libx265", "libvpx-vp9", "libopus", "libmp3lame"):
        assert name in encoders, f"brak enkodera {name}"
    docker("run", "-d", "--name", NAME, "-p", "18080:8080", "-v", f"{host}:/mnt/data/mediaforge", IMAGE)
    until(lambda: call("GET", "/healthz"), "start")
    owner = docker("exec", NAME, "stat", "-c", "%u", "/mnt/data/mediaforge/mediaforge.db").decode().strip()
    assert owner == "1000", f"aplikacja działa jako uid {owner}"

    # Przez plik, nie przez potok: MKV z potoku nie ma zapisanej długości, więc nie byłoby postępu w procentach.
    film = docker("exec", NAME, "sh", "-c",
                  "ffmpeg -loglevel error -f lavfi -i testsrc2=size=1920x1080:rate=30:duration=60 "
                  "-preset ultrafast /tmp/film.mkv && cat /tmp/film.mkv && rm /tmp/film.mkv")
    fid = call("POST", "/api/uploads", {"name": "film.mkv", "size": len(film)})["id"]
    for i in range(0, len(film), 8 << 20):
        call("PATCH", f"/api/uploads/{fid}?offset={i}", raw=film[i:i + (8 << 20)])
    call("POST", f"/api/files/{fid}/jobs", {"format": "mp4"})
    until(lambda: job()["status"] == "running" and job()["progress"] > 0.02, "start konwersji")

    docker("kill", "-s", "KILL", NAME)
    docker("start", NAME)
    j = until(lambda: job()["status"] in ("done", "failed") and job(), "wznowienie po awarii", 400)
    assert j["status"] == "done" and j["attempts"] == 2, j
    assert call("GET", f"/api/jobs/{j['id']}/download")[4:8] == b"ftyp"
    until(lambda: docker("inspect", "-f", "{{.State.Health.Status}}", NAME).strip() == b"healthy", "healthcheck", 90)
    print("OK: konwersja, wznowienie po SIGKILL, healthcheck, uid 1000")
finally:
    subprocess.run(["docker", "rm", "-f", NAME], capture_output=True)
