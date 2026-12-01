"""Test endpoint /favorites dengan TestClient (tanpa jaringan).

Sama seperti tests/routing/test_api.py: router dipasang ke aplikasi kecil khusus
test, graf memakai fixture Jabodetabek, akses memakai fallback haversine, dan
database favorit dibuat di folder sementara.
"""

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.favorites import api as favorites_api
from backend.favorites.store import FavoriteStore
from backend.routing import api as routing_api
from backend.routing.access import HaversineAccessProvider
from backend.routing.graph import TransitGraph, build_graph, load_network

FIXTURE_PATH = (
    Path(__file__).parents[1] / "routing" / "fixtures" / "jabodetabek_small.json"
)
DEPOK = {"lat": -6.3920, "lon": 106.8230}
MONAS = {"lat": -6.1754, "lon": 106.8272}
BEKASI = {"lat": -6.2380, "lon": 107.0010}
DEVICE = {"X-Device-Id": "3f2b8c1e-device-a"}
OTHER_DEVICE = {"X-Device-Id": "9a7d4e2f-device-b"}


@pytest.fixture(scope="module")
def graph() -> TransitGraph:
    return build_graph(*load_network(FIXTURE_PATH))


@pytest.fixture
def client(graph: TransitGraph, tmp_path: Path) -> TestClient:
    store = FavoriteStore(tmp_path / "favorites.db")
    app = FastAPI()
    app.include_router(routing_api.router)
    app.include_router(favorites_api.router)
    app.dependency_overrides[routing_api.require_graph] = lambda: graph
    app.dependency_overrides[routing_api.get_access_provider] = HaversineAccessProvider
    app.dependency_overrides[favorites_api.get_favorite_store] = lambda: store
    return TestClient(app)


def _add(client: TestClient, label: str, origin: dict, destination: dict) -> dict:
    response = client.post(
        "/favorites",
        json={"label": label, "origin": origin, "destination": destination},
        headers=DEVICE,
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_add_then_list(client: TestClient) -> None:
    favorite = _add(client, "  Rumah → Kantor  ", DEPOK, MONAS)
    assert favorite["label"] == "Rumah → Kantor"  # spasi di tepi dibuang
    assert favorite["origin"] == DEPOK
    assert favorite["destination"] == MONAS
    assert favorite["last_used_at"] is None

    response = client.get("/favorites", headers=DEVICE)
    assert response.status_code == 200
    assert response.json() == {"favorites": [favorite]}


def test_saving_same_route_twice_returns_existing(client: TestClient) -> None:
    first = _add(client, "Kantor", DEPOK, MONAS)
    response = client.post(
        "/favorites",
        json={"label": "Kantor lagi", "origin": DEPOK, "destination": MONAS},
        headers=DEVICE,
    )
    assert response.status_code == 200
    assert response.json() == first


def test_route_from_favorite_matches_post_route(client: TestClient) -> None:
    favorite = _add(client, "Kantor", DEPOK, MONAS)
    depart_at = "2026-12-01T10:00:00"

    from_favorite = client.post(
        f"/favorites/{favorite['id']}/route",
        json={"depart_at": depart_at},
        headers=DEVICE,
    )
    direct = client.post(
        "/route",
        json={"origin": DEPOK, "destination": MONAS, "depart_at": depart_at},
    )
    assert from_favorite.status_code == 200, from_favorite.text
    assert from_favorite.json()["itineraries"]
    assert from_favorite.json() == direct.json()


def test_route_from_favorite_without_body(client: TestClient) -> None:
    favorite = _add(client, "Kantor", DEPOK, MONAS)
    response = client.post(f"/favorites/{favorite['id']}/route", headers=DEVICE)
    assert response.status_code == 200, response.text
    assert response.json()["itineraries"]


def test_using_favorite_moves_it_to_top(client: TestClient) -> None:
    old = _add(client, "Lama", DEPOK, MONAS)
    new = _add(client, "Baru", BEKASI, MONAS)
    ids = [
        f["id"] for f in client.get("/favorites", headers=DEVICE).json()["favorites"]
    ]
    assert ids == [new["id"], old["id"]]

    client.post(f"/favorites/{old['id']}/route", headers=DEVICE)
    listed = client.get("/favorites", headers=DEVICE).json()["favorites"]
    assert [f["id"] for f in listed] == [old["id"], new["id"]]
    assert listed[0]["last_used_at"] is not None


def test_rename(client: TestClient) -> None:
    favorite = _add(client, "A", DEPOK, MONAS)
    response = client.patch(
        f"/favorites/{favorite['id']}", json={"label": "Ke kampus"}, headers=DEVICE
    )
    assert response.status_code == 200
    assert response.json()["label"] == "Ke kampus"
    got = client.get(f"/favorites/{favorite['id']}", headers=DEVICE).json()
    assert got["label"] == "Ke kampus"


def test_delete(client: TestClient) -> None:
    favorite = _add(client, "A", DEPOK, MONAS)
    url = f"/favorites/{favorite['id']}"
    assert client.delete(url, headers=DEVICE).status_code == 204
    assert client.get(url, headers=DEVICE).status_code == 404
    assert client.delete(url, headers=DEVICE).status_code == 404


def test_other_device_cannot_see_or_touch(client: TestClient) -> None:
    favorite = _add(client, "Punyaku", DEPOK, MONAS)
    url = f"/favorites/{favorite['id']}"

    assert client.get("/favorites", headers=OTHER_DEVICE).json() == {"favorites": []}
    assert client.get(url, headers=OTHER_DEVICE).status_code == 404
    assert client.post(f"{url}/route", headers=OTHER_DEVICE).status_code == 404
    assert (
        client.patch(url, json={"label": "x"}, headers=OTHER_DEVICE).status_code == 404
    )
    assert client.delete(url, headers=OTHER_DEVICE).status_code == 404
    assert client.get(url, headers=DEVICE).status_code == 200


def test_limit_returns_409(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.favorites import store as store_module

    monkeypatch.setattr(store_module, "MAX_FAVORITES_PER_DEVICE", 1)
    _add(client, "1", DEPOK, MONAS)
    response = client.post(
        "/favorites",
        json={"label": "2", "origin": BEKASI, "destination": MONAS},
        headers=DEVICE,
    )
    assert response.status_code == 409


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Device-Id": "pendek"}, {"X-Device-Id": "ada spasi di sini"}],
)
def test_invalid_device_id_rejected(client: TestClient, headers: dict) -> None:
    assert client.get("/favorites", headers=headers).status_code == 422


@pytest.mark.parametrize(
    "body",
    [
        {"label": "   ", "origin": DEPOK, "destination": MONAS},
        {"label": "x" * 61, "origin": DEPOK, "destination": MONAS},
        {"label": "A", "origin": {"lat": 100, "lon": 106.8}, "destination": MONAS},
        {"label": "A", "origin": DEPOK},
    ],
)
def test_invalid_body_rejected(client: TestClient, body: dict) -> None:
    assert client.post("/favorites", json=body, headers=DEVICE).status_code == 422


def test_unknown_id_returns_404(client: TestClient) -> None:
    assert client.get("/favorites/999", headers=DEVICE).status_code == 404
    response = client.patch("/favorites/999", json={"label": "x"}, headers=DEVICE)
    assert response.status_code == 404


def test_default_store_uses_env_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = tmp_path / "nested" / "fav.db"
    monkeypatch.setenv(favorites_api.FAVORITES_DB_ENV, str(db_path))
    favorites_api.get_favorite_store.cache_clear()
    try:
        assert favorites_api.get_favorite_store().path == db_path
        assert db_path.exists()
    finally:
        favorites_api.get_favorite_store.cache_clear()
