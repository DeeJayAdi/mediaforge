"""Ustawienia czytane ze zmiennych środowiskowych."""
import os
from dataclasses import dataclass, field
from pathlib import Path


def _num(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise SystemExit(f"{name} musi być liczbą, a jest: {raw!r}")


@dataclass
class Config:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("DATA_DIR") or "/mnt/data/mediaforge"))
    retention_days: float = field(default_factory=lambda: _num("RETENTION_DAYS", 7))
    max_upload_gb: float = field(default_factory=lambda: _num("MAX_UPLOAD_GB", 20))
    min_free_gb: float = field(default_factory=lambda: _num("MIN_FREE_GB", 1))
    workers: int = field(default_factory=lambda: int(_num("WORKERS", 1)))
    max_attempts: int = field(default_factory=lambda: int(_num("MAX_ATTEMPTS", 3)))
    stall_minutes: float = field(default_factory=lambda: _num("STALL_MINUTES", 30))
    gpu: str = field(default_factory=lambda: os.environ.get("GPU", "auto").strip().lower() or "auto")
    cleanup_seconds: float = 60
    abandoned_upload_hours: float = 24

    def __post_init__(self):
        if self.gpu not in ("auto", "nvidia", "vaapi", "off"):
            raise SystemExit("GPU musi mieć wartość: auto, nvidia, vaapi albo off")
        if self.retention_days <= 0 or self.workers < 1 or self.max_attempts < 1:
            raise SystemExit("RETENTION_DAYS, WORKERS i MAX_ATTEMPTS muszą być większe od zera")

    @property
    def uploads(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def outputs(self) -> Path:
        return self.data_dir / "outputs"

    @property
    def retention(self) -> float:
        return self.retention_days * 86400

    @property
    def max_upload(self) -> int:
        return int(self.max_upload_gb * 1024**3)

    @property
    def min_free(self) -> int:
        return int(self.min_free_gb * 1024**3)
