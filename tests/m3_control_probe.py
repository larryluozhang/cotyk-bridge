"""验证 control 协议：--permission-prompt-tool stdio 下的 can_use_tool 双向帧。"""
import json
import subprocess
import sys
import threading
import time

CLAUDE = ("/Users/cherrot/.vscode/extensions/"
          "anthropic.claude-code-2.1.195-darwin-x64/resources/native-binary/claude")

proc = subprocess.Popen(
    [CLAUDE, "-p", "--output-format", "stream-json", "--input-format", "stream-json",
     "--verbose", "--permission-mode", "default", "--permission-prompt-tool", "stdio"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    text=True, cwd="/tmp", bufsize=1,
)

def send(obj):
    proc.stdin.write(json.dumps(obj) + "\n")
    proc.stdin.flush()

send({"type": "user", "message": {"role": "user", "content": [
    {"type": "text", "text": "请运行命令: openssl rand -hex 4"}]}})

deadline = time.time() + 60
approved = False
for line in proc.stdout:
    if time.time() > deadline:
        print("TIMEOUT", flush=True)
        break
    try:
        d = json.loads(line)
    except json.JSONDecodeError:
        continue
    t = d.get("type")
    if t == "control_request":
        print("CONTROL_REQUEST:", json.dumps(d, ensure_ascii=False)[:600], flush=True)
        rid = d.get("request_id")
        req = d.get("request", {})
        if req.get("subtype") == "can_use_tool":
            send({"type": "control_response", "response": {
                "request_id": rid,
                "response": {"behavior": "allow", "updatedInput": req.get("input", {})}}})
            approved = True
            print(">>> 已回 allow", flush=True)
    elif t == "user":
        for b in (d.get("message", {}).get("content") or []):
            if isinstance(b, dict) and b.get("type") == "tool_result":
                print("TOOL_RESULT:", str(b.get("content"))[:80], flush=True)
    elif t == "assistant":
        for b in (d.get("message", {}).get("content") or []):
            if b.get("type") == "text" and b.get("text"):
                print("TEXT:", b["text"][:60], flush=True)
    elif t == "result":
        print("RESULT:", d.get("subtype"), flush=True)
        break

proc.terminate()
print("approved:", approved, flush=True)
