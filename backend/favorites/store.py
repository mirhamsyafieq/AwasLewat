"""Penyimpanan rute favorit di SQLite (modul `sqlite3` bawaan Python).

Belum ada sistem akun, jadi favorit dikelompokkan per perangkat (`device_id`,
UUID yang dibuat aplikasi saat pertama kali dibuka). Yang disimpan hanya titik
awal dan tujuan, bukan hasil rutenya: lalu lintas, tarif pagi, dan kepadatan
berubah tiap jam, jadi rute selalu dihitung ulang saat favorit dibuka.

Setiap operasi membuka koneksi sendiri. Endpoint FastAPI yang memakai store ini
berjalan di thread pool, dan koneksi `sqlite3` tidak boleh dipakai bersama
antar-thread.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

# Batas favorit per perangkat, supaya satu klien tidak bisa memenuhi database.
MAX_FAVORITES_PER_DEVICE = 50

# Dua titik dianggap sama bila selisih lat dan lon-nya di bawah ini (~1 meter).
SAME_POINT_TOLERANCE_DEG = 1e-5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS favorites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    label TEXT NOT NULL,
    origin_lat REAL NOT NULL,
    origin_lon REAL NOT NULL,
    destination_lat REAL NOT NULL,
    destination_lon REAL NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_favorites_device ON favorites (device_id);
"""

_COLUMNS = (
    "id, label, origin_lat, origin_lon, destination_lat, destination_lon, "
    "created_at, last_used_at"
)


class FavoriteLimitError(Exception):
    """Perangkat sudah menyimpan `MAX_FAVORITES_PER_DEVICE` favorit."""


@dataclass(frozen=True)
class Favorite:
    id: int
    label: str
    origin_lat: float
    origin_lon: float
    destination_lat: float
    destination_lon: float
    created_at: datetime
    last_used_at: datetime | None


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _to_favorite(row: sqlite3.Row) -> Favorite:
    last_used = row["last_used_at"]
    return Favorite(
        id=row["id"],
        label=row["label"],
        origin_lat=row["origin_lat"],
        origin_lon=row["origin_lon"],
        destination_lat=row["destination_lat"],
        destination_lon=row["destination_lon"],
        created_at=datetime.fromisoformat(row["created_at"]),
        last_used_at=datetime.fromisoformat(last_used) if last_used else None,
    )


class FavoriteStore:
    """CRUD favorit. Semua operasi dibatasi pada satu `device_id`."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Koneksi baru yang otomatis commit (atau rollback bila error) lalu ditutup."""
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            with conn:
                yield conn

    def list(self, device_id: str) -> list[Favorite]:
        """Favorit milik perangkat, yang terakhir dipakai/dibuat di paling atas."""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM favorites WHERE device_id = ? "
                "ORDER BY COALESCE(last_used_at, created_at) DESC, id DESC",
                (device_id,),
            ).fetchall()
        return [_to_favorite(row) for row in rows]

    def get(self, device_id: str, favorite_id: int) -> Favorite | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM favorites WHERE device_id = ? AND id = ?",
                (device_id, favorite_id),
            ).fetchone()
        return _to_favorite(row) if row else None

    def add(
        self,
        device_id: str,
        label: str,
        origin: tuple[float, float],
        destination: tuple[float, float],
    ) -> tuple[Favorite, bool]:
        """Simpan favorit baru; `origin`/`destination` berupa (lat, lon).

        Bila pasangan titik yang sama sudah tersimpan, favorit lama dikembalikan
        tanpa diubah. Nilai kedua: True bila benar-benar baru dibuat.
        """
        with self._connect() as conn:
            existing = conn.execute(
                f"SELECT {_COLUMNS} FROM favorites WHERE device_id = ? "
                "AND ABS(origin_lat - ?) < ? AND ABS(origin_lon - ?) < ? "
                "AND ABS(destination_lat - ?) < ? AND ABS(destination_lon - ?) < ?",
                (
                    device_id,
                    origin[0],
                    SAME_POINT_TOLERANCE_DEG,
                    origin[1],
                    SAME_POINT_TOLERANCE_DEG,
                    destination[0],
                    SAME_POINT_TOLERANCE_DEG,
                    destination[1],
                    SAME_POINT_TOLERANCE_DEG,
                ),
            ).fetchone()
            if existing:
                return _to_favorite(existing), False

            (count,) = conn.execute(
                "SELECT COUNT(*) FROM favorites WHERE device_id = ?", (device_id,)
            ).fetchone()
            if count >= MAX_FAVORITES_PER_DEVICE:
                raise FavoriteLimitError

            cursor = conn.execute(
                "INSERT INTO favorites (device_id, label, origin_lat, origin_lon, "
                "destination_lat, destination_lon, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (device_id, label, *origin, *destination, _now()),
            )
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM favorites WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
        return _to_favorite(row), True

    def rename(self, device_id: str, favorite_id: int, label: str) -> Favorite | None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE favorites SET label = ? WHERE device_id = ? AND id = ?",
                (label, device_id, favorite_id),
            )
        return self.get(device_id, favorite_id)

    def mark_used(self, device_id: str, favorite_id: int) -> None:
        """Catat waktu favorit terakhir dipakai (untuk urutan daftar)."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE favorites SET last_used_at = ? WHERE device_id = ? AND id = ?",
                (_now(), device_id, favorite_id),
            )

    def delete(self, device_id: str, favorite_id: int) -> bool:
        """Hapus favorit; False bila tidak ditemukan."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM favorites WHERE device_id = ? AND id = ?",
                (device_id, favorite_id),
            )
        return cursor.rowcount > 0
