"""Pytest fixtures and lightweight stubs for Home Assistant modules."""

from __future__ import annotations

import sys
import types
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest


def _ensure_module(name: str) -> types.ModuleType:
    if name in sys.modules:
        return sys.modules[name]
    module = types.ModuleType(name)
    sys.modules[name] = module
    return module


def _install_homeassistant_stubs() -> None:
    """Install minimal stubs for homeassistant modules."""
    ha = _ensure_module("homeassistant")
    ha.__path__ = []

    core = _ensure_module("homeassistant.core")

    class HomeAssistant:
        """Stand-in for HomeAssistant core."""

        def __init__(self) -> None:
            self.data: dict[str, Any] = {}
            self.config_entries = None

    def callback(func: Any) -> Any:
        return func

    core.HomeAssistant = HomeAssistant
    core.Event = Any
    core.callback = callback
    constants = _ensure_module("homeassistant.const")
    constants.EVENT_HOMEASSISTANT_STOP = "homeassistant_stop"

    class EntityCategory:
        DIAGNOSTIC = "diagnostic"

    constants.EntityCategory = EntityCategory

    config_entries = _ensure_module("homeassistant.config_entries")

    class ConfigEntry:
        def __init__(
            self,
            version: int = 1,
            domain: str = "dtek",
            title: str = "DTEK",
            data: dict[str, Any] | None = None,
            options: dict[str, Any] | None = None,
            entry_id: str = "test_entry_id",
        ) -> None:
            self.version = version
            self.domain = domain
            self.title = title
            self.data = data or {}
            self.options = options or {}
            self.entry_id = entry_id
            self.runtime_data = None

        def add_update_listener(self, listener: Any) -> Any:
            return lambda: None

        def async_on_unload(self, callback_func: Any) -> None:
            pass

    class ConfigFlow:
        def __init_subclass__(cls, domain: str | None = None, **kwargs: Any) -> None:
            super().__init_subclass__(**kwargs)
            cls._domain = domain

        async def async_set_unique_id(self, unique_id: str) -> None:
            self._unique_id = unique_id

        def _abort_if_unique_id_configured(self) -> None:
            pass

        def async_show_form(
            self, step_id: str, data_schema: Any = None, errors: dict[str, str] | None = None
        ) -> dict[str, Any]:
            return {"type": "form", "step_id": step_id, "data_schema": data_schema, "errors": errors or {}}

        def async_create_entry(self, title: str, data: dict[str, Any]) -> dict[str, Any]:
            return {"type": "create_entry", "title": title, "data": data}

        def _get_reauth_entry(self) -> Any:
            return self._reauth_entry

        def async_update_reload_and_abort(self, entry: Any, data_updates: dict[str, Any]) -> dict[str, Any]:
            entry.data = {**entry.data, **data_updates}
            return {"type": "abort", "reason": "reauth_successful"}

    class OptionsFlow:
        def __init__(self, config_entry: Any = None) -> None:
            self.config_entry = config_entry

        def async_show_form(
            self, step_id: str, data_schema: Any = None, errors: dict[str, str] | None = None
        ) -> dict[str, Any]:
            return {"type": "form", "step_id": step_id, "data_schema": data_schema, "errors": errors or {}}

        def async_create_entry(self, title: str, data: dict[str, Any]) -> dict[str, Any]:
            return {"type": "create_entry", "title": title, "data": data}

    config_entries.ConfigEntry = ConfigEntry
    config_entries.ConfigFlow = ConfigFlow
    config_entries.OptionsFlow = OptionsFlow

    exceptions = _ensure_module("homeassistant.exceptions")

    class HomeAssistantError(Exception):
        pass

    class ConfigEntryError(HomeAssistantError):
        pass

    class ConfigEntryAuthFailed(ConfigEntryError):
        pass

    class ConfigEntryNotReady(ConfigEntryError):
        pass

    exceptions.HomeAssistantError = HomeAssistantError
    exceptions.ConfigEntryError = ConfigEntryError
    exceptions.ConfigEntryAuthFailed = ConfigEntryAuthFailed
    exceptions.ConfigEntryNotReady = ConfigEntryNotReady

    helpers = _ensure_module("homeassistant.helpers")
    helpers.__path__ = []
    ha.helpers = helpers

    aiohttp_client = _ensure_module("homeassistant.helpers.aiohttp_client")

    def async_get_clientsession(hass: Any) -> Any:
        return getattr(hass, "session", None)

    aiohttp_client.async_get_clientsession = async_get_clientsession

    def async_create_clientsession(hass: Any, *, auto_cleanup: bool = True) -> Any:
        session = async_get_clientsession(hass)
        if session is None:
            session = MagicMock()
        if isinstance(session, MagicMock) and not isinstance(session.close, AsyncMock):
            session.close = AsyncMock()
        return session

    aiohttp_client.async_create_clientsession = async_create_clientsession
    helpers.aiohttp_client = aiohttp_client

    selector = _ensure_module("homeassistant.helpers.selector")

    class TextSelectorConfig:
        def __init__(self, multiline: bool = False, **kwargs: Any) -> None:
            self.multiline = multiline

    class TextSelector:
        def __init__(self, config: Any = None) -> None:
            self.config = config

        def __call__(self, value: Any) -> Any:
            return value

    selector.TextSelectorConfig = TextSelectorConfig
    selector.TextSelector = TextSelector
    helpers.selector = selector

    update_coordinator = _ensure_module("homeassistant.helpers.update_coordinator")

    class UpdateFailed(Exception):
        pass

    class DataUpdateCoordinator:
        def __class_getitem__(cls, key: Any) -> Any:
            return cls

        def __init__(self, hass: Any, logger: Any, name: str, update_interval: Any = None) -> None:
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.data = None
            self.last_update_success = True

        async def async_config_entry_first_refresh(self) -> None:
            pass

        def async_add_listener(self, update_callback: Any, context: Any = None) -> Any:
            self._listeners = getattr(self, "_listeners", [])
            self._listeners.append(update_callback)

            def _remove() -> None:
                self._listeners.remove(update_callback)

            return _remove

        def async_notify_listeners(self) -> None:
            for listener in list(getattr(self, "_listeners", [])):
                listener()

    class CoordinatorEntity:
        def __class_getitem__(cls, key: Any) -> Any:
            return cls

        def __init__(self, coordinator: Any) -> None:
            self.coordinator = coordinator

        @property
        def available(self) -> bool:
            return self.coordinator.last_update_success

    update_coordinator.UpdateFailed = UpdateFailed
    update_coordinator.DataUpdateCoordinator = DataUpdateCoordinator
    update_coordinator.CoordinatorEntity = CoordinatorEntity

    entity_platform = _ensure_module("homeassistant.helpers.entity_platform")
    entity_platform.AddEntitiesCallback = Any

    entity_registry = _ensure_module("homeassistant.helpers.entity_registry")

    class EntityRegistry:
        def __init__(self) -> None:
            self.entities: dict[str, Any] = {}

        def async_remove(self, entity_id: str) -> None:
            self.entities.pop(entity_id, None)

    def async_get(hass: Any) -> Any:
        registry = getattr(hass, "entity_registry", None)
        if registry is None:
            registry = EntityRegistry()
            hass.entity_registry = registry
        return registry

    def async_entries_for_config_entry(registry: Any, entry_id: str) -> list[Any]:
        return [entity for entity in registry.entities.values() if entity.config_entry_id == entry_id]

    entity_registry.EntityRegistry = EntityRegistry
    entity_registry.async_get = async_get
    entity_registry.async_entries_for_config_entry = async_entries_for_config_entry

    components = _ensure_module("homeassistant.components")
    components.__path__ = []

    from dataclasses import dataclass

    # binary_sensor
    binary_sensor = _ensure_module("homeassistant.components.binary_sensor")

    class BinarySensorDeviceClass:
        POWER = "power"

    @dataclass(frozen=True, kw_only=True)
    class BinarySensorEntityDescription:
        key: str
        translation_key: str = ""
        device_class: str = ""
        icon: str = ""

    class BinarySensorEntity:
        @property
        def unique_id(self) -> str | None:
            return getattr(self, "_attr_unique_id", None)

    binary_sensor.BinarySensorDeviceClass = BinarySensorDeviceClass
    binary_sensor.BinarySensorEntityDescription = BinarySensorEntityDescription
    binary_sensor.BinarySensorEntity = BinarySensorEntity

    # sensor
    sensor = _ensure_module("homeassistant.components.sensor")

    class SensorDeviceClass:
        TIMESTAMP = "timestamp"

    @dataclass(frozen=True, kw_only=True)
    class SensorEntityDescription:
        key: str
        translation_key: str = ""
        device_class: str = ""
        entity_category: str | None = None
        entity_registry_enabled_default: bool = True
        icon: str = ""
        native_unit_of_measurement: str | None = None

    class SensorEntity:
        pass

    sensor.SensorDeviceClass = SensorDeviceClass
    sensor.SensorEntityDescription = SensorEntityDescription
    sensor.SensorEntity = SensorEntity

    # button
    button = _ensure_module("homeassistant.components.button")

    class ButtonEntity:
        pass

    button.ButtonEntity = ButtonEntity

    # calendar
    calendar = _ensure_module("homeassistant.components.calendar")

    class CalendarEvent:
        def __init__(self, start: Any, end: Any, summary: str, description: str = "") -> None:
            self.start = start
            self.end = end
            self.summary = summary
            self.description = description

    class CalendarEntity:
        pass

    calendar.CalendarEvent = CalendarEvent
    calendar.CalendarEntity = CalendarEntity


_install_homeassistant_stubs()


@pytest.fixture
def mock_html_with_csrf() -> str:
    """Return mock HTML containing a DTEK CSRF token meta tag."""
    return """<!DOCTYPE html>
<html>
<head>
    <meta name="csrf-token" content="test_dtek_csrf_token_1234567890">
    <title>Графіки відключень | ДТЕК</title>
</head>
<body>
    <div id="app"></div>
</body>
</html>"""


@pytest.fixture
def mock_home_num_response() -> dict[str, Any]:
    """Return mock response for getHomeNum matching DTEK street investigation."""
    return {
        "result": True,
        "showCurOutageParam": True,
        "showCurSchedule": True,
        "showTableSchedule": True,
        "showTablePlan": False,
        "showTableFact": True,
        "showUserGroup": True,
        "1": {
            "sub_type": "",
            "start_date": "",
            "end_date": "",
            "type": "",
            "sub_type_reason": ["GPV1.2"],
        },
        "2": {
            "sub_type": "",
            "start_date": "",
            "end_date": "",
            "type": "",
            "sub_type_reason": ["GPV1.1"],
        },
    }
