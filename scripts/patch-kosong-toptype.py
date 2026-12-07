#!/usr/bin/env python3
"""幂等打补丁：kosong.utils.jsonschema.ensure_property_types 补顶层 type。

背景（2026-12-08 实证，task FIX-SELECT-TOOLS-400）：
mac 原生 daemon 2.9.0 会注入动态工具加载工具 ``select_tools``。请求序列化
kosong/chat_provider/kimi.py ``_convert_tool`` 把 ``Tool.parameters`` 原样
塞进 ``function.parameters``，``ensure_property_types`` 按设计只补嵌套
property 的 type、永不碰顶层——select_tools 顶层缺 ``"type":"object"`` 时
直接透传给 Kimi → HTTP 400 ``tools.function.parameters.type is required
and must be "object"``。

本脚本给外层 schema 缺 ``type`` 时补 ``"type": "object"``（只在外层缺
type 时补，不破坏既有语义），幂等可重入：目标文件已含补丁标记则直接跳过。

用法：
    python3 scripts/patch-kosong-toptype.py [--venv /path/to/venv]
    # 不带 --venv 时自动探测常用 SDK venv 的 kosong 安装路径。

桥启动前可跑；venv 被 pip 升级覆盖后需重跑。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys

# 补丁标记：目标 jsonschema.py 里若已出现该行则视为已打过，跳过。
_MARKER_LINE = "    # 2026-12-08 select_tools 实证：daemon 注入的动态工具加载工具顶层"
# 锚点：_patch 依赖函数体形态；若函数体变化则安全退出不硬改。
_ANCHOR = "    _recurse_schema(result)\n    return result\n"
_RECURSE_DEF = "def _recurse_schema(node: JsonType) -> None:\n"

_FALLBACK_CALL = (
    "    # 2026-12-08 select_tools 实证：daemon 注入的动态工具加载工具顶层\n"
    "    # 缺 type，Kimi 拒绝（tools.function.parameters.type is required and\n"
    '    # must be "object"）。这里只在外层缺 type 时补 object，不破坏既有语义。\n'
    "    _ensure_top_type(result)\n"
)
_FALLBACK_FN = (
    "\n"
    "def _ensure_top_type(schema: JsonDict) -> None:\n"
    "    # 外层 schema 缺 type 时补 object（Moonshot/Kimi 顶层严格）。\n"
    "    if \"type\" not in schema and not any(key in schema for key in _COMBINATOR_KEYS):\n"
    '        schema["type"] = "object"\n'
)

_DOC_OLD = (
    "    alone since they legitimately declare their shape without ``type``. The\n"
    "    outer schema object itself is treated as a container and never mutated —\n"
    "    only the property schemas it contains are normalized.\n"
)
_DOC_NEW = (
    "    alone since they legitimately declare their shape without ``type``. The\n"
    "    outer schema object itself is also given a top-level ``type`` when it is\n"
    "    missing (Moonshot/Kimi rejects tools whose parameters omit a top-level\n"
    "    ``type``).\n"
)


def _resolve_target(venv):
    if venv:
        import glob
        hits = glob.glob(f"{venv}/lib/python*/site-packages/kosong/utils/jsonschema.py")
        if not hits:
            sys.exit(f"FATAL: 未在 {venv} 下找到 kosong.utils.jsonschema")
        return sorted(hits)[0]
    try:
        import kosong.utils.jsonschema as _m
        return _m.__file__
    except Exception:
        pass
    for base in (
        "/Users/cherrot/.venvs/kimi-sdk/lib/python3.12/site-packages",
        "/Users/cherrot/.venvs/kimi-sdk/lib/python3.11/site-packages",
    ):
        p = f"{base}/kosong/utils/jsonschema.py"
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as fh:
                if "def ensure_property_types" in fh.read():
                    return p
    sys.exit("FATAL: 无法定位 kosong.utils.jsonschema.py，请用 --venv 指定")


def _patch(path):
    with open(path, "r", encoding="utf-8") as fh:
        src = fh.read()

    if _MARKER_LINE in src:
        print(f"[skip] 已打过补丁: {path}")
        return False
    if "def _ensure_top_type" in src:
        print(f"[skip] 已存在 _ensure_top_type（可能是手工补丁）: {path}")
        return False
    if _ANCHOR not in src or _RECURSE_DEF not in src:
        sys.exit(f"FATAL: 未找到预期锚点（函数体形态不符），{path} 未改动")

    backup = f"{path}.bak-toptype"
    if not os.path.exists(backup):
        shutil.copy2(path, backup)
        print(f"[backup] {backup}")

    src = src.replace(_ANCHOR, _FALLBACK_CALL + _ANCHOR, 1)
    src = src.replace(_RECURSE_DEF, _FALLBACK_FN + "\n" + _RECURSE_DEF, 1)

    if _DOC_OLD in src:
        src = src.replace(_DOC_OLD, _DOC_NEW, 1)

    with open(path, "w", encoding="utf-8") as fh:
        fh.write(src)
    print(f"[patch] {path}")
    return True


def _smoke_via_python(target):
    """用目标 venv 的解释器跑一段冒烟代码，确认顶层补丁生效。"""
    site_root = target.rsplit("/kosong/utils", 1)[0]
    venv_bin = os.path.dirname(os.path.dirname(os.path.dirname(site_root)))
    candidates = [f"{venv_bin}/bin/python", f"{venv_bin}/bin/python3", sys.executable]
    code = (
        "import sys\n"
        "from kosong.utils.jsonschema import ensure_property_types\n"
        "out = ensure_property_types({'properties': {'a': {'enum': ['x', 'y']}}})\n"
        "assert out.get('type') == 'object', out\n"
        "assert out['properties']['a']['type'] == 'string', out\n"
        "print('[smoke] ensure_property_types 顶层 type 补丁生效')\n"
    )
    last_err = None
    for exe in candidates:
        if not os.path.exists(exe):
            continue
        try:
            r = subprocess.run([exe, "-c", code], capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            continue
        if r.returncode == 0:
            print(r.stdout.strip())
            return
        last_err = (r.stderr or r.stdout or "").strip()
    sys.exit(f"FATAL: 冒烟校验失败——补丁已写入但未通过 import 验证。\n{last_err}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--venv", help="venv 根目录；缺省自动探测")
    args = ap.parse_args()
    target = _resolve_target(args.venv)
    _patch(target)
    _smoke_via_python(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
