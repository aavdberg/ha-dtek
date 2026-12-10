"""DTEK HTTP API client with session management, CSRF extraction, and retries."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import re
import secrets
import shlex
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil
from time import monotonic
from typing import Any, Final, NoReturn
from urllib.parse import unquote
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo

import aiohttp

from ..const import OUTAGE_TYPE_EMERGENCY, OUTAGE_TYPE_PLANNED, OUTAGE_TYPE_SCHEDULE
from .endpoints import (
    AJAX_PATH,
    METHOD_CHECK_DISCON_UPDATE,
    METHOD_GET_HOME_NUM,
    METHOD_GET_STREETS,
    PATH_CABINET_AUTH_PERSON,
    PATH_CABINET_BALANCE,
    PATH_CABINET_CHOICE_ACCOUNT,
    PATH_CABINET_CHOICE_APART,
    PATH_CABINET_OBJECTS_INFO,
    PATH_CABINET_POWERTRACK,
    SHUTDOWNS_PATH,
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
)

_LOGGER = logging.getLogger(__name__)
CSRF_COOKIE_NAME: Final = "_csrf-dtek-dnem"
_CSRF_COOKIE_TOKEN_PATTERN = re.compile(r'i:1;s:32:"([^"]{32})";')


def extract_csrf_cookie(text: str) -> str | None:
    """Extract only the DTEK CSRF cookie from cookie text or a copied cURL command."""
    if not isinstance(text, str) or not text.strip():
        return None

    candidates: list[str] = []
    try:
        parts = shlex.split(text)
    except ValueError:
        parts = text.split()

    index = 0
    while index < len(parts):
        part = parts[index]
        lower = part.lower()
        if lower in ("-b", "--cookie") and index + 1 < len(parts):
            candidates.append(parts[index + 1])
            index += 2
            continue
        if lower in ("-h", "--header") and index + 1 < len(parts):
            header = parts[index + 1]
            if header.lower().startswith(("cookie:", "cookie ")):
                candidates.append(header.split(":", 1)[-1].strip())
            index += 2
            continue
        if lower.startswith("--cookie="):
            candidates.append(part.split("=", 1)[1])
        elif lower.startswith("-b") and len(part) > 2:
            candidates.append(part[2:])
        elif lower.startswith("-h") and len(part) > 2 and part[2:].lower().startswith("cookie:"):
            candidates.append(part[2:].split(":", 1)[1].strip())
        elif part.lower().startswith("cookie:"):
            candidates.append(part.split(":", 1)[1].strip())
        else:
            candidates.append(part)
        index += 1

    for candidate in candidates:
        if "=" not in candidate and csrf_token_from_cookie(candidate.strip()):
            return candidate.strip()
        for item in candidate.split(";"):
            name, separator, value = item.strip().partition("=")
            if separator and name.strip() == CSRF_COOKIE_NAME and value.strip():
                return value.strip()
    return None


def csrf_token_from_cookie(value: str) -> str | None:
    """Decode a Yii CSRF cookie and return its embedded 32-character token."""
    if not isinstance(value, str):
        return None
    match = _CSRF_COOKIE_TOKEN_PATTERN.search(unquote(value))
    if not match:
        return None
    try:
        match.group(1).encode("ascii")
    except UnicodeEncodeError:
        return None
    return match.group(1)


def mask_csrf_token(token: str) -> str:
    """Create Yii2's URL-safe masked CSRF header value."""
    token_bytes = token.encode("ascii")
    if len(token_bytes) != 32:
        raise ValueError("Yii CSRF token must contain exactly 32 ASCII bytes")
    mask = secrets.token_bytes(32)
    return base64.urlsafe_b64encode(mask + bytes(a ^ b for a, b in zip(mask, token_bytes, strict=True))).decode("ascii")


_RESPONSE_SCHEMA_KEYS = frozenset(
    {
        "account",
        "accountNumber",
        "code",
        "construction",
        "data",
        "devices",
        "entity",
        "error",
        "files",
        "id",
        "installationEic",
        "items",
        "method",
        "message",
        "meterType",
        "meters",
        "payload",
        "post",
        "request",
        "response",
        "result",
        "serial_number",
        "serialNum",
        "serialNumber",
        "site",
        "status",
        "success",
        "token",
        "type",
        "value",
    }
)


def _response_shape(value: Any, depth: int = 0) -> dict[str, Any] | str:
    """Describe a bounded response structure without including data values."""
    if isinstance(value, dict):
        keys: dict[str, Any] = {}
        for index, key in enumerate(sorted(value, key=lambda item: str(item))[:20]):
            safe_key = key if key in _RESPONSE_SCHEMA_KEYS else f"<other-key-{index}>"
            keys[safe_key] = _shape_value(value[key], depth)
        return {"type": "object", "key_count": len(value), "keys": keys}
    return _shape_value(value, depth)


def _shape_value(value: Any, depth: int) -> dict[str, Any] | str:
    if depth >= 4:
        return _value_type(value)
    if isinstance(value, dict):
        return _response_shape(value, depth + 1)
    if isinstance(value, list):
        return {
            "type": "array",
            "length": len(value),
            "items": [_shape_value(item, depth + 1) for item in value[:3]],
        }
    if isinstance(value, str) and len(value) <= 8192:
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, RecursionError):
            pass
        else:
            if not isinstance(parsed, str):
                return {"type": "json-string", "content": _shape_value(parsed, depth + 1)}
    return _value_type(value)


def _value_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    return type(value).__name__


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
# The public shutdowns portal sits behind Incapsula, which rejects a client that
# claims to be Chrome but never runs the JS challenge. An honest identifier gets
# a 403 with fresh visid/incap_ses cookies once, and the retried request passes.
PORTAL_USER_AGENT: Final = "ha-dtek (Home Assistant custom integration)"
MAX_RETRIES = 3
INITIAL_BACKOFF = 1.0
PORTAL_BLOCK_COOLDOWN_SECONDS: Final = 15 * 60


@dataclass(frozen=True, slots=True)
class _PortalCooldown:
    retry_at: float
    reason: str


# Cooldowns persist across clients that share the same owned HTTP session.
_PORTAL_COOLDOWNS: WeakKeyDictionary[aiohttp.ClientSession, dict[str, _PortalCooldown]] = WeakKeyDictionary()

# Regex patterns for CSRF token
CSRF_META_PATTERN = re.compile(
    r'<meta\s+[^>]*name=["\']csrf-token["\'][^>]*content=["\']([^"\']+)["\']|'
    r'<meta\s+[^>]*content=["\']([^"\']+)["\'][^>]*name=["\']csrf-token["\']',
    re.IGNORECASE,
)
CSRF_JS_PATTERN = re.compile(r'["\']csrf-token["\']\s*:\s*["\']([^"\']+)["\']', re.IGNORECASE)
INCAPSULA_RESOURCE_PATTERN = re.compile(
    r'<(?:script|iframe)\b[^>]*\bsrc\s*=\s*["\'][^"\']*/_Incapsula_Resource(?:[?"\'])',
    re.IGNORECASE,
)
_INCIDENT_ID_TEXT_PATTERN = re.compile(r"Incapsula\s+incident\s+ID\s*:\s*(\d+-\d+)", re.IGNORECASE)
_INCIDENT_ID_URL_PATTERN = re.compile(r"incident_id(?:=|%3d)(\d+-\d+)", re.IGNORECASE)
_SAFE_AJAX_METHODS = frozenset({METHOD_CHECK_DISCON_UPDATE, METHOD_GET_HOME_NUM, METHOD_GET_STREETS})

SETTLEMENT_PREFIX_PATTERN = re.compile(
    r"^(с-ще|смт|м\.|с\.|тг|селище|село|місто)\s*",
    re.IGNORECASE,
)
STREET_PREFIX_PATTERN = re.compile(
    r"^(вул\.|пров\.|просп\.|бульв\.|туп\.|узвіз|площа|пл\.|вулиця|провулок|проспект)\s*",
    re.IGNORECASE,
)

# getHomeNum reports outage windows as "HH:MM DD.MM.YYYY".
HOUSE_DATE_FORMAT: Final = "%H:%M %d.%m.%Y"

# The portal reports wall-clock times for Ukraine. Home Assistant may run in any
# timezone (UTC is common in containers), so timestamps are anchored to the
# source zone rather than the host's, keeping DST transitions correct.
DTEK_TIMEZONE: Final = ZoneInfo("Europe/Kyiv")

# The portal renders type "1" as планові ремонтні роботи and type "2" using the
# free-text sub_type. See the switch in /src/js/static/discon-schedule.js.
OUTAGE_TYPE_CODES: Final[dict[str, str]] = {
    "1": OUTAGE_TYPE_PLANNED,
    "2": OUTAGE_TYPE_EMERGENCY,
}
PLANNED_WORKS_DESCRIPTION: Final = "Планові ремонтні роботи"


def ensure_dtek_timezone(value: datetime) -> datetime:
    """Anchor a naive timestamp to the DTEK source timezone.

    Mixing naive and aware datetimes raises TypeError on comparison, which
    would abort an entire coordinator refresh, so every timestamp entering the
    integration is normalised here.
    """
    return value if value.tzinfo is not None else value.replace(tzinfo=DTEK_TIMEZONE)


def _parse_house_datetime(value: str) -> datetime | None:
    """Parse a getHomeNum timestamp, returning None when absent or malformed."""
    cleaned = (value or "").strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.strptime(cleaned, HOUSE_DATE_FORMAT)
    except ValueError:
        _LOGGER.debug("Unrecognised DTEK outage timestamp: %s", cleaned)
        return None
    return ensure_dtek_timezone(parsed)


def parse_house_outage(house_info: DtekHouseInfo) -> DtekOutageEvent | None:
    """Build an outage event from a getHomeNum house entry.

    Returns None when the house has no outage window attached, which is the
    normal case for an address that is not currently affected.
    """
    start = _parse_house_datetime(house_info.start_date)
    end = _parse_house_datetime(house_info.end_date)
    if start is None or end is None or end <= start:
        return None

    # Only the documented codes are trusted. An unknown or missing type would
    # otherwise be reported to the user as a confirmed emergency.
    outage_type = OUTAGE_TYPE_CODES.get(str(house_info.outage_type).strip())
    if outage_type is None:
        _LOGGER.debug("Ignoring DTEK outage with unknown type: %s", house_info.outage_type)
        return None

    description = (house_info.sub_type or "").strip()
    if not description:
        description = PLANNED_WORKS_DESCRIPTION if outage_type == OUTAGE_TYPE_PLANNED else ""

    return DtekOutageEvent(
        start=start,
        end=end,
        outage_type=outage_type,
        description=description,
        group=house_info.group,
    )


# The cabinet reports queue groups in Cyrillic (e.g. "ГПВ1.2") while the public
# shutdowns portal uses the Latin transliteration ("GPV1.2").
GROUP_CYRILLIC_TRANSLATION = str.maketrans({"Г": "G", "П": "P", "В": "V", "г": "G", "п": "P", "в": "V"})

# Address strings from the cabinet look like
# "с-ще Тестове, вул. Тестова буд. 1 Б".
ADDRESS_HOUSE_PATTERN = re.compile(r"\s*(?:буд\.?|б\.)\s*", re.IGNORECASE)


def normalize_group(raw: str) -> str:
    """Normalise a queue group label to the Latin ``GPV<n>.<n>`` form."""
    return raw.strip().translate(GROUP_CYRILLIC_TRANSLATION).upper()


def _to_float(value: Any) -> float | None:
    """Coerce a cabinet numeric field to float, tolerating strings and nulls."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        cleaned = value.strip().replace(",", ".").replace(" ", "")
        if not cleaned:
            return None
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def _clean_str(value: Any) -> str | None:
    """Return a trimmed string, or None for empty/non-string values."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, int | float) and not isinstance(value, bool):
        return str(value)
    return None


def _format_capacity(value: Any) -> str | None:
    """Format the contracted capacity (``demPerm``) as a kW value."""
    capacity = _to_float(value)
    if capacity is None:
        return None
    return f"{capacity:.2f}".rstrip("0").rstrip(".") + " kW"


def parse_cabinet_address(address: str) -> tuple[str | None, str | None, str | None]:
    """Split a cabinet address string into settlement, street and house number.

    Returns ``(city, street, house_number)``; any part that cannot be determined
    is returned as ``None``.
    """
    if not address or "," not in address:
        return None, None, None

    city_part, _, street_part = address.partition(",")
    city = city_part.strip() or None

    street_part = street_part.strip()
    if not street_part:
        return city, None, None

    # Prefer an explicit "буд." separator, otherwise split before the first digit.
    if ADDRESS_HOUSE_PATTERN.search(street_part):
        street, house = ADDRESS_HOUSE_PATTERN.split(street_part, maxsplit=1)
    else:
        match = re.search(r"\s\d", street_part)
        if not match:
            return city, street_part or None, None
        street, house = street_part[: match.start()], street_part[match.start() :]

    house = house.strip().replace(" ", "")
    return city, street.strip() or None, house or None


def resolve_settlement_and_street(
    input_city: str,
    input_street: str,
    streets_map: dict[str, list[str]],
) -> tuple[str, str] | None:
    """Resolve user input to exact DTEK settlement and street names."""
    clean_input_city = SETTLEMENT_PREFIX_PATTERN.sub("", input_city).strip().lower()
    clean_input_street = STREET_PREFIX_PATTERN.sub("", input_street).strip().lower()

    # Step 1: find candidate settlements
    candidate_cities: list[str] = []
    for c in streets_map:
        clean_c = SETTLEMENT_PREFIX_PATTERN.sub("", c).strip().lower()
        if clean_c == clean_input_city:
            candidate_cities.append(c)

    if not candidate_cities:
        for c in streets_map:
            clean_c = SETTLEMENT_PREFIX_PATTERN.sub("", c).strip().lower()
            if clean_input_city in clean_c:
                candidate_cities.append(c)

    # Step 2: match street in candidate settlements
    for c in candidate_cities:
        for s in streets_map.get(c, []):
            clean_s = STREET_PREFIX_PATTERN.sub("", s).strip().lower()
            if clean_s == clean_input_street:
                return c, s

    for c in candidate_cities:
        for s in streets_map.get(c, []):
            clean_s = STREET_PREFIX_PATTERN.sub("", s).strip().lower()
            if clean_input_street in clean_s:
                return c, s

    return None


def normalize_house_number(value: str) -> str:
    """Normalise a house number for comparison across DTEK data sources.

    The public portal writes "1/Б" while the Personal Cabinet returns "1Б" for
    the same address, and users type either form with assorted spacing. Latin
    lookalikes are folded onto their Cyrillic counterparts.
    """
    return (
        (value or "")
        .strip()
        .replace(" ", "")
        .replace("/", "")
        .replace("-", "")
        .lower()
        .replace("b", "б")
        .replace("a", "а")
        .replace("e", "е")
        .replace("k", "к")
        .replace("m", "м")
    )


def find_house_info(houses: dict[str, DtekHouseInfo], house_number: str | None) -> DtekHouseInfo | None:
    """Look up a house entry tolerating formatting differences between sources."""
    if not house_number:
        return None
    if house_number in houses:
        return houses[house_number]

    target = normalize_house_number(house_number)
    if not target:
        return None
    for key, info in houses.items():
        if normalize_house_number(key) == target:
            return info
    return None


def _dedupe_events(events: list[DtekOutageEvent]) -> list[DtekOutageEvent]:
    """Drop duplicate windows that several sources may report identically."""
    seen: set[tuple[datetime, datetime, str]] = set()
    unique: list[DtekOutageEvent] = []
    for event in events:
        key = (event.start, event.end, event.outage_type)
        if key in seen:
            continue
        seen.add(key)
        unique.append(event)
    unique.sort(key=lambda event: event.start)
    return unique


# checkDisconUpdate reports its version as "DD.MM.YYYY HH:MM" and the page sends
# the last value it saw back as `update`. Any older value returns the full payload.
SCHEDULE_UPDATE_FORMAT: Final = "%d.%m.%Y %H:%M"
SCHEDULE_INITIAL_UPDATE: Final = "01.01.2000 00:00"

# Minutes without power inside an hour slot, per status code. "maybe", "mfirst"
# and "msecond" only appear in the weekly probable schedule (`preset`) and are
# not confirmed outages, so they are deliberately absent.
SCHEDULE_OFF_MINUTES: Final[dict[str, tuple[int, int]]] = {
    "no": (0, 60),
    "first": (0, 30),
    "second": (30, 60),
}
SCHEDULE_OUTAGE_DESCRIPTION: Final = "Відключення за графіком"


def _group_key(group: str) -> str:
    """Map "GPV1.2", "ГПВ1.2" or "1.2" to the portal's "GPV1.2" key."""
    normalized = normalize_group(group)
    return normalized if normalized.startswith("GPV") else f"GPV{normalized}"


def parse_group_schedule(data: dict[str, Any]) -> DtekGroupSchedule | None:
    """Parse a checkDisconUpdate payload, returning None when it has no schedule."""
    fact = data.get("fact")
    if not isinstance(fact, dict):
        return None
    update = str(fact.get("update") or "").strip()
    try:
        updated_at: datetime | None = datetime.strptime(update, SCHEDULE_UPDATE_FORMAT).replace(tzinfo=DTEK_TIMEZONE)
    except ValueError:
        updated_at = None

    days: dict[datetime, dict[str, dict[int, str]]] = {}
    raw_days = fact.get("data")
    if isinstance(raw_days, dict):
        for day_ts, groups in raw_days.items():
            if not isinstance(groups, dict):
                continue
            try:
                day = datetime.fromtimestamp(int(day_ts), DTEK_TIMEZONE)
            except (TypeError, ValueError, OverflowError):
                _LOGGER.debug("Ignoring DTEK schedule day with invalid timestamp: %s", day_ts)
                continue
            parsed_groups: dict[str, dict[int, str]] = {}
            for group, hours in groups.items():
                if not isinstance(hours, dict):
                    continue
                slots: dict[int, str] = {}
                for hour, status in hours.items():
                    try:
                        slots[int(hour)] = str(status)
                    except (TypeError, ValueError):
                        continue
                parsed_groups[str(group)] = slots
            days[day] = parsed_groups

    return DtekGroupSchedule(update=update, updated_at=updated_at, days=days)


def hourly_schedule_for_group(schedule: DtekGroupSchedule, group: str) -> dict[str, dict[str, str]]:
    """Return {ISO date: {"HH:MM": status}} for one queue, as shown in the portal table."""
    key = _group_key(group)
    table: dict[str, dict[str, str]] = {}
    for day in sorted(schedule.days):
        hours = schedule.days[day].get(key)
        if hours:
            table[day.date().isoformat()] = {f"{hour - 1:02d}:00": hours[hour] for hour in sorted(hours)}
    return table


def schedule_events_for_group(schedule: DtekGroupSchedule, group: str) -> list[DtekOutageEvent]:
    """Turn the hourly slots of one queue into merged outage windows."""
    key = _group_key(group)
    events: list[DtekOutageEvent] = []
    for day in sorted(schedule.days):
        hours = schedule.days[day].get(key)
        if not hours:
            continue
        for hour in sorted(hours):
            off = SCHEDULE_OFF_MINUTES.get(hours[hour])
            if off is None or not 1 <= hour <= 24:
                continue
            slot = day + timedelta(hours=hour - 1)
            start = slot + timedelta(minutes=off[0])
            end = slot + timedelta(minutes=off[1])
            if events and events[-1].end == start:
                events[-1] = DtekOutageEvent(
                    start=events[-1].start,
                    end=end,
                    outage_type=OUTAGE_TYPE_SCHEDULE,
                    description=SCHEDULE_OUTAGE_DESCRIPTION,
                    group=key,
                )
                continue
            events.append(
                DtekOutageEvent(
                    start=start,
                    end=end,
                    outage_type=OUTAGE_TYPE_SCHEDULE,
                    description=SCHEDULE_OUTAGE_DESCRIPTION,
                    group=key,
                )
            )
    return events


class DtekApiClient:
    """API client for interacting with DTEK portals."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str = "https://www.dtek-dnem.com.ua",
        cabinet_base_url: str = "https://ok.dtek-dnem.com.ua",
        csrf_cookie: str | None = None,
    ) -> None:
        """Initialize the DTEK API client."""
        self._session = session
        self._base_url = base_url.rstrip("/")
        self._cabinet_base_url = cabinet_base_url.rstrip("/")
        self._csrf_cookie = csrf_cookie
        self._csrf_cookie_token = csrf_token_from_cookie(csrf_cookie) if csrf_cookie else None
        self._csrf_token: str | None = None
        self._streets_cache: dict[str, list[str]] | None = None
        self._group_schedule: DtekGroupSchedule | None = None
        self._cabinet_token: str | None = None
        self._portal_cooldowns = _PORTAL_COOLDOWNS.setdefault(session, {})
        self._last_successful_portal_response: float | None = None
        self._successful_portal_requests_since_block = 0
        self._portal_blocked_at: float | None = None

    @property
    def base_url(self) -> str:
        """Return current base URL."""
        return self._base_url

    @property
    def session(self) -> aiohttp.ClientSession:
        """Return the HTTP session owned by this client."""
        return self._session

    @property
    def has_csrf_cookie(self) -> bool:
        """Return whether an explicit portal CSRF cookie is configured."""
        return bool(self._csrf_cookie)

    def raise_if_portal_cooling_down(self) -> None:
        """Reject requests locally while this session's portal is cooling down."""
        cooldown = self._portal_cooldowns.get(self._base_url)
        if cooldown is None:
            return
        remaining = ceil(cooldown.retry_at - monotonic())
        if remaining > 0:
            self._csrf_token = None
            raise DtekRateLimitError(f"{cooldown.reason}; portal requests paused for another {remaining} seconds")
        del self._portal_cooldowns[self._base_url]

    @staticmethod
    def _logged_ajax_method(data: dict[str, Any] | None) -> str | None:
        """Return the safe method field used to identify a portal AJAX request."""
        if data is None:
            return None
        value = data.get("method")
        return value if isinstance(value, str) and value in _SAFE_AJAX_METHODS else None

    @staticmethod
    def _incapsula_incident_id(text: str) -> str | None:
        """Extract a numeric Incapsula incident ID from known stub formats."""
        match = _INCIDENT_ID_TEXT_PATTERN.search(text) or _INCIDENT_ID_URL_PATTERN.search(unquote(text))
        return match.group(1) if match else None

    def _log_portal_request(
        self,
        *,
        method: str,
        path: str,
        ajax_method: str | None,
        status: int | str,
        started_at: float,
        incident_id: str | None = None,
    ) -> None:
        """Log request metadata only; never include request or response content."""
        fields = (
            f"method={method} path={path} ajax_method={ajax_method or '-'} "
            f"status={status} duration_ms={(monotonic() - started_at) * 1000:.1f}"
        )
        if incident_id:
            fields += f" incapsula_incident_id={incident_id}"
        _LOGGER.debug("DTEK portal request %s", fields)

    def _record_portal_success(self, *, method: str, path: str, ajax_method: str | None) -> None:
        """Track a successful portal response and report the first recovery once."""
        now = monotonic()
        if self._portal_blocked_at is not None:
            _LOGGER.info(
                "DTEK portal recovered after %.1f seconds: method=%s path=%s ajax_method=%s",
                now - self._portal_blocked_at,
                method,
                path,
                ajax_method or "-",
            )
            self._portal_blocked_at = None
        self._last_successful_portal_response = now
        self._successful_portal_requests_since_block += 1

    def _raise_portal_blocked(
        self,
        reason: str,
        *,
        method: str,
        path: str,
        status: int,
        ajax_method: str | None = None,
        incapsula_retry: bool,
    ) -> NoReturn:
        self._csrf_token = None
        now = monotonic()
        seconds_since_success = (
            "never"
            if self._last_successful_portal_response is None
            else f"{now - self._last_successful_portal_response:.1f}"
        )
        successful_requests = self._successful_portal_requests_since_block
        self._successful_portal_requests_since_block = 0
        self._portal_blocked_at = now
        self._portal_cooldowns[self._base_url] = _PortalCooldown(
            retry_at=now + PORTAL_BLOCK_COOLDOWN_SECONDS,
            reason=reason,
        )
        _LOGGER.warning(
            "%s; pausing portal requests for 15 minutes "
            "(method=%s path=%s ajax_method=%s status=%s incapsula_retry=%s csrf_cookie=%s "
            "seconds_since_success=%s successful_requests_since_block=%s)",
            reason,
            method,
            path,
            ajax_method or "-",
            status,
            str(incapsula_retry).lower(),
            "yes" if self._csrf_cookie else "no",
            seconds_since_success,
            successful_requests,
        )
        raise DtekRateLimitError(f"{reason}; portal requests paused for 15 minutes")

    @staticmethod
    def _is_portal_challenge(text: str) -> bool:
        return bool(
            INCAPSULA_RESOURCE_PATTERN.search(text)
            and not CSRF_META_PATTERN.search(text)
            and not CSRF_JS_PATTERN.search(text)
        )

    def _check_portal_challenge(
        self,
        text: str,
        *,
        method: str,
        path: str,
        status: int,
        ajax_method: str | None,
        incapsula_retry: bool,
    ) -> None:
        if self._is_portal_challenge(text):
            self._raise_portal_blocked(
                "DTEK portal returned an Incapsula security page instead of portal data",
                method=method,
                path=path,
                status=status,
                ajax_method=ajax_method,
                incapsula_retry=incapsula_retry,
            )

    def _cabinet_headers(self, token: str | None = None) -> dict[str, str]:
        """Return headers for cabinet REST calls."""
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Origin": self._cabinet_base_url,
            "Referer": f"{self._cabinet_base_url}/",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def async_ensure_csrf_token(self, force_refresh: bool = False, *, retry_challenge: bool = True) -> str:
        """Fetch the shutdowns page to obtain session cookies and CSRF token."""
        self.raise_if_portal_cooling_down()
        if self._csrf_cookie:
            if not self._csrf_cookie_token:
                raise DtekCsrfError("Configured DTEK CSRF cookie is invalid")
            return mask_csrf_token(self._csrf_cookie_token)
        if self._csrf_token and not force_refresh:
            return self._csrf_token

        url = f"{self._base_url}{SHUTDOWNS_PATH}"
        headers = {
            "User-Agent": PORTAL_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7",
        }
        started_at = monotonic()
        status: int | str = "error"
        request_logged = False
        try:
            async with self._session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                status = resp.status
                issued_cookies = bool(resp.cookies)
                text = await resp.text()
                challenge = self._is_portal_challenge(text)
                self._log_portal_request(
                    method="GET",
                    path=SHUTDOWNS_PATH,
                    ajax_method=None,
                    status=status,
                    started_at=started_at,
                    incident_id=self._incapsula_incident_id(text) if challenge or status in (403, 429) else None,
                )
                request_logged = True
                if resp.status == 429:
                    self._raise_portal_blocked(
                        "DTEK portal rate limit / WAF response (HTTP 429)",
                        method="GET",
                        path=SHUTDOWNS_PATH,
                        status=resp.status,
                        incapsula_retry=not retry_challenge,
                    )
                if resp.status == 403 and retry_challenge and issued_cookies:
                    return await self.async_ensure_csrf_token(force_refresh=True, retry_challenge=False)
                if resp.status == 403:
                    self._raise_portal_blocked(
                        "DTEK portal denied the request with HTTP 403; the portal or its WAF may be blocking "
                        "this connection",
                        method="GET",
                        path=SHUTDOWNS_PATH,
                        status=resp.status,
                        incapsula_retry=not retry_challenge,
                    )
                if resp.status >= 400:
                    raise DtekConnectionError(f"Failed to fetch DTEK portal: HTTP {resp.status}")
        except (TimeoutError, aiohttp.ClientError) as err:
            if not request_logged:
                self._log_portal_request(
                    method="GET",
                    path=SHUTDOWNS_PATH,
                    ajax_method=None,
                    status=status,
                    started_at=started_at,
                )
            raise DtekConnectionError(f"Connection error while fetching DTEK portal: {err}") from err

        self.raise_if_portal_cooling_down()
        if retry_challenge and issued_cookies and self._is_portal_challenge(text):
            # First contact gets the Incapsula stub plus visid/incap_ses cookies;
            # with those cookies the same request returns the real page.
            return await self.async_ensure_csrf_token(force_refresh=True, retry_challenge=False)
        self._check_portal_challenge(
            text,
            method="GET",
            path=SHUTDOWNS_PATH,
            status=int(status),
            ajax_method=None,
            incapsula_retry=not retry_challenge,
        )

        # Extract CSRF token
        match = CSRF_META_PATTERN.search(text)
        if match:
            self._csrf_token = match.group(1) or match.group(2)
        elif js_match := CSRF_JS_PATTERN.search(text):
            self._csrf_token = js_match.group(1)
        else:
            # Check cookies as fallback
            for cookie in self._session.cookie_jar:
                if "csrf" in cookie.key.lower() or "xsrf" in cookie.key.lower():
                    self._csrf_token = cookie.value
                    break
            if not self._csrf_token:
                raise DtekCsrfError("Could not find CSRF token in DTEK portal HTML or cookies")

        # Cache streets from HTML if embedded
        if not self._streets_cache:
            streets_match = re.search(r"DisconSchedule\.streets\s*=\s*(\{.*?\});", text)
            if streets_match:
                try:
                    import json

                    self._streets_cache = json.loads(streets_match.group(1))
                except Exception:
                    pass

        self._record_portal_success(method="GET", path=SHUTDOWNS_PATH, ajax_method=None)
        return self._csrf_token

    async def _async_post_ajax(
        self,
        data: dict[str, Any],
        retry_count: int = 0,
        incapsula_retry: bool = False,
    ) -> dict[str, Any]:
        """Send a stateful AJAX request with CSRF token and retries."""
        csrf_token = await self.async_ensure_csrf_token()
        self.raise_if_portal_cooling_down()

        ajax_method = self._logged_ajax_method(data)
        url = f"{self._base_url}{AJAX_PATH}"
        headers = {
            "User-Agent": PORTAL_USER_AGENT,
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRF-Token": csrf_token,
            "Origin": self._base_url,
            "Referer": f"{self._base_url}{SHUTDOWNS_PATH}",
            "Accept": "application/json, text/javascript, */*; q=0.01",
        }
        if self._csrf_cookie:
            headers["Cookie"] = f"{CSRF_COOKIE_NAME}={self._csrf_cookie}"

        started_at = monotonic()
        status: int | str = "error"
        request_logged = False
        try:
            async with self._session.post(
                url,
                data=data,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=25),
            ) as resp:
                status = resp.status
                response_text = await resp.text()
                challenge = self._is_portal_challenge(response_text)
                self._log_portal_request(
                    method="POST",
                    path=AJAX_PATH,
                    ajax_method=ajax_method,
                    status=status,
                    started_at=started_at,
                    incident_id=(
                        self._incapsula_incident_id(response_text) if challenge or status in (403, 429) else None
                    ),
                )
                request_logged = True
                if resp.status == 429:
                    self._raise_portal_blocked(
                        "DTEK portal rate limit / WAF response (HTTP 429)",
                        method="POST",
                        path=AJAX_PATH,
                        status=resp.status,
                        ajax_method=ajax_method,
                        incapsula_retry=incapsula_retry,
                    )

                if resp.status == 403 and retry_count == 0 and resp.cookies:
                    # Incapsula answers a client it has not seen yet with 403 and
                    # issues visid_incap_*/incap_ses_* cookies. The session keeps
                    # them, and the same request then reaches the portal.
                    return await self._async_post_ajax(data, retry_count + 1, incapsula_retry=True)

                if resp.status == 403:
                    self._raise_portal_blocked(
                        "DTEK portal denied the request with HTTP 403; the portal or its WAF may be blocking "
                        "this connection",
                        method="POST",
                        path=AJAX_PATH,
                        status=resp.status,
                        ajax_method=ajax_method,
                        incapsula_retry=incapsula_retry,
                    )

                if resp.status == 400 and self._csrf_cookie:
                    raise DtekCsrfError("Configured DTEK CSRF cookie was rejected (HTTP 400)")

                if resp.status in (401, 419):
                    # CSRF token might have expired, try refreshing once
                    if retry_count == 0:
                        _LOGGER.debug("CSRF token expired or rejected (HTTP %d), refreshing token", resp.status)
                        await self.async_ensure_csrf_token(force_refresh=True)
                        return await self._async_post_ajax(data, retry_count + 1, incapsula_retry=incapsula_retry)
                    raise DtekCsrfError(f"CSRF validation failed with HTTP {resp.status}")

                if resp.status >= 500:
                    if retry_count < MAX_RETRIES:
                        backoff = (INITIAL_BACKOFF * (2**retry_count)) + random.uniform(0.1, 0.5)
                        _LOGGER.warning("DTEK server error %d, retrying in %.1f seconds", resp.status, backoff)
                        await asyncio.sleep(backoff)
                        return await self._async_post_ajax(data, retry_count + 1, incapsula_retry=incapsula_retry)
                    raise DtekResponseError(f"DTEK server error HTTP {resp.status}")

                if resp.status >= 400:
                    raise DtekResponseError(f"DTEK request failed with HTTP {resp.status}")

                self._check_portal_challenge(
                    response_text,
                    method="POST",
                    path=AJAX_PATH,
                    status=resp.status,
                    ajax_method=ajax_method,
                    incapsula_retry=incapsula_retry,
                )

                try:
                    json_data = await resp.json(content_type=None)
                except Exception as err:
                    raw_text = response_text
                    raise DtekResponseError(f"Failed to parse DTEK JSON response: {raw_text[:200]}") from err

                self._record_portal_success(method="POST", path=AJAX_PATH, ajax_method=ajax_method)
                return json_data

        except (TimeoutError, aiohttp.ClientError) as err:
            if not request_logged:
                self._log_portal_request(
                    method="POST",
                    path=AJAX_PATH,
                    ajax_method=ajax_method,
                    status=status,
                    started_at=started_at,
                )
            if retry_count < MAX_RETRIES:
                backoff = (INITIAL_BACKOFF * (2**retry_count)) + random.uniform(0.1, 0.5)
                _LOGGER.warning("DTEK connection error, retrying in %.1f seconds: %s", backoff, err)
                await asyncio.sleep(backoff)
                return await self._async_post_ajax(data, retry_count + 1, incapsula_retry=incapsula_retry)
            raise DtekConnectionError(f"Connection failed to DTEK endpoint: {err}") from err

    async def async_get_streets(self, force_refresh: bool = False) -> dict[str, list[str]]:
        """Fetch all settlements and streets from DTEK portal."""
        if self._streets_cache and not force_refresh:
            return self._streets_cache

        payload: dict[str, Any] = {"method": METHOD_GET_STREETS}
        try:
            data = await self._async_post_ajax(payload)
            if isinstance(data, dict) and "streets" in data and isinstance(data["streets"], dict):
                self._streets_cache = data["streets"]
                return self._streets_cache
        except (DtekConnectionError, DtekCsrfError, DtekRateLimitError):
            raise
        except Exception as err:
            _LOGGER.debug("Could not fetch streets list via AJAX: %s", err)

        return self._streets_cache or {}

    async def async_get_home_numbers(
        self,
        city: str,
        street: str,
        update_fact: str | None = None,
        auto_resolve: bool = True,
    ) -> DtekAddressLookupResult:
        """Fetch house numbers and queue mapping for a city and street."""
        resolved_city = city
        resolved_street = street

        if auto_resolve:
            try:
                streets_map = await self.async_get_streets()
                if streets_map:
                    resolved = resolve_settlement_and_street(city, street, streets_map)
                    if resolved:
                        resolved_city, resolved_street = resolved
            except (DtekConnectionError, DtekCsrfError, DtekRateLimitError):
                raise
            except Exception as err:
                _LOGGER.debug("Address resolution failed or skipped: %s", err)

        payload: dict[str, Any] = {
            "method": METHOD_GET_HOME_NUM,
            "data[0][name]": "city",
            "data[0][value]": resolved_city,
            "data[1][name]": "street",
            "data[1][value]": resolved_street,
        }
        if update_fact:
            payload["data[2][name]"] = "updateFact"
            payload["data[2][value]"] = update_fact

        data = await self._async_post_ajax(payload)

        updated_at = None
        update_timestamp = data.get("updateTimestamp")
        if isinstance(update_timestamp, str):
            try:
                updated_at = datetime.strptime(update_timestamp, HOUSE_DATE_FORMAT).replace(tzinfo=DTEK_TIMEZONE)
            except ValueError:
                _LOGGER.debug("DTEK address update timestamp is malformed")
        elif update_timestamp is not None:
            _LOGGER.debug("DTEK address update timestamp is malformed")
        else:
            _LOGGER.debug("DTEK address update timestamp is missing")

        # Parse flags
        result_flag = bool(data.get("result", False))
        lookup_result = DtekAddressLookupResult(
            result=result_flag,
            show_cur_outage_param=bool(data.get("showCurOutageParam", False)),
            show_cur_schedule=bool(data.get("showCurSchedule", False)),
            show_table_schedule=bool(data.get("showTableSchedule", False)),
            show_table_plan=bool(data.get("showTablePlan", False)),
            show_table_fact=bool(data.get("showTableFact", False)),
            show_user_group=bool(data.get("showUserGroup", False)),
            resolved_city=resolved_city,
            resolved_street=resolved_street,
            updated_at=updated_at,
        )

        raw_houses = data.get("data")
        if not isinstance(raw_houses, dict):
            raw_houses = data

        houses: dict[str, DtekHouseInfo] = {}
        for key, val in raw_houses.items():
            if not isinstance(val, dict):
                continue

            sub_type_reason = val.get("sub_type_reason", [])
            group: str | None = None
            if sub_type_reason and isinstance(sub_type_reason, list) and len(sub_type_reason) > 0:
                group = str(sub_type_reason[0])

            house_info = DtekHouseInfo(
                house_num=key,
                group=group,
                sub_type=str(val.get("sub_type", "")),
                start_date=str(val.get("start_date", "")),
                end_date=str(val.get("end_date", "")),
                outage_type=str(val.get("type", "")),
                sub_type_reason=list(sub_type_reason) if isinstance(sub_type_reason, list) else [],
            )
            houses[key] = house_info

        object.__setattr__(lookup_result, "houses", houses)
        if not houses and not result_flag:
            raise DtekAddressNotFoundError(f"No house numbers found for city '{city}', street '{street}'")

        return lookup_result

    @property
    def group_schedule(self) -> DtekGroupSchedule | None:
        """Return the last queue schedule received from the portal."""
        return self._group_schedule

    async def async_get_group_schedule(self) -> DtekGroupSchedule | None:
        """Return the queue schedule, asking the portal only for changes.

        Mirrors the shutdowns page, which polls checkDisconUpdate with the
        version it already has and only receives a payload when it changed.
        """
        since = self._group_schedule.update if self._group_schedule else SCHEDULE_INITIAL_UPDATE
        data = await self._async_post_ajax({"method": METHOD_CHECK_DISCON_UPDATE, "update": since})
        if not isinstance(data, dict):
            raise DtekResponseError("Unexpected checkDisconUpdate response")

        if data.get("result") and (schedule := parse_group_schedule(data)) is not None:
            self._group_schedule = schedule
        elif data.get("error"):
            # Regions without the method answer {"result": false, "error": [...]}.
            _LOGGER.debug("checkDisconUpdate is not available: %s", data.get("error"))
        return self._group_schedule

    async def async_get_schedule(self, group: str | None = None) -> list[DtekOutageEvent]:
        """Return the scheduled outage windows of a queue group."""
        if not group:
            return []
        schedule = await self.async_get_group_schedule()
        if schedule is None:
            return []
        return schedule_events_for_group(schedule, group)

    async def async_cabinet_authenticate(
        self,
        phone: str,
        password: str,
        site: str = "dnem",
    ) -> DtekCabinetUser:
        """Authenticate user against DTEK Personal Cabinet (ok.dtek)."""
        clean_phone = phone.strip().replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
        if not clean_phone.startswith("+"):
            clean_phone = f"+{clean_phone}" if len(clean_phone) > 10 else f"+38{clean_phone}"

        credentials = f"{clean_phone}:{password}"
        encoded_auth = base64.b64encode(credentials.encode("utf-8")).decode("ascii")

        url = f"{self._cabinet_base_url}{PATH_CABINET_AUTH_PERSON}"
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Authorization": f"Basic {encoded_auth}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
        }
        payload = {
            "phone": clean_phone,
            "userType": "person",
            "language": "uk-UA",
            "platform": "Win32",
            "site": site,
        }

        try:
            async with self._session.post(
                url, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=20)
            ) as resp:
                if resp.status in (401, 403):
                    raise DtekAuthError("Invalid phone number or password for DTEK Personal Cabinet")
                if resp.status >= 400:
                    raise DtekConnectionError(f"Cabinet authentication failed with HTTP {resp.status}")

                data = await resp.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError) as err:
            raise DtekConnectionError(f"Connection failed to DTEK cabinet: {err}") from err

        # Handle direct response dict or nested "data" dict
        resp_data = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
        user_data = resp_data.get("user") if isinstance(resp_data, dict) else None
        if not user_data or not user_data.get("token"):
            # Check if token is at top level of user_data or resp_data
            if isinstance(resp_data, dict) and resp_data.get("token"):
                user_data = resp_data
            else:
                status_text = (
                    data.get("message")
                    or data.get("status")
                    or (resp_data.get("message") if isinstance(resp_data, dict) else None)
                    or "Authentication failed"
                )
                raise DtekAuthError(f"DTEK cabinet login rejected: {status_text}")

        token = str(user_data["token"])
        self._cabinet_token = token

        # Extract account info (from user_data or resp_data)
        accounts: list[str] = []
        eic_codes: list[str] = []

        raw_accounts = (
            user_data.get("accounts") or (resp_data.get("accounts") if isinstance(resp_data, dict) else None) or []
        )
        for acc in raw_accounts:
            if isinstance(acc, dict):
                if acc.get("account"):
                    accounts.append(str(acc["account"]))
                if acc.get("eic"):
                    eic_codes.append(str(acc["eic"]))
            elif isinstance(acc, str):
                accounts.append(acc)

        primary_account = accounts[0] if accounts else None
        primary_eic = eic_codes[0] if eic_codes else None
        # The cabinet splits the account holder over surname/name/middle name.
        name_parts = [user_data.get(part) for part in ("surname", "name", "middle_n")]
        customer_name = " ".join(p.strip() for p in name_parts if isinstance(p, str) and p.strip()) or None

        return DtekCabinetUser(
            token=token,
            phone=clean_phone,
            accounts=accounts,
            eic_codes=eic_codes,
            primary_account=primary_account,
            primary_eic=primary_eic,
            customer_name=customer_name,
        )

    async def async_get_cabinet_objects_info(
        self,
        token: str,
        account: str | None = None,
        *,
        strict: bool = False,
    ) -> dict[str, Any]:
        """Fetch customer, place and contract info for an account.

        The cabinet returns a mapping shaped like
        ``{"customer": {...}, "place": {...}, "serviceProviders": [...]}`` -- it is
        not a list of objects, so the whole payload is returned for the caller to
        pick fields from.

        Strict mode validates account access during credential replacement,
        while regular polling retains best-effort metadata behavior.
        """
        url = f"{self._cabinet_base_url}{PATH_CABINET_OBJECTS_INFO}"
        payload: dict[str, Any] = {"token": token}
        if account:
            payload["account"] = account

        try:
            async with self._session.post(
                url,
                json=payload,
                headers=self._cabinet_headers(token),
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status != 200:
                    if strict:
                        if resp.status in (401, 403):
                            raise DtekAuthError("DTEK cabinet account access was rejected")
                        if resp.status == 429:
                            raise DtekRateLimitError("DTEK cabinet account validation was rate limited")
                        raise DtekConnectionError(f"DTEK cabinet account validation failed (HTTP {resp.status})")
                    return {}
                data = await resp.json(content_type=None)
        except DtekError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            if strict:
                if isinstance(err, ValueError):
                    raise DtekResponseError("DTEK cabinet account validation returned invalid JSON") from None
                raise DtekConnectionError("DTEK cabinet account validation request failed") from None
            _LOGGER.debug("Could not fetch cabinet objects info (%s)", type(err).__name__)
            return {}
        except Exception as err:
            if strict:
                raise
            _LOGGER.debug("Could not fetch cabinet objects info (%s)", type(err).__name__)
            return {}

        if not isinstance(data, dict):
            if strict:
                raise DtekResponseError("DTEK cabinet account validation returned an invalid response")
            return {}
        if strict and data.get("status") in ("fail", "error"):
            raise DtekResponseError("DTEK cabinet account validation was unsuccessful")
        # Some deployments wrap the payload in a "data" envelope.
        if "customer" not in data and isinstance(data.get("data"), dict):
            data = data["data"]
        if strict:
            customer = data.get("customer")
            if data.get("status") in ("fail", "error") or not isinstance(customer, dict):
                raise DtekResponseError("DTEK cabinet account validation was unsuccessful")
            if _clean_str(customer.get("account")) != account:
                raise DtekResponseError("DTEK cabinet account validation does not match the selected account")
        return data

    async def async_get_cabinet_meters(
        self,
        token: str,
        account: str,
        site: str = "dnem",
    ) -> list[dict[str, Any]]:
        """Fetch the metering devices registered on an account.

        The account must first be selected in the session via ``/api/choice-apart``;
        the meter list is then returned by ``/api/entity/choice-account``.
        """
        headers = self._cabinet_headers(token)
        try:
            async with self._session.post(
                f"{self._cabinet_base_url}{PATH_CABINET_CHOICE_APART}",
                json={"token": token, "item": {"account": account}},
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                await resp.read()
        except Exception as err:
            _LOGGER.debug("Could not select cabinet account: %s", err)

        try:
            async with self._session.post(
                f"{self._cabinet_base_url}{PATH_CABINET_CHOICE_ACCOUNT}",
                json={"token": token, "account": account, "site": site},
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json(content_type=None)
                _LOGGER.debug("DTEK legacy meter response shape: %s", _response_shape(data))
        except Exception as err:
            _LOGGER.debug("Could not fetch cabinet meters: %s", err)
            return []

        if isinstance(data, dict):
            meters = data.get("meters")
            if isinstance(meters, list):
                return [m for m in meters if isinstance(m, dict)]
        return []

    async def async_get_cabinet_powertrack_schedule(
        self,
        token: str,
        eic: str,
        account: str,
        site: str = "dnem",
    ) -> dict[str, Any]:
        """Fetch precise account-level GPV schedule from cabinet."""
        url = f"{self._cabinet_base_url}{PATH_CABINET_POWERTRACK}"
        payload = {
            "token": token,
            "eic": eic,
            "account": account,
            "site": site,
        }
        try:
            async with self._session.post(
                url,
                json=payload,
                headers=self._cabinet_headers(token),
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict):
                        return data
        except Exception as err:
            _LOGGER.debug("Could not fetch powertrack schedule: %s", err)
        return {}

    async def async_get_cabinet_group(
        self,
        token: str,
        eic: str,
        account: str,
        site: str = "dnem",
    ) -> str | None:
        """Return the normalised GPV queue group for an account, if available."""
        data = await self.async_get_cabinet_powertrack_schedule(
            token=token,
            eic=eic,
            account=account,
            site=site,
        )
        raw = data.get("gpv")
        if raw is None and isinstance(data.get("data"), dict):
            raw = data["data"].get("gpv")
        return normalize_group(raw) if isinstance(raw, str) else None

    async def async_get_cabinet_balance(
        self,
        token: str,
        account: str,
    ) -> float | None:
        """Fetch account balance from cabinet.

        The cabinet reports separate ``debet`` (owed) and ``credit`` (prepaid)
        figures; the balance is expressed as credit minus debet so a negative
        value means an outstanding amount.
        """
        url = f"{self._cabinet_base_url}{PATH_CABINET_BALANCE}"
        payload = {"token": token, "account": account}
        try:
            async with self._session.post(
                url,
                json=payload,
                headers=self._cabinet_headers(token),
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
        except Exception as err:
            _LOGGER.debug("Could not fetch cabinet balance: %s", err)
            return None

        if not isinstance(data, dict):
            return None

        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        balance_val = inner.get("balance")
        if balance_val is not None:
            return _to_float(balance_val)

        debet = _to_float(inner.get("debet"))
        credit = _to_float(inner.get("credit"))
        if debet is None and credit is None:
            return None
        return (credit or 0.0) - (debet or 0.0)

    async def async_get_cabinet_profile(
        self,
        token: str,
        account: str,
        site: str = "dnem",
    ) -> DtekCabinetProfile:
        """Aggregate customer, contract, meter, balance and queue data for an account."""
        info = await self.async_get_cabinet_objects_info(token=token, account=account)
        customer = info.get("customer") if isinstance(info.get("customer"), dict) else {}
        place = info.get("place") if isinstance(info.get("place"), dict) else {}

        address = _clean_str(customer.get("address")) or _clean_str(place.get("address"))
        city, street, house_number = parse_cabinet_address(address or "")
        eic = _clean_str(customer.get("eic"))

        meters = await self.async_get_cabinet_meters(token=token, account=account, site=site)
        meter_serial = None
        meter_type = None
        if meters:
            meter = meters[0]
            # Serial numbers are returned with a leading underscore, e.g. "_04860803".
            serial = _clean_str(meter.get("serialNumber")) or _clean_str(meter.get("serial_number"))
            meter_serial = serial.lstrip("_") if serial else None
            type_parts = [_clean_str(meter.get("type")), _clean_str(meter.get("construction"))]
            meter_type = " ".join(p for p in type_parts if p) or None

        balance = await self.async_get_cabinet_balance(token=token, account=account)

        group = None
        if eic:
            group = await self.async_get_cabinet_group(
                token=token,
                eic=eic,
                account=account,
                site=site,
            )

        return DtekCabinetProfile(
            account=_clean_str(customer.get("account")) or account,
            customer_name=_clean_str(customer.get("name")),
            eic=eic,
            address=address,
            object_type=_clean_str(customer.get("objectType")) or _clean_str(place.get("type")),
            contract_capacity=_format_capacity(customer.get("demPerm")),
            contract_date=_clean_str(customer.get("contractDate")),
            city=city,
            street=street,
            house_number=house_number,
            meter_serial=meter_serial,
            meter_type=meter_type,
            balance=balance,
            group=group,
        )
