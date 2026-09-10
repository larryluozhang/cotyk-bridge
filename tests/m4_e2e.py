"""M4 e2e：fork / undo / archive / 图片上传。"""
import json
import time
import urllib.request

BASE = "http://127.0.0.1:9100"
TOKEN = open("/Users/cherrot/.claude-bridge/token").read().strip()


def call(method, path, body=None, raw=False):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
        method=method)
    resp = urllib.request.urlopen(req)
    return resp.read() if raw else json.load(resp)


# 用一个真实老会话（3 条以上 user 消息）
sid = call("GET", "/api/v1/sessions?page_size=50")["data"]["items"][3]["id"]
n0 = call("GET", f"/api/v1/sessions/{sid}/messages?page_size=100")["data"]["raw_count"]
print("目标会话:", sid[:8], "消息页首条:", n0)

# 1. fork
r = call("POST", f"/api/v1/sessions/{sid}:fork", {})
new_id = r["data"].get("new_session_id")
print("fork =>", new_id[:8] if new_id else r)
assert new_id
m1 = call("GET", f"/api/v1/sessions/{new_id}/messages?page_size=5")["data"]["raw_count"]
print("fork 会话可读历史:", m1, "条")

# 2. undo（fork 出的副本上操作，不动原会话）
r = call("POST", f"/api/v1/sessions/{new_id}:undo", {"count": 1})
print("undo =>", r["code"], r["data"].get("msg") or r["msg"])
m2 = call("GET", f"/api/v1/sessions/{new_id}/messages?page_size=100")["data"]["raw_count"]
print("undo 前后原始条数对比: 上一页对比即可，latest 页变少=", m2)

# 3. archive
call("POST", f"/api/v1/sessions/{new_id}:archive", {})
ids = [s["id"] for s in call("GET", "/api/v1/sessions?page_size=50")["data"]["items"]]
print("archive 后从默认列表消失:", new_id not in ids)

# 4. 图片上传/下载
import io
png = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c626001000000ffff03000006000557bfabd40000000049454e44ae426082")
boundary = "----b"
body = b"\r\n".join([
    f"--{boundary}".encode(),
    b'Content-Disposition: form-data; name="file"; filename="1x1.png"',
    b"Content-Type: image/png",
    b"",
    png,
    f"--{boundary}--".encode(),
    b""])
req = urllib.request.Request(BASE + "/api/v1/files", data=body,
                             headers={"Authorization": f"Bearer {TOKEN}",
                                      "Content-Type": f"multipart/form-data; boundary={boundary}"},
                             method="POST")
fid = json.load(urllib.request.urlopen(req))["data"]["id"]
back = call("GET", f"/api/v1/files/{fid}", raw=True)
print("图片上传/下载一致:", back == png, "file_id:", fid)
