"""Managed Exec API 层测试（httpx AsyncClient + FastAPI app）。"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.mkdtemp(prefix="mexec-api-test-")
os.environ.setdefault("CLAUDE_BRIDGE_DIR", _TMP)
os.environ.setdefault("BRIDGE_BACKEND", "claude")

import httpx  # noqa: E402
from bridge.main import app, TOKEN  # noqa: E402
from bridge import execution_registry as er  # noqa: E402

_AUTH = {"Authorization": f"Bearer {TOKEN}", "Host": "localhost:9199"}


class ManagedExecApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                        base_url="http://localhost:9199",
                                        headers=_AUTH)

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_start_get_result_flow(self):
        r = await self.client.post("/api/v1/executions", json={
            "command": f"{sys.executable} -c \"print('handoff-ok')\"",
            "session_id": "api-sess-1", "awaited": True})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["code"], 0)
        rec = body["data"]
        eid = rec["execution_id"]
        self.assertEqual(rec["status"], "running")
        self.assertTrue(rec["awaited"])
        # 等完成
        deadline = time.time() + 10
        while time.time() < deadline:
            r = await self.client.get(f"/api/v1/executions/{eid}")
            if r.json()["data"]["status"] == "completed":
                break
            await asyncio.sleep(0.05)
        else:
            self.fail("execution 未完成")
        # 结果交接
        r = await self.client.get(f"/api/v1/executions/{eid}/result")
        self.assertEqual(r.status_code, 200)
        result = r.json()["data"]
        self.assertIn("handoff-ok", result["output"])
        self.assertEqual(result["exit_code"], 0)

    async def test_idempotent_start_replay(self):
        payload = {"command": f"{sys.executable} -c \"print('x')\"",
                   "session_id": "api-idem", "execution_id": "fixed-id-123"}
        r1 = await self.client.post("/api/v1/executions", json=payload)
        r2 = await self.client.post("/api/v1/executions", json=payload)
        self.assertEqual(r1.json()["data"]["execution_id"], "fixed-id-123")
        self.assertEqual(r2.json()["msg"], "idempotent-replay")
        # 只有一个 execution 被创建
        r = await self.client.get("/api/v1/executions", params={"session_id": "api-idem"})
        ids = [e["execution_id"] for e in r.json()["data"]["executions"]]
        self.assertEqual(ids.count("fixed-id-123"), 1)

    async def test_validation_error(self):
        r = await self.client.post("/api/v1/executions", json={"command": ""})
        self.assertEqual(r.json()["code"], 40001)

    async def test_404(self):
        r = await self.client.get("/api/v1/executions/nope")
        self.assertEqual(r.json()["code"], 40404)
        r = await self.client.get("/api/v1/executions/nope/result")
        self.assertEqual(r.json()["code"], 40404)


if __name__ == "__main__":
    unittest.main()
