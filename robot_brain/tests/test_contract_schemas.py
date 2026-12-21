"""契约的 JSON Schema：每份都是合法的 2020-12 Schema、引用都解析得到；假语音前端发的每条消息、
大脑的语音端口发的每条指令都符合信封、耳朵和嘴。

校验用的 jsonschema 不是大脑的运行依赖，没装就跳过。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

try:
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource
except ImportError:
    Draft202012Validator = None

from robot_brain.senses.voice import VoiceConfig, VoicePort

from fakes.voice import FakeVoice

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"
EARS = CONTRACTS / "sense" / "schema" / "ears.json"
MOUTH = CONTRACTS / "sense" / "schema" / "mouth.json"
ENVELOPE = CONTRACTS / "envelope" / "envelope.json"


def _registry() -> Any:
    return Registry().with_resources(
        (p.as_uri(), Resource.from_contents(json.loads(p.read_text(encoding="utf-8"))))
        for p in CONTRACTS.rglob("*.json"))


def _refs(node: Any) -> list[str]:
    if isinstance(node, dict):
        return ([node["$ref"]] if isinstance(node.get("$ref"), str) else []) + [
            r for v in node.values() for r in _refs(v)]
    if isinstance(node, list):
        return [r for v in node for r in _refs(v)]
    return []


@unittest.skipIf(Draft202012Validator is None, "没装 jsonschema")
class SchemaFilesTest(unittest.TestCase):
    def test_voice_control_handshake_requires_role_and_hearing(self):
        validator = Draft202012Validator({"$ref": f"{EARS.as_uri()}#/$defs/state"}, registry=_registry())
        state = {"wake_id": 0, "role": "controller", "hearing": False}
        validator.validate(state)
        validator.validate({**state, "hearing": True, "ready": True, "turn_id": 0})
        for field in ("role", "hearing"):
            self.assertFalse(validator.is_valid({k: v for k, v in state.items() if k != field}))
        self.assertFalse(validator.is_valid({**state, "role": "observer"}))
        self.assertFalse(validator.is_valid({**state, "hearing": 1}))

    def test_every_schema_is_valid_and_its_refs_resolve(self) -> None:
        registry = _registry()
        files = sorted(CONTRACTS.rglob("*.json"))
        self.assertIn(EARS, files)
        self.assertIn(MOUTH, files)
        for path in files:
            with self.subTest(path=str(path.relative_to(CONTRACTS))):
                schema = json.loads(path.read_text(encoding="utf-8"))
                Draft202012Validator.check_schema(schema)
                resolver = registry.resolver(base_uri=path.as_uri())
                for ref in _refs(schema):
                    resolver.lookup(ref)  # 解析不到会抛异常


class _ContractCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.registry = _registry()
        self.schemas = {p: json.loads(p.read_text(encoding="utf-8")) for p in (EARS, MOUTH)}

    def check(self, schema: Path, pointer: str, instance: Any) -> None:
        validator = Draft202012Validator({"$ref": f"{schema.as_uri()}#{pointer}"}, registry=self.registry)
        errors = [e.message for e in validator.iter_errors(instance)]
        self.assertEqual(errors, [], f"{schema.name}#{pointer}：{instance}")

    def owner(self, section: str, name: str) -> list[Path]:
        return [p for p, s in self.schemas.items() if name in s["$defs"].get(section, {})]

    def check_cmd(self, msg: dict[str, Any]) -> None:
        self.check(ENVELOPE, "", msg)
        owners = self.owner("args", msg["name"])
        self.assertTrue(owners, f"指令 {msg['name']} 不在耳朵或嘴的契约里")
        for schema in owners:
            self.check(schema, f"/$defs/args/{msg['name']}", msg["args"])


@unittest.skipIf(Draft202012Validator is None, "没装 jsonschema")
class FakeVoiceConformsTest(_ContractCase):
    """测试用的假语音前端要守契约，大脑的测试才算是对着契约测的。"""

    async def test_every_message_matches_the_envelope_ears_and_mouth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            voice = FakeVoice(Path(tmp) / "voice.sock", say_s=0.2)
            await voice.start()
            reader, writer = await asyncio.open_unix_connection(str(voice.path))
            lines: list[dict[str, Any]] = []
            sent: dict[str, str] = {}

            async def read() -> None:
                while line := await reader.readline():
                    lines.append(json.loads(line))

            async def cmd(name: str, args: dict[str, Any] | None = None) -> None:
                cid = f"t-{len(sent) + 1}"
                sent[cid] = name
                writer.write((json.dumps({"v": 1, "type": "cmd", "id": cid, "name": name, "args": args or {}})
                              + "\n").encode())
                await writer.drain()
                await asyncio.sleep(0.05)

            reading = asyncio.create_task(read())
            try:
                await asyncio.sleep(0.05)
                await cmd("status")
                await cmd("cancel")                    # 没在播：cancelled=false
                await cmd("say", {"text": "你好"})
                await cmd("say", {"text": "再来一句"})  # 正在播：busy
                wake_id = await voice.wake("kws")      # 播报中唤醒：wake、barge_in、turn.end
                await voice.asr("往前走", wake_id=wake_id)
                await voice.asr("小进小进", wake_id=wake_id, dropped="wake_only")
                await voice.set_hearing(False)
                await voice.set_hearing(True)
                await cmd("say", {"text": "第三句"})
                await asyncio.sleep(0.3)               # 播完：turn.end completed
                await cmd("wake")                      # 可选指令，假前端不支持：unsupported
            finally:
                writer.close()
                await voice.close()
                reading.cancel()

        names = {m.get("name") for m in lines if m["type"] == "event"}
        self.assertTrue({"wake", "asr.final", "barge_in", "hearing", "turn.start", "turn.end"} <= names, names)
        for msg in lines:
            self.check(ENVELOPE, "", msg)
            if msg["type"] == "hello":
                for schema in (EARS, MOUTH):
                    self.check(schema, "/$defs/state", msg["data"]["state"])
            elif msg["type"] == "event":
                owners = self.owner("event_data", msg["name"])
                self.assertEqual(len(owners), 1, f"事件 {msg['name']} 不在耳朵或嘴的契约里")
                self.check(owners[0], f"/$defs/event_data/{msg['name']}", msg["data"])
            elif msg["type"] == "reply" and msg["ok"]:
                name = sent[msg["id"]]
                owners = self.owner("reply_data", name)
                self.assertTrue(owners, f"指令 {name} 不在耳朵或嘴的契约里")
                for schema in owners:  # status 两边都有：同时满足
                    self.check(schema, f"/$defs/reply_data/{name}", msg.get("data", {}))
        self.assertEqual(len(voice.received), len(sent))
        for msg in voice.received:
            self.check_cmd(msg)


class _Senses:
    def wake(self, *args: Any, **kwargs: Any) -> None: ...
    def hear(self, *args: Any, **kwargs: Any) -> None: ...
    def voice_changed(self) -> None: ...


@unittest.skipIf(Draft202012Validator is None, "没装 jsonschema")
class VoicePortConformsTest(_ContractCase):
    """大脑的语音端口发给语音前端的每条指令也要守契约。"""

    async def test_every_command_the_brain_sends_matches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            voice = FakeVoice(Path(tmp) / "voice.sock", say_s=1.0)
            await voice.start()
            port = VoicePort(_Senses(), VoiceConfig(socket=str(voice.path), reconnect_s=0.05))  # type: ignore[arg-type]
            await port.start()
            try:
                for _ in range(100):
                    if port.up:
                        break
                    await asyncio.sleep(0.01)
                port.say("你好")
                for _ in range(100):
                    if port.speaking:
                        break
                    await asyncio.sleep(0.01)
                port.silence()                 # 正在播：cancel
                for _ in range(100):
                    if voice.cancels:
                        break
                    await asyncio.sleep(0.01)
            finally:
                await port.stop()
                await voice.close()
        self.assertEqual([m["name"] for m in voice.received], ["say", "cancel"])
        for msg in voice.received:
            self.check_cmd(msg)


if __name__ == "__main__":
    unittest.main()
