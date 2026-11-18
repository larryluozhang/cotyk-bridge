"""G0 验收：晚订阅 30 秒后进会话仍能拿到完整输出（AND-RT-01）。

起一个真实 uvicorn WS 桥，模拟 turn 进行中的字符级流（经真实广播入口，
150ms delta 合并生效）；模拟客户端在 30 秒后才 subscribe_v3(after_seq=0)，
校验：subscribed 应答、补发完整性（与源文本逐字一致）、seq 连续单调。

用法：python tests/contract/late_subscribe_probe.py [--wait 30]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import socket
import threading
import time
import urllib.request
from datetime import datetime

import uvicorn
import websockets

from bridge import ws as ws_mod
from bridge.ws import hub, router

TOKEN = "probe-token"


def now_bj() -> str:
    return datetime.now().astimezone().strftime("%H:%M:%S.%f")[:-3] + " 北京时间"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def main(wait_seconds: int) -> bool:
    ws_mod.load_token = lambda: TOKEN
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(router)
    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                        log_level="error"))
    loop_holder: dict = {}

    def _serve():
        server_loop = asyncio.new_event_loop()
        loop_holder["loop"] = server_loop
        asyncio.set_event_loop(server_loop)
        server_loop.run_until_complete(srv.serve())
        server_loop.close()

    threading.Thread(target=_serve, daemon=True).start()
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/openapi.json", timeout=1)
            break
        except Exception:
            await asyncio.sleep(0.1)

    sid = "probe-session"
    chunks = [f"第{i}个字符块：" + "实" * 20 for i in range(120)]  # 30 秒持续流
    full_text = "".join(chunks)
    url = f"ws://127.0.0.1:{port}/api/v1/ws"

    async def produce():
        """模拟 turn 进行中：先 turn.upsert，再逐块字符 delta（150ms 节流）。"""
        await hub.broadcast_ops(sid, [{"op": "turn.upsert",
                                       "turn": {"state": "running"}}])
        offset = 0
        for c in chunks:
            await hub.broadcast_ops(sid, [
                {"op": "append", "target": {"type": "frame", "frameId": "f"},
                 "offset": offset, "text": c}])
            offset += len(c)
            await asyncio.sleep(0.25)
        await hub.broadcast_ops(sid, [{"op": "turn.upsert",
                                       "turn": {"state": "completed"}}])

    task = asyncio.create_task(produce())
    print(f"[{now_bj()}] 桥已启动 :{port}，turn 开始流式输出（共 {len(full_text)} 字）")
    print(f"[{now_bj()}] 客户端等待 {wait_seconds} 秒后晚订阅……")
    await asyncio.sleep(wait_seconds)
    consumed = task.done() is False
    print(f"[{now_bj()}] 客户端连接（turn 仍在进行中: {not task.done()}）")

    async with websockets.connect(url, additional_headers={
            "Authorization": f"Bearer {TOKEN}"}) as ws:
        await ws.recv()  # server_hello
        await ws.send(json.dumps({"type": "subscribe_v3",
                                  "payload": {"session_id": sid, "after_seq": 0}}))
        sub = json.loads(await ws.recv())
        assert sub["type"] == "subscribed", sub
        p = sub["payload"]
        print(f"[{now_bj()}] subscribed: replay_from={p['replay_from']} "
              f"high_watermark={p['high_watermark']} cursor={p['cursor']} "
              f"live_turn_supported={p['live_turn_supported']} "
              f"replay_supported={p['replay_supported']}")
        seqs, text, live_events = [], "", 0
        while True:
            frame = json.loads(await asyncio.wait_for(ws.recv(), 10))
            if frame.get("type") in ("transcript.op", "session.event"):
                seqs.append(frame["seq"])
                op = frame["op"]
                if op.get("op") == "append":
                    text += op["text"]
                elif op.get("op") == "turn.upsert" and op["turn"]["state"] == "completed":
                    break
            if time.time() - start > 90:
                raise SystemExit("超时未收到 turn 完成")
        assert seqs == list(range(1, len(seqs) + 1)), "seq 必须连续单调"
        assert text == full_text, "补发文本与源输出不一致"
        print(f"[{now_bj()}] 共收到 {len(seqs)} 个事件帧（150ms 合并后），seq 连续 1..{len(seqs)}")
        print(f"[{now_bj()}] 拼接文本与源输出逐字一致（{len(text)} 字）✓")
        print(f"[{now_bj()}] 结论：晚订阅 {wait_seconds} 秒后进会话拿到完整输出，"
              f"重放无逐字符（合并事件数 {len(seqs)} << 字符数 {len(full_text)}）"
              f"{'，且订阅时 turn 尚在进行（live 接续验证）' if consumed else ''}")
        print("PASS")
        return True

start = time.time()
if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--wait", type=int, default=30)
    args = ap.parse_args()
    ok = asyncio.run(main(args.wait))
    raise SystemExit(0 if ok else 1)
