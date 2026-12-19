"""通用模型路由策略（productize：显式 model > 桥配置 > CLI 默认）。

只实现通用机制，不含任何私有网关/模型名。桥默认不干预：`model_routing`
缺省或为空时完全跟随 codex CLI 自身 `~/.codex/config.toml` 的 `model`。

配置结构（`runtime_config` 白名单字段 `model_routing`，源码默认值为空）：
    {"default": "",
     "rules": [{"timezone": "Asia/Shanghai", "days": ["fri", "sat", "sun"],
                "start_hour": 23, "end_hour": 9, "model": "<模型名>"}]}

语义：
- 按 `timezone` 下当前时间匹配 `days`（`start_hour`→`end_hour`，支持跨午夜
  窗口如 23→9），命中返回该规则 `model`；无命中返回 `default`；
- `default` 为空 → 调用方不传 `model`（跟随 CLI 默认）；
- 配置缺省/格式非法 → 记 warning 并视为无规则（跟随 CLI 默认），不得抛异常。
"""
from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

log = logging.getLogger("model-routing")

# 星期名 → python weekday()（周一=0 ... 周日=6）
_DAY_INDEX = {
    "mon": 0, "tue": 1, "wed": 2, "thu": 3,
    "fri": 4, "sat": 5, "sun": 6,
}


def _default_of(cfg: dict) -> str:
    d = cfg.get("default") if isinstance(cfg, dict) else None
    return d if isinstance(d, str) else ""


def _parse_rule(rule: dict) -> dict | None:
    """校验/归一单条规则；非法返回 None（调用方记 warning，不抛异常）。"""
    if not isinstance(rule, dict):
        return None
    model = rule.get("model")
    if not isinstance(model, str) or not model:
        return None
    tz_name = rule.get("timezone") or "UTC"
    try:
        ZoneInfo(tz_name)
    except Exception:
        return None
    days = rule.get("days")
    if not isinstance(days, list):
        return None
    day_set: set[int] = set()
    for d in days:
        if not isinstance(d, str):
            return None
        idx = _DAY_INDEX.get(d.strip().lower())
        if idx is None:
            return None
        day_set.add(idx)
    if not day_set:
        return None
    try:
        start = int(rule.get("start_hour"))
        end = int(rule.get("end_hour"))
    except (TypeError, ValueError):
        return None
    if not (0 <= start <= 23 and 0 <= end <= 23):
        return None
    return {"timezone": tz_name, "days": day_set,
            "start_hour": start, "end_hour": end, "model": model}


def _in_window(now: datetime, r: dict) -> bool:
    """给定规则是否命中当前时刻（支持跨午夜窗口，如 23→9）。"""
    if now.weekday() not in r["days"]:
        return False
    h = now.hour
    s, e = r["start_hour"], r["end_hour"]
    if s == e:
        # 起始=结束：视为整天窗口（当日命中即窗口内）
        return True
    if s < e:
        return s <= h < e
    # 跨午夜：s..23 或 0..e
    return h >= s or h < e


def _match_rules(cfg: dict, now: datetime | None = None) -> str:
    """按当前时间在规则里找命中的 model；无命中返回 default（可为空串）。"""
    rules = cfg.get("rules") if isinstance(cfg, dict) else None
    if rules is not None and not isinstance(rules, list):
        log.warning("model_routing: rules 非数组已忽略: %r", rules)
        return _default_of(cfg)
    if not rules:
        return _default_of(cfg)
    if now is None:
        now = datetime.now().astimezone()
    for raw in rules:
        r = _parse_rule(raw)
        if r is None:
            log.warning("model_routing: 规则格式非法已忽略: %r", raw)
            continue
        try:
            local_now = now.astimezone(ZoneInfo(r["timezone"]))
        except Exception:
            log.warning("model_routing: 时区 %s 不可用，忽略该规则", r["timezone"])
            continue
        if _in_window(local_now, r):
            return r["model"]
    return _default_of(cfg)


def resolve_model(cfg: dict, explicit: str = "", now: datetime | None = None) -> str:
    """解析当前生效模型名。

    显式 model 永远优先；否则匹配 rules；再否则返回 default。
    返回空串 = 不传 model（跟随 CLI 默认）。绝不回退到任何硬编码模型名。
    """
    if explicit:
        return explicit
    return _match_rules(cfg, now)


def routing_config() -> dict:
    """从 runtime_config 读 model_routing（脱敏配置），缺省/非法返回空 dict。

    永远不抛异常——读不到或格式坏按"无规则"处理（调用方跟随 CLI 默认）。
    """
    try:
        from . import runtime_config
        v = runtime_config.get().get("model_routing") or {}
    except Exception as e:
        log.warning("model_routing: 读取 runtime_config 失败，视为无规则: %s", e)
        return {}
    if not isinstance(v, dict):
        log.warning("model_routing: 配置非对象，视为无规则: %r", v)
        return {}
    return v
