"""探测：thread/start → turn/start → 通知流（含审批请求形状）。"""
import json
import subprocess
import time

proc = subprocess.Popen(
    ["codex", "app-server"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    text=True, bufsize=1,
)
_id = [0]
pending = {}

def send(method, params=None):
    _id[0] += 1
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": _id[0],
                                 "method": method, "params": params or {}}) + "\n")
    proc.stdin.flush()
    return _id[0]

def respond(req_id, result):
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}) + "\n")
    proc.stdin.flush()

init_id = send("initialize", {"clientInfo": {"name": "probe", "version": "0.1"}})
tid = None
turn_started = False
deadline = time.time() + 90

while time.time() < deadline:
    line = proc.stdout.readline()
    if not line:
        break
    try:
        d = json.loads(line)
    except json.JSONDecodeError:
        continue
    if "id" in d and ("result" in d or "error" in d):
        rid = d["id"]
        if rid == init_id:
            print("== init ok, thread/start ==", flush=True)
            send("thread/start", {"cwd": "/tmp", "approvalPolicy": "on-request",
                                  "sandboxPolicy": {"type": "readOnly"}})
        elif tid is None:
            res = d.get("result", {})
            tid = (res.get("thread") or res.get("threadId") or {})
            if isinstance(tid, dict):
                tid = tid.get("id")
            print("thread:", tid, json.dumps(res, ensure_ascii=False)[:200], flush=True)
            if tid:
                send("turn/start", {"threadId": tid, "input": [
                    {"type": "text", "text": "运行命令 echo codex-bridge-ok，然后只回复结果"}]})
    elif "method" in d:
        m = d["method"]
        p = json.dumps(d.get("params", {}), ensure_ascii=False)[:250]
        print(f"[req/notify] {m} {p}", flush=True)
        # 审批类服务器请求：带 id 的 method 调用需应答
        if "id" in d and ("Approval" in m or "requestApproval" in m or "approval" in m.lower()):
            respond(d["id"], {"decision": "accept"} if "command" in p.lower() or True else {})
            print(">>> 已应答 accept", flush=True)
    if tid and not turn_started:
        turn_started = True

proc.terminate()
