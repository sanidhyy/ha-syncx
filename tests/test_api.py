"""Tests for the handling of ConnectX HTTP responses."""

from unittest.mock import AsyncMock, MagicMock

from custom_components.syncx.api import SyncXApiClient


async def test_login_does_not_follow_redirects() -> None:
    """A redirect cannot replay the login body at another destination."""
    session = MagicMock()
    response = session.request.return_value.__aenter__.return_value
    response.status = 200
    response.headers = {"Authorization": "token"}
    response.text = AsyncMock(return_value='{"id":"user-1"}')
    response.json = AsyncMock(return_value={"id": "user-1"})

    client = SyncXApiClient(session, "user@example.com", "secret")
    await client.async_login()

    assert client.user_id == "user-1"
    assert session.request.call_args.kwargs["allow_redirects"] is False


async def test_empty_consumption_is_supported() -> None:
    """The API uses HTTP 204 for absent consumption telemetry."""
    session = MagicMock()
    login = MagicMock()
    login.status = 200
    login.headers = {"Authorization": "token"}
    login.text = AsyncMock(return_value='{"id":"user-1"}')
    login.json = AsyncMock(return_value={"id": "user-1"})
    empty = MagicMock()
    empty.status = 204
    empty.headers = {}
    empty.text = AsyncMock(return_value="")
    session.request.return_value.__aenter__.side_effect = [login, empty]

    client = SyncXApiClient(session, "user@example.com", "secret")
    assert await client.async_get_consumption_trend("plant-1", 0) == {}
    assert session.request.call_count == 2
