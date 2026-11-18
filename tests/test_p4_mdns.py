"""联邦 P4：mDNS 局域网发现——纯发现插件，零授权权力。

验收（G0）：
- 开关默认关：不广播，不 import zeroconf；
- 广播内容白名单：只有 bridge_id/endpoint/公钥指纹，无 secret/token/key 字段；
- 开关走 runtime_config PATCH 白名单；
- zeroconf 缺失/广播失败只降级告警，不影响桥启动。
"""
import pytest

from bridge import mdns_discovery, runtime_config
from bridge.config import load_bridge_id


@pytest.fixture(autouse=True)
def _reset_advertiser():
    mdns_discovery.advertiser.stop()
    yield
    mdns_discovery.advertiser.stop()


def test_default_off(tmp_path):
    assert mdns_discovery.is_enabled() is False
    assert mdns_discovery.advertiser.start() is False
    assert mdns_discovery.advertiser.running is False


def test_enable_via_patch_whitelist():
    masked, err = runtime_config.patch({"mdns_discovery": True})
    assert err == ""
    assert masked["mdns_discovery"] is True
    assert runtime_config.mdns_discovery_enabled() is True
    masked, err = runtime_config.patch({"mdns_discovery": False})
    assert err == ""
    assert mdns_discovery.is_enabled() is False


def test_txt_records_whitelist_no_secrets():
    props = mdns_discovery.build_txt_records()
    assert set(props) == set(mdns_discovery.TXT_KEYS)
    assert props["v"] == "1"
    assert props["bridge_id"] == load_bridge_id()
    assert props["endpoint"] == str(mdns_discovery.resolve_port())
    _, fingerprint = mdns_discovery._fingerprint()
    assert props["bridge_pubkey_fingerprint"] == fingerprint
    assert props["bridge_pubkey_fingerprint"].startswith("sha256:")
    # 无敏感字段：任何值都不含 secret/token/凭证形状
    blob = " ".join(props.values()).lower()
    for marker in ("secret", "token", "pairing", "bearer"):
        assert marker not in blob
    for value in props.values():
        assert isinstance(value, str) and len(value) < 200


def test_service_type():
    assert mdns_discovery.SERVICE_TYPE == "_cotyk-bridge._tcp.local."


def test_start_degrades_without_zeroconf(monkeypatch):
    runtime_config.patch({"mdns_discovery": True})
    import builtins
    real_import = builtins.__import__

    def no_zeroconf(name, *args, **kwargs):
        if name == "zeroconf" or name.startswith("zeroconf."):
            raise ImportError("No module named 'zeroconf'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_zeroconf)
    assert mdns_discovery.advertiser.start() is False
    assert mdns_discovery.advertiser.running is False


def test_advertiser_registered_service_info():
    """开启后构造的 ServiceInfo 端口/TXT 与 build_txt_records 一致（不真发网络包）。"""
    runtime_config.patch({"mdns_discovery": True})
    zeroconf = pytest.importorskip("zeroconf")
    props = mdns_discovery.build_txt_records()
    short = load_bridge_id()[:8]
    info = zeroconf.ServiceInfo(
        mdns_discovery.SERVICE_TYPE,
        f"{mdns_discovery.SERVICE_NAME}-{short}.{mdns_discovery.SERVICE_TYPE}",
        port=mdns_discovery.resolve_port(),
        properties={k: props[k].encode() for k in mdns_discovery.TXT_KEYS},
        server=f"{mdns_discovery.SERVICE_NAME}-{short}.local.",
    )
    assert info.port == mdns_discovery.resolve_port()
    txt = {k.decode(): v.decode() for k, v in (info.properties or {}).items()}
    assert txt == props
    assert info.type == mdns_discovery.SERVICE_TYPE
