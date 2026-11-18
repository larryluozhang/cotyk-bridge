"""联邦 P4：mDNS 局域网发现（纯发现插件，零授权权力）。

设计定案：
- 可选开关 mdns_discovery（runtime_config 白名单，默认关，写后重启生效）；
- 广播 _cotyk-bridge._tcp.local. 服务，TXT 只含 bridge_id / endpoint /
  桥公钥指纹——无凭证、无 secret、无 token；
- app 收到广播后不自动配对不自动授权，仍走 P1b pairing 流程
  （QR 或手动确认公钥指纹）；
- zeroconf 为可选依赖：未安装或广播失败只告警，不影响桥本身。
"""
from __future__ import annotations

import logging

from . import runtime_config
from .config import DEFAULT_PORT, load_bridge_id

log = logging.getLogger("uvicorn")

SERVICE_TYPE = "_cotyk-bridge._tcp.local."
SERVICE_NAME = "cotyk-bridge"

# TXT 白名单：广播内容只允许这些键（验收：无敏感字段）。指纹是公钥的
# SHA-256 摘要，非凭证；endpoint 只含端口，主机名由 mDNS SRV 记录承载。
TXT_KEYS = ("v", "bridge_id", "endpoint", "bridge_pubkey_fingerprint")


def is_enabled() -> bool:
    return runtime_config.mdns_discovery_enabled()


def resolve_port() -> int:
    return runtime_config.get_port(DEFAULT_PORT)


def _fingerprint() -> tuple[str, str]:
    # 惰性导入 devices：devices 在 import 期不做重活，这里只为避免模块序耦合
    from .devices import bridge_pubkey_fingerprint
    return bridge_pubkey_fingerprint()


def build_txt_records() -> dict[str, str]:
    """广播 TXT：bridge_id + endpoint + 公钥指纹。严禁加 secret/token/key 字段。"""
    _, fingerprint = _fingerprint()
    return {
        "v": "1",
        "bridge_id": load_bridge_id(),
        "endpoint": str(resolve_port()),
        "bridge_pubkey_fingerprint": fingerprint,
    }


class MdnsAdvertiser:
    """zeroconf 广播器：start 失败只降级为未广播，绝不抛出到启动流程。"""

    def __init__(self):
        self._zc = None

    @property
    def running(self) -> bool:
        return self._zc is not None

    def start(self) -> bool:
        if not is_enabled():
            return False
        if self._zc is not None:
            return True
        try:
            from zeroconf import ServiceInfo, Zeroconf
            props = build_txt_records()
            short = load_bridge_id()[:8]
            info = ServiceInfo(
                SERVICE_TYPE,
                f"{SERVICE_NAME}-{short}.{SERVICE_TYPE}",
                port=resolve_port(),
                properties={k: props[k].encode() for k in TXT_KEYS},
                server=f"{SERVICE_NAME}-{short}.local.",
            )
            self._zc = Zeroconf()
            self._zc.register_service(info, ttl=1200)
            log.info("mDNS discovery: advertising %s (port %s, bridge %s)",
                     SERVICE_TYPE, props["endpoint"], props["bridge_id"])
            return True
        except Exception as exc:  # 可选依赖缺失/网络不可用一律降级
            log.warning("mDNS discovery disabled: %s", exc)
            self._zc = None
            return False

    def stop(self) -> None:
        if self._zc is not None:
            try:
                self._zc.close()
            except Exception:
                pass
            self._zc = None


advertiser = MdnsAdvertiser()
