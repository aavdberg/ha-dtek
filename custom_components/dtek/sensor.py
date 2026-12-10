"""Sensor platform for DTEK integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import DtekState
from .const import DOMAIN, MANUFACTURER, OUTAGE_TYPE_NONE
from .coordinator import DtekDataUpdateCoordinator

if TYPE_CHECKING:
    from .models import DtekConfigEntry


@dataclass(frozen=True, kw_only=True)
class DtekSensorEntityDescription(SensorEntityDescription):
    """Class describing DTEK sensor entities."""

    value_fn: Callable[[DtekState], Any]
    attributes_fn: Callable[[DtekState], dict[str, Any] | None] | None = None


SENSOR_DESCRIPTIONS: tuple[DtekSensorEntityDescription, ...] = (
    DtekSensorEntityDescription(
        key="next_outage",
        translation_key="next_outage",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:clock-alert-outline",
        value_fn=lambda state: state.next_outage.start if state.next_outage else None,
    ),
    DtekSensorEntityDescription(
        key="restore_time",
        translation_key="restore_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:clock-check-outline",
        value_fn=lambda state: state.current_outage.end if state.current_outage else None,
    ),
    DtekSensorEntityDescription(
        key="outage_reason",
        translation_key="outage_reason",
        icon="mdi:information-outline",
        value_fn=lambda state: (
            state.current_outage.description
            if state.current_outage
            else (state.next_outage.description if state.next_outage else OUTAGE_TYPE_NONE)
        ),
    ),
    DtekSensorEntityDescription(
        key="schedule_updated",
        translation_key="schedule_updated",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:calendar-clock",
        value_fn=lambda state: state.schedule_updated,
        attributes_fn=lambda state: {"hourly_schedule": state.hourly_schedule},
    ),
    DtekSensorEntityDescription(
        key="portal_data_updated",
        translation_key="portal_data_updated",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:home-clock-outline",
        value_fn=lambda state: state.portal_data_updated,
    ),
    DtekSensorEntityDescription(
        key="outage_start",
        translation_key="outage_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        icon="mdi:clock-start",
        value_fn=lambda state: state.current_outage.start if state.current_outage else None,
    ),
    DtekSensorEntityDescription(
        key="last_update",
        translation_key="last_update",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        icon="mdi:update",
        value_fn=lambda state: state.last_updated,
    ),
    DtekSensorEntityDescription(
        key="group",
        translation_key="group",
        icon="mdi:numeric",
        value_fn=lambda state: state.group,
    ),
)

# Entities below are only available when a Personal Cabinet account is linked.
# They are created on demand: a field the cabinet does not expose for an account
# would otherwise surface as a permanently "unknown" entity.
CABINET_SENSOR_DESCRIPTIONS: tuple[DtekSensorEntityDescription, ...] = (
    DtekSensorEntityDescription(
        key="balance",
        translation_key="balance",
        icon="mdi:cash-multiple",
        native_unit_of_measurement="UAH",
        value_fn=lambda state: state.balance,
    ),
    DtekSensorEntityDescription(
        key="customer_name",
        translation_key="customer_name",
        icon="mdi:account",
        value_fn=lambda state: state.customer_name,
    ),
    DtekSensorEntityDescription(
        key="eic",
        translation_key="eic",
        icon="mdi:identifier",
        value_fn=lambda state: state.eic,
    ),
    DtekSensorEntityDescription(
        key="address",
        translation_key="address",
        icon="mdi:map-marker",
        value_fn=lambda state: state.address,
    ),
    DtekSensorEntityDescription(
        key="object_type",
        translation_key="object_type",
        icon="mdi:home-city-outline",
        value_fn=lambda state: state.object_type,
    ),
    DtekSensorEntityDescription(
        key="contract_capacity",
        translation_key="contract_capacity",
        icon="mdi:transmission-tower",
        value_fn=lambda state: state.contract_capacity,
    ),
    DtekSensorEntityDescription(
        key="meter_serial",
        translation_key="meter_serial",
        icon="mdi:counter",
        value_fn=lambda state: state.meter_serial,
    ),
    DtekSensorEntityDescription(
        key="meter_type",
        translation_key="meter_type",
        icon="mdi:information",
        value_fn=lambda state: state.meter_type,
    ),
)

# Sensors that earlier releases created but for which no DTEK endpoint exists at
# all. These can never return, so their registry entries are removed. Cabinet
# sensors are deliberately NOT treated this way: a missing value may simply be a
# temporarily failing endpoint, and discarding the entity would lose its history.
OBSOLETE_SENSOR_KEYS: frozenset[str] = frozenset({"day_reading", "night_reading"})
ALWAYS_ADD_CABINET_SENSOR_KEYS: frozenset[str] = frozenset({"meter_serial", "meter_type"})


@callback
def _async_remove_obsolete_entities(hass: HomeAssistant, entry: DtekConfigEntry) -> None:
    """Remove registry entries for sensors the integration no longer provides."""
    registry = er.async_get(hass)
    prefix = f"{entry.entry_id}_"
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.domain != "sensor":
            continue
        if entity.unique_id.removeprefix(prefix) in OBSOLETE_SENSOR_KEYS:
            registry.async_remove(entity.entity_id)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DtekConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up DTEK sensor entities."""
    coordinator = entry.runtime_data.coordinator
    account = entry.runtime_data.account
    group = entry.runtime_data.group

    _async_remove_obsolete_entities(hass, entry)

    def _build(description: DtekSensorEntityDescription) -> DtekSensor:
        return DtekSensor(
            coordinator=coordinator,
            description=description,
            entry_id=entry.entry_id,
            group=group,
            account=account,
        )

    descriptions = [
        description
        for description in SENSOR_DESCRIPTIONS
        if description.key != "portal_data_updated" or (coordinator.city and coordinator.street)
    ]
    async_add_entities([_build(description) for description in descriptions])

    if not entry.runtime_data.cabinet_enabled:
        return

    # Keep meter entities registered if the initial cabinet response is
    # incomplete, so existing entity IDs can recover when DTEK returns values.
    always_add = [
        description for description in CABINET_SENSOR_DESCRIPTIONS if description.key in ALWAYS_ADD_CABINET_SENSOR_KEYS
    ]
    async_add_entities([_build(description) for description in always_add])
    known_keys = set(ALWAYS_ADD_CABINET_SENSOR_KEYS)

    @callback
    def _async_add_available_cabinet_sensors() -> None:
        state = coordinator.data
        if state is None:
            return
        new_entities = [
            _build(description)
            for description in CABINET_SENSOR_DESCRIPTIONS
            if description.key not in known_keys and description.value_fn(state) is not None
        ]
        if not new_entities:
            return
        known_keys.update(entity.entity_description.key for entity in new_entities)
        async_add_entities(new_entities)

    _async_add_available_cabinet_sensors()
    entry.async_on_unload(coordinator.async_add_listener(_async_add_available_cabinet_sensors))


class DtekSensor(CoordinatorEntity[DtekDataUpdateCoordinator], SensorEntity):
    """Representation of a DTEK sensor."""

    entity_description: DtekSensorEntityDescription

    def __init__(
        self,
        coordinator: DtekDataUpdateCoordinator,
        description: DtekSensorEntityDescription,
        entry_id: str,
        group: str,
        account: str | None = None,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry_id}_{description.key}"
        self._attr_has_entity_name = True

        device_name = f"DTEK Account {account}" if account else f"DTEK Grid ({group})"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry_id)},
            "name": device_name,
            "manufacturer": MANUFACTURER,
            "model": f"Queue {group}",
        }

    @property
    def available(self) -> bool:
        """Keep known queue and cabinet data independent of public outages."""
        if self.coordinator.data is None:
            return False
        if self.entity_description.key == "group":
            return bool(self.coordinator.data.group)
        return super().available and (
            self.entity_description in CABINET_SENSOR_DESCRIPTIONS or self.coordinator.data.outage_data_available
        )

    @property
    def native_value(self) -> datetime | str | float | None:
        """Return the value of the sensor."""
        if not self.available:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra attributes, such as the hourly queue table."""
        if self.entity_description.attributes_fn is None or not self.available:
            return None
        return self.entity_description.attributes_fn(self.coordinator.data)
