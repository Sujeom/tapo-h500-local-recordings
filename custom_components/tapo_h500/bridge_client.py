"""Private, paired connection to the local HA app."""
from __future__ import annotations

import asyncio
import json
import ssl
import struct
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING
from pathlib import Path

if TYPE_CHECKING:
    from .api import H500Client

Pair = tuple[ssl.SSLContext, str, str, int]


def load_pair() -> Pair:
    pair = json.loads(Path("/config/.obsidian-h500-pair.json").read_text())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=pair["cert"])
    return context, pair["token"], pair["host"], 8187


async def request(pair: Pair, operation: str, **payload) -> AsyncIterator[bytes]:
    context, token, host, port = pair
    reader, writer = await asyncio.wait_for(asyncio.open_connection(
        host, port, ssl=context, server_hostname='h500-bridge'), 6)
    try:
        writer.write(json.dumps(dict(op=operation,token=token,**payload)).encode()+b'\n')
        await asyncio.wait_for(writer.drain(), 5)
        while True:
            header = await asyncio.wait_for(reader.readexactly(4), 50)
            size, = struct.unpack("!I",header)
            if size == 0xffffffff:
                retry = await asyncio.wait_for(reader.readexactly(5), 5)
                raise BridgePaused(*struct.unpack("!IB",retry))
            if not size:
                return
            if size > 16 * 1024**2:
                raise ValueError("Bridge frame too large")
            yield await asyncio.wait_for(reader.readexactly(size), 30)
    finally:
        writer.close()


async def probe(pair: Pair) -> dict:
    async with asyncio.timeout(8):
        result = [p async for p in request(pair, "status")]
        status = json.loads(result[0])
        if status["version"] != "0.1.0":
            raise ValueError("Unsupported bridge")
        return status


async def stream(client: H500Client, camera: dict, start: int, end: int, kind: str, channels: list[int] | None) -> AsyncIterator[bytes]:
    if kind == "automatic_download":
        kind = "download"
    cam = {k:camera[k] for k in ('device_id','mac','channel_id','alias') if k in camera}
    async for data in request(client.bridge_pair, "stream", host=client.host,
            username=client.username, cloud=client.cloud_password,
            secret=client._super_secret_key, method=client._encryption_method,
            player=client.player_id, client=client._client_id, camera=cam,
            start=start, end=end, channels=channels, kind=kind, pause_v1=True):
        yield data


class BridgePaused(Exception):
    """No media request went to the hub."""
    def __init__(self, seconds: int, clip_only: bool) -> None:
        self.seconds = max(1,min(600,seconds))
        self.clip_only = bool(clip_only)
        super().__init__(f"H500 Bridge väntar {self.seconds} s")
