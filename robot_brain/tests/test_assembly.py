import asyncio
import unittest
from unittest import mock

from robot_brain import core
from robot_brain.component import Component, run


def _holders(c: core.Core, target: object) -> set[str]:
    return {name for name, comp in vars(c).items() if any(v is target for v in vars(comp).values())}


class AssemblyTest(unittest.TestCase):
    def test_every_module_assembled_once(self):
        comps = core.build().components()
        self.assertEqual(len(comps), 14)
        self.assertEqual(len({id(x) for x in comps}), 14)
        self.assertTrue(all(isinstance(x, Component) for x in comps))
        self.assertEqual(len({x.name for x in comps}), 14)

    def test_dependencies_start_first(self):
        c = core.build()
        order = [x.name for x in c.components()]
        for comp in c.components():
            for dep in vars(comp).values():
                if isinstance(dep, Component):
                    self.assertLess(order.index(dep.name), order.index(comp.name), f"{comp.name} 依赖 {dep.name}")
        self.assertEqual(order[-1], "arbiter")

    def test_only_catalog_and_executor_hold_body(self):
        c = core.build()
        self.assertEqual(_holders(c, c.body), {"catalog", "executor"})

    def test_all_inputs_share_one_inbox(self):
        c = core.build()
        self.assertEqual(_holders(c, c.arbiter.inbox), {"senses", "executor", "tasks", "planner", "judge", "arbiter"})


class RunTest(unittest.TestCase):
    def _recording(self, names, fail_stop=()):
        events = []

        class Rec(Component):
            def __init__(self, name):
                self.name = name

            async def start(self):
                events.append(("start", self.name))

            async def stop(self):
                events.append(("stop", self.name))
                if self.name in fail_stop:
                    raise RuntimeError("boom")

        return [Rec(n) for n in names], events

    def _run(self, comps):
        async def go():
            stop = asyncio.Event()
            stop.set()
            await run(comps, stop)

        asyncio.run(go())

    def test_start_in_order_stop_reversed(self):
        comps, events = self._recording(["a", "b", "c"])
        self._run(comps)
        self.assertEqual(
            events, [("start", "a"), ("start", "b"), ("start", "c"), ("stop", "c"), ("stop", "b"), ("stop", "a")]
        )

    def test_stop_error_does_not_skip_the_rest(self):
        comps, events = self._recording(["a", "b", "c"], fail_stop={"b"})
        with self.assertLogs("robot_brain.component", "ERROR"):
            self._run(comps)
        self.assertEqual([e for e in events if e[0] == "stop"], [("stop", "c"), ("stop", "b"), ("stop", "a")])

    def test_preflight_failure_refuses_to_start(self):
        with mock.patch.object(core.Ops, "preflight", return_value=["没有声明停止源"]):
            with self.assertRaises(SystemExit):
                asyncio.run(core._main(core.CoreConfig(), False))


if __name__ == "__main__":
    unittest.main()
