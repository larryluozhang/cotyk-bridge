"""SPLIT-2：逐端点契约测试——openapi.yaml 声明的每个 HTTP 端点至少一次真实调用，
冻结请求/响应形状（envelope、错误码、HTTP 状态）。

隔离前提：conftest 已把 CLAUDE_BRIDGE_DIR 指向临时目录（claude 后端、无真实 jsonl）。
POST /prompts 只测空 content 的 40000 路径——不会拉起 claude 子进程。
"""
import pytest
from fastapi.testclient import TestClient

import bridge.cli_config as cli_config
import bridge.main as bridge_main
from bridge.main import TOKEN

AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_config, "CODEX_CONFIG_PATH", tmp_path / "config.toml")
    # base_url 须落在 Host 白名单内（写方法有 host/origin 校验，testserver 不在）
    return TestClient(bridge_main.app, base_url="http://127.0.0.1")


def _ok(resp):
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body.keys()) == {"code", "msg", "data"}
    assert body["code"] == 0, body
    return body["data"]


def _code(resp, http=200):
    assert resp.status_code == http, resp.text
    body = resp.json()
    assert set(body.keys()) == {"code", "msg", "data"}
    return body


# ---- 鉴权 ----

def test_api_requires_auth(client):
    resp = client.get("/api/v1/sessions")
    assert resp.status_code == 401


# ---- misc ----

def test_healthz(client):
    # healthz 是契约里的裸响应例外：不包信封。
    # 除 ok 外还常驻 wire / gateway_guard 观测块（/metrics 不存在，指标
    # 收在 healthz，见 api_misc.healthz docstring），故只断言必含字段。
    resp = client.get("/api/v1/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert set(body) >= {"ok", "wire", "gateway_guard"}


def test_version(client):
    data = _ok(client.get("/api/v1/version", headers=AUTH))
    assert set(data.keys()) == {"version", "api_version", "bridge_id"}
    assert data["api_version"] == "v1"
    # BACKLOG B1 回归：/version 必须等于 pyproject.toml 的 [project].version，绝不是静态 1.0.0
    import tomllib, pathlib
    pp = pathlib.Path(__file__).resolve().parents[2] / "pyproject.toml"
    want = tomllib.load(open(pp, "rb"))["project"]["version"]
    assert data["version"] == want, f"/version={data['version']} != pyproject {want}"


def test_version_matches_pyproject_even_with_stale_egg_info(client):
    """残留 cotyk_bridge.egg-info（旧 Version: 1.0.0）不得污染 /version。"""
    import bridge
    assert bridge.__version__ != "1.0.0"
    info = _ok(client.get("/api/v1/version", headers=AUTH))
    assert info["version"] == bridge.__version__


def test_meta(client):
    data = _ok(client.get("/api/v1/meta", headers=AUTH))
    assert set(data.keys()) == {"server", "version"}


def test_info(client):
    data = _ok(client.get("/api/v1/info", headers=AUTH))
    assert set(data.keys()) == {"bridge_id", "backend", "version"}


def test_audit(client):
    data = _ok(client.get("/api/v1/audit", headers=AUTH))
    assert set(data.keys()) == {"items"} and isinstance(data["items"], list)


def test_config_get_and_patch(client):
    data = _ok(client.get("/api/v1/config", headers=AUTH))
    assert isinstance(data, dict)
    patched = _ok(client.patch("/api/v1/config", headers=AUTH, json={}))
    assert isinstance(patched, dict)


def test_config_patch_bad_expected_version(client):
    body = _code(client.patch("/api/v1/config?expected_version=abc",
                              headers=AUTH, json={}))
    assert body["code"] == 40001


def test_cli_config_get(client):
    # 不带 backend 参数 = 跟随本桥实际后端（E2-B1：此前恒回落 codex，
    # 146:claude / 146:kimi 桥拿到的是别人的字段树）
    from bridge.backend import BACKEND
    data = _ok(client.get("/api/v1/cli-config", headers=AUTH))
    assert set(data.keys()) == {"backend", "config"}
    assert data["backend"] == BACKEND


def test_cli_config_get_unsupported_backend(client):
    # E2-B1（2026-12-12）：codex/kimi/claude 三个后端均已支持；未注册的后端
    # 明确报 40001，禁止静默回落 codex。
    body = _code(client.get("/api/v1/cli-config?backend_name=zcode", headers=AUTH))
    assert body["code"] == 40001
    assert "unsupported backend: zcode" in body["msg"]


def test_cli_config_patch_empty_rejected(client):
    # 空 PATCH 是 400 契约路径（empty_update），不触碰真实 config.toml
    body = _code(client.patch("/api/v1/cli-config", headers=AUTH, json={}), http=400)
    assert body["code"] == 40001


def test_cli_config_secret_put_requires_value(client):
    body = _code(client.put("/api/v1/cli-config/secrets/OPENAI_API_KEY",
                            headers=AUTH, json={"value": ""}), http=400)
    assert body["code"] == 40001


def test_models(client):
    data = _ok(client.get("/api/v1/models", headers=AUTH))
    assert set(data.keys()) == {"items"} and isinstance(data["items"], list)


def test_workspaces(client):
    data = _ok(client.get("/api/v1/workspaces", headers=AUTH))
    assert set(data.keys()) == {"items"} and isinstance(data["items"], list)


def test_files_upload_and_download(client):
    resp = client.post("/api/v1/files", headers=AUTH,
                       files={"file": ("a.txt", b"hello", "text/plain")})
    fid = _ok(resp)["id"]
    raw = client.get(f"/api/v1/files/{fid}", headers=AUTH)
    assert raw.status_code == 200 and raw.content == b"hello"
    assert raw.headers["content-type"].startswith("text/plain")


def test_files_upload_missing(client):
    body = _code(client.post("/api/v1/files", headers=AUTH, files={}))
    assert body["code"] == 40000


def test_files_download_404(client):
    assert client.get("/api/v1/files/nonexistent", headers=AUTH).status_code == 404


# ---- devices ----

def test_pairing_start(client):
    data = _ok(client.post("/api/v1/pairing/start", headers=AUTH))
    assert set(data.keys()) == {"pairing_id", "secret", "intended_role",
                                "intended_hosts", "bridge_pubkey",
                                "bridge_pubkey_fingerprint", "expires_in", "qr_payload"}


def test_pairing_complete_missing_fields(client):
    body = _code(client.post("/api/v1/pairing/complete", json={}))
    assert body["code"] == 40000


def test_devices_list(client):
    data = _ok(client.get("/api/v1/devices", headers=AUTH))
    assert set(data.keys()) == {"items"}
    for dev in data["items"]:
        assert "token_hash" not in dev


def test_device_revoke_not_found(client):
    body = _code(client.post("/api/v1/devices/nope/revoke", headers=AUTH))
    assert body["code"] == 40400


# ---- grants ----

def test_grants_lifecycle(client):
    data = _ok(client.get("/api/v1/grants", headers=AUTH))
    assert set(data.keys()) == {"items"}
    body = _code(client.post("/api/v1/grants", headers=AUTH, json={}))
    assert body["code"] == 40000
    grant = _ok(client.post("/api/v1/grants", headers=AUTH, json={
        "member_id": "m1", "bridge_id": "claude", "role": "viewer"}))
    assert grant["member_id"] == "m1" and grant["bridge_id"] == "claude"
    body = _code(client.delete("/api/v1/grants", headers=AUTH))
    assert body["code"] == 40000
    assert _ok(client.delete("/api/v1/grants", headers=AUTH,
                             params={"member_id": "m1", "bridge_id": "claude"})) == {"deleted": True}
    body = _code(client.delete("/api/v1/grants", headers=AUTH,
                               params={"member_id": "m1", "bridge_id": "claude"}))
    assert body["code"] == 40400


# ---- search & sessions ----

def test_search_empty_query(client):
    data = _ok(client.post("/api/v1/search", headers=AUTH, json={"query": ""}))
    assert data == {"items": []}


def test_sessions_list(client):
    data = _ok(client.get("/api/v1/sessions", headers=AUTH))
    assert set(data.keys()) == {"items", "total"}
    for s in data["items"]:
        # codex 后端（本测试环境默认）经 codex_backend.list_sessions 取数，
        # 不含 origin/dispatch_id；kimi/claude 桥自管分支带 origin
        expected = {"id", "title", "last_prompt", "updated_at", "busy",
                    "workspace_id", "pending_interaction",
                    # session-runtime-state-01：会话级运行方式真源下发
                    "permission_mode", "model"}
        if "dispatch_id" in s:
            expected.add("dispatch_id")
        if "origin" in s:
            expected.add("origin")
            assert s["origin"] in ("bridge", "native")
        assert set(s.keys()) == expected


def test_session_lifecycle(client):
    created = _ok(client.post("/api/v1/sessions", headers=AUTH, json={
        "metadata": {"title": "契约测试会话", "dispatch_id": "d-42",
                     "owner_agent_id": "agent-x"}}))
    assert set(created.keys()) == {"id", "title", "updated_at", "workspace_id"}
    sid = created["id"]

    info = _ok(client.get(f"/api/v1/sessions/{sid}", headers=AUTH))
    assert set(info.keys()) == {"id", "backend", "busy", "usage",
                                "permission_mode", "model"}
    assert set(info["usage"].keys()) == {"context_tokens", "context_limit"}

    msgs = _ok(client.get(f"/api/v1/sessions/{sid}/messages", headers=AUTH))
    assert set(msgs.keys()) == {"items", "raw_count"} and msgs["items"] == []

    queue = _ok(client.get(f"/api/v1/sessions/{sid}/prompts?status=queued", headers=AUTH))
    assert set(queue.keys()) == {"queued", "active"}
    empty_queue = _ok(client.get(f"/api/v1/sessions/{sid}/prompts", headers=AUTH))
    assert empty_queue == {"queued": [], "active": None}

    profile = _ok(client.get(f"/api/v1/sessions/{sid}/profile", headers=AUTH))
    assert set(profile.keys()) == {"agent_config", "title"}
    assert set(profile["agent_config"].keys()) == {
        "plan_mode", "swarm_mode", "permission_mode", "model", "thinking", "goal_objective"}
    renamed = _ok(client.post(f"/api/v1/sessions/{sid}/profile", headers=AUTH,
                              json={"title": "改名"}))
    assert renamed["title"] == "改名"

    assert _ok(client.post(f"/api/v1/sessions/{sid}:archive", headers=AUTH)) == {}
    assert _ok(client.get("/api/v1/sessions?archived_only=true", headers=AUTH))  # 归档可见
    assert _ok(client.post(f"/api/v1/sessions/{sid}:delete", headers=AUTH)) == {}
    body = _code(client.get("/api/v1/sessions", headers=AUTH))
    assert all(s["id"] != sid for s in body["data"]["items"])
    assert _ok(client.post(f"/api/v1/sessions/{sid}:restore", headers=AUTH)) == {}


def test_session_not_found_semantics(client):
    """不存在会话的各端点错误码冻结。"""
    assert _code(client.get("/api/v1/sessions/ghost", headers=AUTH))["code"] in (0, 40404)
    assert _code(client.post("/api/v1/sessions/ghost:delete", headers=AUTH))["code"] == 40404
    assert _code(client.post("/api/v1/sessions/ghost:restore", headers=AUTH))["code"] == 40404
    assert _code(client.post("/api/v1/sessions/ghost:fork", headers=AUTH))["code"] == 40404
    assert _code(client.post("/api/v1/sessions/ghost:compact", headers=AUTH))["code"] == 40910
    assert _code(client.post("/api/v1/sessions/ghost:undo", headers=AUTH, json={}))["code"] == 40911
    body = _code(client.get("/api/v1/sessions/ghost/worktree", headers=AUTH))
    assert body["code"] == 40404


def test_worktree_close_missing_session(client):
    body = _code(client.post("/api/v1/sessions/ghost/worktree:close", headers=AUTH, json={}))
    assert body["code"] in (40911, 40404)


def test_create_session_worktree_requires_cwd(client):
    body = _code(client.post("/api/v1/sessions", headers=AUTH,
                             json={"metadata": {"worktree": True}}))
    assert body["code"] == 40001


def test_prompt_empty_content_rejected(client):
    """空 content 在触达后端进程前拒绝（40000）——契约路径，不拉起 CLI 子进程。"""
    body = _code(client.post("/api/v1/sessions/ghost/prompts", headers=AUTH,
                             json={"content": []}))
    assert body["code"] == 40000


def test_steer_requires_prompt_ids(client):
    body = _code(client.post("/api/v1/sessions/ghost/prompts:steer", headers=AUTH,
                             json={"prompt_ids": []}))
    assert body["code"] == 40001
    body = _code(client.post("/api/v1/sessions/ghost/prompts:steer", headers=AUTH,
                             json={}))
    assert body["code"] == 40001


# ---- interact ----

def test_approvals_and_questions_empty(client):
    sid = _ok(client.post("/api/v1/sessions", headers=AUTH, json={}))["id"]
    for kind in ("approvals", "questions"):
        data = _ok(client.get(f"/api/v1/sessions/{sid}/{kind}?status=pending", headers=AUTH))
        assert data == {"items": []}
        target = f"{kind[: -1]}-x" if kind == "questions" else "approval-x"
        body = _code(client.post(f"/api/v1/sessions/{sid}/{kind}/{target}",
                                 headers=AUTH, json={}))
        assert body["code"] == 40404


def test_abort_nonexistent_session_is_silent_success(client):
    assert _ok(client.post("/api/v1/sessions/ghost:abort", headers=AUTH)) == {}


# ---- :compact（app /compact 斜杠命令；2026-12-08 SDK 路径补全）----

def test_compact_claude_empty_history_40910(client):
    """claude 后端无档会话 → 既有 40910 空历史路径（本仓 claude 测试环境）。"""
    body = _code(client.post("/api/v1/sessions/ghost:compact", headers=AUTH))
    assert body["code"] == 40910


def test_compact_kimi_busy_40911(client, monkeypatch):
    from types import SimpleNamespace
    import bridge.backend as backend_mod

    class FakeReg:
        sessions = {"s-busy": SimpleNamespace(busy=True, _mode="auto")}

        @staticmethod
        def get(sid):
            return FakeReg.sessions[sid]

    monkeypatch.setattr(backend_mod, "registry", lambda: FakeReg())
    monkeypatch.setattr(backend_mod, "is_kimi", lambda: True)
    import bridge.api_sessions as api_sessions_mod
    monkeypatch.setattr(api_sessions_mod, "is_native_session",
                        lambda sid: False)
    body = _code(client.post("/api/v1/sessions/s-busy:compact", headers=AUTH))
    assert body["code"] == 40911
    assert "忙碌" in body["msg"]


def test_compact_kimi_sdk_via_send_ok(client, monkeypatch):
    from types import SimpleNamespace
    import bridge.backend as backend_mod

    calls = {}

    class FakeHandle:
        cfg = ("m1", "auto")

    class FakeSess:
        busy = False
        _mode = "auto"
        _handle = FakeHandle()

        async def send(self, content, model, plan_mode, permission_mode):
            calls["content"] = content
            calls["cfg"] = (model, permission_mode)
            return "running"

    class FakeReg:
        sessions = {"s-ok": FakeSess()}

        @staticmethod
        def get(sid):
            return FakeReg.sessions[sid]

    monkeypatch.setattr(backend_mod, "registry", lambda: FakeReg())
    monkeypatch.setattr(backend_mod, "is_kimi", lambda: True)
    import bridge.api_sessions as api_sessions_mod
    monkeypatch.setattr(api_sessions_mod, "is_native_session",
                        lambda sid: False)
    assert _ok(client.post("/api/v1/sessions/s-ok:compact", headers=AUTH)) == {}
    assert calls["content"] == [{"type": "text", "text": "/compact"}]
    assert calls["cfg"] == ("m1", "auto")

def test_workspaces_create_registers_dir(client, tmp_path):
    """POST /workspaces 登记主机目录：列表并入（session_count 可为 0），非法路径 40000。"""
    d = tmp_path / "my-proj"
    d.mkdir()
    created = _ok(client.post("/api/v1/workspaces", headers=AUTH, json={"path": str(d)}))
    assert created["root"] == str(d.resolve())
    assert created["name"] == "my-proj"
    items = _ok(client.get("/api/v1/workspaces", headers=AUTH))["items"]
    hit = [i for i in items if i["root"] == str(d.resolve())]
    assert len(hit) == 1 and hit[0]["session_count"] == 0
    # 幂等：重复登记不重复出现
    _ok(client.post("/api/v1/workspaces", headers=AUTH, json={"path": str(d)}))
    items2 = _ok(client.get("/api/v1/workspaces", headers=AUTH))["items"]
    assert sum(1 for i in items2 if i["root"] == str(d.resolve())) == 1
    # 非绝对路径 / 不存在目录 → 40000
    b = _code(client.post("/api/v1/workspaces", headers=AUTH, json={"path": "relative/x"}))
    assert b["code"] == 40000
    b = _code(client.post("/api/v1/workspaces", headers=AUTH, json={"path": "/nonexistent-xyz-123"}))
    assert b["code"] == 40000
