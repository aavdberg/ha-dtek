"""Owned HTTP session helpers for the DTEK public portal."""

from __future__ import annotations

import aiohttp


def create_portal_session() -> aiohttp.ClientSession:
    """Create an owned session with an isolated cookie jar and bounded requests."""
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
