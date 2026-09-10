"""M5 e2e：codex-bridge 全链路——建会话 → WS 订阅 → prompt → 流式 → 审批。"""
import asyncio
import json
import urllib.request

import websockets

BASE = "http://127.0.0.1:9101"
TOKEN = open("/Users/cherrot/.claude-bridge/token").read().strip()


def call(method, path, body=None):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
        method=method)
    return json.load(urllib.request.urlopen(req))


async def main():
    s = call("POST", "/api/v1/sessions", {"metadata": {"cwd": "/tmp"}, "workspace_id": "test-ws"})
    sid = s["data"]["id"]
    print("thread:", sid)

    async with websockets.connect(
        f"ws://127.0.0.1:9101/api/v1/ws",
        additional_headers={"Authorization": f"Bearer {TOKEN}"},
    ) as ws:
        assert json.loads(await ws.recv())["type"] == "server_hello"
        await ws.send(json.dumps({"type": "client_hello", "id": "h-1", "payload": {"client_id": "m5"}}))
        await ws.recv()  # ack
        await ws.send(json.dumps({"type": "subscribe_v2", "id": "s-1",
                                  "payload": {"session_id": sid, "transcript": {"*": "delta"}}}))

        async def send():
            await asyncio.sleep(1)
            r = call("POST", f"/api/v1/sessions/{sid}/prompts",
                     {"content": [{"type": "text",
                                   "text": "运行 curl -s https://api.github.com/zen 并告诉我返回的禅语是什么"}],
                      "model": "", "plan_mode": False, "permission_mode": "manual"})
            print("prompt:", r["data"])
        asyncio.create_task(send())

        texts = []
        deadline = asyncio.get_event_loop().time() + 120
        while asyncio.get_event_loop().time() < deadline:
            try:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            except asyncio.TimeoutError:
                # 顺便轮询审批（app 的真实行为）
                items = call("GET", f"/api/v1/sessions/{sid}/approvals?status=pending")["data"]["items"]
                if items:
                    a = items[0]
                    print("[审批]", a["tool_name"], "|", a["tool_input_display"]["summary"][:60])
                    call("POST", f"/api/v1/sessions/{sid}/approvals/{a['approval_id']}",
                         {"decision": "approved"})
                    print(">>> 已批准")
                continue
            t = msg.get("type")
            if t == "ping":
                await ws.send(json.dumps({"type": "pong", "payload": {"nonce": msg["payload"]["nonce"]}}))
                continue
            if t == "event.session.work_changed":
                print("[busy]", msg["payload"]["busy"])
                if not msg["payload"]["busy"] and texts:
                    print("[完成] 正文:", "".join(texts)[:80])
                    break
            elif t == "transcript.ops":
                for op in msg["payload"]["ops"]:
                    k = op.get("op")
                    if k == "frame.upsert":
                        f = op["frame"]
                        if f.get("kind") == "tool":
                            print(f"[工具] {f.get('name')} {f.get('state')} | {f.get('display',{}).get('summary','')[:60]}")
                    elif k == "append":
                        texts.append(op.get("text", ""))
                    elif k == "turn.upsert":
                        print("[turn]", op["turn"].get("state"))
                    elif k == "meta.merge":
                        ct = op.get("meta", {}).get("agent", {}).get("contextTokens")
                        if ct:
                            print("[ctx]", ct)

    # 历史回读
    msgs = call("GET", f"/api/v1/sessions/{sid}/messages?page_size=5")["data"]["items"]
    print("历史条数:", len(msgs))
    for m in msgs[:3]:
        text = "".join(b.get("text", "") for b in m["content"] if b.get("type") == "text")
        if text:
            print(" ", m["role"], "|", text[:50].replace("\n", " "))


asyncio.run(main())
