"""API i panel WWW."""
import asyncio
import fcntl
import json
import logging
import os
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import Config
from .db import Database
from .formats import FORMATS, QUALITIES, RESOLUTIONS, available_for
from .worker import Engine

log = logging.getLogger("mediaforge")
STATIC = Path(__file__).parent / "static"
MAX_CHUNK = 32 * 1024 * 1024


class NewUpload(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0)


class NewJob(BaseModel):
    format: str
    quality: str = "medium"
    resolution: int = 0


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or Config()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg.uploads.mkdir(parents=True, exist_ok=True)
        cfg.outputs.mkdir(parents=True, exist_ok=True)
        # Dwa kontenery na jednym wolumenie psułyby sobie nawzajem kolejkę.
        lock = open(cfg.data_dir / ".lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"Inna instancja mediaforge używa już katalogu {cfg.data_dir}")
        except OSError as e:
            log.warning("Ten wolumen nie obsługuje blokad (%s). Uruchamiaj tylko jedną instancję.", e)
        db = Database(cfg.data_dir / "mediaforge.db")
        engine = Engine(cfg, db)
        app.state.db, app.state.engine = db, engine
        await run_in_threadpool(engine.start)
        try:
            yield
        finally:
            await run_in_threadpool(engine.stop)
            db.close()
            lock.close()

    app = FastAPI(title="mediaforge", lifespan=lifespan, docs_url="/api/docs", redoc_url=None)
    upload_locks: dict[str, asyncio.Lock] = {}

    def get_file(file_id: str) -> dict:
        f = app.state.db.one("SELECT * FROM files WHERE id=?", file_id)
        if not f:
            raise HTTPException(404, "Nie ma takiego pliku.")
        return f

    def get_job(job_id: str) -> dict:
        j = app.state.db.one("SELECT * FROM jobs WHERE id=?", job_id)
        if not j:
            raise HTTPException(404, "Nie ma takiej konwersji.")
        return j

    @app.get("/healthz")
    def healthz():
        app.state.db.one("SELECT 1")
        return {"ok": True}

    @app.get("/api/config")
    def config():
        return {
            "formats": [{"id": f.id, "label": f.label, "kind": f.kind} for f in FORMATS.values()],
            "qualities": QUALITIES, "resolutions": RESOLUTIONS,
            "retention_days": cfg.retention_days, "max_upload": cfg.max_upload,
        }

    @app.get("/api/state")
    def state():
        db, engine, now = app.state.db, app.state.engine, time.time()
        jobs: dict[str, list] = {}
        for j in db.all("SELECT * FROM jobs ORDER BY created_at DESC"):
            jobs.setdefault(j["file_id"], []).append(j)
        files = []
        for f in db.all("SELECT * FROM files ORDER BY created_at DESC"):
            f["info"] = json.loads(f["info"]) if f["info"] else None
            f["source_available"] = f["status"] == "ready" and not f["source_deleted"] and f["expires_at"] > now
            f["formats"] = available_for(f["info"]) if f["source_available"] else []
            f["jobs"] = jobs.get(f["id"], [])
            files.append(f)
        return {"now": now, "files": files, "free": shutil.disk_usage(cfg.data_dir).free,
                "gpu": engine.gpu and engine.gpu["label"], "gpu_checked": engine.gpu_checked}

    # --- przesyłanie w kawałkach, z możliwością wznowienia ---
    @app.post("/api/uploads", status_code=201)
    def start_upload(body: NewUpload):
        if body.size > cfg.max_upload:
            raise HTTPException(413, f"Plik jest za duży. Limit to {cfg.max_upload_gb:g} GB.")
        pending = app.state.db.one(
            "SELECT COALESCE(SUM(size-received),0) AS n FROM files WHERE status='uploading'")["n"]
        if shutil.disk_usage(cfg.data_dir).free - pending - body.size < cfg.min_free:
            raise HTTPException(507, "Na serwerze jest za mało miejsca na ten plik.")
        file_id, now = uuid.uuid4().hex, time.time()
        name = body.name.replace("\\", "/").rsplit("/", 1)[-1] or "plik"
        name = "".join(c for c in name if c.isprintable()) or "plik"
        app.state.engine.source(file_id).touch()
        app.state.db.run("INSERT INTO files (id,name,size,status,created_at,updated_at) VALUES (?,?,?,'uploading',?,?)",
                         file_id, name, body.size, now, now)
        return {"id": file_id, "received": 0}

    @app.get("/api/uploads/{file_id}")
    def upload_status(file_id: str):
        f = get_file(file_id)
        return {"id": f["id"], "received": f["received"], "size": f["size"], "status": f["status"]}

    @app.patch("/api/uploads/{file_id}")
    async def upload_chunk(file_id: str, offset: int, request: Request):
        chunk = bytearray()
        async for part in request.stream():
            chunk += part
            if len(chunk) > MAX_CHUNK:
                raise HTTPException(413, "Kawałek pliku jest za duży.")
        lock = upload_locks.setdefault(file_id, asyncio.Lock())
        async with lock:
            f = await run_in_threadpool(get_file, file_id)
            if f["status"] != "uploading" or offset != f["received"]:
                return JSONResponse({"received": f["received"], "status": f["status"]}, 409)
            if not chunk or offset + len(chunk) > f["size"]:
                raise HTTPException(400, "Nieprawidłowy rozmiar kawałka.")
            await run_in_threadpool(_write_chunk, app, f, offset, chunk)
        received = offset + len(chunk)
        if received == f["size"]:
            await run_in_threadpool(app.state.engine.finish_upload, file_id)
            upload_locks.pop(file_id, None)
        return {"received": received, "status": get_file(file_id)["status"]}

    # --- konwersje ---
    @app.post("/api/files/{file_id}/jobs", status_code=201)
    def add_job(file_id: str, body: NewJob):
        f = get_file(file_id)
        if f["status"] != "ready" or f["source_deleted"] or f["expires_at"] <= time.time():
            raise HTTPException(409, "Plik źródłowy nie jest już dostępny.")
        if body.format not in available_for(json.loads(f["info"])):
            raise HTTPException(422, "Tego pliku nie da się zapisać w tym formacie.")
        if body.quality not in QUALITIES or body.resolution not in RESOLUTIONS:
            raise HTTPException(422, "Nieznana jakość albo rozdzielczość.")
        job_id = uuid.uuid4().hex
        app.state.db.run("INSERT INTO jobs (id,file_id,format,quality,resolution,status,created_at) "
                         "VALUES (?,?,?,?,?,'queued',?)",
                         job_id, file_id, body.format, body.quality, body.resolution, time.time())
        app.state.engine.wake()
        return {"id": job_id}

    @app.get("/api/jobs/{job_id}/download")
    def download(job_id: str):
        j = get_job(job_id)
        path = app.state.engine.output(j)
        if j["status"] != "done":
            raise HTTPException(409, "Konwersja nie jest jeszcze gotowa.")
        if j["expires_at"] <= time.time() or not path.exists():
            raise HTTPException(410, "Ten plik już wygasł.")
        fmt = FORMATS[j["format"]]
        stem = os.path.splitext(get_file(j["file_id"])["name"])[0] or "plik"
        return FileResponse(path, media_type=fmt.mime, filename=f"{stem}.{fmt.ext}")

    @app.delete("/api/jobs/{job_id}", status_code=204)
    def delete_job(job_id: str):
        app.state.engine.delete_job(get_job(job_id))

    @app.delete("/api/files/{file_id}", status_code=204)
    def delete_file(file_id: str):
        get_file(file_id)
        app.state.engine.delete_file(file_id)

    app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
    return app


def _write_chunk(app: FastAPI, f: dict, offset: int, chunk: bytes):
    """Najpierw dane na dysk, dopiero potem licznik w bazie. Po awarii licznik nigdy nie kłamie."""
    with open(app.state.engine.source(f["id"]), "r+b") as out:
        out.truncate(offset)
        out.seek(offset)
        out.write(chunk)
        out.flush()
        os.fsync(out.fileno())
    app.state.db.run("UPDATE files SET received=?, updated_at=? WHERE id=?",
                     offset + len(chunk), time.time(), f["id"])
