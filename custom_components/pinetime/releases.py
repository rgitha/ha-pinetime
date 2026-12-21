"""The latest firmware release of each source (InfiniTime HA, InfiniTime),
from GitHub's releases of its repository (FIRMWARE_REPOS).

GitHub's "latest release" leaves out drafts and pre-releases. Its version is
the release's tag without a leading "v". A release without a DFU zip
(FIRMWARE_ASSET) counts as no release. An InfiniTime HA release names the
InfiniTime version it is based on in its notes ("Based on InfiniTime 1.16.1+").
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import re

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import FIRMWARE_ASSET, FIRMWARE_HA, FIRMWARE_REPOS
from .aioinfinitime.dfu import MAX_IMAGE

_LOGGER = logging.getLogger(__name__)

TIMEOUT = aiohttp.ClientTimeout(total=30)
MAX_DOWNLOAD = MAX_IMAGE + 64 * 1024  # bytes: the image, its init packet and manifest
_BASE_RE = re.compile(r"based on infinitime\s+v?(\d+(?:\.\d+)*\+?)", re.IGNORECASE)


class ReleaseError(Exception):
    """The release couldn't be looked up or downloaded."""


@dataclass(frozen=True)
class Release:
    version: str
    url: str  # the release's page
    asset_url: str  # the DFU zip
    source: str = FIRMWARE_HA  # FIRMWARE_HA or FIRMWARE_STOCK
    base: str | None = None  # InfiniTime HA: the InfiniTime version it is based on


def latest_url(source: str) -> str:
    return f"https://api.github.com/repos/{FIRMWARE_REPOS[source]}/releases/latest"


def parse_base(notes: str | None) -> str | None:
    """"1.16.1+" from a line like "Based on InfiniTime 1.16.1+"."""
    match = _BASE_RE.search(notes or "")
    return match.group(1) if match else None


async def async_latest_release(hass: HomeAssistant, source: str = FIRMWARE_HA) -> Release | None:
    """The source's latest release with a DFU zip; None when there is none."""
    repo = FIRMWARE_REPOS[source]
    session = async_get_clientsession(hass)
    try:
        async with session.get(
            latest_url(source),
            headers={"Accept": "application/vnd.github+json"},
            timeout=TIMEOUT,
        ) as response:
            if response.status == 404:
                return None  # no release yet
            response.raise_for_status()
            data = await response.json()
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise ReleaseError(f"couldn't look up the latest release of {repo}: {err}") from err
    try:
        tag = str(data["tag_name"])
        assets = [
            a for a in data.get("assets") or [] if re.fullmatch(FIRMWARE_ASSET, str(a.get("name", "")))
        ]
        if not assets:
            _LOGGER.debug("release %s of %s has no DFU zip", tag, repo)
            return None
        return Release(
            version=tag[1:] if tag[:1] in ("v", "V") else tag,
            url=str(data["html_url"]),
            asset_url=str(assets[0]["browser_download_url"]),
            source=source,
            base=parse_base(data.get("body")) if source == FIRMWARE_HA else None,
        )
    except (KeyError, TypeError) as err:
        raise ReleaseError(f"unexpected release data from {repo}: {err}") from err


async def async_download(hass: HomeAssistant, release: Release) -> bytes:
    """The release's DFU zip."""
    session = async_get_clientsession(hass)
    data = bytearray()
    try:
        async with session.get(release.asset_url, timeout=TIMEOUT) as response:
            response.raise_for_status()
            async for chunk in response.content.iter_chunked(64 * 1024):
                data += chunk
                if len(data) > MAX_DOWNLOAD:
                    raise ReleaseError(f"firmware {release.version}'s file is too big for a DFU zip")
    except (aiohttp.ClientError, TimeoutError) as err:
        raise ReleaseError(f"couldn't download firmware {release.version}: {err}") from err
    return bytes(data)
