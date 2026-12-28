"""Rozpoznawanie plików i wykrywanie GPU."""
import glob
import json
import logging
import subprocess

from .formats import SAFE_INPUT, video_args

log = logging.getLogger("mediaforge")


class NotMedia(Exception):
    pass


def probe(path: str) -> dict:
    cmd = ["ffprobe", "-v", "error", *SAFE_INPUT, "-show_format", "-show_streams", "-of", "json", path]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise NotMedia("Analiza pliku trwała zbyt długo.")
    if res.returncode:
        raise NotMedia("To nie jest plik wideo ani audio, który da się odczytać.")
    data = json.loads(res.stdout or b"{}")
    info: dict = {"video": False, "audio": False}
    for s in data.get("streams", []):
        cover = s.get("disposition", {}).get("attached_pic")
        if s.get("codec_type") == "video" and not cover and not info["video"]:
            info.update(video=True, video_index=s["index"], vcodec=s.get("codec_name"),
                        width=s.get("width"), height=s.get("height"))
        elif s.get("codec_type") == "audio" and not info["audio"]:
            info.update(audio=True, audio_index=s["index"], acodec=s.get("codec_name"),
                        channels=s.get("channels") or 2)
    if not info["video"] and not info["audio"]:
        raise NotMedia("W pliku nie ma obrazu ani dźwięku.")
    try:
        info["duration"] = float(data.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        info["duration"] = None
    return info


def _can_encode(codec: str, kind: str, device: str | None) -> bool:
    """Koduje kilka klatek naprawdę: sama obecność enkodera w FFmpeg nic nie mówi o karcie."""
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error"]
    if device:
        cmd += ["-vaapi_device", device]
    cmd += ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=10", "-frames:v", "5",
            "-vf", "format=nv12,hwupload" if device else "format=yuv420p",
            *video_args(codec, kind, 1), "-f", "null", "-"]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError) as e:
        log.info("Test %s/%s: %s", kind, codec, e)
        return False
    if res.returncode:
        log.info("Test %s/%s nieudany: %s", kind, codec, res.stderr.decode(errors="replace").strip()[-300:])
    return res.returncode == 0


def detect_gpu(mode: str) -> dict | None:
    candidates = []
    if mode in ("auto", "nvidia"):
        candidates.append(("nvidia", None, "NVIDIA"))
    if mode in ("auto", "vaapi"):
        candidates += [("vaapi", d, "VAAPI") for d in sorted(glob.glob("/dev/dri/renderD*"))]
    for kind, device, label in candidates:
        codecs = [c for c in ("h264", "hevc") if _can_encode(c, kind, device)]
        if codecs:
            log.info("GPU: %s %s, kodeki: %s", label, device or "", ", ".join(codecs))
            return {"kind": kind, "device": device, "label": label, "codecs": codecs}
    if mode != "off":
        log.warning("Nie znaleziono działającego GPU, konwersja pójdzie na CPU.")
    return None
