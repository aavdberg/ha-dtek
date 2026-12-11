"""Tests for config entry setup helpers."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from homeassistant.exceptions import ConfigEntryNotReady

from custom_components.dtek import _async_persist_discovered_data, async_setup_entry, async_unload_entry
from custom_components.dtek.api import DtekApiClient, DtekRateLimitError
from custom_components.dtek.api.models import DtekCabinetProfile, DtekCabinetUser
from custom_components.dtek.const import CONF_HOUSE_UPDATE_INTERVAL, CONF_UPDATE_INTERVAL
from custom_components.dtek.coordinator import DtekDataUpdateCoordinator


def test_persist_discovered_data_updates_stale_values() -> None:
    """Stale queue group and empty address fields are refreshed."""
    hass = MagicMock()
    entry = MagicMock()
    entry.data = {"group": "GPV1.1", "eic": "", "city": "", "account": "12345678"}

    _async_persist_discovered_data(
        hass,
        entry,
        {
            "group": "GPV1.2",
            "eic": "62Z1234567890123",
            "city": "с-ще Тестове",
            "account": "12345678",
        },
    )

    hass.config_entries.async_update_entry.assert_called_once()
    _, kwargs = hass.config_entries.async_update_entry.call_args
    assert kwargs["data"]["group"] == "GPV1.2"
    assert kwargs["data"]["eic"] == "62Z1234567890123"
    assert kwargs["data"]["city"] == "с-ще Тестове"


def test_persist_discovered_data_skips_when_unchanged() -> None:
    """No write happens when nothing new was discovered."""
    hass = MagicMock()
    entry = MagicMock()
    entry.data = {"group": "GPV1.2", "eic": "62Z1234567890123"}

    _async_persist_discovered_data(hass, entry, {"group": "GPV1.2", "eic": None, "city": None})

    hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.asyncio
async def test_setup_retries_skip_all_requests_during_portal_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a cabinet, setup/reload makes no requests during the public cooldown."""
    session = MagicMock(spec=aiohttp.ClientSession)
    session.close = AsyncMock()
    response = MagicMock()
    response.status = 403
    response.cookies = {}
    response.text = AsyncMock(return_value="")
    response.__aenter__.return_value = response
    session.get.return_value = response
    with pytest.raises(DtekRateLimitError):
        await DtekApiClient(session).async_ensure_csrf_token()

    hass = MagicMock()
    hass.session = session
    monkeypatch.setattr("custom_components.dtek.create_portal_session", lambda: session)
    entry = MagicMock()
    entry.data = {"dso": "dtek-dnem"}
    entry.options = {}
    for _ in range(3):
        with pytest.raises(ConfigEntryNotReady, match="portal requests paused"):
            await async_setup_entry(hass, entry)

    assert session.get.call_count == 1
    session.post.assert_not_called()
    hass.config_entries.async_forward_entry_setups.assert_not_called()


@pytest.mark.asyncio
async def test_failed_setup_closes_owned_session_without_creating_ha_session(monkeypatch: pytest.MonkeyPatch) -> None:
    owned_session = MagicMock()
    owned_session.close = AsyncMock()
    client = MagicMock()
    monkeypatch.setattr("custom_components.dtek.create_portal_session", lambda: owned_session)
    monkeypatch.setattr("custom_components.dtek.DtekApiClient", lambda **kwargs: client)
    monkeypatch.setattr(
        "custom_components.dtek._async_setup_with_client",
        AsyncMock(side_effect=ConfigEntryNotReady("test setup failure")),
    )
    ha_session_factory = MagicMock(side_effect=AssertionError("must use an owned aiohttp session"))
    monkeypatch.setattr("homeassistant.helpers.aiohttp_client.async_create_clientsession", ha_session_factory)
    entry = MagicMock()
    entry.data = {"dso": "dtek-dnem"}
    entry.options = {}

    with pytest.raises(ConfigEntryNotReady):
        await async_setup_entry(MagicMock(), entry)

    owned_session.close.assert_awaited_once()
    ha_session_factory.assert_not_called()


@pytest.mark.asyncio
async def test_setup_loads_cabinet_during_public_portal_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    """A working cabinet allows platforms to load with outage data unavailable."""
    client = MagicMock()
    client.raise_if_portal_cooling_down.side_effect = DtekRateLimitError("requests paused")
    client.async_cabinet_authenticate = AsyncMock(
        return_value=DtekCabinetUser(token="test_token", phone="test_phone", primary_account="test_account")
    )
    client.async_get_cabinet_profile = AsyncMock(return_value=DtekCabinetProfile(meter_serial="test_meter"))
    client.async_get_home_numbers = AsyncMock()
    client.async_get_schedule = AsyncMock()
    session = MagicMock(spec=aiohttp.ClientSession)
    session.close = AsyncMock()
    client.session = session
    monkeypatch.setattr("custom_components.dtek.DtekApiClient", lambda **kwargs: client)
    monkeypatch.setattr("custom_components.dtek.create_portal_session", lambda: session)

    async def first_refresh(coordinator: DtekDataUpdateCoordinator) -> None:
        coordinator.data = await coordinator._async_update_data()

    monkeypatch.setattr(DtekDataUpdateCoordinator, "async_config_entry_first_refresh", first_refresh)
    hass = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    entry = MagicMock()
    entry.data = {"dso": "dtek-dnem", "phone": "test_phone", "password": "test_password"}
    entry.options = {}

    assert await async_setup_entry(hass, entry) is True
    assert entry.runtime_data.coordinator.data.meter_serial == "test_meter"
    assert entry.runtime_data.coordinator.data.outage_data_available is False
    client.async_cabinet_authenticate.assert_awaited_once()
    client.async_get_home_numbers.assert_not_awaited()
    client.async_get_schedule.assert_not_awaited()
    hass.config_entries.async_forward_entry_setups.assert_awaited_once()
    stop_callback = hass.bus.async_listen_once.call_args.args[1]
    await stop_callback(MagicMock())
    session.close.assert_awaited_once()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    assert await async_unload_entry(hass, entry)
    assert session.close.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "schedule_minutes", "house_minutes"),
    [
        ({}, 5, 15),
        ({CONF_UPDATE_INTERVAL: 30}, 30, 15),
        ({CONF_UPDATE_INTERVAL: 10, CONF_HOUSE_UPDATE_INTERVAL: 25}, 10, 25),
    ],
)
async def test_setup_passes_both_polling_intervals_to_coordinator(
    options: dict[str, int], schedule_minutes: int, house_minutes: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = MagicMock()
    client.raise_if_portal_cooling_down = MagicMock()
    session = MagicMock(spec=aiohttp.ClientSession)
    session.close = AsyncMock()
    client.session = session
    monkeypatch.setattr("custom_components.dtek.DtekApiClient", lambda **kwargs: client)
    monkeypatch.setattr("custom_components.dtek.create_portal_session", lambda: session)

    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()
    coordinator.group = "GPV1.2"
    coordinator.city = "Synthetic City"
    coordinator.street = "Synthetic Street"
    coordinator.house_number = "1"
    coordinator.cabinet_eic = None
    coordinator_factory = MagicMock(return_value=coordinator)
    monkeypatch.setattr("custom_components.dtek.DtekDataUpdateCoordinator", coordinator_factory)
    hass = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    entry = MagicMock()
    entry.data = {
        "dso": "dtek-dnem",
        "group": "GPV1.2",
        "city": "Synthetic City",
        "street": "Synthetic Street",
        "house_number": "1",
    }
    entry.options = options

    assert await async_setup_entry(hass, entry)

    assert coordinator_factory.call_args.kwargs["update_interval"] == timedelta(minutes=schedule_minutes)
    assert coordinator_factory.call_args.kwargs["house_update_interval"] == timedelta(minutes=house_minutes)
