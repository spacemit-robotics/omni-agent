"""用两条本地连接分别控制主通道与停止通道的握手和断线。"""

import asyncio
import tempfile
import unittest
from pathlib import Path

from fakes.runtime import FakeRuntime
from robot_brain.body import Body, BodyConfig
from robot_brain.envelope import Connection, RemoteError


class BodyLinkTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.rt = FakeRuntime(Path(tmp.name) / "body.sock")
        self.accepted = asyncio.Queue()
        self.commands = []

        async def accept(reader, writer):
            async def command(name, args):
                self.commands.append(name)
                return await self.rt._cmd(conn, name, args)

            conn = Connection(reader, writer, on_cmd=command)
            self.accepted.put_nowait(conn)
            try:
                await conn.run()
            finally:
                self.rt.conns.discard(conn)

        self.rt.server = await asyncio.start_unix_server(accept, self.rt.path)
        self.addAsyncCleanup(self.rt.close)
        self.body = Body(BodyConfig(socket=self.rt.path, cmd_timeout_s=0.4, reconnect_s=0.02))
        self.addAsyncCleanup(self.body.stop)
        await self.body.start()

    async def peer(self):
        return await asyncio.wait_for(self.accepted.get(), 2)

    async def hello(self, conn, state=None, contract="body/1"):
        await conn.hello(self.rt.state() if state is None else state, contract=contract,
                         capabilities=self.rt.capabilities)
        self.rt.conns.add(conn)

    async def ready(self):
        async with asyncio.timeout(2):
            while self.body.blockers():
                await asyncio.sleep(0.005)

    async def test_missing_or_malformed_state_never_acquires(self):
        for field in ("owned", "ready", "motion_ready", "latch", "lease"):
            main = await self.peer()
            state = self.rt.state()
            del state[field]
            await self.hello(main, state)
            await asyncio.wait_for(main.closed.wait(), 1)
        for invalid in ({"owned": 1}, {"ready": "false"}, {"motion_ready": None},
                        {"lease": {}}, {"latch": {"latched": 0}}):
            main = await self.peer()
            await self.hello(main, {**self.rt.state(), **invalid})
            await asyncio.wait_for(main.closed.wait(), 1)
        self.assertFalse(self.commands)
        self.assertTrue(self.body.blockers())

    async def test_both_hellos_required_and_newer_main_state_wins(self):
        main = await self.peer()
        await self.hello(main)
        stop = await self.peer()
        self.rt.owned = False
        await main.event("state.changed", self.rt.state())
        async with asyncio.timeout(1):
            while self.body.state.get("owned") is not False:
                await asyncio.sleep(0.005)
        self.assertNotEqual(self.body.link, "up")
        self.assertNotIn("lease.acquire", self.commands)
        await self.hello(stop)
        async with asyncio.timeout(1):
            while self.body.link != "up":
                await asyncio.sleep(0.005)
        self.assertTrue(self.body.blockers())
        self.assertNotIn("lease.acquire", self.commands)
        self.rt.owned = True
        await main.event("state.changed", self.rt.state())
        await self.ready()

    async def test_stalled_or_wrong_stop_peer_does_not_enable_motion(self):
        for invalid in (None, {"boot": "different"}, {"robot_id": "different"}, {"contract": "body/2"}):
            main = await self.peer()
            await self.hello(main)
            stop = await self.peer()
            if invalid is not None:
                await self.hello(stop, {**self.rt.state(), **invalid}, contract=invalid.get("contract", "body/1"))
            await asyncio.wait_for(stop.closed.wait(), 1)
            await asyncio.wait_for(main.closed.wait(), 1)
            self.assertNotIn("lease.acquire", self.commands)
            self.assertTrue(self.body.blockers())
        await self.hello(await self.peer())
        await self.hello(await self.peer())
        await self.ready()

    async def test_invalid_state_update_closes_main_and_blocks_submission(self):
        main = await self.peer()
        await self.hello(main)
        await self.hello(await self.peer())
        await self.ready()
        state = self.rt.state()
        del state["motion_ready"]
        await main.event("state.changed", state)
        await asyncio.wait_for(main.closed.wait(), 1)
        self.assertTrue(self.body.blockers())
        with self.assertRaises(RemoteError):
            await self.body.submit("test", "sit", {})
        self.assertNotIn("action.submit", self.commands)

    async def test_replacement_stop_connection_also_requires_hello(self):
        await self.hello(await self.peer())
        stop = await self.peer()
        await self.hello(stop)
        await self.ready()
        stop.writer.close()
        replacement = await self.peer()
        self.assertTrue(self.body.blockers())
        with self.assertRaises(RemoteError):
            await self.body.submit("test", "sit", {})
        self.assertNotIn("action.submit", self.commands)
        await self.hello(replacement)
        await self.ready()
        self.assertEqual(self.commands.count("lease.acquire"), 1)

    async def test_emergency_stop_can_use_main_during_stop_handshake(self):
        await self.hello(await self.peer())
        stop = await self.peer()
        await self.hello(stop)
        await self.ready()
        stop.writer.close()
        await self.peer()  # 停止连接的重连握手暂不回复
        result = await self.body.emergency_stop("test")
        self.assertTrue(result["latched"])
        self.assertEqual(self.rt.stops, ["test"])
