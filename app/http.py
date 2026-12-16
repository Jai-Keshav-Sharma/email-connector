import httpx

_client: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    """Shared async HTTP client, created on first use."""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=30.0)
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None
