from unittest.mock import patch, AsyncMock
import importlib
import test_preview_recovery as fixture

bridge=importlib.import_module("tapo_h500.bridge_client")
sensor=importlib.import_module("tapo_h500.sensor")
api=importlib.import_module("tapo_h500.api")


class BridgeTests(fixture.Recovery):
    async def test_pause_no_failure(self):
        async def paused(*args,**kwargs):
            raise bridge.BridgePaused(100,True)
            yield
        self.client.iter_recording=paused
        await self.coord._background_preview(0,self.coord.cameras[0],100,110)
        self.assertEqual(self.coord._preview_failures,0)
        self.assertEqual(self.coord._preview_pending[(0,100)],110)
        self.assertEqual(self.coord._preview_retry[(0,100)][0],0)
        self.assertEqual(self.coord._preview_next,0)

    async def test_health(self):
        self.client.bridge_pair=None
        h=sensor.BridgeHealth(self.coord,self.coord.entry)
        await h.async_update()
        self.assertEqual(h._attr_native_value,"Av")
        self.client.bridge_pair=True
        with patch.object(bridge,'probe',AsyncMock(return_value={'cooldown':0,'busy':False,'last_success':123,'errors':1})):
            await h.async_update()
            self.assertEqual(h._attr_native_value,"OK")
            self.assertEqual(h._attr_extra_state_attributes['errors'],1)
        with patch.object(bridge,'probe',AsyncMock(side_effect=TimeoutError)):
            await h.async_update()
            self.assertEqual(h._attr_native_value,'Ingen kontakt')

    async def test_session_stats(self):
        async def paused(*a,**kw):
            raise bridge.BridgePaused(40,False)
            yield
        client=api.H500Client("localhost","user","","")
        client.bridge_pair=True
        with patch.object(bridge,'stream',paused):
            with self.assertRaises(bridge.BridgePaused):
                await anext(client.iter_recording({},1,3))
        self.assertEqual(client._sessions,0)
        self.assertFalse(client._session_log)
        self.assertFalse(client._lock.locked())

    async def test_preview_end(self):
        media=fixture.media
        c=self.coord
        camera=c.cameras[0]
        c.async_recordings=AsyncMock()
        for duration in (1,2,4,5,6,24):
            c.clips_for=lambda _: [{'startTime':100,'endTime':100+duration}]
            self.assertEqual(await media._preview_end(c,0,camera,100),100+min(5,duration))
        c.async_recordings.assert_not_awaited()
        c.clips_for=lambda _: []
        c.async_recordings.return_value=camera,[{'startTime':100,'endTime':103}]
        self.assertEqual(await media._preview_end(c,0,camera,100),103)
        self.assertIsNone(await media._preview_end(c,0,camera,120))
        c.async_recordings.return_value={'device_id':'other'},[{'startTime':100,'endTime':130}]
        self.assertIsNone(await media._preview_end(c,0,camera,100))

    async def test_background_bounds(self):
        calls=[]
        async def sample(camera,start,end,kind):
            calls.append((start,end,kind))
            yield b"test"
        self.client.iter_recording=sample
        with patch.object(fixture.media,'async_stream_thumbnails',AsyncMock(return_value=True)):
            for start,end in ((100,100),(200,202),(300,324)):
                await self.coord._background_preview(0,self.coord.cameras[0],start,end)
        self.assertEqual(calls,[(200,202,'background_preview'),(300,305,'background_preview')])

    async def test_same_start_multiple_ends(self):
        c=self.coord
        camera=c.cameras[0]
        for durations in ((12,2),(2,12)):
            c.clips_for=lambda _:[dict(startTime=100,endTime=100+n) for n in durations]
            self.assertEqual(await fixture.media._preview_end(c,0,camera,100),105)


class TransportTests(fixture.Recovery):
    async def test_paired_switch(self):
        from unittest.mock import Mock
        from homeassistant.exceptions import HomeAssistantError
        switch = importlib.import_module("tapo_h500.switch")
        entity = switch.BridgeSwitch(self.coord, self.coord.entry)
        entity.hass = self.coord.hass
        entity.async_write_ha_state = Mock()
        self.client.bridge_pair = None
        with patch.object(bridge, 'load_pair', return_value=object()), patch.object(
                bridge, 'probe', AsyncMock(side_effect=TimeoutError)):
            with self.assertRaises(HomeAssistantError):
                await entity.async_turn_on()
            self.assertFalse(entity.is_on)
        with patch.object(bridge, 'load_pair', return_value=object()), patch.object(
                bridge, 'probe', AsyncMock(return_value={})):
            await entity.async_turn_on()
            self.assertTrue(entity.is_on)
        await entity.async_turn_off()
        self.assertFalse(entity.is_on)

    async def test_wire_protocol(self):
        import asyncio
        import struct
        from unittest.mock import Mock
        pair = (object(), "test", "localhost", 8187)
        writer = Mock(drain=AsyncMock())
        reader = asyncio.StreamReader()
        def send(chunk):
            reader.feed_data(struct.pack("!I", len(chunk)) + chunk + bytes(4))
        with patch.object(asyncio, "open_connection", AsyncMock(return_value=(reader, writer))):
            send(b'{"version":"0.1.0"}')
            self.assertEqual((await bridge.probe(pair))["version"], "0.1.0")
            send(b'{"version":"bad"}')
            with self.assertRaises(ValueError):
                await bridge.probe(pair)
            reader.feed_data(struct.pack("!IIB", 0xffffffff, 7, 1))
            with self.assertRaises(bridge.BridgePaused) as err:
                await bridge.probe(pair)
            self.assertTrue(err.exception.clip_only)
            reader.feed_data(struct.pack("!I", 16 * 1024**2 + 1))
            with self.assertRaises(ValueError):
                await bridge.probe(pair)
            client = api.H500Client("localhost", "user", "", "")
            client.bridge_pair = pair
            send(b"media")
            parts = [part async for part in client.iter_recording({}, 1, 2)]
            self.assertEqual(parts, [b"media"])
            self.assertEqual(writer.close.call_count, 5)
