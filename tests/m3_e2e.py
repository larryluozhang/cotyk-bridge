"""M3 e2e：prompt 触发审批 → 轮询 approvals → approved → 验证执行 + abort 测试。"""
import json
import time
import urllib.request

BASE = "http://127.0.0.1:9100"
TOKEN = open("/Users/cherrot/.claude-bridge/token").read().strip()


def call(method, path, body=None):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
        method=method)
    return json.load(urllib.request.urlopen(req))


# 1. 建会话 + 发需审批的 prompt
sid = call("POST", "/api/v1/sessions",
           {"metadata": {"cwd": "/tmp"}, "workspace_id": "test-ws"})["data"]["id"]
print("session:", sid)
r = call("POST", f"/api/v1/sessions/{sid}/prompts",
         {"content": [{"type": "text", "text": "运行命令 openssl rand -hex 4，然后只告诉我结果"}],
          "model": "", "plan_mode": False, "permission_mode": "manual"})
print("prompt:", r["data"])

# 2. 轮询 approvals（模拟 app 5s 轮询）
approved = False
for i in range(30):
    time.sleep(2)
    items = call("GET", f"/api/v1/sessions/{sid}/approvals?status=pending")["data"]["items"]
    if items:
        a = items[0]
        print(f"[{(i+1)*2}s] pending approval: {a['tool_name']} | {a['tool_input_display']['summary']}")
        call("POST", f"/api/v1/sessions/{sid}/approvals/{a['approval_id']}", {"decision": "approved"})
        approved = True
        break
    # busy 结束且无 pending → turn 完成
print("approved:", approved)

# 3. 等 turn 完成，验证历史里 tool_result 有真实输出
time.sleep(12)
items = call("GET", f"/api/v1/sessions/{sid}/messages?page_size=10")["data"]["items"]
for m in items[:4]:
    text = "".join(b.get("text", "") for b in m["content"] if b.get("type") == "text")
    print(m["role"], "|", text[:60].replace("\n", " "))

# 4. abort 测试：发长任务然后中止
r = call("POST", f"/api/v1/sessions/{sid}/prompts",
         {"content": [{"type": "text", "text": "从 1 数到 500，每个数字一行，慢慢数"}],
          "model": "", "plan_mode": False, "permission_mode": "manual"})
print("长任务:", r["data"])
time.sleep(5)
call("POST", f"/api/v1/sessions/{sid}:abort", {})
print("已 abort")
time.sleep(2)
q = call("GET", f"/api/v1/sessions/{sid}/prompts?status=queued")["data"]
print("abort 后队列状态:", q)
