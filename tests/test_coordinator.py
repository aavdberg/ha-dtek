"""Unit tests for DtekDataUpdateCoordinator."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed

import custom_components.dtek.coordinator as coordinator_module
from custom_components.dtek.api.client import DTEK_TIMEZONE, parse_group_schedule
from custom_components.dtek.api.exceptions import DtekConnectionError, DtekCsrfError, DtekError, DtekRateLimitError
from custom_components.dtek.api.models import (
    DtekAddressLookupResult,
    DtekCabinetProfile,
    DtekHouseInfo,
    DtekOutageEvent,
)
from custom_components.dtek.button import DtekRefreshButton
from custom_components.dtek.coordinator import DtekDataUpdateCoordinator, UpdateFailed


class FrozenDateTime(datetime):
    """Replaceable coordinator clock for polling interval tests."""

    current = datetime(2026, 12, 11, 9, 0, tzinfo=DTEK_TIMEZONE)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def skip_portal_request_spacing(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Keep coordinator tests fast while allowing request-order assertions."""
    sleep = AsyncMock()
    monkeypatch.setattr("custom_components.dtek.coordinator.asyncio.sleep", sleep)
    schedule_events = coordinator_module.schedule_events_for_group

    def schedule_events_for_test_result(schedule, group: str):
        if isinstance(schedule, list):
            return schedule
        if isinstance(schedule, dict):
            return schedule.get(group, [])
        return schedule_events(schedule, group)

    monkeypatch.setattr(coordinator_module, "schedule_events_for_group", schedule_events_for_test_result)
    return sleep


@pytest.mark.asyncio
async def test_coordinator_cooldown_without_cabinet_data_keeps_update_failed() -> None:
    """A cooldown and a failed cabinet must not become a successful empty schedule."""
    client = MagicMock()
    client.raise_if_portal_cooling_down.side_effect = DtekRateLimitError("portal requests paused")
    client.async_get_cabinet_profile = AsyncMock(side_effect=DtekConnectionError("cabinet down"))
    client.async_get_home_numbers = AsyncMock()
    client.async_get_group_schedule = AsyncMock()
    coordinator = DtekDataUpdateCoordinator(
        hass=MagicMock(),
        client=client,
        group="GPV1.2",
        cabinet_token="test_token",
        cabinet_account="test_account",
    )

    with pytest.raises(UpdateFailed, match="portal requests paused"):
        await coordinator._async_update_data()
    assert coordinator.data is None
    client.async_get_cabinet_profile.assert_awaited_once()
    client.async_get_home_numbers.assert_not_called()
    client.async_get_group_schedule.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["cooldown", "address", "schedule"])
@pytest.mark.parametrize("error_type", [DtekRateLimitError, DtekConnectionError, DtekError])
async def test_cabinet_data_survives_public_portal_failure(
    failure_stage: str, error_type: type[DtekError], caplog: pytest.LogCaptureFixture
) -> None:
    """A working cabinet keeps data available without claiming a known grid status."""
    client = MagicMock()
    client.async_get_cabinet_profile = AsyncMock(
        return_value=DtekCabinetProfile(meter_serial="test_meter", balance=0.0)
    )
    client.async_get_home_numbers = AsyncMock(return_value=DtekAddressLookupResult(result=True))
    client.async_get_group_schedule = AsyncMock(return_value=[])
    error = error_type("private_city private_street private_house private_response")
    if failure_stage == "cooldown":
        client.raise_if_portal_cooling_down.side_effect = error
    elif failure_stage == "address":
        client.async_get_home_numbers.side_effect = error
    else:
        client.async_get_group_schedule.side_effect = error
    coordinator = DtekDataUpdateCoordinator(
        hass=MagicMock(),
        client=client,
        group="GPV1.2",
        city="Test city",
        street="Test street",
        cabinet_token="test_token",
        cabinet_account="test_account",
    )

    state = await coordinator._async_update_data()

    assert state.meter_serial == "test_meter"
    assert state.balance == 0.0
    assert state.outage_data_available is False
    assert state.power_expected is None
    assert state.events == []
    assert state.current_outage is None
    assert state.next_outage is None
    assert state.flags == {}
    assert "cabinet data remains available" in caplog.text
    assert error_type.__name__ in caplog.text
    assert all(
        value not in caplog.text for value in ("private_city", "private_street", "private_house", "private_response")
    )
    if failure_stage == "cooldown":
        client.async_get_home_numbers.assert_not_awaited()
        client.async_get_group_schedule.assert_not_awaited()
    elif failure_stage == "schedule":
        client.async_get_home_numbers.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cabinet_result", [None, DtekCabinetProfile(account="test_account")])
async def test_empty_cabinet_does_not_mask_failed_outages(cabinet_result: DtekCabinetProfile | None) -> None:
    """A successful but empty profile does not count as independent fresh data."""
    client = MagicMock()
    client.async_get_cabinet_profile = AsyncMock(return_value=cabinet_result)
    client.raise_if_portal_cooling_down.side_effect = DtekRateLimitError("requests paused")
    coordinator = DtekDataUpdateCoordinator(
        hass=MagicMock(),
        client=client,
        group="GPV1.2",
        cabinet_token="test_token",
        cabinet_account="test_account",
    )
    with pytest.raises(UpdateFailed, match="requests paused"):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_both_sources_fail_after_successful_cabinet_update() -> None:
    """Retained metadata must not hide a later failure of both data sources."""
    client = MagicMock()
    client.async_get_cabinet_profile = AsyncMock(
        side_effect=[DtekCabinetProfile(meter_serial="test_meter"), DtekConnectionError("cabinet down")]
    )
    client.raise_if_portal_cooling_down.side_effect = DtekRateLimitError("requests paused")
    coordinator = DtekDataUpdateCoordinator(
        hass=MagicMock(),
        client=client,
        group="GPV1.2",
        cabinet_token="test_token",
        cabinet_account="test_account",
    )
    state = await coordinator._async_update_data()
    assert state.meter_serial == "test_meter"
    with pytest.raises(UpdateFailed, match="requests paused"):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_public_portal_recovers_after_partial_update() -> None:
    """A later successful outage request restores a known outage state."""
    client = MagicMock()
    client.async_get_cabinet_profile = AsyncMock(return_value=DtekCabinetProfile(meter_serial="test_meter"))
    client.raise_if_portal_cooling_down.side_effect = [DtekRateLimitError("requests paused"), None]
    now = datetime.now(DTEK_TIMEZONE)
    event = DtekOutageEvent(
        start=now - timedelta(minutes=10),
        end=now + timedelta(hours=1),
        outage_type="emergency",
        description="Test outage",
    )
    client.async_get_group_schedule = AsyncMock(return_value=[event])
    coordinator = DtekDataUpdateCoordinator(
        hass=MagicMock(),
        client=client,
        group="GPV1.2",
        cabinet_token="test_token",
        cabinet_account="test_account",
    )
    assert (await coordinator._async_update_data()).outage_data_available is False
    recovered = await coordinator._async_update_data()
    assert recovered.outage_data_available is True
    assert recovered.power_expected is False
    assert recovered.current_outage == event


@pytest.mark.asyncio
async def test_coordinator_update_data_with_address() -> None:
    """Test coordinator updating data with address information."""
    hass = MagicMock()
    client = MagicMock()

    # Mock get_home_numbers
    lookup = DtekAddressLookupResult(
        result=True,
        show_cur_outage_param=True,
        show_cur_schedule=True,
        show_table_schedule=True,
        show_table_plan=False,
        show_table_fact=True,
        show_user_group=True,
        houses={
            "1": DtekHouseInfo(
                house_num="1",
                group="GPV1.2",
                sub_type_reason=["GPV1.2"],
            )
        },
    )
    client.async_get_home_numbers = AsyncMock(return_value=lookup)

    # Mock get_schedule with an upcoming outage
    now = datetime.now(DTEK_TIMEZONE)
    event = DtekOutageEvent(
        start=now + timedelta(hours=2),
        end=now + timedelta(hours=5),
        outage_type="planned",
        description="Planned maintenance",
        group="GPV1.2",
    )
    client.async_get_group_schedule = AsyncMock(return_value=[event])

    coordinator = DtekDataUpdateCoordinator(
        hass=hass,
        client=client,
        group="GPV1.2",
        city="м. Дніпро",
        street="вул. Центральна",
        house_number="1",
    )

    state = await coordinator._async_update_data()

    assert state.group == "GPV1.2"
    assert state.power_expected is True
    assert state.current_outage is None
    assert state.next_outage is not None
    assert state.next_outage.description == "Planned maintenance"
    assert len(state.events) == 1
    assert state.flags["show_cur_outage_param"] is True


@pytest.mark.asyncio
async def test_coordinator_carries_portal_data_updated_timestamp() -> None:
    timestamp = datetime(2026, 12, 10, 11, 6, tzinfo=DTEK_TIMEZONE)
    client = MagicMock()
    client.async_get_home_numbers = AsyncMock(return_value=DtekAddressLookupResult(result=True, updated_at=timestamp))
    client.async_get_group_schedule = AsyncMock(return_value=[])
    state = await DtekDataUpdateCoordinator(
        MagicMock(), client, "GPV1.2", city="Synthetic City", street="Synthetic Street"
    )._async_update_data()
    assert state.portal_data_updated == timestamp


@pytest.mark.asyncio
async def test_coordinator_active_outage_power_expected_false() -> None:
    """Test power_expected is False when current outage is active."""
    hass = MagicMock()
    client = MagicMock()
    client.async_get_home_numbers = AsyncMock()

    now = datetime.now(DTEK_TIMEZONE)
    active_outage = DtekOutageEvent(
        start=now - timedelta(minutes=30),
        end=now + timedelta(hours=2),
        outage_type="emergency",
        description="Transformer repair",
        group="GPV1.2",
    )
    client.async_get_group_schedule = AsyncMock(return_value=[active_outage])

    coordinator = DtekDataUpdateCoordinator(
        hass=hass,
        client=client,
        group="GPV1.2",
    )

    state = await coordinator._async_update_data()

    assert state.power_expected is False
    assert state.current_outage is not None
    assert state.current_outage.description == "Transformer repair"


@pytest.mark.asyncio
@pytest.mark.parametrize("house_starts_later", [False, True])
async def test_active_house_outage_wins_over_schedule(house_starts_later: bool) -> None:
    now = datetime.now(DTEK_TIMEZONE)
    house_start = now - timedelta(minutes=10) if not house_starts_later else now - timedelta(minutes=2)
    house_end = now + timedelta(hours=1)
    schedule = DtekOutageEvent(
        start=now - timedelta(minutes=15), end=now + timedelta(hours=2), outage_type="planned", description="Schedule"
    )
    house = DtekHouseInfo(
        house_num="1",
        start_date=house_start.strftime("%H:%M %d.%m.%Y"),
        end_date=house_end.strftime("%H:%M %d.%m.%Y"),
        outage_type="2",
        sub_type="House outage",
    )
    client = MagicMock()
    client.async_get_home_numbers = AsyncMock(return_value=DtekAddressLookupResult(result=True, houses={"1": house}))
    client.async_get_group_schedule = AsyncMock(return_value=[schedule])
    coordinator = DtekDataUpdateCoordinator(
        MagicMock(), client, "GPV1.2", city="Synthetic City", street="Synthetic Street", house_number="1"
    )

    state = await coordinator._async_update_data()
    assert state.current_outage is not None
    assert state.current_outage.description == "House outage"
    assert state.current_outage.start == house_start.replace(second=0, microsecond=0)
    assert len(state.events) == 2


@pytest.mark.asyncio
async def test_schedule_is_current_after_house_outage_ends() -> None:
    now = datetime.now(DTEK_TIMEZONE)
    house = DtekHouseInfo(
        house_num="1",
        start_date=(now - timedelta(hours=2)).strftime("%H:%M %d.%m.%Y"),
        end_date=(now - timedelta(minutes=1)).strftime("%H:%M %d.%m.%Y"),
        outage_type="2",
        sub_type="House outage",
    )
    schedule = DtekOutageEvent(
        start=now - timedelta(minutes=30), end=now + timedelta(hours=1), outage_type="planned", description="Schedule"
    )
    client = MagicMock()
    client.async_get_home_numbers = AsyncMock(return_value=DtekAddressLookupResult(result=True, houses={"1": house}))
    client.async_get_group_schedule = AsyncMock(return_value=[schedule])
    state = await DtekDataUpdateCoordinator(
        MagicMock(), client, "GPV1.2", city="Synthetic City", street="Synthetic Street", house_number="1"
    )._async_update_data()
    assert state.current_outage == schedule


def _poll_test_lookup(*, start: str = "08:00 11.12.2026", end: str = "10:00 11.12.2026") -> DtekAddressLookupResult:
    return DtekAddressLookupResult(
        result=True,
        show_cur_outage_param=True,
        show_cur_schedule=True,
        show_table_schedule=True,
        houses={
            "1": DtekHouseInfo(
                house_num="1",
                group="GPV1.2",
                start_date=start,
                end_date=end,
                outage_type="2",
                sub_type="Synthetic outage",
            )
        },
        updated_at=datetime(2026, 12, 11, 8, 55, tzinfo=DTEK_TIMEZONE),
    )


def _freeze_coordinator_time(monkeypatch: pytest.MonkeyPatch) -> None:
    FrozenDateTime.current = datetime(2026, 12, 11, 9, 0, tzinfo=DTEK_TIMEZONE)
    monkeypatch.setattr("custom_components.dtek.coordinator.datetime", FrozenDateTime)


@pytest.mark.asyncio
async def test_house_lookup_is_cached_until_due_and_requests_are_spaced(
    monkeypatch: pytest.MonkeyPatch, skip_portal_request_spacing: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    _freeze_coordinator_time(monkeypatch)
    lookup = _poll_test_lookup()
    order: list[str] = []
    client = MagicMock()

    async def get_house_numbers(**kwargs):
        order.append("house")
        return lookup

    async def get_schedule():
        order.append("schedule")
        return []

    async def fake_sleep(seconds: float) -> None:
        order.append("sleep")

    client.async_get_home_numbers = AsyncMock(side_effect=get_house_numbers)
    client.async_get_group_schedule = AsyncMock(side_effect=get_schedule)
    skip_portal_request_spacing.side_effect = fake_sleep
    coordinator = DtekDataUpdateCoordinator(
        MagicMock(), client, "GPV1.2", city="Synthetic City", street="Synthetic Street", house_number="1"
    )

    first = await coordinator._async_update_data()
    FrozenDateTime.current += timedelta(minutes=5)
    with caplog.at_level("DEBUG", logger="custom_components.dtek.coordinator"):
        second = await coordinator._async_update_data()

    client.async_get_home_numbers.assert_awaited_once()
    assert client.async_get_group_schedule.await_count == 2
    assert order == ["schedule", "sleep", "house", "schedule"]
    assert first.current_outage is not None
    assert second.current_outage == first.current_outage
    assert second.flags == first.flags
    assert second.portal_data_updated == lookup.updated_at
    assert "cached result age=300.0 seconds" in caplog.text


@pytest.mark.asyncio
async def test_house_group_selects_schedule_from_same_update() -> None:
    """A group learned from house information selects that group's schedule immediately."""
    now = datetime.now(DTEK_TIMEZONE)
    old_group_event = DtekOutageEvent(
        start=now + timedelta(hours=1),
        end=now + timedelta(hours=2),
        outage_type="planned",
        description="Old queue",
        group="GPV1.2",
    )
    selected_group_event = DtekOutageEvent(
        start=now + timedelta(hours=3),
        end=now + timedelta(hours=4),
        outage_type="planned",
        description="House-selected queue",
        group="GPV1.3",
    )
    client = MagicMock()
    client.async_get_group_schedule = AsyncMock(
        return_value={"GPV1.2": [old_group_event], "GPV1.3": [selected_group_event]}
    )
    client.async_get_home_numbers = AsyncMock(
        return_value=DtekAddressLookupResult(
            result=True,
            houses={"1": DtekHouseInfo(house_num="1", group="GPV1.3")},
        )
    )
    coordinator = DtekDataUpdateCoordinator(
        MagicMock(), client, "GPV1.2", city="Synthetic City", street="Synthetic Street", house_number="1"
    )

    state = await coordinator._async_update_data()

    assert state.group == "GPV1.3"
    assert state.events == [selected_group_event]


@pytest.mark.asyncio
async def test_house_lookup_tolerance_triggers_at_fourteen_minutes_forty_five_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_coordinator_time(monkeypatch)
    client = MagicMock()
    client.async_get_home_numbers = AsyncMock(return_value=_poll_test_lookup())
    client.async_get_group_schedule = AsyncMock(return_value=[])
    coordinator = DtekDataUpdateCoordinator(
        MagicMock(), client, "GPV1.2", city="Synthetic City", street="Synthetic Street"
    )

    await coordinator._async_update_data()
    FrozenDateTime.current += timedelta(minutes=14, seconds=45)
    await coordinator._async_update_data()

    assert client.async_get_home_numbers.await_count == 2


@pytest.mark.asyncio
async def test_house_lookup_cache_is_invalidated_when_address_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze_coordinator_time(monkeypatch)
    client = MagicMock()
    client.async_get_home_numbers = AsyncMock(return_value=_poll_test_lookup())
    client.async_get_group_schedule = AsyncMock(return_value=[])
    coordinator = DtekDataUpdateCoordinator(
        MagicMock(), client, "GPV1.2", city="Synthetic City", street="Synthetic Street"
    )

    await coordinator._async_update_data()
    coordinator.city = "Second Synthetic City"
    FrozenDateTime.current += timedelta(minutes=5)
    await coordinator._async_update_data()

    assert client.async_get_home_numbers.await_count == 2
    assert client.async_get_home_numbers.await_args_list[0].kwargs == {
        "city": "Synthetic City",
        "street": "Synthetic Street",
    }
    assert client.async_get_home_numbers.await_args_list[1].kwargs == {
        "city": "Second Synthetic City",
        "street": "Synthetic Street",
    }


@pytest.mark.asyncio
async def test_cached_house_outage_stops_being_current_without_a_new_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_coordinator_time(monkeypatch)
    client = MagicMock()
    client.async_get_home_numbers = AsyncMock(return_value=_poll_test_lookup(end="09:03 11.12.2026"))
    client.async_get_group_schedule = AsyncMock(return_value=[])
    coordinator = DtekDataUpdateCoordinator(
        MagicMock(), client, "GPV1.2", city="Synthetic City", street="Synthetic Street", house_number="1"
    )

    first = await coordinator._async_update_data()
    FrozenDateTime.current += timedelta(minutes=5)
    second = await coordinator._async_update_data()

    assert first.current_outage is not None
    assert second.current_outage is None
    client.async_get_home_numbers.assert_awaited_once()
    assert client.async_get_group_schedule.await_count == 2


@pytest.mark.asyncio
async def test_failed_due_house_lookup_is_retried_on_next_update(monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze_coordinator_time(monkeypatch)
    client = MagicMock()
    client.async_get_home_numbers = AsyncMock(
        side_effect=[DtekConnectionError("portal unavailable"), _poll_test_lookup()]
    )
    client.async_get_group_schedule = AsyncMock(return_value=[])
    coordinator = DtekDataUpdateCoordinator(
        MagicMock(), client, "GPV1.2", city="Synthetic City", street="Synthetic Street"
    )

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    FrozenDateTime.current += timedelta(minutes=5)
    state = await coordinator._async_update_data()

    assert state.outage_data_available
    assert client.async_get_home_numbers.await_count == 2
    assert client.async_get_group_schedule.await_count == 2


@pytest.mark.asyncio
async def test_refresh_button_forces_house_lookup_with_fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze_coordinator_time(monkeypatch)
    client = MagicMock()
    client.async_get_home_numbers = AsyncMock(return_value=_poll_test_lookup())
    client.async_get_group_schedule = AsyncMock(return_value=[])
    coordinator = DtekDataUpdateCoordinator(
        MagicMock(), client, "GPV1.2", city="Synthetic City", street="Synthetic Street"
    )
    await coordinator._async_update_data()
    FrozenDateTime.current += timedelta(minutes=5)
    coordinator.async_request_refresh = AsyncMock(side_effect=coordinator._async_update_data)
    button = DtekRefreshButton(coordinator, "synthetic-entry", None, "GPV1.2")

    await button.async_press()

    assert client.async_get_home_numbers.await_count == 2


@pytest.mark.asyncio
async def test_fifteen_minute_schedule_and_house_intervals_fetch_both_each_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_coordinator_time(monkeypatch)
    client = MagicMock()
    client.async_get_home_numbers = AsyncMock(return_value=_poll_test_lookup())
    client.async_get_group_schedule = AsyncMock(return_value=[])
    coordinator = DtekDataUpdateCoordinator(
        MagicMock(),
        client,
        "GPV1.2",
        city="Synthetic City",
        street="Synthetic Street",
        update_interval=timedelta(minutes=15),
        house_update_interval=timedelta(minutes=15),
    )

    await coordinator._async_update_data()
    FrozenDateTime.current += timedelta(minutes=15)
    await coordinator._async_update_data()

    assert client.async_get_home_numbers.await_count == 2
    assert client.async_get_group_schedule.await_count == 2


@pytest.mark.asyncio
async def test_house_lookup_is_not_requested_without_city_and_street() -> None:
    client = MagicMock()
    client.async_get_home_numbers = AsyncMock()
    client.async_get_group_schedule = AsyncMock(return_value=[])
    coordinator = DtekDataUpdateCoordinator(MagicMock(), client, "GPV1.2")

    await coordinator._async_update_data()

    client.async_get_home_numbers.assert_not_awaited()


@pytest.mark.asyncio
async def test_coordinator_cabinet_profile_update() -> None:
    """Test coordinator enriches state from the cabinet profile."""
    hass = MagicMock()
    client = MagicMock()
    client.async_get_group_schedule = AsyncMock(return_value=[])
    client.async_get_home_numbers = AsyncMock(return_value=MagicMock(houses={}))
    client.async_get_cabinet_profile = AsyncMock(
        return_value=DtekCabinetProfile(
            account="12345678",
            customer_name="Іван Іванов",
            eic="62Z1234567890123",
            address="с-ще Тестове, вул. Тестова буд. 1 Б",
            object_type="Житловий будинок",
            contract_capacity="40.2 kW",
            city="с-ще Тестове",
            street="вул. Тестова",
            house_number="1Б",
            meter_serial="987654",
            meter_type="MTX 1A",
            balance=-42.50,
            group="GPV1.2",
        )
    )

    coordinator = DtekDataUpdateCoordinator(
        hass=hass,
        client=client,
        group="GPV1.1",
        cabinet_token="mock_token",
        cabinet_account="12345678",
    )

    state = await coordinator._async_update_data()

    assert state.balance == -42.50
    assert state.customer_name == "Іван Іванов"
    assert state.eic == "62Z1234567890123"
    assert state.meter_serial == "987654"
    assert state.meter_type == "MTX 1A"
    assert state.contract_capacity == "40.2 kW"
    assert state.object_type == "Житловий будинок"
    assert state.cabinet_authenticated is True
    # The cabinet is authoritative for the queue group and the address.
    assert state.group == "GPV1.2"
    assert coordinator.city == "с-ще Тестове"
    assert coordinator.house_number == "1Б"


@pytest.mark.asyncio
async def test_coordinator_without_cabinet_leaves_fields_empty() -> None:
    """Without cabinet credentials no cabinet calls are made."""
    hass = MagicMock()
    client = MagicMock()
    client.async_get_group_schedule = AsyncMock(return_value=[])
    client.async_get_cabinet_profile = AsyncMock()

    coordinator = DtekDataUpdateCoordinator(hass=hass, client=client, group="GPV1.2")

    state = await coordinator._async_update_data()

    client.async_get_cabinet_profile.assert_not_awaited()
    assert state.balance is None
    assert state.customer_name is None
    assert state.meter_serial is None
    assert state.cabinet_authenticated is False


@pytest.mark.asyncio
async def test_coordinator_raises_update_failed_on_rate_limit() -> None:
    """A 429 from the portal surfaces as UpdateFailed, not a crash."""
    hass = MagicMock()
    client = MagicMock()
    client.async_get_group_schedule = AsyncMock(side_effect=DtekRateLimitError("429 Too Many Requests"))

    coordinator = DtekDataUpdateCoordinator(hass=hass, client=client, group="GPV1.2")

    with pytest.raises(UpdateFailed, match="rate limit"):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_coordinator_raises_update_failed_on_connection_error() -> None:
    """Network failures surface as UpdateFailed with a descriptive reason."""
    hass = MagicMock()
    client = MagicMock()
    client.async_get_group_schedule = AsyncMock(side_effect=DtekConnectionError("connection reset"))

    coordinator = DtekDataUpdateCoordinator(hass=hass, client=client, group="GPV1.2")

    with pytest.raises(UpdateFailed, match="Cannot connect"):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_coordinator_survives_cabinet_outage() -> None:
    """A failing cabinet must not fail the whole update."""
    hass = MagicMock()
    client = MagicMock()
    client.async_get_group_schedule = AsyncMock(return_value=[])
    client.async_get_cabinet_profile = AsyncMock(side_effect=DtekConnectionError("cabinet down"))

    coordinator = DtekDataUpdateCoordinator(
        hass=hass,
        client=client,
        group="GPV1.2",
        cabinet_token="token",
        cabinet_account="12345678",
    )

    state = await coordinator._async_update_data()

    # Outage data stays accurate even though cabinet enrichment failed.
    assert state.group == "GPV1.2"
    assert state.power_expected is True
    assert state.customer_name is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["partial", "empty", "connection"])
async def test_coordinator_retains_cabinet_metadata(failure: str, caplog: pytest.LogCaptureFixture) -> None:
    """Missing metadata keeps last-known values without retaining balance or outages."""
    client = MagicMock()
    client.async_get_home_numbers = AsyncMock(return_value=MagicMock(houses={}))
    now = datetime.now(DTEK_TIMEZONE)
    client.async_get_group_schedule = AsyncMock(
        side_effect=[
            [
                DtekOutageEvent(
                    start=now - timedelta(hours=1),
                    end=now + timedelta(hours=1),
                    outage_type="planned",
                    description="Test maintenance",
                )
            ],
            [],
            [],
            [],
        ]
    )
    original = DtekCabinetProfile(
        account="12345678",
        customer_name="Test Customer",
        eic="test-eic",
        address="Test address",
        object_type="Test building",
        contract_capacity="40.2 kW",
        city="Test city",
        street="Test street",
        house_number="1",
        meter_serial="test-meter",
        meter_type="Test type",
        balance=12.5,
    )
    missing = {
        "partial": DtekCabinetProfile(customer_name="Updated Customer"),
        "empty": DtekCabinetProfile(),
        "connection": DtekConnectionError("cabinet down"),
    }[failure]
    updated = DtekCabinetProfile(contract_capacity="50 kW", meter_serial="new-meter", balance=0.0)
    client.async_get_cabinet_profile = AsyncMock(side_effect=[original, missing, missing, updated])
    coordinator = DtekDataUpdateCoordinator(
        hass=MagicMock(),
        client=client,
        group="GPV1.2",
        cabinet_token="mock-token",
        cabinet_account="12345678",
    )

    with caplog.at_level("DEBUG", logger="custom_components.dtek.coordinator"):
        first = await coordinator._async_update_data()
        second = await coordinator._async_update_data()
        repeated = await coordinator._async_update_data()
        third = await coordinator._async_update_data()

    assert first.power_expected is False
    assert second.power_expected is True
    assert second.current_outage is None
    assert second.events == []
    assert second.balance is None
    for field in ("eic", "address", "object_type", "contract_capacity", "meter_serial", "meter_type"):
        assert getattr(second, field) == getattr(original, field)
    assert second.customer_name == ("Updated Customer" if failure == "partial" else original.customer_name)
    assert repeated.contract_capacity == original.contract_capacity
    assert repeated.balance is None
    assert third.contract_capacity == "50 kW"
    assert third.meter_serial == "new-meter"
    assert third.meter_type == original.meter_type
    assert third.balance == 0.0
    assert "Retaining last-known DTEK cabinet metadata" in caplog.text
    assert "Test address" not in caplog.text
    assert "mock-token" not in caplog.text


@pytest.mark.asyncio
async def test_coordinator_cabinet_cache_is_instance_local() -> None:
    """Reloading or using another account cannot reuse an old profile."""
    client = MagicMock()
    client.async_get_group_schedule = AsyncMock(return_value=[])
    client.async_get_cabinet_profile = AsyncMock(
        side_effect=[DtekCabinetProfile(contract_capacity="40.2 kW"), DtekCabinetProfile()]
    )
    for account, expected in (("12345678", "40.2 kW"), ("87654321", None)):
        coordinator = DtekDataUpdateCoordinator(
            hass=MagicMock(),
            client=client,
            group="GPV1.2",
            cabinet_token="mock-token",
            cabinet_account=account,
        )
        state = await coordinator._async_update_data()
        assert state.contract_capacity == expected


@pytest.mark.asyncio
async def test_coordinator_raises_update_failed_on_generic_api_error() -> None:
    """Any other DtekError surfaces as UpdateFailed via the generic handler."""
    hass = MagicMock()
    client = MagicMock()
    client.async_get_group_schedule = AsyncMock(side_effect=DtekError("unexpected payload"))

    coordinator = DtekDataUpdateCoordinator(hass=hass, client=client, group="GPV1.2")

    with pytest.raises(UpdateFailed, match="DTEK API error"):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_coordinator_requests_reauth_for_rejected_configured_csrf_cookie() -> None:
    client = MagicMock()
    client.group_schedule = None
    client.has_csrf_cookie = True
    client.raise_if_portal_cooling_down = MagicMock()
    client.async_get_group_schedule = AsyncMock(side_effect=DtekCsrfError("rejected"))
    coordinator = DtekDataUpdateCoordinator(hass=MagicMock(), client=client, group="GPV1.2")

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_coordinator_builds_outage_from_house_info() -> None:
    """Planned works on the resolved house become a real outage event.

    Regression test for the bug where getHomeNum outage fields were parsed
    into DtekHouseInfo but then discarded by the coordinator, leaving every
    outage entity permanently empty.
    """
    hass = MagicMock()
    client = MagicMock()
    client.async_get_group_schedule = AsyncMock(return_value=[])
    client.async_get_home_numbers = AsyncMock(
        return_value=DtekAddressLookupResult(
            result=True,
            houses={
                "7": DtekHouseInfo(
                    house_num="7",
                    group="GPV1.2",
                    sub_type="",
                    start_date="10:00 24.09.2026",
                    end_date="17:00 24.09.2026",
                    outage_type="1",
                )
            },
        )
    )

    coordinator = DtekDataUpdateCoordinator(
        hass=hass,
        client=client,
        group="GPV1.2",
        city="с-ще Тестове",
        street="вул. Тестова",
        house_number="7",
    )

    state = await coordinator._async_update_data()

    assert len(state.events) == 1
    assert state.events[0].outage_type == "planned"
    assert state.events[0].start == datetime(2026, 9, 24, 10, 0, tzinfo=DTEK_TIMEZONE)
    assert state.events[0].end == datetime(2026, 9, 24, 17, 0, tzinfo=DTEK_TIMEZONE)


@pytest.mark.asyncio
async def test_coordinator_deduplicates_house_and_schedule_events() -> None:
    """The same window from both sources must be reported once."""
    # Deliberately naive: the schedule source may omit timezone information
    # while the house source is anchored to Europe/Kyiv. The merge must
    # normalise both so the duplicate is still detected.
    duplicate = DtekOutageEvent(
        start=datetime(2026, 9, 24, 10, 0),
        end=datetime(2026, 9, 24, 17, 0),
        outage_type="planned",
        description="Планові ремонтні роботи",
        group="GPV1.2",
    )

    hass = MagicMock()
    client = MagicMock()
    client.async_get_group_schedule = AsyncMock(return_value=[duplicate])
    client.async_get_home_numbers = AsyncMock(
        return_value=DtekAddressLookupResult(
            result=True,
            houses={
                "7": DtekHouseInfo(
                    house_num="7",
                    group="GPV1.2",
                    sub_type="",
                    start_date="10:00 24.09.2026",
                    end_date="17:00 24.09.2026",
                    outage_type="1",
                )
            },
        )
    )

    coordinator = DtekDataUpdateCoordinator(
        hass=hass,
        client=client,
        group="GPV1.2",
        city="с-ще Тестове",
        street="вул. Тестова",
        house_number="7",
    )

    state = await coordinator._async_update_data()

    assert len(state.events) == 1


@pytest.mark.asyncio
async def test_coordinator_unaffected_house_yields_no_events() -> None:
    """An address with empty outage fields produces no events."""
    hass = MagicMock()
    client = MagicMock()
    client.async_get_group_schedule = AsyncMock(return_value=[])
    client.async_get_home_numbers = AsyncMock(
        return_value=DtekAddressLookupResult(
            result=True,
            houses={"7": DtekHouseInfo(house_num="7", group="GPV1.2")},
        )
    )

    coordinator = DtekDataUpdateCoordinator(
        hass=hass,
        client=client,
        group="GPV1.2",
        city="с-ще Тестове",
        street="вул. Тестова",
        house_number="7",
    )

    state = await coordinator._async_update_data()

    assert state.events == []
    assert state.power_expected is True


@pytest.mark.asyncio
async def test_coordinator_matches_house_despite_format_difference() -> None:
    """A cabinet-formatted house number resolves against the portal key.

    The Personal Cabinet reports "1Б" while getHomeNum keys the same address
    as "1/Б"; exact matching dropped the house and with it every outage.
    """
    hass = MagicMock()
    client = MagicMock()
    client.async_get_group_schedule = AsyncMock(return_value=[])
    client.async_get_home_numbers = AsyncMock(
        return_value=DtekAddressLookupResult(
            result=True,
            houses={
                "1/Б": DtekHouseInfo(
                    house_num="1/Б",
                    group="GPV1.2",
                    sub_type="",
                    start_date="10:00 24.09.2026",
                    end_date="17:00 24.09.2026",
                    outage_type="1",
                )
            },
        )
    )

    coordinator = DtekDataUpdateCoordinator(
        hass=hass,
        client=client,
        group="GPV1.1",
        city="с-ще Тестове",
        street="вул. Тестова",
        house_number="1Б",
    )

    state = await coordinator._async_update_data()

    assert len(state.events) == 1
    assert state.events[0].outage_type == "planned"
    assert state.group == "GPV1.2"


@pytest.mark.asyncio
async def test_coordinator_exposes_schedule_version_and_table() -> None:
    """The queue schedule version and hourly table reach the state."""
    schedule = parse_group_schedule(
        {
            "result": True,
            "fact": {"update": "08.12.2026 21:52", "data": {"1796767200": {"GPV1.2": {"1": "no", "2": "yes"}}}},
        }
    )
    client = MagicMock()
    client.async_get_group_schedule = AsyncMock(return_value=[])
    client.group_schedule = schedule
    coordinator = DtekDataUpdateCoordinator(hass=MagicMock(), client=client, group="GPV1.2")

    state = await coordinator._async_update_data()

    assert state.schedule_updated == datetime(2026, 12, 8, 21, 52, tzinfo=DTEK_TIMEZONE)
    assert state.hourly_schedule == {"2026-12-09": {"00:00": "no", "01:00": "yes"}}
