"""API client module for DTEK integration."""

from __future__ import annotations

from .client import (
    DTEK_TIMEZONE,
    DtekApiClient,
    csrf_token_from_cookie,
    ensure_dtek_timezone,
    extract_csrf_cookie,
    find_house_info,
    hourly_schedule_for_group,
    mask_csrf_token,
    normalize_house_number,
    parse_group_schedule,
    parse_house_outage,
    schedule_events_for_group,
)
from .exceptions import (
    DtekAddressNotFoundError,
    DtekAuthError,
    DtekConnectionError,
    DtekCsrfError,
    DtekError,
    DtekRateLimitError,
    DtekResponseError,
)
from .models import (
    DtekAddressLookupResult,
    DtekCabinetProfile,
    DtekCabinetUser,
    DtekGroupSchedule,
    DtekHouseInfo,
    DtekOutageEvent,
    DtekState,
)

__all__ = [
    "DTEK_TIMEZONE",
    "DtekAddressLookupResult",
    "DtekAddressNotFoundError",
    "DtekApiClient",
    "DtekAuthError",
    "DtekCabinetProfile",
    "DtekCabinetUser",
    "DtekConnectionError",
    "DtekCsrfError",
    "DtekError",
    "DtekGroupSchedule",
    "DtekHouseInfo",
    "DtekOutageEvent",
    "DtekRateLimitError",
    "DtekResponseError",
    "DtekState",
    "csrf_token_from_cookie",
    "ensure_dtek_timezone",
    "extract_csrf_cookie",
    "find_house_info",
    "hourly_schedule_for_group",
    "mask_csrf_token",
    "normalize_house_number",
    "parse_group_schedule",
    "parse_house_outage",
    "schedule_events_for_group",
]
