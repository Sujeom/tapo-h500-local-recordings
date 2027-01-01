"""Thumbnails for clips that have not been downloaded, made on demand.

Generating a preview for every listed clip up front would open one media
session per clip against a hub that is easy to overload. Serving them from a
URL instead means the browser only asks for the rows it actually shows — the
card already marks its images ``loading="lazy"`` — and each answer is cached on
disk, so the cost is paid once per clip and never again.
"""
from __future__ import annotations

import asyncio
import logging

from datetime import datetime, timezone

from .clips import end_of, start_of

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant


from .const import PREVIEW_MAX_BYTES
from .media import (
    async_preview_clip, async_stream_thumbnails, sign, clip_path, _has_content,
)

try:  # KEY_HASS replaced the string key; the fallback keeps older cores working
    from homeassistant.components.http import KEY_HASS
except ImportError:  # pragma: no cover
    KEY_HASS = "hass"

_LOGGER = logging.getLogger(__name__)

PREVIEW_PATH = "/api/tapo_h500/preview/{entry_id}/{camera_index}/{start_time}"


def preview_url(hass: HomeAssistant, entry_id: str, camera_index: int,
                start_time: int) -> str:
    """A signed URL the dashboard can put straight into <img>."""
    return sign(
        hass,
        PREVIEW_PATH.format(entry_id=entry_id, camera_index=camera_index,
                            start_time=int(start_time)),
    )


class H500PreviewView(HomeAssistantView):
    """Fetch a couple of seconds of one clip and return a single frame."""

    url = PREVIEW_PATH
    name = "api:tapo_h500:preview"

    async def get(self, request: web.Request, entry_id: str, camera_index: str,
                  start_time: str) -> web.Response:
        hass = request.app[KEY_HASS]
        try:
            index, start = int(camera_index), int(start_time)
        except ValueError:
            return web.Response(status=400, text="Bad preview request")
        if start < 0 or index < 0:
            return web.Response(status=400, text="Bad preview request")

        entry = hass.config_entries.async_get_entry(entry_id)
        coordinator = getattr(entry, "runtime_data", None) if entry else None
        if coordinator is None:
            return web.Response(status=404, text="Unknown config entry")
        try:
            camera = await hass.async_add_executor_job(
                coordinator.client.camera_at, index)
        except Exception:
            return web.Response(status=404, text="Unknown camera")

        try:
            if (coordinator.downloading(index, start)
                    or getattr(coordinator, "previews_paused", False)):
                # Prefer the cached frame, but never start a second media session.
                path = clip_path(hass, camera, start, ".jpg")
                if not await hass.async_add_executor_job(_has_content, path):
                    return web.Response(status=404, text="Preview temporarily unavailable")
            else:
                path = await async_preview_clip(
                    hass, coordinator.client, camera, start, coordinator=coordinator, index=index)
        except Exception as err:  # noqa: BLE001 - a preview must not 500
            # async_preview_clip catches its own download failures, but the
            # lines that set the session up -- building the path, making the
            # temp file -- run above that guard, and a start_time outside the
            # hub's retention reaches them. Unhandled, this view answers a
            # dashboard tile with a stack trace.
            _LOGGER.debug("Preview for clip %s failed: %s", start, err)
            path = None
        if path is None:
            # The card renders a missing image as a blank tile, which is the
            # right outcome for a clip the hub would not preview.
            return web.Response(status=404, text="No preview available")
        try:
            image = await hass.async_add_executor_job(path.read_bytes)
        except OSError as err:
            # Retention runs on its own schedule and does not know a request
            # is in flight, so the frame can be pruned between being made and
            # being read.
            _LOGGER.debug("Preview %s vanished before it was read: %s",
                          path, err)
            return web.Response(status=404, text="No preview available")
        return web.Response(
            body=image, content_type="image/jpeg",
            # Immutable: a clip's opening frame never changes, and the signed
            # URL already carries its own expiry.
            headers={"Cache-Control": "private, max-age=3600"},
        )


class H500StreamView(HomeAssistantView):
    """Relay one indexed recording, including all its video tracks."""

    url = "/api/tapo_h500/stream/{entry_id}/{camera_index}/{start_time}"
    name = "api:tapo_h500:stream"
    requires_auth = True

    async def get(self, request: web.Request, entry_id: str, camera_index: str, start_time: str) -> web.StreamResponse:
        hass = request.app[KEY_HASS]
        if request.method != "GET":
            raise web.HTTPMethodNotAllowed(request.method, ["GET"])
        entry = hass.config_entries.async_get_entry(entry_id)
        if not entry or entry.domain != "tapo_h500" or not getattr(entry, "runtime_data", None):
            raise web.HTTPNotFound()
        coordinator = entry.runtime_data
        try:
            index, start = int(camera_index), int(start_time)
            if not 0 <= index < len(coordinator.cameras) or not 0 < start < 2**32:
                raise ValueError
        except ValueError:
            raise web.HTTPBadRequest() from None
        client = coordinator.client
        # Match the dashboard's full UTC day. A narrow query may clip the
        # recording at the query boundary instead of its actual end.
        day = datetime.fromtimestamp(start, timezone.utc).strftime("%Y%m%d")
        camera, clips = await coordinator.async_recordings(index, day, day)
        end = max((end_of(clip) or 0 for clip in clips if start_of(clip) == start),
                  default=None)
        if end is None or end <= start:
            raise web.HTTPNotFound()
        if coordinator.downloading(index, start):
            raise web.HTTPConflict()

        response = web.StreamResponse(headers={
            "Content-Type": "video/mp2t", "Cache-Control": "private, no-store",
            "X-Accel-Buffering": "no",
        })
        await response.prepare(request)

        async def thumbnails(sample: bytes) -> None:
            try:
                if await async_stream_thumbnails(hass, camera, start, sample, options=getattr(entry, "options", {})):
                    hass.bus.async_fire("tapo_h500_thumbnails_ready", {
                        "entry_id": entry_id, "camera_index": index, "start_time": start,
                    })
            except Exception:
                _LOGGER.debug("Could not create stream thumbnails", exc_info=True)

        async def relay() -> None:
            # Finish the hub session even if the viewer closes the dialog.
            connected = True
            sample = bytearray()
            try:
                async for chunk in client.iter_recording(camera, start, end, kind="playback"):
                    if sample is not None:
                        sample.extend(chunk[:PREVIEW_MAX_BYTES - len(sample)])
                        if len(sample) == PREVIEW_MAX_BYTES:
                            hass.async_create_task(thumbnails(bytes(sample)))
                            sample = None
                    if connected:
                        try:
                            async with asyncio.timeout(8):
                                await response.write(chunk)
                        except (ConnectionError, TimeoutError, RuntimeError):
                            connected = False
                            if request.transport:
                                request.transport.close()
                if sample:
                    hass.async_create_task(thumbnails(bytes(sample)))
            except Exception:
                _LOGGER.warning("H500 playback interrupted", exc_info=True)
                if request.transport:
                    request.transport.close()

        await asyncio.shield(hass.async_create_task(relay()))
        return response
