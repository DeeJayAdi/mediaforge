"""Kolejka konwersji, wznawianie po awarii i sprzątanie."""
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import media
from .config import Config
from .db import Database
from .formats import FORMATS, build_command, encoders_for

log = logging.getLogger("mediaforge")


class Interrupted(Exception):
    """Serwer się zamyka: zadanie wraca do kolejki bez straty próby."""


class Cancelled(Exception):
    """Użytkownik usunął zadanie."""


class Killed(Exception):
    """FFmpeg został zabity z zewnątrz (np. brak pamięci) albo zawisł. Warto spróbować ponownie."""


class Failed(Exception):
    """FFmpeg nie umie przetworzyć tego pliku."""


def fsync_path(path: Path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Engine:
    def __init__(self, cfg: Config, db: Database):
        self.cfg, self.db = cfg, db
        self.gpu: dict | None = None
        self.gpu_checked = False
        self._stop = threading.Event()
        self._wake = threading.Condition()
        self._cancelled: set[str] = set()
        self._threads: list[threading.Thread] = []

    # --- ścieżki ---
    def source(self, file_id: str) -> Path:
        return self.cfg.uploads / file_id

    def output(self, job: dict) -> Path:
        return self.cfg.outputs / f"{job['id']}.{FORMATS[job['format']].ext}"

    # --- cykl życia ---
    def recover(self):
        """Po starcie: dokończ to, co przerwała awaria."""
        self.db.run("UPDATE jobs SET status='failed', finished_at=?, expires_at=?, progress=NULL, error=? "
                    "WHERE status='running' AND attempts>=?",
                    time.time(), time.time() + self.cfg.retention,
                    f"Konwersja została przerwana {self.cfg.max_attempts} razy z rzędu.", self.cfg.max_attempts)
        n = self.db.run("UPDATE jobs SET status='queued', progress=NULL WHERE status='running'")
        if n:
            log.warning("Wznawiam po awarii: %d zadań wraca do kolejki", n)
        for f in self.db.all("SELECT * FROM files WHERE status='uploading' AND received=size"):
            self.finish_upload(f["id"])

    def start(self):
        self.recover()
        self._spawn(self._cleanup_loop, "cleanup")
        self._spawn(self._boot_workers, "gpu-probe")

    def _spawn(self, target, name):
        t = threading.Thread(target=target, name=name, daemon=True)
        self._threads.append(t)
        t.start()

    def _boot_workers(self):
        try:
            self.gpu = media.detect_gpu(self.cfg.gpu)
        except Exception:
            log.exception("Wykrywanie GPU nie powiodło się")
        self.gpu_checked = True
        for i in range(self.cfg.workers):
            self._spawn(self._worker_loop, f"worker-{i}")

    def stop(self):
        self._stop.set()
        self.wake()
        for t in list(self._threads):
            t.join(timeout=15)

    def wake(self):
        with self._wake:
            self._wake.notify_all()

    def cancel(self, job_id: str):
        self._cancelled.add(job_id)

    # --- przesłane pliki ---
    def finish_upload(self, file_id: str):
        now = time.time()
        try:
            info = media.probe(str(self.source(file_id)))
        except media.NotMedia as e:
            self.source(file_id).unlink(missing_ok=True)
            self.db.run("UPDATE files SET status='invalid', error=?, source_deleted=1, updated_at=?, expires_at=? "
                        "WHERE id=?", str(e), now, now + 86400, file_id)
            return
        self.db.run("UPDATE files SET status='ready', info=?, updated_at=?, expires_at=? WHERE id=?",
                    json.dumps(info), now, now + self.cfg.retention, file_id)

    # --- konwersja ---
    def _worker_loop(self):
        while not self._stop.is_set():
            try:
                job = self._claim()
                if job:
                    self._process(job)
                    continue
            except Exception:
                log.exception("Błąd w kolejce, próbuję dalej")
                self._stop.wait(2)
            with self._wake:
                if not self._stop.is_set():
                    self._wake.wait(timeout=2)

    def _claim(self) -> dict | None:
        rows = self.db.all(
            "UPDATE jobs SET status='running', attempts=attempts+1, progress=0, error=NULL WHERE id="
            "(SELECT id FROM jobs WHERE status='queued' ORDER BY created_at LIMIT 1) RETURNING *")
        return rows[0] if rows else None

    def _process(self, job: dict):
        jid, out = job["id"], self.output(job)
        part = out.with_name(out.name + ".part")
        try:
            encoder = self._convert(job, part)
            fsync_path(part)
            os.replace(part, out)          # gotowy plik pojawia się w całości albo wcale
            fsync_path(out.parent)
            now = time.time()
            saved = self.db.run(
                "UPDATE jobs SET status='done', progress=1, encoder=?, size=?, finished_at=?, expires_at=? "
                "WHERE id=? AND status='running'",
                encoder, out.stat().st_size, now, now + self.cfg.retention, jid)
            if not saved:                  # usunięte w ostatniej chwili
                out.unlink(missing_ok=True)
        except Interrupted:
            self.db.run("UPDATE jobs SET status='queued', attempts=attempts-1, progress=NULL WHERE id=?", jid)
        except Cancelled:
            pass
        except Killed as e:
            if job["attempts"] < self.cfg.max_attempts:
                log.warning("Zadanie %s: %s Ponawiam.", jid, e)
                self.db.run("UPDATE jobs SET status='queued', progress=NULL WHERE id=?", jid)
            else:
                self._fail(jid, str(e))
        except Failed as e:
            self._fail(jid, str(e))
        except Exception as e:
            log.exception("Zadanie %s", jid)
            self._fail(jid, f"Nieoczekiwany błąd: {e}")
        finally:
            part.unlink(missing_ok=True)
            self._cancelled.discard(jid)

    def _fail(self, jid: str, message: str):
        now = time.time()
        log.error("Zadanie %s nieudane: %s", jid, message)
        self.db.run("UPDATE jobs SET status='failed', progress=NULL, error=?, finished_at=?, expires_at=? WHERE id=?",
                    message[-600:], now, now + self.cfg.retention, jid)

    def _convert(self, job: dict, part: Path) -> str:
        file = self.db.one("SELECT * FROM files WHERE id=?", job["file_id"])
        if not file:
            raise Cancelled
        src = self.source(file["id"])
        if not src.exists():
            raise Failed("Plik źródłowy już nie istnieje.")
        if shutil.disk_usage(self.cfg.data_dir).free < self.cfg.min_free:
            raise Failed("Za mało miejsca na dysku.")
        info, fmt = json.loads(file["info"]), FORMATS[job["format"]]
        encoders = encoders_for(fmt, self.gpu)
        for encoder in encoders:
            cmd = build_command(str(src), str(part), fmt, job["quality"], job["resolution"], info, encoder, self.gpu)
            try:
                self._run(job["id"], cmd, info.get("duration"))
                media.probe(str(part))     # wynik musi dać się otworzyć
                return encoder
            except (Failed, Killed, media.NotMedia) as e:
                if encoder == encoders[-1]:
                    raise e if not isinstance(e, media.NotMedia) else Failed("FFmpeg utworzył uszkodzony plik.")
                log.warning("Zadanie %s: %s nie dał rady (%s), przechodzę na CPU", job["id"], encoder, e)
        raise AssertionError("nieosiągalne")

    def _run(self, jid: str, cmd: list[str], duration: float | None):
        state = {"time": 0.0, "moved": time.monotonic()}

        def read_progress(pipe):
            for raw in pipe:
                key, _, value = raw.decode(errors="replace").strip().partition("=")
                if key == "out_time_us" and value.lstrip("-").isdigit():
                    t = int(value) / 1e6
                    if t > state["time"]:
                        state.update(time=t, moved=time.monotonic())

        with tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err)
            reader = threading.Thread(target=read_progress, args=(proc.stdout,), daemon=True)
            reader.start()
            shown = -1.0
            try:
                while True:
                    try:
                        proc.wait(timeout=0.3)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    if self._stop.is_set():
                        raise Interrupted
                    if jid in self._cancelled:
                        raise Cancelled
                    if time.monotonic() - state["moved"] > self.cfg.stall_minutes * 60:
                        raise Killed("Konwersja stanęła w miejscu.")
                    progress = min(state["time"] / duration, 0.99) if duration else None
                    if progress is not None and progress - shown >= 0.01:
                        shown = progress
                        self.db.run("UPDATE jobs SET progress=? WHERE id=? AND status='running'", progress, jid)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                reader.join(timeout=5)
                proc.stdout.close()
            if proc.returncode < 0:
                raise Killed(f"FFmpeg został zatrzymany przez system (sygnał {-proc.returncode}).")
            if proc.returncode:
                err.seek(max(0, err.seek(0, 2) - 1000))
                raise Failed(err.read().decode(errors="replace").strip() or f"FFmpeg: kod {proc.returncode}")

    # --- usuwanie ---
    def delete_job(self, job: dict):
        if job["status"] == "running":
            self.cancel(job["id"])
        self.output(job).unlink(missing_ok=True)
        self.db.run("DELETE FROM jobs WHERE id=?", job["id"])

    def delete_file(self, file_id: str):
        for job in self.db.all("SELECT * FROM jobs WHERE file_id=?", file_id):
            self.delete_job(job)
        self.source(file_id).unlink(missing_ok=True)
        self.db.run("DELETE FROM files WHERE id=?", file_id)

    def cleanup(self):
        """Najpierw znika plik, potem wpis. Awaria pomiędzy nie zostawi śmieci na dysku."""
        now = time.time()
        for job in self.db.all("SELECT * FROM jobs WHERE status IN ('done','failed') AND expires_at<=?", now):
            self.delete_job(job)
        for f in self.db.all(
                "SELECT * FROM files WHERE source_deleted=0 AND expires_at<=? AND NOT EXISTS "
                "(SELECT 1 FROM jobs WHERE file_id=files.id AND status IN ('queued','running'))", now):
            self.source(f["id"]).unlink(missing_ok=True)
            self.db.run("UPDATE files SET source_deleted=1 WHERE id=?", f["id"])
        self.db.run("DELETE FROM files WHERE source_deleted=1 AND expires_at<=? AND NOT EXISTS "
                    "(SELECT 1 FROM jobs WHERE file_id=files.id)", now)
        for f in self.db.all("SELECT id FROM files WHERE status='uploading' AND updated_at<=?",
                             now - self.cfg.abandoned_upload_hours * 3600):
            self.delete_file(f["id"])
        self._remove_orphans(now)

    def _remove_orphans(self, now: float):
        known = {f["id"] for f in self.db.all("SELECT id FROM files")}
        known |= {j["id"] for j in self.db.all("SELECT id FROM jobs")}
        for folder in (self.cfg.uploads, self.cfg.outputs):
            for p in folder.iterdir():
                try:
                    if p.name.split(".")[0] not in known and now - p.stat().st_mtime > 3600:
                        p.unlink()
                except FileNotFoundError:
                    pass

    def _cleanup_loop(self):
        while not self._stop.is_set():
            try:
                self.cleanup()
            except Exception:
                log.exception("Sprzątanie nie powiodło się, spróbuję ponownie")
            self._stop.wait(self.cfg.cleanup_seconds)
