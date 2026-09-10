"""M2 端到端测试：建会话 → WS 订阅 → 发 prompt → 收流式帧。"""
import asyncio
import json
import urllib.request

import websockets  # type: ignore

BASE = "http://127.0.0.1:9100"
TOKEN = open(__file__.replace("/tests/m2_e2e.py", "/../../.claude-bridge/token")).read().strip() \
    if False else open("/Users/cherrot/.claude-bridge/token").read().strip()


def post(path, body):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {TOKEN}",
                                          "Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req))


async def main():
    # 1. 建会话（cwd=/tmp 测试工作区）
    s = post("/api/v1/sessions", {"metadata": {"cwd": "/tmp"}, "workspace_id": "test-ws"})
    sid = s["data"]["id"]
    print("session:", sid)

    # 2. WS 订阅
    async with websockets.connect(
        f"ws://127.0.0.1:9100/api/v1/ws",
        additional_headers={"Authorization": f"Bearer {TOKEN}"},
    ) as ws:
        hello = json.loads(await ws.recv())
        assert hello["type"] == "server_hello", hello
        await ws.send(json.dumps({"type": "client_hello", "id": "h-1",
                                  "payload": {"client_id": "m2-test"}}))
        ack = json.loads(await ws.recv())
        assert ack["type"] == "ack" and ack["code"] == 0, ack
        await ws.send(json.dumps({"type": "subscribe_v2", "id": "s-1",
                                  "payload": {"session_id": sid,
                                              "transcript": {"*": "delta"}}}))

        # 3. 发 prompt（不等 WS ack 齐，并行收）
        async def send():
            await asyncio.sleep(1)
            r = post(f"/api/v1/sessions/{sid}/prompts",
                     {"content": [{"type": "text",
                                   "text": "只回复：桥接测试通过。不要调用任何工具。"}],
                      "model": "", "plan_mode": False, "permission_mode": "manual"})
            print("prompt status:", r["data"])
        asyncio.create_task(send())

        # 4. 收帧 40s
        deadline = asyncio.get_event_loop().time() + 40
        texts = []
        while asyncio.get_event_loop().time() < deadline:
            try:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=deadline - asyncio.get_event_loop().time()))
            except asyncio.TimeoutError:
                break
            t = msg.get("type")
            if t == "ping":
                await ws.send(json.dumps({"type": "pong",
                                          "payload": {"nonce": msg["payload"]["nonce"]}}))
                continue
            if t in ("ack",):
                continue
            if t == "transcript.reset":
                print("[reset] frames:", len(msg["payload"].get("snapshot", {}).get("frames", [])))
                continue
            if t == "event.session.work_changed":
                print("[busy]", msg["payload"]["busy"])
                if msg["payload"]["busy"] is False and texts:
                    print("[完成] 正文:", "".join(texts)[:60])
                    return
                continue
            if t == "transcript.ops":
                for op in msg["payload"]["ops"]:
                    kind = op.get("op")
                    if kind == "frame.upsert":
                        f = op["frame"]
                        print(f"[upsert] kind={f.get('kind')} text={str(f.get('text'))[:40]!r}")
                    elif kind == "append":
                        texts.append(op.get("text", ""))
                    elif kind == "turn.upsert":
                        print("[turn]", op["turn"].get("state"))
                    elif kind == "meta.merge":
                        agent = op.get("meta", {}).get("agent", {})
                        if agent.get("contextTokens"):
                            print("[ctx]", agent["contextTokens"])
        print("[超时] 收到正文:", "".join(texts)[:60])


asyncio.run(main())
