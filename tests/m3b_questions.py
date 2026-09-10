"""M3b e2e：AskUserQuestion → questions 轮询 → 回答 → 验证。"""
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


sid = call("POST", "/api/v1/sessions",
           {"metadata": {"cwd": "/tmp"}, "workspace_id": "test-ws"})["data"]["id"]
print("session:", sid)
call("POST", f"/api/v1/sessions/{sid}/prompts",
     {"content": [{"type": "text",
                   "text": "请用 AskUserQuestion 工具问我一个问题：晚饭想吃中餐还是西餐？"
                           "选项就这两个。然后根据我的回答说一句简短的话。"}],
      "model": "", "plan_mode": False, "permission_mode": "manual"})

answered = False
for i in range(40):
    time.sleep(3)
    items = call("GET", f"/api/v1/sessions/{sid}/questions?status=pending")["data"]["items"]
    if items:
        q = items[0]
        print(f"[{(i+1)*3}s] question:", q["questions"][0]["question"],
              "| options:", [(o["id"], o["label"]) for o in q["questions"][0]["options"]])
        call("POST", f"/api/v1/sessions/{sid}/questions/{q['question_id']}",
             {"answers": {q["questions"][0]["id"]: {"kind": "other", "text": "我想吃火锅"}}})
        answered = True
        break
print("answered:", answered)
time.sleep(15)
items = call("GET", f"/api/v1/sessions/{sid}/messages?page_size=3")["data"]["items"]
for m in items:
    text = "".join(b.get("text", "") for b in m["content"] if b.get("type") == "text")
    if text:
        print(m["role"], "|", text[:80].replace("\n", " "))
