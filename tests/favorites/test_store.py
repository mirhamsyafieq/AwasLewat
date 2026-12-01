"""Unit test FavoriteStore (SQLite di folder sementara)."""

from pathlib import Path

import pytest

from backend.favorites import store as store_module
from backend.favorites.store import FavoriteLimitError, FavoriteStore

DEVICE = "device-aaaa"
OTHER_DEVICE = "device-bbbb"
DEPOK = (-6.3920, 106.8230)
MONAS = (-6.1754, 106.8272)
BEKASI = (-6.2380, 107.0010)


@pytest.fixture
def store(tmp_path: Path) -> FavoriteStore:
    return FavoriteStore(tmp_path / "sub" / "favorites.db")


def test_add_and_get(store: FavoriteStore) -> None:
    favorite, created = store.add(DEVICE, "Rumah → Kantor", DEPOK, MONAS)
    assert created
    assert store.get(DEVICE, favorite.id) == favorite
    assert (favorite.origin_lat, favorite.origin_lon) == DEPOK
    assert favorite.last_used_at is None


def test_data_survives_new_store_instance(tmp_path: Path) -> None:
    path = tmp_path / "favorites.db"
    favorite, _ = FavoriteStore(path).add(DEVICE, "Pulang", MONAS, DEPOK)
    assert FavoriteStore(path).get(DEVICE, favorite.id) == favorite


def test_same_points_not_duplicated(store: FavoriteStore) -> None:
    first, _ = store.add(DEVICE, "A", DEPOK, MONAS)
    # Geser < 1 m: masih dianggap rute yang sama; label lama dipertahankan.
    nudged = (DEPOK[0] + 0.000001, DEPOK[1])
    again, created = store.add(DEVICE, "B", nudged, MONAS)
    assert not created
    assert again == first
    assert len(store.list(DEVICE)) == 1


def test_reverse_direction_is_a_different_favorite(store: FavoriteStore) -> None:
    store.add(DEVICE, "Berangkat", DEPOK, MONAS)
    _, created = store.add(DEVICE, "Pulang", MONAS, DEPOK)
    assert created
    assert len(store.list(DEVICE)) == 2


def test_devices_are_isolated(store: FavoriteStore) -> None:
    favorite, _ = store.add(DEVICE, "Punyaku", DEPOK, MONAS)
    _, created = store.add(OTHER_DEVICE, "Punya orang", DEPOK, MONAS)
    assert created
    assert store.get(OTHER_DEVICE, favorite.id) is None
    assert not store.delete(OTHER_DEVICE, favorite.id)
    assert store.rename(OTHER_DEVICE, favorite.id, "Curian") is None
    assert store.get(DEVICE, favorite.id).label == "Punyaku"


def test_list_orders_by_last_used(store: FavoriteStore) -> None:
    old, _ = store.add(DEVICE, "Lama", DEPOK, MONAS)
    new, _ = store.add(DEVICE, "Baru", BEKASI, MONAS)
    assert [f.id for f in store.list(DEVICE)] == [new.id, old.id]

    store.mark_used(DEVICE, old.id)
    listed = store.list(DEVICE)
    assert [f.id for f in listed] == [old.id, new.id]
    assert listed[0].last_used_at is not None


def test_rename_and_delete(store: FavoriteStore) -> None:
    favorite, _ = store.add(DEVICE, "A", DEPOK, MONAS)
    assert store.rename(DEVICE, favorite.id, "Kantor").label == "Kantor"
    assert store.delete(DEVICE, favorite.id)
    assert store.get(DEVICE, favorite.id) is None
    assert not store.delete(DEVICE, favorite.id)


def test_limit_per_device(
    store: FavoriteStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_module, "MAX_FAVORITES_PER_DEVICE", 2)
    store.add(DEVICE, "1", DEPOK, MONAS)
    store.add(DEVICE, "2", BEKASI, MONAS)
    with pytest.raises(FavoriteLimitError):
        store.add(DEVICE, "3", MONAS, BEKASI)
    # Menyimpan ulang rute yang sudah ada tetap boleh walau sudah penuh.
    _, created = store.add(DEVICE, "1 lagi", DEPOK, MONAS)
    assert not created
    # Batas berlaku per perangkat.
    _, created = store.add(OTHER_DEVICE, "1", DEPOK, MONAS)
    assert created
