"""联邦 P3 双人流水线验证脚本：模拟第二台设备（Partner 角色，仅 claude 会话读写）。

场景（Owner 在本机、Partner 为第二台设备，全程走 HTTP API）：
1. Partner 完整配对入网（Ed25519 pairing 流水线，角色 viewer）；
2. Owner 通过 POST /api/v1/grants 签发 grant：claude 后端 operator + session.create；
3. Partner 能建 claude 会话；
4. Partner 不能写 config（403）、不能写 secrets（403）、不能管理 grants（403）；
5. Partner 看不了 kimi 会话（跨 backend 隔离，403）；
6. Owner 撤销 grant 后 Partner 建会话被拒（回退 viewer 三角色）。

运行（桥本地强制执行验证，不依赖真实桥数据，默认落临时目录）：
    cd bridge && python3 -m bridge.two_party_sim
    python3 -m bridge.two_party_sim --live   # 用真实 ~/.claude-bridge（慎用）
退出码 0 = 全部通过；任一 ✗ 即非 0。
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true",
                        help="使用真实 ~/.claude-bridge（默认临时目录）")
    args = parser.parse_args()
    if not args.live:
        os.environ["CLAUDE_BRIDGE_DIR"] = tempfile.mkdtemp(prefix="p3-two-party-")

    from fastapi.testclient import TestClient

    from bridge import grants as grants_mod
    from bridge.main import TOKEN, app

    client = TestClient(app, raise_server_exceptions=False)
    owner_auth = {"Authorization": f"Bearer {TOKEN}", "Host": "localhost:9199"}
    results: list[tuple[bool, str]] = []

    def check(ok: bool, label: str) -> None:
        results.append((ok, label))
        print(("  ✓ " if ok else "  ✗ ") + label)

    def pair(name: str, role: str | None = None) -> dict:
        data = client.post("/api/v1/pairing/start", json={}, headers=owner_auth).json()["data"]
        body = {"pairing_id": data["pairing_id"], "secret": data["secret"],
                "device_name": name, "device_pubkey": f"sim-{name}"}
        if role:
            body["role"] = role
        r = client.post("/api/v1/pairing/complete", json=body,
                        headers={"Host": "localhost:9199"})
        assert r.status_code == 200, r.text
        return r.json()["data"]

    print("== P3 双人流水线模拟（bridge 本地强制执行）==")

    # Owner / Partner 两台设备入网
    owner = pair("sim-owner")
    check(owner["role"] == "owner", "首台设备配对为 Owner")
    partner = pair("sim-partner", role="viewer")
    partner_hdr = {"X-Device-Key": partner["device_token"], "Host": "localhost:9199"}
    check(bool(partner["device_token"]), "第二台设备（Partner）配对入网")

    # Owner 签发 grant
    r = client.post("/api/v1/grants", json={
        "member_id": "partner", "device_id": partner["device_id"],
        "bridge_id": "claude", "role": "operator",
        "capabilities": ["session.create"],
    }, headers=owner_auth)
    check(r.status_code == 200 and r.json()["code"] == 0,
          "Owner 签发 grant：claude 后端 operator + session.create")

    # Partner 正向能力
    r = client.post("/api/v1/sessions", json={"metadata": {"cwd": "/tmp"}},
                    headers=partner_hdr)
    check(r.status_code == 200 and r.json()["code"] == 0 and r.json()["data"].get("id"),
          "Partner 能建 claude 会话")

    # Partner 反向约束
    r = client.patch("/api/v1/config", json={"extra_hosts": ["x.example"]},
                     headers=partner_hdr)
    check(r.status_code == 403, "Partner 不能写 config（403）")
    r = client.put("/api/v1/cli-config/secrets/SIM_KEY", json={"value": "v"},
                   headers=partner_hdr)
    check(r.status_code == 403, "Partner 不能写 secrets（403）")
    r = client.get("/api/v1/grants", headers=partner_hdr)
    check(r.status_code == 403, "Partner 不能读 grants 表（403）")

    # 跨 backend 隔离：kimi 后端无 grant
    from bridge import backend as backend_mod
    saved = backend_mod.BACKEND
    backend_mod.BACKEND = "kimi"
    try:
        r = client.get("/api/v1/sessions", headers=partner_hdr)
        check(r.status_code == 403, "Partner 看不了 kimi 会话（跨 backend 隔离 403）")
    finally:
        backend_mod.BACKEND = saved

    # 撤销 grant → 回退 viewer 三角色
    r = client.delete("/api/v1/grants?member_id=partner&bridge_id=claude"
                      f"&device_id={partner['device_id']}", headers=owner_auth)
    check(r.json().get("data", {}).get("deleted") is True, "Owner 撤销 grant")
    r = client.post("/api/v1/sessions", json={"metadata": {"cwd": "/tmp"}},
                    headers=partner_hdr)
    check(r.status_code == 403, "撤销后 Partner 建会话被拒（回退 viewer）")

    passed = sum(1 for ok, _ in results if ok)
    ok = passed == len(results)
    print(f"== 结果：{passed}/{len(results)} 通过，"
          f"{'全部通过' if ok else '存在失败'} ==")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
