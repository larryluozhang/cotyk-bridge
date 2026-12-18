# Bridge Backlog

> 待办池：不夹带进功能补丁的小问题、外部依赖阻塞项、待评估的加固建议。
> 约定：每条含「现象 / 根因 / 影响 / 修复方向」，修完移到条目末尾的「已关闭」并注明版本。
> 发版时从这里挑可做的项一起处理。

## B2 · `auto:kimi` 链网关侧 429 限流（登记 2026-12-04）

**现象**
2026-12-04 实测：`auto:kimi` 经网关（100.111.255.71:3001）返回 429
`All models exhausted: 2 routes checked (2 rate-limited or on cooldown).
Soonest reset ~84s`；早前同类 429 还带「1 route rate-limited,
2 model lacks tool-calling」。

**根因**
Unwalled / FreeLLMAPI 网关侧 key 容量与候选模型能力问题，桥无法本地修复；
kimi SDK 模型名修复（v1.6.1）只解决了 LLMNotSet，不解决限流。

**影响**
带显式 `auto:kimi` 的 turn 会间歇整轮失败；用户侧只看到「turn 失败」，原因埋在
wire / audit 里。

**修复方向（可选，需评估）**
- 429 的 error.message 透传到 `turn.upsert` 的 error 文案，UI 能直接看到原因；
- 对 `auto:*` 链的 429 做桥侧短退避重试，避免一次 429 就整 turn 失败；
- 网关运维项（需与 gateway owner 确认）：加 key，或把不支持 tool-calling 的模型
  剔出 `auto:kimi` 候选路由——否则候选命中必然不可用。

## 已关闭

### B1 · `/api/v1/version` 版本号与 pyproject 脱节（登记 2026-12-04，**已关闭 v1.7.12**）

**修复**：`bridge/__init__.py` 不再手写 `__version__ = "1.0.0"`，改 `_resolve_version()`：优先读同仓 `pyproject.toml` 的 `[project].version`（源码直跑/本地仓库都准；避免被残留旧 `cotyk_bridge.egg-info` 的 1.0.0 污染），读不到再退 `importlib.metadata`，最后退 `0.0.0+unknown`。`/api/v1/version` 与 `/api/v1/server-info` 同步修正。回归测试 `test_version` 断言等于 pyproject、`test_version_matches_pyproject_even_with_stale_egg_info`。实测 9102 `/version` = `1.7.12`。

**现象**
`GET /api/v1/version` 返回 `{"version": "1.0.0"}`，而 `pyproject.toml` 已是 1.6.1。

**根因**
`bridge/api_misc.py:31-38` 的 version 端点 `from . import __version__` 读的是
`bridge/__init__.py:2` 的静态常量 `__version__ = "1.0.0"`；自 2026-11-28
SPLIT-1 骨架落地以来，所有发版只改 `pyproject.toml` + `CHANGELOG.md`，这个常量
从未同步。

**影响**
任何靠 `/version` 判断桥版本的客户端、部署脚本、排障动作都会误判为 1.0.0。
2026-12-04 排查 LLMNotSet 时该值一度干扰判断（先用它排除了「进程没重启」这条假设）。

**修复方向**
- 首选：运行时读包元数据 `importlib.metadata.version("cotyk-bridge")`，安装态与
  pyproject 天然一致；源码直跑（未安装）时兜底静态常量。
- 备选：发版脚本/CI 同步写 `__version__`（双处维护，不推荐）。
- 补一条单测断言 `/version` 等于 `pyproject.toml` 的版本；CHANGELOG 注明口径变更。

