"""Unit tests for DtekApiClient."""

from __future__ import annotations

import asyncio
import base64
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.dtek.api.client import (
    DTEK_TIMEZONE,
    MAX_RETRIES,
    PORTAL_BLOCK_COOLDOWN_SECONDS,
    DtekApiClient,
    _response_shape,
    csrf_token_from_cookie,
    ensure_dtek_timezone,
    extract_csrf_cookie,
    find_house_info,
    hourly_schedule_for_group,
    mask_csrf_token,
    normalize_house_number,
    parse_cabinet_address,
    parse_group_schedule,
    parse_house_outage,
    schedule_events_for_group,
)
from custom_components.dtek.api.exceptions import (
    DtekAddressNotFoundError,
    DtekAuthError,
    DtekConnectionError,
    DtekCsrfError,
    DtekRateLimitError,
    DtekResponseError,
)
from custom_components.dtek.api.models import DtekHouseInfo


def _synthetic_csrf_cookie(token: str = "SyntheticToken0123456789abcdefgh") -> str:
    """Build a URL-encoded Yii cookie with synthetic test data."""
    from urllib.parse import quote

    return quote(f'{"a" * 64}:a:2:{{i:0;s:15:"_csrf-dtek-dnem";i:1;s:32:"{token}";}}', safe="")


@pytest.mark.parametrize(
    "source",
    [
        lambda cookie: cookie,
        lambda cookie: f"_csrf-dtek-dnem={cookie}",
        lambda cookie: f"Cookie: other=x; _csrf-dtek-dnem={cookie}",
        lambda cookie: f"curl 'https://example.invalid/ua/ajax' -H 'cookie: other=x; _csrf-dtek-dnem={cookie}'",
    ],
)
def test_extract_csrf_cookie_supported_input_shapes(source: Any) -> None:
    cookie = _synthetic_csrf_cookie()
    assert extract_csrf_cookie(source(cookie)) == cookie


@pytest.mark.parametrize("source", ["", "garbage", "session=abc", "curl --cookie other=abc"])
def test_extract_csrf_cookie_rejects_garbage(source: str) -> None:
    assert extract_csrf_cookie(source) is None


def test_mask_csrf_token_round_trip() -> None:
    token = "SyntheticToken0123456789abcdefgh"
    masked = base64.urlsafe_b64decode(mask_csrf_token(token))
    mask, encrypted = masked[:32], masked[32:]
    assert bytes(a ^ b for a, b in zip(mask, encrypted, strict=True)).decode() == token


def test_csrf_token_from_cookie() -> None:
    cookie = _synthetic_csrf_cookie()
    assert csrf_token_from_cookie(cookie) == "SyntheticToken0123456789abcdefgh"
    assert csrf_token_from_cookie("not-a-cookie") is None


@pytest.mark.asyncio
async def test_cookie_client_posts_without_get_and_maps_http_400() -> None:
    cookie = _synthetic_csrf_cookie()
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.get = MagicMock()
    session.post = MagicMock(return_value=MockResponse(status=200, json_data={"result": False}))
    client = DtekApiClient(session=session, csrf_cookie=cookie)

    await client.async_get_group_schedule()

    session.get.assert_not_called()
    headers = session.post.call_args.kwargs["headers"]
    assert headers["Cookie"] == f"_csrf-dtek-dnem={cookie}"
    assert len(base64.urlsafe_b64decode(headers["X-CSRF-Token"])) == 64

    session.post.return_value = MockResponse(status=400)
    with pytest.raises(DtekCsrfError):
        await client.async_get_group_schedule()


class MockResponse:
    """Mock for aiohttp response."""

    def __init__(
        self, status: int, text_data: str = "", json_data: Any = None, cookies: dict[str, Any] | None = None
    ) -> None:
        self.status = status
        self.cookies = cookies or {}
        self._text_data = text_data
        self._json_data = json_data

    async def text(self) -> str:
        return self._text_data

    async def json(self, content_type: Any = None) -> Any:
        return self._json_data

    async def __aenter__(self) -> MockResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        pass


@pytest.mark.asyncio
async def test_ensure_csrf_token_success(mock_html_with_csrf: str) -> None:
    """Test extracting CSRF token from portal HTML."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.get = MagicMock(return_value=MockResponse(status=200, text_data=mock_html_with_csrf))

    client = DtekApiClient(session=session)
    token = await client.async_ensure_csrf_token()

    assert token == "test_dtek_csrf_token_1234567890"
    assert client._csrf_token == "test_dtek_csrf_token_1234567890"


@pytest.mark.asyncio
async def test_ensure_csrf_token_missing() -> None:
    """Test exception when CSRF token is not found in HTML."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.get = MagicMock(return_value=MockResponse(status=200, text_data="<html><body>No token</body></html>"))

    client = DtekApiClient(session=session)
    with pytest.raises(DtekCsrfError):
        await client.async_ensure_csrf_token()


@pytest.mark.asyncio
async def test_ensure_csrf_token_rate_limit() -> None:
    """Test exception when 429 received while getting CSRF token."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.get = MagicMock(return_value=MockResponse(status=429))

    client = DtekApiClient(session=session)
    with pytest.raises(DtekRateLimitError):
        await client.async_ensure_csrf_token()


@pytest.mark.asyncio
async def test_ensure_csrf_token_connection_error() -> None:
    """Test exception on connection failure."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.get = MagicMock(side_effect=aiohttp.ClientConnectionError("Network down"))

    client = DtekApiClient(session=session)
    with pytest.raises(DtekConnectionError):
        await client.async_ensure_csrf_token()


@pytest.mark.asyncio
async def test_ensure_csrf_token_forbidden_mentions_possible_waf() -> None:
    """The HTTP 403 error identifies a possible WAF block and cooldown."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.get.return_value = MockResponse(status=403)

    with pytest.raises(DtekRateLimitError, match="portal or its WAF may be blocking"):
        await DtekApiClient(session).async_ensure_csrf_token()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 429])
async def test_portal_cooldown_survives_new_clients_and_expires(
    status: int, monkeypatch: pytest.MonkeyPatch, mock_html_with_csrf: str
) -> None:
    """Setup retries/reloads do not reset or extend the 900-second pause."""
    clock = MagicMock(return_value=1000.0)
    monkeypatch.setattr("custom_components.dtek.api.client.monotonic", clock)
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.get.side_effect = [
        MockResponse(status=status),
        MockResponse(status=200, text_data=mock_html_with_csrf),
    ]
    with pytest.raises(DtekRateLimitError, match="15 minutes"):
        await DtekApiClient(session).async_ensure_csrf_token()

    for elapsed in (5, 15, 35, 75, 155, 315, 635, 899):
        clock.return_value = 1000.0 + elapsed
        client = DtekApiClient(session)
        client._csrf_token = "previous_token"
        with pytest.raises(DtekRateLimitError, match=f"another {900 - elapsed} seconds"):
            await client.async_ensure_csrf_token()
        assert client._csrf_token is None
        assert session.get.call_count == 1
        session.post.assert_not_called()

    clock.return_value = 1000.0 + PORTAL_BLOCK_COOLDOWN_SECONDS
    recovered = DtekApiClient(session)
    assert await recovered.async_ensure_csrf_token() == "test_dtek_csrf_token_1234567890"
    assert session.get.call_count == 2
    assert await recovered.async_ensure_csrf_token() == "test_dtek_csrf_token_1234567890"
    assert session.get.call_count == 2


@pytest.mark.asyncio
async def test_portal_cooldown_is_scoped_to_session_and_portal(mock_html_with_csrf: str) -> None:
    """A blocked portal does not block another region or HA session."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.get.side_effect = [
        MockResponse(status=403),
        MockResponse(status=200, text_data=mock_html_with_csrf),
    ]
    with pytest.raises(DtekRateLimitError):
        await DtekApiClient(session).async_ensure_csrf_token()

    other_portal = DtekApiClient(session, base_url="https://www.dtek-kem.com.ua")
    assert await other_portal.async_ensure_csrf_token() == "test_dtek_csrf_token_1234567890"

    other_session = MagicMock(spec=aiohttp.ClientSession)
    other_session.cookie_jar = []
    other_session.get.return_value = MockResponse(status=200, text_data=mock_html_with_csrf)
    assert await DtekApiClient(other_session).async_ensure_csrf_token() == "test_dtek_csrf_token_1234567890"


@pytest.mark.asyncio
async def test_concurrent_csrf_get_cannot_post_after_another_client_starts_cooldown(
    mock_html_with_csrf: str,
) -> None:
    """A GET already in flight must not lead to a new POST during cooldown."""
    reading = asyncio.Event()
    finish = asyncio.Event()

    class DelayedResponse(MockResponse):
        async def text(self) -> str:
            reading.set()
            await finish.wait()
            return await super().text()

    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.get.side_effect = [
        DelayedResponse(status=200, text_data=mock_html_with_csrf),
        MockResponse(status=403),
    ]
    first_client = DtekApiClient(session)
    pending = asyncio.create_task(first_client._async_post_ajax({"method": "getStreets"}))
    try:
        await asyncio.wait_for(reading.wait(), timeout=5)
        with pytest.raises(DtekRateLimitError, match="15 minutes"):
            await DtekApiClient(session).async_ensure_csrf_token()
    finally:
        finish.set()
        with pytest.raises(DtekRateLimitError, match="another"):
            await pending

    assert first_client._csrf_token is None
    assert session.get.call_count == 2
    session.post.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("tag", ["script", "iframe"])
async def test_portal_challenge_is_not_a_csrf_error(tag: str) -> None:
    """An HTTP 200 Incapsula challenge is recognized even with stale cookies."""
    session = MagicMock(spec=aiohttp.ClientSession)
    cookie = MagicMock()
    cookie.key = "_csrf"
    cookie.value = "stale_cookie_token"
    session.cookie_jar = [cookie]
    session.get.return_value = MockResponse(
        status=200,
        text_data=f'<html><{tag} src="/_Incapsula_Resource?test=1"></{tag}></html>',
    )
    client = DtekApiClient(session)
    client._csrf_token = "previous_token"
    with pytest.raises(DtekRateLimitError, match="Incapsula security page"):
        await client.async_ensure_csrf_token(force_refresh=True)

    with pytest.raises(DtekRateLimitError, match="another"):
        await DtekApiClient(session).async_ensure_csrf_token()
    assert client._csrf_token is None
    assert session.get.call_count == 1
    session.post.assert_not_called()


@pytest.mark.asyncio
async def test_normal_portal_with_incapsula_resource_still_works(mock_html_with_csrf: str) -> None:
    """An Incapsula script alone is not proof of a challenge."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.get.return_value = MockResponse(
        status=200,
        text_data=mock_html_with_csrf + '<script src="/_Incapsula_Resource?test=1"></script>',
    )
    assert await DtekApiClient(session).async_ensure_csrf_token() == "test_dtek_csrf_token_1234567890"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "text", "error"),
    [
        (403, "", DtekRateLimitError),
        (429, "", DtekRateLimitError),
        (200, '<script src="/_Incapsula_Resource?test=1"></script>', DtekRateLimitError),
        (200, "<html>No token</html>", DtekCsrfError),
    ],
)
async def test_address_resolution_does_not_repeat_failed_portal_request(
    status: int, text: str, error: type[Exception]
) -> None:
    """A failed streets lookup must not trigger another GET for house lookup."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.get.return_value = MockResponse(status=status, text_data=text)

    with pytest.raises(error):
        await DtekApiClient(session).async_get_home_numbers(city="Example", street="Test")
    assert session.get.call_count == 1
    session.post.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "text"),
    [
        (403, ""),
        (429, ""),
        (200, '<script src="/_Incapsula_Resource?test=1"></script>'),
    ],
)
async def test_schedule_block_is_an_error_not_an_empty_schedule(status: int, text: str) -> None:
    """Stop at the first blocked legacy method and preserve update failure."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post.return_value = MockResponse(status=status, text_data=text)
    client = DtekApiClient(session)
    client._csrf_token = "cached_token"

    with pytest.raises(DtekRateLimitError, match="15 minutes"):
        await client.async_get_schedule(group="GPV1.2")
    with pytest.raises(DtekRateLimitError, match="another"):
        await client.async_get_schedule(group="GPV1.2")
    assert session.post.call_count == 1
    session.get.assert_not_called()


@pytest.mark.asyncio
async def test_get_home_numbers_success(mock_home_num_response: dict[str, Any]) -> None:
    """Test successful address and house number lookup."""
    session = MagicMock(spec=aiohttp.ClientSession)
    client = DtekApiClient(session=session)
    client._csrf_token = "cached_token"

    session.post = MagicMock(return_value=MockResponse(status=200, json_data=mock_home_num_response))

    result = await client.async_get_home_numbers(
        city="м. Дніпро",
        street="вул. Центральна",
    )

    assert result.result is True
    assert result.show_cur_outage_param is True
    assert result.show_cur_schedule is True
    assert result.show_table_plan is False
    assert "1" in result.houses
    assert result.houses["1"].group == "GPV1.2"
    assert result.houses["1"].sub_type_reason == ["GPV1.2"]
    assert "2" in result.houses
    assert result.houses["2"].group == "GPV1.1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [("10:11 10.12.2026", datetime(2026, 12, 10, 10, 11, tzinfo=DTEK_TIMEZONE)), ("garbage", None), (None, None)],
)
async def test_get_home_numbers_parses_portal_update_timestamp(
    timestamp: str | None, expected: datetime | None, caplog: pytest.LogCaptureFixture
) -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    client = DtekApiClient(session=session)
    client._csrf_token = "cached_token"
    response: dict[str, Any] = {"result": True, "1": {"sub_type_reason": ["GPV1.2"]}}
    if timestamp is not None:
        response["updateTimestamp"] = timestamp
    session.post = MagicMock(return_value=MockResponse(status=200, json_data=response))

    with caplog.at_level(logging.DEBUG, logger="custom_components.dtek.api.client"):
        result = await client.async_get_home_numbers(
            city="Synthetic City", street="Synthetic Street", auto_resolve=False
        )

    assert result.updated_at == expected
    if timestamp is None or timestamp == "garbage":
        assert "DTEK address update timestamp is" in caplog.text


@pytest.mark.asyncio
async def test_get_home_numbers_not_found() -> None:
    """Test when no houses are found and result is false."""
    session = MagicMock(spec=aiohttp.ClientSession)
    client = DtekApiClient(session=session)
    client._csrf_token = "cached_token"

    empty_response = {"result": False}
    session.post = MagicMock(return_value=MockResponse(status=200, json_data=empty_response))

    with pytest.raises(DtekAddressNotFoundError):
        await client.async_get_home_numbers(city="Nonexistent", street="Fake")


def test_resolve_settlement_and_street() -> None:
    """Test resolving plain address inputs against streets map."""
    from custom_components.dtek.api.client import resolve_settlement_and_street

    streets_map = {
        "с-ще Прикладне": ["вул. Миру", "вул. Шевченка"],
        "м. Дніпро": ["вул. Центральна", "просп. Поля"],
        "с. Степове": ["пров. Сонячний"],
    }

    # Plain city and street without prefixes
    resolved = resolve_settlement_and_street("Прикладне", "Миру", streets_map)
    assert resolved == ("с-ще Прикладне", "вул. Миру")

    # City with prefix and street without
    resolved = resolve_settlement_and_street("м. Дніпро", "Центральна", streets_map)
    assert resolved == ("м. Дніпро", "вул. Центральна")

    # Both with prefixes
    resolved = resolve_settlement_and_street("с. Степове", "пров. Сонячний", streets_map)
    assert resolved == ("с. Степове", "пров. Сонячний")

    # Non-existent
    resolved = resolve_settlement_and_street("Невідоме", "Невідома", streets_map)
    assert resolved is None


@pytest.mark.asyncio
async def test_cabinet_authenticate_success() -> None:
    """Test successful login to DTEK cabinet."""
    session = MagicMock(spec=aiohttp.ClientSession)
    mock_resp_data = {
        "status": "success",
        "data": {
            "user": {
                "id": "123",
                "phone": "+380501112233",
                "name": "Тестовий Користувач",
                "token": "secret_cabinet_jwt_token",
            },
            "accounts": [
                {
                    "account": "12345678",
                    "eic": "62Z1234567890123",
                    "address": "м. Дніпро, вул. Центральна, 1",
                }
            ],
        },
    }
    session.post = MagicMock(return_value=MockResponse(status=200, json_data=mock_resp_data))

    client = DtekApiClient(session=session)
    user = await client.async_cabinet_authenticate("+380501112233", "password123")

    assert user.token == "secret_cabinet_jwt_token"
    assert user.phone == "+380501112233"
    assert user.primary_account == "12345678"
    assert user.primary_eic == "62Z1234567890123"


@pytest.mark.asyncio
async def test_cabinet_authenticate_invalid_credentials() -> None:
    """Test cabinet authentication failure."""
    session = MagicMock(spec=aiohttp.ClientSession)
    mock_resp_data = {
        "status": "error",
        "message": "Invalid credentials",
    }
    session.post = MagicMock(return_value=MockResponse(status=200, json_data=mock_resp_data))

    client = DtekApiClient(session=session)
    with pytest.raises(DtekAuthError):
        await client.async_cabinet_authenticate("+380501112233", "wrong_pass")


@pytest.mark.asyncio
async def test_cabinet_balance_success() -> None:
    """Test fetching balance from cabinet."""
    session = MagicMock(spec=aiohttp.ClientSession)
    mock_resp_data = {
        "status": "success",
        "data": {
            "balance": 150.75,
        },
    }
    session.post = MagicMock(return_value=MockResponse(status=200, json_data=mock_resp_data))

    client = DtekApiClient(session=session)
    balance = await client.async_get_cabinet_balance("secret_token", "12345678")

    assert balance == 150.75


@pytest.mark.asyncio
async def test_cabinet_authenticate_real_response_shape() -> None:
    """Login response puts user/accounts at the root and splits the name."""
    session = MagicMock(spec=aiohttp.ClientSession)
    mock_resp_data = {
        "status": "success",
        "accounts": [{"account": "100000000000", "name": None, "address": None}],
        "user": {
            "token": "secret_cabinet_jwt_token",
            "name": "Тест",
            "surname": "Тестенко",
            "middle_n": "Тестович",
            "phone": "+380501112233",
        },
    }
    session.post = MagicMock(return_value=MockResponse(status=200, json_data=mock_resp_data))

    client = DtekApiClient(session=session)
    user = await client.async_cabinet_authenticate("+380501112233", "pwd")

    assert user.token == "secret_cabinet_jwt_token"
    assert user.primary_account == "100000000000"
    assert user.primary_eic is None
    assert user.customer_name == "Тестенко Тест Тестович"


@pytest.mark.asyncio
async def test_cabinet_objects_info_returns_mapping() -> None:
    """objects/info returns a customer/place mapping rather than a list."""
    session = MagicMock(spec=aiohttp.ClientSession)
    payload = {
        "customer": {"account": "100000000000", "eic": "62Z1234567890123"},
        "place": {"address": "с-ще Тестове, вул. Тестова буд. 1 Б"},
        "status": "success",
    }
    session.post = MagicMock(return_value=MockResponse(status=200, json_data=payload))

    client = DtekApiClient(session=session)
    info = await client.async_get_cabinet_objects_info("token", "100000000000")

    assert info["customer"]["eic"] == "62Z1234567890123"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error"),
    [(401, DtekAuthError), (403, DtekAuthError), (429, DtekRateLimitError), (503, DtekConnectionError)],
)
async def test_strict_cabinet_validation_propagates_http_failures(status: int, error: type[Exception]) -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post.return_value = MockResponse(status=status)
    client = DtekApiClient(session=session)
    with pytest.raises(error):
        await client.async_get_cabinet_objects_info("test_token", "12345", strict=True)
    assert await client.async_get_cabinet_objects_info("test_token", "12345") == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True])
async def test_strict_cabinet_validation_accepts_matching_account(wrapped: bool) -> None:
    data = {"customer": {"account": "12345"}, "status": "success"}
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post.return_value = MockResponse(status=200, json_data={"data": data} if wrapped else data)
    info = await DtekApiClient(session=session).async_get_cabinet_objects_info("test_token", "12345", strict=True)
    assert info == data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {},
        {"status": "fail"},
        {"customer": {"account": "67890"}},
        {"status": "fail", "data": {"customer": {"account": "12345"}}},
        {"status": "error", "data": {"customer": {"account": "12345"}}},
        {"data": {"status": "fail", "customer": {"account": "12345"}}},
        {"data": {"status": "error", "customer": {"account": "12345"}}},
    ],
)
async def test_strict_cabinet_validation_rejects_invalid_account_response(data: Any) -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post.return_value = MockResponse(status=200, json_data=data)
    with pytest.raises(DtekResponseError):
        await DtekApiClient(session=session).async_get_cabinet_objects_info("test_token", "12345", strict=True)


@pytest.mark.asyncio
async def test_cabinet_balance_from_debet_and_credit() -> None:
    """Balance is derived from credit minus debet when no balance field exists."""
    session = MagicMock(spec=aiohttp.ClientSession)
    payload = {"data": {"debet": "120.50", "credit": "20.00"}, "status": "success"}
    session.post = MagicMock(return_value=MockResponse(status=200, json_data=payload))

    client = DtekApiClient(session=session)
    assert await client.async_get_cabinet_balance("token", "123") == -100.5


@pytest.mark.asyncio
async def test_cabinet_balance_none_when_empty() -> None:
    """A cabinet account without billing figures yields no balance."""
    session = MagicMock(spec=aiohttp.ClientSession)
    payload = {"data": {"debet": None, "credit": None}, "items": [], "status": "success"}
    session.post = MagicMock(return_value=MockResponse(status=200, json_data=payload))

    client = DtekApiClient(session=session)
    assert await client.async_get_cabinet_balance("token", "123") is None


@pytest.mark.asyncio
async def test_cabinet_group_normalises_cyrillic() -> None:
    """The cabinet reports the queue in Cyrillic; it is normalised to Latin."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post = MagicMock(return_value=MockResponse(status=200, json_data={"status": "success", "gpv": "ГПВ1.2"}))

    client = DtekApiClient(session=session)
    group = await client.async_get_cabinet_group("token", "62Z123", "123")

    assert group == "GPV1.2"


@pytest.mark.asyncio
async def test_cabinet_meters_extracted_from_choice_account(caplog: pytest.LogCaptureFixture) -> None:
    """Meter details come from the account selection endpoint."""
    caplog.set_level(logging.DEBUG, logger="custom_components.dtek.api.client")
    session = MagicMock(spec=aiohttp.ClientSession)
    responses = [
        MockResponse(status=200, json_data={"status": "success"}),
        MockResponse(
            status=200,
            json_data={
                "meters": [
                    {
                        "type": "private_meter_type",
                        "construction": "private_construction",
                        "serialNumber": "private_serial_value",
                        "private_serial_registry_key": "private_value",
                    },
                ]
            },
        ),
    ]
    session.post = MagicMock(side_effect=responses)

    client = DtekApiClient(session=session)
    meters = await client.async_get_cabinet_meters("token", "123")

    assert meters[0]["serialNumber"] == "private_serial_value"
    assert "DTEK legacy meter response shape" in caplog.text
    assert "serialNumber" in caplog.text
    assert "private_serial_registry_key" not in caplog.text
    assert "private_serial_value" not in caplog.text
    assert "private_meter_type" not in caplog.text
    assert "private_construction" not in caplog.text


def test_response_shape_describes_json_strings_without_private_values() -> None:
    shape = _response_shape(
        {
            "data": '{"meters":[{"serialNumber":"private_serial_value","type":"private_meter_type"}]}',
            "message": "private_error_message",
        }
    )
    serialized = str(shape)

    assert shape["keys"]["data"]["content"]["keys"]["meters"]["length"] == 1
    assert "serialNumber" in serialized
    assert all(
        value not in serialized for value in ("private_serial_value", "private_meter_type", "private_error_message")
    )


def test_response_shape_bounds_nested_json_strings() -> None:
    value = "[" * 50 + "0" + "]" * 50
    shape = _response_shape(value)

    assert isinstance(shape, dict)
    assert shape["type"] == "json-string"
    assert len(str(shape)) < 500


def test_response_shape_handles_json_recursion_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    def reject_deep_json(value: str) -> None:
        raise RecursionError

    monkeypatch.setattr("custom_components.dtek.api.client.json.loads", reject_deep_json)
    assert _response_shape("[0]") == "string"


@pytest.mark.asyncio
async def test_cabinet_profile_aggregates_all_sources() -> None:
    """The profile combines customer info, meters, balance and queue group."""
    session = MagicMock(spec=aiohttp.ClientSession)
    client = DtekApiClient(session=session)
    client.async_get_cabinet_objects_info = AsyncMock(
        return_value={
            "customer": {
                "account": "100000000000",
                "name": "Тестенко Т.Т.",
                "address": "с-ще Тестове, вул. Тестова буд. 1 Б",
                "objectType": "Житловий будинок",
                "demPerm": "40.2000000",
                "contractDate": "24.10.2024",
                "eic": "62Z1234567890123",
            },
            "place": {"address": "с-ще Тестове, вул. Тестова буд. 1 Б"},
        }
    )
    client.async_get_cabinet_meters = AsyncMock(
        return_value=[{"type": "GAMA", "construction": "G3M 144.230", "serialNumber": "_04860803"}]
    )
    client.async_get_cabinet_balance = AsyncMock(return_value=-12.5)
    client.async_get_cabinet_group = AsyncMock(return_value="GPV1.2")

    profile = await client.async_get_cabinet_profile("token", "100000000000")

    assert profile.customer_name == "Тестенко Т.Т."
    assert profile.eic == "62Z1234567890123"
    assert profile.meter_serial == "04860803"
    assert profile.meter_type == "GAMA G3M 144.230"
    assert profile.contract_capacity == "40.2 kW"
    assert profile.object_type == "Житловий будинок"
    assert profile.city == "с-ще Тестове"
    assert profile.street == "вул. Тестова"
    assert profile.house_number == "1Б"
    assert profile.balance == -12.5
    assert profile.group == "GPV1.2"


def test_parse_cabinet_address_variants() -> None:
    """Addresses with and without an explicit house marker are split correctly."""
    assert parse_cabinet_address("с-ще Тестове, вул. Тестова буд. 1 Б") == (
        "с-ще Тестове",
        "вул. Тестова",
        "1Б",
    )
    assert parse_cabinet_address("м. Дніпро, вул. Центральна 12") == (
        "м. Дніпро",
        "вул. Центральна",
        "12",
    )
    assert parse_cabinet_address("") == (None, None, None)


@pytest.mark.asyncio
async def test_post_ajax_starts_cooldown_on_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429 starts a cooldown instead of retrying after a few seconds."""
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr("custom_components.dtek.api.client.asyncio.sleep", fake_sleep)

    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    responses = [
        MockResponse(status=429),
        MockResponse(status=429),
        MockResponse(status=200, json_data={"data": "ok"}),
    ]
    session.post = MagicMock(side_effect=responses)

    client = DtekApiClient(session=session)
    client._csrf_token = "token"

    with pytest.raises(DtekRateLimitError, match="15 minutes"):
        await client._async_post_ajax({"method": "getSchedule"})

    assert session.post.call_count == 1
    assert delays == []


@pytest.mark.asyncio
async def test_post_ajax_does_not_retry_rate_limit_during_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    """Repeated calls after a 429 do not send further AJAX requests."""
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr("custom_components.dtek.api.client.asyncio.sleep", fake_sleep)

    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.post = MagicMock(return_value=MockResponse(status=429))

    client = DtekApiClient(session=session)
    client._csrf_token = "token"

    with pytest.raises(DtekRateLimitError, match="15 minutes"):
        await client._async_post_ajax({"method": "getSchedule"})

    with pytest.raises(DtekRateLimitError, match="another"):
        await client._async_post_ajax({"method": "getSchedule"})

    assert session.post.call_count == 1
    session.get.assert_not_called()
    assert delays == []


@pytest.mark.asyncio
async def test_portal_block_warning_has_safe_request_context(caplog: pytest.LogCaptureFixture) -> None:
    cookie = _synthetic_csrf_cookie()
    token = csrf_token_from_cookie(cookie)
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.post = MagicMock(return_value=MockResponse(status=403, text_data="synthetic response"))
    client = DtekApiClient(session=session, csrf_cookie=cookie)
    request = {
        "method": "getHomeNum",
        "data[1][name]": "street",
        "data[1][value]": "Synthetic Street 123",
    }

    with (
        caplog.at_level(logging.DEBUG, logger="custom_components.dtek.api.client"),
        pytest.raises(DtekRateLimitError),
    ):
        await client._async_post_ajax(request)

    warning = next(record.getMessage() for record in caplog.records if record.levelno == logging.WARNING)
    assert "method=POST" in warning
    assert "path=/ua/ajax" in warning
    assert "ajax_method=getHomeNum" in warning
    assert "status=403" in warning
    assert "incapsula_retry=false" in warning
    assert "csrf_cookie=yes" in warning
    assert "seconds_since_success=never" in warning
    assert "successful_requests_since_block=0" in warning
    assert cookie not in caplog.text
    assert token not in caplog.text
    assert "Synthetic Street 123" not in caplog.text
    assert "data[1][value]" not in caplog.text


@pytest.mark.asyncio
async def test_portal_block_warning_reports_recent_success_count(caplog: pytest.LogCaptureFixture) -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.get = MagicMock(
        return_value=MockResponse(status=200, text_data='<meta name="csrf-token" content="test_token">')
    )
    session.post = MagicMock(return_value=MockResponse(status=403))
    client = DtekApiClient(session)

    with caplog.at_level(logging.WARNING, logger="custom_components.dtek.api.client"):
        await client.async_ensure_csrf_token()
        with pytest.raises(DtekRateLimitError):
            await client._async_post_ajax({"method": "getHomeNum"})

    record = next(record for record in caplog.records if record.levelno == logging.WARNING)
    message = record.getMessage()
    assert "seconds_since_success=never" not in message
    assert "successful_requests_since_block=1" in message


@pytest.mark.asyncio
async def test_incapsula_retry_warning_and_incident_id_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.post = MagicMock(
        side_effect=[
            MockResponse(status=403, text_data="first challenge", cookies={"incap": "synthetic"}),
            MockResponse(
                status=200,
                text_data='<iframe src="/_Incapsula_Resource?incident_id=12345-67890"></iframe>',
            ),
        ]
    )
    client = DtekApiClient(session=session, csrf_cookie=_synthetic_csrf_cookie())

    with (
        caplog.at_level(logging.DEBUG, logger="custom_components.dtek.api.client"),
        pytest.raises(DtekRateLimitError),
    ):
        await client._async_post_ajax({"method": "checkDisconUpdate"})

    warning = next(record.getMessage() for record in caplog.records if record.levelno == logging.WARNING)
    assert "incapsula_retry=true" in warning
    request_lines = [record.getMessage() for record in caplog.records if "DTEK portal request" in record.getMessage()]
    assert len(request_lines) == 2
    assert "status=403" in request_lines[0]
    assert "status=200" in request_lines[1]
    assert "incapsula_incident_id=12345-67890" in request_lines[1]


@pytest.mark.asyncio
async def test_portal_recovery_info_is_logged_once(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = MagicMock(side_effect=[1000.0, 1000.0, 1000.0, *([1900.0] * 10)])
    monkeypatch.setattr("custom_components.dtek.api.client.monotonic", clock)
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.get = MagicMock(
        side_effect=[
            MockResponse(status=403),
            MockResponse(status=200, text_data='<meta name="csrf-token" content="test_token">'),
        ]
    )
    client = DtekApiClient(session)

    with caplog.at_level(logging.INFO, logger="custom_components.dtek.api.client"):
        with pytest.raises(DtekRateLimitError):
            await client.async_ensure_csrf_token()
        assert await client.async_ensure_csrf_token() == "test_token"
        assert await client.async_ensure_csrf_token() == "test_token"

    recovery = [record for record in caplog.records if "DTEK portal recovered" in record.getMessage()]
    assert len(recovery) == 1
    assert "after 900.0 seconds" in recovery[0].getMessage()
    assert "method=GET path=/ua/shutdowns" in recovery[0].getMessage()


@pytest.mark.asyncio
async def test_successful_ajax_debug_logs_only_safe_request_metadata(caplog: pytest.LogCaptureFixture) -> None:
    cookie = _synthetic_csrf_cookie()
    token = csrf_token_from_cookie(cookie)
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.post = MagicMock(
        side_effect=[
            MockResponse(status=403, cookies={"incap": "synthetic"}),
            MockResponse(status=200, json_data={"result": False}),
        ]
    )
    client = DtekApiClient(session=session, csrf_cookie=cookie)

    with caplog.at_level(logging.DEBUG, logger="custom_components.dtek.api.client"):
        await client._async_post_ajax(
            {
                "method": "checkDisconUpdate",
                "data[1][name]": "street",
                "data[1][value]": "Synthetic Street 123",
            }
        )

    request_lines = [record.getMessage() for record in caplog.records if "DTEK portal request" in record.getMessage()]
    assert len(request_lines) == 2
    assert all("method=POST path=/ua/ajax ajax_method=checkDisconUpdate" in line for line in request_lines)
    assert "status=403" in request_lines[0] and "status=200" in request_lines[1]
    assert cookie not in caplog.text
    assert token not in caplog.text
    assert "Synthetic Street 123" not in caplog.text
    assert "data[1][value]" not in caplog.text


def test_incapsula_incident_id_parser_handles_text_and_resource_url() -> None:
    assert DtekApiClient._incapsula_incident_id("Incapsula incident ID: 12345-67890") == "12345-67890"
    assert DtekApiClient._incapsula_incident_id('<iframe src="/_Incapsula_Resource?incident_id=54321-09876">') == (
        "54321-09876"
    )


@pytest.mark.asyncio
async def test_post_ajax_retries_on_network_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Network failures are retried with backoff before succeeding."""
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr("custom_components.dtek.api.client.asyncio.sleep", fake_sleep)

    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.post = MagicMock(
        side_effect=[
            aiohttp.ClientConnectionError("connection reset"),
            MockResponse(status=200, json_data={"data": "ok"}),
        ]
    )

    client = DtekApiClient(session=session)
    client._csrf_token = "token"

    result = await client._async_post_ajax({"method": "getSchedule"})

    assert result == {"data": "ok"}
    assert len(delays) == 1


@pytest.mark.asyncio
async def test_post_ajax_raises_connection_error_after_max_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Persistent network failures give up and raise DtekConnectionError."""

    async def fake_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr("custom_components.dtek.api.client.asyncio.sleep", fake_sleep)

    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.post = MagicMock(side_effect=aiohttp.ClientConnectionError("network down"))

    client = DtekApiClient(session=session)
    client._csrf_token = "token"

    with pytest.raises(DtekConnectionError, match="Connection failed"):
        await client._async_post_ajax({"method": "getSchedule"})

    assert session.post.call_count == MAX_RETRIES + 1


@pytest.mark.asyncio
async def test_post_ajax_retries_on_server_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP 5xx is retried with backoff before succeeding."""
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr("custom_components.dtek.api.client.asyncio.sleep", fake_sleep)

    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.post = MagicMock(
        side_effect=[
            MockResponse(status=503),
            MockResponse(status=200, json_data={"data": "ok"}),
        ]
    )

    client = DtekApiClient(session=session)
    client._csrf_token = "token"

    result = await client._async_post_ajax({"method": "getSchedule"})

    assert result == {"data": "ok"}
    assert len(delays) == 1


def _house(**kwargs: Any) -> DtekHouseInfo:
    """Build a DtekHouseInfo with getHomeNum defaults."""
    defaults: dict[str, Any] = {
        "house_num": "7",
        "group": "GPV1.2",
        "sub_type": "",
        "start_date": "",
        "end_date": "",
        "outage_type": "",
    }
    defaults.update(kwargs)
    return DtekHouseInfo(**defaults)


def test_parse_house_outage_planned_works() -> None:
    """type=1 maps to a planned maintenance window."""
    event = parse_house_outage(_house(outage_type="1", start_date="10:00 24.09.2026", end_date="17:00 24.09.2026"))

    assert event is not None
    assert event.outage_type == "planned"
    assert event.start == datetime(2026, 9, 24, 10, 0, tzinfo=DTEK_TIMEZONE)
    assert event.end == datetime(2026, 9, 24, 17, 0, tzinfo=DTEK_TIMEZONE)
    assert event.description == "Планові ремонтні роботи"
    assert event.group == "GPV1.2"


def test_parse_house_outage_emergency_uses_sub_type_text() -> None:
    """type=2 keeps the portal's free-text reason."""
    event = parse_house_outage(
        _house(
            outage_type="2",
            sub_type="Аварійні ремонтні роботи",
            start_date="07:56 02.07.2025",
            end_date="15:25 01.10.2026",
        )
    )

    assert event is not None
    assert event.outage_type == "emergency"
    assert event.description == "Аварійні ремонтні роботи"


def test_parse_house_outage_without_window_returns_none() -> None:
    """An unaffected address carries empty date fields."""
    assert parse_house_outage(_house()) is None


def test_parse_house_outage_ignores_malformed_dates() -> None:
    """A malformed timestamp must not raise."""
    assert parse_house_outage(_house(outage_type="1", start_date="not-a-date", end_date="17:00 24.09.2026")) is None


def test_parse_house_outage_rejects_end_before_start() -> None:
    """An inverted window is not a usable event."""
    assert (
        parse_house_outage(_house(outage_type="1", start_date="17:00 24.09.2026", end_date="10:00 24.09.2026")) is None
    )


def test_parse_house_outage_ignores_unknown_type() -> None:
    """An undocumented type code must not be reported as a real outage."""
    assert (
        parse_house_outage(_house(outage_type="7", start_date="10:00 24.09.2026", end_date="17:00 24.09.2026")) is None
    )


def test_parse_house_outage_ignores_missing_type() -> None:
    """A window with no type must not be fabricated into an emergency."""
    assert (
        parse_house_outage(_house(outage_type="", start_date="10:00 24.09.2026", end_date="17:00 24.09.2026")) is None
    )


def test_parse_house_outage_is_timezone_aware_in_source_zone() -> None:
    """Wall-clock portal times are anchored to Ukraine, not to the host."""
    event = parse_house_outage(_house(outage_type="1", start_date="10:00 24.09.2026", end_date="17:00 24.09.2026"))

    assert event is not None
    assert event.start.tzinfo is not None
    # 24 September is summer time in Kyiv: UTC+3.
    assert event.start.utcoffset() == timedelta(hours=3)
    assert event.start.astimezone(UTC) == datetime(2026, 9, 24, 7, 0, tzinfo=UTC)


def test_parse_house_outage_handles_winter_time() -> None:
    """A January window uses UTC+2, so DST is applied rather than a fixed offset."""
    event = parse_house_outage(_house(outage_type="1", start_date="10:00 15.01.2026", end_date="17:00 15.01.2026"))

    assert event is not None
    assert event.start.utcoffset() == timedelta(hours=2)


def test_ensure_dtek_timezone_leaves_aware_values_untouched() -> None:
    """An already-aware timestamp must not be re-anchored."""
    aware = datetime(2026, 9, 24, 10, 0, tzinfo=UTC)

    assert ensure_dtek_timezone(aware) is aware
    assert ensure_dtek_timezone(datetime(2026, 9, 24, 10, 0)).tzinfo is DTEK_TIMEZONE


@pytest.mark.asyncio
async def test_get_schedule_returns_empty_on_unknown_method() -> None:
    """A region without checkDisconUpdate answers 'Unknown method!' and yields no events."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.post = MagicMock(
        return_value=MockResponse(status=200, json_data={"result": False, "error": ["Unknown method!"]})
    )

    client = DtekApiClient(session=session)
    client._csrf_token = "token"

    assert await client.async_get_schedule(group="GPV1.2") == []


# Kyiv midnight of 2026-12-09 (UTC+2).
SCHEDULE_DAY_TS = 1796767200


def _schedule_payload(update: str = "08.12.2026 21:52") -> dict[str, Any]:
    hours = {str(hour): "yes" for hour in range(1, 25)}
    hours.update({"1": "no", "2": "first", "5": "second", "6": "no", "10": "maybe", "11": "mfirst"})
    return {
        "result": True,
        "fact": {
            "data": {str(SCHEDULE_DAY_TS): {"GPV1.2": hours, "GPV2.1": {"1": "yes"}}},
            "update": update,
            "today": SCHEDULE_DAY_TS,
        },
        "preset": {"data": {}},
    }


def test_parse_group_schedule_reads_days_and_version() -> None:
    """The fact block becomes Kyiv-midnight days with integer hour slots."""
    schedule = parse_group_schedule(_schedule_payload())

    assert schedule is not None
    assert schedule.update == "08.12.2026 21:52"
    assert schedule.updated_at == datetime(2026, 12, 8, 21, 52, tzinfo=DTEK_TIMEZONE)
    day = datetime(2026, 12, 9, tzinfo=DTEK_TIMEZONE)
    assert list(schedule.days) == [day]
    assert schedule.days[day]["GPV1.2"][2] == "first"


def test_parse_group_schedule_without_fact_is_none() -> None:
    """A response without a fact block carries no schedule."""
    assert parse_group_schedule({"result": True}) is None


def test_schedule_events_merge_adjacent_slots_and_skip_probable() -> None:
    """Full and half-hour slots merge into windows; "maybe" slots are not outages."""
    schedule = parse_group_schedule(_schedule_payload())
    assert schedule is not None

    events = schedule_events_for_group(schedule, "ГПВ1.2")

    def at(hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 12, 9, hour, minute, tzinfo=DTEK_TIMEZONE)

    assert [(e.start, e.end) for e in events] == [(at(0), at(1, 30)), (at(4, 30), at(6))]
    assert {e.outage_type for e in events} == {"stabilization_schedule"}
    assert {e.group for e in events} == {"GPV1.2"}
    assert schedule_events_for_group(schedule, "1.2") == events
    assert schedule_events_for_group(schedule, "GPV2.1") == []


def test_hourly_schedule_for_group_keys_slots_by_start_time() -> None:
    """The table mirrors the portal grid: one row per day, slots keyed by start time."""
    schedule = parse_group_schedule(_schedule_payload())
    assert schedule is not None

    table = hourly_schedule_for_group(schedule, "GPV1.2")

    assert list(table) == ["2026-12-09"]
    assert len(table["2026-12-09"]) == 24
    assert table["2026-12-09"]["00:00"] == "no"
    assert table["2026-12-09"]["01:00"] == "first"
    assert table["2026-12-09"]["23:00"] == "yes"
    assert hourly_schedule_for_group(schedule, "GPV9.9") == {}


@pytest.mark.asyncio
async def test_get_schedule_polls_only_for_changes() -> None:
    """The first poll asks for everything; later polls send the known version."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.post = MagicMock(
        side_effect=[
            MockResponse(status=200, json_data=_schedule_payload()),
            MockResponse(status=200, json_data={"result": False}),
        ]
    )
    client = DtekApiClient(session=session)
    client._csrf_token = "token"

    first = await client.async_get_schedule(group="GPV1.2")
    second = await client.async_get_schedule(group="GPV1.2")

    assert len(first) == 2
    assert second == first
    sent = [call.kwargs["data"] for call in session.post.call_args_list]
    assert sent[0] == {"method": "checkDisconUpdate", "update": "01.01.2000 00:00"}
    assert sent[1] == {"method": "checkDisconUpdate", "update": "08.12.2026 21:52"}
    assert client.group_schedule is not None


@pytest.mark.asyncio
async def test_ajax_retries_once_after_incapsula_issues_cookies() -> None:
    """A first-contact 403 that sets Incapsula cookies is retried, not treated as a block."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.post = MagicMock(
        side_effect=[
            MockResponse(status=403, text_data="<html></html>", cookies={"visid_incap_1": "x"}),
            MockResponse(status=200, json_data=_schedule_payload()),
        ]
    )
    client = DtekApiClient(session=session)
    client._csrf_token = "token"

    events = await client.async_get_schedule(group="GPV1.2")

    assert len(events) == 2
    assert session.post.call_count == 2
    client.raise_if_portal_cooling_down()


@pytest.mark.asyncio
async def test_ajax_403_after_retry_pauses_portal() -> None:
    """A 403 that persists after the cookie retry still pauses the portal."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    session.post = MagicMock(
        side_effect=[
            MockResponse(status=403, cookies={"visid_incap_1": "x"}),
            MockResponse(status=403, cookies={"incap_ses_1": "y"}),
        ]
    )
    client = DtekApiClient(session=session)
    client._csrf_token = "token"

    with pytest.raises(DtekRateLimitError, match="15 minutes"):
        await client.async_get_schedule(group="GPV1.2")
    assert session.post.call_count == 2


@pytest.mark.asyncio
async def test_csrf_retries_once_after_incapsula_stub_with_cookies(mock_html_with_csrf: str) -> None:
    """The Incapsula stub on first contact is retried once with the cookies it issued."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    stub = '<html><script src="/_Incapsula_Resource?SWJIYLWA=1"></script></html>'
    session.get = MagicMock(
        side_effect=[
            MockResponse(status=200, text_data=stub, cookies={"visid_incap_1": "x"}),
            MockResponse(status=200, text_data=mock_html_with_csrf),
        ]
    )
    client = DtekApiClient(session=session)

    assert await client.async_ensure_csrf_token()
    assert session.get.call_count == 2


@pytest.mark.asyncio
async def test_csrf_stub_after_retry_pauses_portal() -> None:
    """A stub that persists after the cookie retry still pauses the portal."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.cookie_jar = []
    stub = '<html><script src="/_Incapsula_Resource?SWJIYLWA=1"></script></html>'
    session.get = MagicMock(
        side_effect=[
            MockResponse(status=200, text_data=stub, cookies={"visid_incap_1": "x"}),
            MockResponse(status=200, text_data=stub, cookies={"incap_ses_1": "y"}),
        ]
    )
    client = DtekApiClient(session=session)

    with pytest.raises(DtekRateLimitError, match="15 minutes"):
        await client.async_ensure_csrf_token()
    assert session.get.call_count == 2


@pytest.mark.asyncio
async def test_get_schedule_without_group_skips_request() -> None:
    """Address entries without a known queue do not poll the schedule."""
    session = MagicMock(spec=aiohttp.ClientSession)
    client = DtekApiClient(session=session)

    assert await client.async_get_schedule(group=None) == []
    session.post.assert_not_called()


def test_normalize_house_number_folds_separators_and_lookalikes() -> None:
    """The portal writes 1/Б where the cabinet returns 1Б."""
    assert normalize_house_number("1/Б") == normalize_house_number("1Б")
    assert normalize_house_number(" 1 / б ") == normalize_house_number("1Б")
    # Latin B typed instead of Cyrillic Б.
    assert normalize_house_number("1/B") == normalize_house_number("1Б")
    assert normalize_house_number("12-A") == normalize_house_number("12А")


def test_find_house_info_matches_across_formats() -> None:
    """A cabinet-derived house number resolves against portal keys."""
    houses = {
        "1": _house(house_num="1"),
        "1/А": _house(house_num="1/А"),
        "1/Б": _house(house_num="1/Б", outage_type="1"),
    }

    # Regression: the cabinet stores "1Б" while the portal key is "1/Б", so
    # exact matching silently dropped the house and every outage with it.
    matched = find_house_info(houses, "1Б")
    assert matched is not None
    assert matched.house_num == "1/Б"

    # An exact key still wins and must not be confused with its neighbours.
    assert find_house_info(houses, "1/А").house_num == "1/А"
    assert find_house_info(houses, "1").house_num == "1"


def test_find_house_info_returns_none_when_absent() -> None:
    """A house that genuinely is not listed yields None rather than a guess."""
    houses = {"1": _house(house_num="1")}
    assert find_house_info(houses, "99") is None
    assert find_house_info(houses, "") is None
    assert find_house_info(houses, None) is None
