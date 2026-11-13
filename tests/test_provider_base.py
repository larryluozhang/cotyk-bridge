"""Provider 基础契约测试，不依赖具体后端或第三方测试框架。

运行：cd bridge && python3 tests/test_provider_base.py
"""

import subprocess
import sys
import unittest
from dataclasses import fields
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bridge.provider import base


CAPABILITY_VALUES = {
    "external_cwd": True,
    "native_worktree": False,
    "git_metadata_write": "manual",
    "steering": True,
    "fork": False,
    "undo": False,
    "session_resume_requires_validation": True,
    "additional_workspace_roots": False,
}


class FakeProvider(base.Provider):
    name = "fake-provider-contract-test"
    capabilities = base.ProviderCapabilities(**CAPABILITY_VALUES)

    def __init__(self):
        self.calls = []

    async def spawn(self, session_id, cwd, model, permission_mode) -> None:
        self.calls.append(("spawn", session_id, cwd, model, permission_mode))

    async def send(self, content) -> str:
        self.calls.append(("send", content))
        return content

    async def stop(self) -> None:
        self.calls.append(("stop",))


class IncompleteProvider(base.Provider):
    name = "incomplete"
    capabilities = base.ProviderCapabilities(**CAPABILITY_VALUES)


class ProviderBaseTests(unittest.IsolatedAsyncioTestCase):
    def test_registry_round_trip(self):
        with patch.dict(base._REGISTRY, clear=True):
            registered = base.register(FakeProvider)
            self.assertIs(registered, FakeProvider)
            self.assertIs(base.get(FakeProvider.name), FakeProvider)
            self.assertEqual(base.all(), {FakeProvider.name: FakeProvider})

            # all() 返回快照，调用方修改不得污染注册表。
            snapshot = base.all()
            snapshot.clear()
            self.assertIs(base.get(FakeProvider.name), FakeProvider)
            with self.assertRaises(KeyError):
                base.get("not-registered")

    def test_capabilities_dataclass_has_every_contract_field(self):
        expected_types = {
            **{name: bool for name in CAPABILITY_VALUES},
            "git_metadata_write": str,
        }
        actual = {field.name: field.type for field in fields(base.ProviderCapabilities)}
        self.assertEqual(actual, expected_types)

        capabilities = base.ProviderCapabilities(**CAPABILITY_VALUES)
        self.assertEqual(
            {name: getattr(capabilities, name) for name in CAPABILITY_VALUES},
            CAPABILITY_VALUES,
        )

    def test_abstract_provider_cannot_be_instantiated(self):
        self.assertEqual(base.Provider.__abstractmethods__, {"spawn", "send", "stop"})
        with self.assertRaisesRegex(TypeError, "spawn|send|stop"):
            base.Provider()
        with self.assertRaisesRegex(TypeError, "spawn|send|stop"):
            IncompleteProvider()

    async def test_fake_provider_satisfies_runtime_contract(self):
        provider = FakeProvider()
        await provider.spawn("session-1", "/tmp/workspace", "test-model", "default")
        self.assertEqual(await provider.send("hello"), "hello")
        await provider.stop()
        self.assertEqual(
            provider.calls,
            [
                ("spawn", "session-1", "/tmp/workspace", "test-model", "default"),
                ("send", "hello"),
                ("stop",),
            ],
        )

    def test_import_does_not_load_bridge_backends(self):
        backend_modules = {"bridge.claude_proc", "bridge.codex_backend"}
        self.assertTrue(backend_modules.isdisjoint(sys.modules))

        # 在真实、隔离的解释器中复测，避免测试运行器提前导入后端导致假阳性。
        package_parent = str(Path(__file__).resolve().parent.parent)
        probe = (
            "import sys; "
            "assert not {'bridge.claude_proc', 'bridge.codex_backend'} & sys.modules.keys(); "
            "import bridge.provider.base; "
            "loaded = {'bridge.claude_proc', 'bridge.codex_backend'} & sys.modules.keys(); "
            "assert not loaded, f'unexpected backend imports: {sorted(loaded)}'"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {package_parent!r}); {probe}"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
