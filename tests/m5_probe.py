"""探测 codex app-server v2 方法名与响应形状。"""
import json
import subprocess
import sys
import time

proc = subprocess.Popen(
    ["codex", "app-server"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    text=True, bufsize=1,
)

_id = [0]

def call(method, params=None, wait=8):
    _id[0] += 1
    my_id = _id[0]
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": my_id,
                                 "method": method, "params": params or {}}) + "\n")
    proc.stdin.flush()
    import select
    deadline = time.time() + wait
    buf = ""
    while time.time() < deadline:
        line = proc.stdout.readline()
        if not line:
            break
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("id") == my_id:
            return d
        # 通知打印方法名
        if "method" in d:
            print(f"  [notify] {d['method']}", flush=True)
    return {"timeout": True}


print("== initialize ==", flush=True)
print(json.dumps(call("initialize", {"clientInfo": {"name": "probe", "version": "0.1"}}))[:200], flush=True)

for m in ["thread/list", "thread/listKnown", "model/list"]:
    print(f"== {m} ==", flush=True)
    r = call(m, {"limit": 3} if "list" in m.lower() else {})
    print(json.dumps(r, ensure_ascii=False)[:400], flush=True)

proc.terminate()
