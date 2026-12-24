import httpx
import pytest

from app.main import app
from app import store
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


def _use_store(monkeypatch, namespace: str, document: dict | None):
    async def fake_get(namespace_arg):
        return document if namespace_arg == namespace else None

    async def fake_list():
        return [document] if document else []

    async def fake_upsert(ns, tagging_url, drafting_url):
        return {
            "namespace": ns,
            "tagging_url": tagging_url,
            "drafting_url": drafting_url,
            "updated_at": "2026-12-24T00:00:00Z",
        }

    monkeypatch.setattr(store, "get_tenant_settings", fake_get)
    monkeypatch.setattr(store, "list_tenant_settings", fake_list)
    monkeypatch.setattr(store, "upsert_tenant_settings", fake_upsert)


async def test_tenant_settings_requires_admin_key(monkeypatch):
    monkeypatch.setattr(settings, "admin_api_key", "test-admin-key")
    response = await httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ).get("/admin/tenant-settings")
    assert response.status_code == 401


async def test_list_tenant_settings_empty(admin_client, monkeypatch):
    _use_store(monkeypatch, "acme-ecom", None)
    response = await admin_client.get("/admin/tenant-settings")
    assert response.status_code == 200
    assert response.json() == []


async def test_upsert_tenant_settings_validates_urls(admin_client, monkeypatch):
    _use_store(monkeypatch, "acme-ecom", None)
    response = await admin_client.post(
        "/admin/tenant-settings",
        json={"namespace": "acme-ecom", "tagging_url": "not a url"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_upsert_tenant_settings_sets_and_clears(admin_client, monkeypatch):
    captured = {}

    async def fake_upsert(namespace, tagging_url, drafting_url):
        captured["args"] = (namespace, tagging_url, drafting_url)
        return {
            "namespace": namespace,
            "tagging_url": tagging_url,
            "drafting_url": drafting_url,
            "updated_at": "2026-12-24T00:00:00Z",
        }

    monkeypatch.setattr(store, "upsert_tenant_settings", fake_upsert)

    response = await admin_client.post(
        "/admin/tenant-settings",
        json={
            "namespace": "acme-ecom",
            "tagging_url": "https://a1b2.ngrok-free.app/v1/tag",
            "drafting_url": None,
        },
    )

    assert response.status_code == 200
    assert captured["args"] == (
        "acme-ecom",
        "https://a1b2.ngrok-free.app/v1/tag",
        None,
    )
    assert response.json()["tagging_url"].endswith("/v1/tag")
    assert response.json()["drafting_url"] is None


async def test_upsert_tenant_settings_omitted_field_preserved(
    admin_client, monkeypatch
):
    _use_store(
        monkeypatch,
        "acme-ecom",
        {
            "namespace": "acme-ecom",
            "tagging_url": "https://kept.example/v1/tag",
            "drafting_url": None,
            "updated_at": "2026-12-24T00:00:00Z",
        },
    )

    response = await admin_client.post(
        "/admin/tenant-settings",
        json={"namespace": "acme-ecom"},
    )

    assert response.status_code == 200
    assert response.json()["tagging_url"] == "https://kept.example/v1/tag"
