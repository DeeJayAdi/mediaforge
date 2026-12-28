"""Formaty wyjściowe i budowanie poleceń FFmpeg."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Format:
    id: str
    label: str
    ext: str
    mime: str
    kind: str            # video | audio
    vcodec: str = ""
    acodec: str = ""


FORMATS = {f.id: f for f in [
    Format("mp4", "MP4 (H.264)", "mp4", "video/mp4", "video", "h264", "aac"),
    Format("mp4-hevc", "MP4 (H.265)", "mp4", "video/mp4", "video", "hevc", "aac"),
    Format("mkv", "MKV (H.264)", "mkv", "video/x-matroska", "video", "h264", "aac"),
    Format("mov", "MOV (H.264)", "mov", "video/quicktime", "video", "h264", "aac"),
    Format("webm", "WebM (VP9)", "webm", "video/webm", "video", "vp9", "opus"),
    Format("avi", "AVI (MPEG-4)", "avi", "video/x-msvideo", "video", "mpeg4", "mp3"),
    Format("gif", "GIF (bez dźwięku)", "gif", "image/gif", "video", "gif"),
    Format("mp3", "MP3", "mp3", "audio/mpeg", "audio", "", "mp3"),
    Format("m4a", "M4A (AAC)", "m4a", "audio/mp4", "audio", "", "aac"),
    Format("ogg", "OGG (Vorbis)", "ogg", "audio/ogg", "audio", "", "vorbis"),
    Format("opus", "Opus", "opus", "audio/ogg", "audio", "", "opus"),
    Format("flac", "FLAC (bezstratny)", "flac", "audio/flac", "audio", "", "flac"),
    Format("wav", "WAV (bez kompresji)", "wav", "audio/wav", "audio", "", "pcm"),
]}

QUALITIES = {"high": "Wysoka", "medium": "Średnia", "small": "Mały plik"}
RESOLUTIONS = (0, 2160, 1440, 1080, 720, 480)

_Q = {"high": 0, "medium": 1, "small": 2}
_CRF = {"h264": (18, 22, 28), "hevc": (21, 25, 31), "vp9": (26, 32, 40), "mpeg4": (3, 5, 9)}
_AUDIO_RATE = {
    "aac": ("256k", "160k", "96k"), "mp3": ("320k", "192k", "112k"),
    "opus": ("192k", "128k", "64k"), "vorbis": ("256k", "160k", "96k"),
}
_AUDIO_LIB = {"aac": "aac", "mp3": "libmp3lame", "opus": "libopus", "vorbis": "libvorbis",
              "flac": "flac", "pcm": "pcm_s16le"}

# Tylko prawdziwe kontenery multimedialne. Bez tego spreparowana playlista (HLS, concat)
# mogłaby kazać FFmpeg odczytać inne pliki albo adresy w sieci.
DEMUXERS = ("mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,flv,mpeg,mpegts,mpegvideo,m4v,h264,hevc,ivf,"
            "asf,rm,mxf,dv,gif,ogg,wav,w64,aiff,flac,mp3,aac,ac3,eac3,dts,amr,caf,au,ape,wv,tta")
SAFE_INPUT = ["-protocol_whitelist", "file", "-format_whitelist", DEMUXERS]


def available_for(info: dict) -> list[str]:
    return [f.id for f in FORMATS.values() if info.get(f.kind)]


def encoders_for(fmt: Format, gpu: dict | None) -> list[str]:
    """Kolejność prób: najpierw GPU (jeśli umie dany kodek), potem zawsze CPU."""
    if gpu and fmt.vcodec in gpu["codecs"]:
        return [gpu["kind"], "cpu"]
    return ["cpu"]


def _scale(limit: int) -> str:
    """Ogranicza krótszy bok (działa też dla filmów pionowych) i wymusza parzyste wymiary."""
    if not limit:
        return "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    return (f"scale=w='if(gte(iw,ih),-2,trunc(min({limit},iw)/2)*2)'"
            f":h='if(gte(iw,ih),trunc(min({limit},ih)/2)*2,-2)'")


def video_args(codec: str, encoder: str, q: int) -> list[str]:
    crf = str(_CRF[codec][q])
    if encoder == "nvidia":
        return ["-c:v", f"{codec}_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", crf, "-b:v", "0"]
    if encoder == "vaapi":
        return ["-c:v", f"{codec}_vaapi", "-rc_mode", "CQP", "-qp", crf]
    return {
        "h264": ["-c:v", "libx264", "-preset", "fast", "-crf", crf],
        "hevc": ["-c:v", "libx265", "-preset", "fast", "-crf", crf, "-x265-params", "log-level=error"],
        "vp9": ["-c:v", "libvpx-vp9", "-crf", crf, "-b:v", "0", "-deadline", "good",
                "-cpu-used", "4", "-row-mt", "1"],
        "mpeg4": ["-c:v", "mpeg4", "-q:v", crf],
    }[codec]


def build_command(src: str, dst: str, fmt: Format, quality: str, resolution: int,
                  info: dict, encoder: str, gpu: dict | None) -> list[str]:
    q = _Q[quality]
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
           "-progress", "pipe:1", "-stats_period", "0.5"]
    if encoder == "vaapi":
        cmd += ["-vaapi_device", gpu["device"]]
    cmd += [*SAFE_INPUT, "-i", src, "-map_metadata", "0", "-sn", "-dn"]

    if fmt.kind == "video":
        cmd += ["-map", f"0:{info['video_index']}"]
        if fmt.id == "gif":
            side = resolution or (720, 480, 320)[q]
            # Paleta liczona osobno dla każdej klatki, żeby długi film nie zajął całej pamięci.
            cmd += ["-filter_complex_threads", "1", "-vf",
                    f"fps={(15, 12, 8)[q]},{_scale(side)},split[a][b];"
                    "[a]palettegen=stats_mode=single[p];[b][p]paletteuse=new=1"]
        else:
            pixels = "format=nv12,hwupload" if encoder == "vaapi" else "format=yuv420p"
            cmd += ["-vf", f"{_scale(resolution)},{pixels}", *video_args(fmt.vcodec, encoder, q)]
            if fmt.vcodec == "hevc":
                cmd += ["-tag:v", "hvc1"]
    else:
        cmd += ["-vn"]

    if fmt.acodec and info.get("audio"):
        cmd += ["-map", f"0:{info['audio_index']}", "-c:a", _AUDIO_LIB[fmt.acodec]]
        if fmt.acodec in _AUDIO_RATE:
            cmd += ["-b:a", _AUDIO_RATE[fmt.acodec][q]]
            if info.get("channels", 2) > (6 if fmt.acodec == "aac" else 2):
                cmd += ["-ac", "2"]
    else:
        cmd += ["-an"]

    muxer = {"mp4": "mp4", "mkv": "matroska", "mov": "mov", "webm": "webm", "avi": "avi", "gif": "gif",
             "mp3": "mp3", "m4a": "ipod", "ogg": "ogg", "opus": "opus", "flac": "flac", "wav": "wav"}[fmt.ext]
    if muxer in ("mp4", "mov", "ipod"):
        cmd += ["-movflags", "+faststart"]
    if muxer == "wav":
        cmd += ["-rf64", "auto"]
    return [*cmd, "-max_muxing_queue_size", "4096", "-f", muxer, dst]
