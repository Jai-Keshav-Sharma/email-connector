import httpx
import pytest

from app import connections, store
from app.main import app
from app.settings import settings


@pytest.fixture()
async def admin_client(monkeypatch):
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-key")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as client:
        client.headers["X-API-Key"] = settings.admin_api_key
        yield client


def _account(**overrides) -> dict:
    account = {
        "account_id": "acc-1",
        "namespace": "acme-ecom",
        "provider": "gmail",
        "email": "support@acme.com",
        "status": "active",
        "created_at": "2026-12-18T00:00:00Z",
        "updated_at": "2026-12-18T00:00:00Z",
    }
    account.update(overrides)
    return account


def test_account_view_includes_toggles_with_true_defaults():
    view = connections.account_view(_account())
    assert view["tagging_enabled"] is True
    assert view["drafting_enabled"] is True


def test_account_view_returns_stored_toggles():
    view = connections.account_view(
        _account(tagging_enabled=False, drafting_enabled=False)
    )
    assert view["tagging_enabled"] is False
    assert view["drafting_enabled"] is False


async def test_toggles_reject_empty_body(admin_client, monkeypatch):
    captured = {}

    async def fake_get(account_id):
        return _account()

    async def fake_update(account_id, fields):
        captured["fields"] = fields

    monkeypatch.setattr(store, "get_account", fake_get)
    monkeypatch.setattr(store, "update_account", fake_update)

    response = await admin_client.post(
        "/admin/account/toggles", json={"account_id": "acc-1"}
    )
    assert response.status_code == 400
    assert "captured" not in captured


async def test_toggles_unknown_account_returns_404(admin_client, monkeypatch):
    async def fake_get(account_id):
        return None

    monkeypatch.setattr(store, "get_account", fake_get)

    response = await admin_client.post(
        "/admin/account/toggles",
        json={"account_id": "missing", "tagging_enabled": False},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "account_not_found"


async def test_toggles_update_and_echo_effective_values(admin_client, monkeypatch):
    updated = {}

    async def fake_get(account_id):
        return _account(tagging_enabled=True, drafting_enabled=True)

    async def fake_update(account_id, fields):
        updated.update(fields)

    monkeypatch.setattr(store, "get_account", fake_get)
    monkeypatch.setattr(store, "update_account", fake_update)

    response = await admin_client.post(
        "/admin/account/toggles",
        json={"account_id": "acc-1", "drafting_enabled": False},
    )

    assert response.status_code == 200
    assert response.json() == {
        "account_id": "acc-1",
        "tagging_enabled": True,
        "drafting_enabled": False,
    }
    assert updated == {"drafting_enabled": False}
