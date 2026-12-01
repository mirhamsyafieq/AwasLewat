"""Endpoint rute favorit (router FastAPI).

Anggota 1 cukup menambahkan di `main.py`:

    from backend.favorites.api import router as favorites_router
    app.include_router(favorites_router)

Alur di aplikasi:
1. Pengguna mencari rute lewat `POST /route`, lalu menekan "Simpan ke favorit"
   → `POST /favorites` dengan titik awal/tujuan yang sama.
2. Besoknya, layar favorit memanggil `GET /favorites`.
3. Pengguna memilih satu favorit → `POST /favorites/{id}/route` menghitung rute
   terbaru (lalu lintas dan tarif saat itu), dengan bentuk respons yang sama
   seperti `POST /route`.

Semua endpoint butuh header `X-Device-Id`: UUID yang dibuat aplikasi sekali saat
pertama dibuka dan disimpan di perangkat. Ini bukan autentikasi; ganti dengan
akun pengguna bila nanti ada fitur login.
"""

import os
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, StringConstraints

from backend.favorites.store import (
    MAX_FAVORITES_PER_DEVICE,
    Favorite,
    FavoriteLimitError,
    FavoriteStore,
)
from backend.routing.access import AccessProvider
from backend.routing.api import (
    Coordinate,
    RouteRequest,
    RouteResponse,
    get_access_provider,
    plan_route,
    require_graph,
)
from backend.routing.graph import TransitGraph

# Lokasi file database favorit (bisa diganti lewat env).
FAVORITES_DB_ENV = "AWASLEWAT_FAVORITES_DB"
DEFAULT_FAVORITES_DB = Path("data/favorites.db")

router = APIRouter(prefix="/favorites", tags=["favorites"])

DeviceId = Annotated[
    str,
    Header(
        alias="X-Device-Id",
        min_length=8,
        max_length=64,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="ID perangkat (UUID) yang dibuat aplikasi saat pertama dibuka.",
    ),
]
Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)
]


# --- Skema request/response ---


class FavoriteCreate(BaseModel):
    label: Label
    origin: Coordinate
    destination: Coordinate


class FavoriteRename(BaseModel):
    label: Label


class FavoriteRouteRequest(BaseModel):
    depart_at: datetime | None = None


class FavoriteOut(BaseModel):
    id: int
    label: str
    origin: Coordinate
    destination: Coordinate
    created_at: datetime
    last_used_at: datetime | None


class FavoriteList(BaseModel):
    favorites: list[FavoriteOut]


def to_favorite_out(favorite: Favorite) -> FavoriteOut:
    return FavoriteOut(
        id=favorite.id,
        label=favorite.label,
        origin=Coordinate(lat=favorite.origin_lat, lon=favorite.origin_lon),
        destination=Coordinate(
            lat=favorite.destination_lat, lon=favorite.destination_lon
        ),
        created_at=favorite.created_at,
        last_used_at=favorite.last_used_at,
    )


# --- Sumber daya bersama ---


@lru_cache(maxsize=1)
def get_favorite_store() -> FavoriteStore:
    """Satu store untuk semua request; tabel dibuat otomatis bila belum ada."""
    path = Path(os.environ.get(FAVORITES_DB_ENV, str(DEFAULT_FAVORITES_DB)))
    return FavoriteStore(path)


Store = Annotated[FavoriteStore, Depends(get_favorite_store)]


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Favorit tidak ditemukan")


# --- Endpoint ---
# Endpoint biasa (`def`, bukan `async def`) supaya akses SQLite yang blocking
# dijalankan FastAPI di thread pool, tidak menahan event loop.


@router.get("", response_model=FavoriteList)
def list_favorites(device_id: DeviceId, store: Store) -> FavoriteList:
    """Daftar favorit perangkat ini, yang terakhir dipakai di paling atas."""
    return FavoriteList(favorites=[to_favorite_out(f) for f in store.list(device_id)])


@router.post(
    "",
    response_model=FavoriteOut,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"description": "Rute ini sudah ada di favorit; data lama dikembalikan"},
        409: {"description": f"Sudah mencapai {MAX_FAVORITES_PER_DEVICE} favorit"},
    },
)
def add_favorite(
    body: FavoriteCreate, device_id: DeviceId, store: Store, response: Response
) -> FavoriteOut:
    """Simpan pasangan titik awal–tujuan sebagai favorit.

    Menyimpan rute yang sama dua kali tidak membuat duplikat (status 200).
    """
    try:
        favorite, created = store.add(
            device_id,
            body.label,
            (body.origin.lat, body.origin.lon),
            (body.destination.lat, body.destination.lon),
        )
    except FavoriteLimitError as error:
        raise HTTPException(
            status_code=409,
            detail=f"Maksimal {MAX_FAVORITES_PER_DEVICE} favorit per perangkat",
        ) from error
    if not created:
        response.status_code = status.HTTP_200_OK
    return to_favorite_out(favorite)


@router.get("/{favorite_id}", response_model=FavoriteOut)
def get_favorite(favorite_id: int, device_id: DeviceId, store: Store) -> FavoriteOut:
    favorite = store.get(device_id, favorite_id)
    if favorite is None:
        raise _not_found()
    return to_favorite_out(favorite)


@router.patch("/{favorite_id}", response_model=FavoriteOut)
def rename_favorite(
    favorite_id: int, body: FavoriteRename, device_id: DeviceId, store: Store
) -> FavoriteOut:
    """Ganti nama favorit (mis. "Rumah → Kantor")."""
    favorite = store.rename(device_id, favorite_id, body.label)
    if favorite is None:
        raise _not_found()
    return to_favorite_out(favorite)


@router.delete("/{favorite_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_favorite(favorite_id: int, device_id: DeviceId, store: Store) -> None:
    if not store.delete(device_id, favorite_id):
        raise _not_found()


@router.post("/{favorite_id}/route", response_model=RouteResponse)
async def route_from_favorite(
    favorite_id: int,
    device_id: DeviceId,
    store: Store,
    graph: Annotated[TransitGraph, Depends(require_graph)],
    access: Annotated[AccessProvider, Depends(get_access_provider)],
    body: FavoriteRouteRequest | None = None,
) -> RouteResponse:
    """Hitung ulang rute untuk favorit ini dengan kondisi saat ini.

    Respons sama persis dengan `POST /route`. Body boleh kosong; `depart_at`
    kosong berarti berangkat sekarang.
    """
    # Endpoint ini async (planner memanggil OSRM/TomTom), jadi akses SQLite-nya
    # dilempar ke thread pool secara manual.
    favorite = await run_in_threadpool(store.get, device_id, favorite_id)
    if favorite is None:
        raise _not_found()
    await run_in_threadpool(store.mark_used, device_id, favorite_id)

    request = RouteRequest(
        origin=Coordinate(lat=favorite.origin_lat, lon=favorite.origin_lon),
        destination=Coordinate(
            lat=favorite.destination_lat, lon=favorite.destination_lon
        ),
        depart_at=body.depart_at if body else None,
    )
    return await plan_route(request, graph, access)
