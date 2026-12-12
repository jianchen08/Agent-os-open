#!/usr/bin/env python3
"""插件清单未知字段机械闸（manifest schema 守卫，deny_unknown_fields 真源镜像）。

**问题类别**：manifest 顶层/能力域键名拼错或放错层级 → 内核 `deny_unknown_fields`
拒收，装载面红。实证事故（元任务 2026-12-10，提交 `96bed734c` 收口）：
`tasks/plugin.json` 顶层放了 `stop_reasons`（权威位置是
`capabilities.stop_reasons`）→ engine 1 + plugin-loader 2 例测试红、装载必败。
该类错误纯静态可判：字段集合是封闭契约，多写一个键即违规，全仓可扫描。

**真源单点**：字段集合不镜像——运行时解析 Rust 权威定义
`kernel/crates/core/src/traits/manifest.rs` 的 `PluginManifest` 与
`ManifestCapabilities` 两个 `#[serde(deny_unknown_fields)]` 结构体取字段名。
Rust 侧加字段本闸自动放行；以下真源形态变更一律 fail-closed（exit 2，本闸须
同步后再评估）：结构体缺失/花括号失衡/字段集为空/最小字段集不变式不满足/
结构体级 `deny_unknown_fields` 缺失/serde `rename`、`alias`、`flatten`
（键名非恒等，静态面无法镜像）。

**扫描面**：`plugins/shared/*/plugin.json`（平铺布局，一层 glob；`_libs`/
`_host` 无清单不在面内）。红 = 未知顶层键 / 未知 capabilities 键 / 清单 JSON
不可解析。capabilities 整键缺失、必填字段缺失、取值类型等语义面由内核装载
校验承载，不在本闸（本闸只管"多写的键"，与 deny_unknown_fields 同口径）。

**接线**：CI `python-lint` 车道（kernel/ 真源与 plugins/ 清单任一变更都点亮
python_full，无盲区）；不进 fast 档（提交通道不做全量清单扫描，归全量件
taxonomy）。`--scan-root` 供红样本演练（红样本禁短存于 plugins/shared/——
dev 内核 watcher 热发现会真装载）。

退出码：0 绿 / 1 红（违规清单逐条打印）/ 2 真源解析失败（fail-closed）。

用法：
    python scripts/check_manifest_schema.py
    python scripts/check_manifest_schema.py --scan-root <目录>（含 */plugin.json 一层）
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_RS = ROOT / "kernel" / "crates" / "core" / "src" / "traits" / "manifest.rs"
DEFAULT_SCAN_ROOT = ROOT / "plugins" / "shared"

_FIELD_RE = re.compile(r"\bpub\s+(\w+)\s*:")
_SERDE_ATTR_RE = re.compile(r"#\[serde\((.*?)\)\]", re.DOTALL)
# 结构体声明前的属性块窗口：deny_unknown_fields 断言只看紧邻属性行，
# 文档注释（///）行终止回溯——避免误吞更早的无关结构体属性。
_ATTR_LINE_RE = re.compile(r"^\s*#\[")

#: 最小字段集不变式：解析结果连这些键都不含 = 真源形态已变，拒绝以残缺字段集判定。
_TOP_INVARIANT = frozenset(
    {"id", "name", "version", "plugin_type", "language", "host_type", "entry", "capabilities"}
)
_CAPS_INVARIANT = frozenset({"tools", "services", "steps", "stop_reasons"})


class ManifestTruthError(RuntimeError):
    """Rust 真源不可解析或形态超出本闸镜像面（fail-closed，exit 2）。"""


def _struct_body(text: str, struct_name: str) -> str:
    """取 `pub struct <名>` 花括号体；声明缺失或括号失衡即真源错误。"""
    m = re.search(rf"\bpub struct {struct_name}\b", text)
    if m is None:
        raise ManifestTruthError(f"manifest.rs 解析不到 pub struct {struct_name}")
    open_idx = text.find("{", m.end())
    if open_idx == -1:
        raise ManifestTruthError(f"struct {struct_name} 后解析不到 '{{'")
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : i]
    raise ManifestTruthError(f"struct {struct_name} 花括号失衡")


def _struct_serde_attrs(text: str, struct_name: str) -> list[str]:
    """取紧邻 `pub struct <名>` 上方的 serde 属性组（文档注释终止回溯）。"""
    m = re.search(rf"\bpub struct {struct_name}\b", text)
    if m is None:  # pragma: no cover - _struct_body 已先报同一错误
        raise ManifestTruthError(f"manifest.rs 解析不到 pub struct {struct_name}")
    head = text[: m.start()].splitlines()
    attrs: list[str] = []
    for line in reversed(head):
        if _ATTR_LINE_RE.match(line):
            attrs.insert(0, line)
        else:
            break
    found = _SERDE_ATTR_RE.findall("\n".join(attrs))
    if not found:
        raise ManifestTruthError(f"struct {struct_name} 上方解析不到 serde 属性块")
    return found


def _parse_struct_fields(text: str, struct_name: str) -> frozenset[str]:
    """解析结构体字段名集合；serde rename/alias/flatten 即真源错误（键名非恒等）。"""
    body = _struct_body(text, struct_name)
    fields: list[str] = []
    prev_end = 0
    for m in _FIELD_RE.finditer(body):
        attrs = _SERDE_ATTR_RE.findall(body[prev_end : m.start()])
        for attr in attrs:
            if re.search(r"\b(rename|alias|flatten)\b", attr):
                raise ManifestTruthError(
                    f"struct {struct_name} 字段 {m.group(1)} 带 serde rename/alias/flatten——"
                    "JSON 键名与字段名非恒等，本闸静态面无法镜像，须同步扩展后复评"
                )
        fields.append(m.group(1))
        prev_end = m.end()
    if not fields:
        raise ManifestTruthError(f"struct {struct_name} 解析到 0 个字段——真源形态已变")
    return frozenset(fields)


def load_manifest_fields(manifest_rs: Path | None = None) -> tuple[frozenset[str], frozenset[str]]:
    """解析 Rust 真源，返回 (顶层字段集, capabilities 字段集)。

    deny_unknown_fields 缺失 = 内核不再拒收未知键，本闸前提失效，一并 fail-closed。
    """
    truth = manifest_rs if manifest_rs is not None else MANIFEST_RS
    try:
        text = truth.read_text(encoding="utf-8")
    except OSError as exc:
        raise ManifestTruthError(f"真源文件不可读: {truth} ({exc})") from exc

    def _load_struct(struct_name: str) -> frozenset[str]:
        attrs = " ".join(_struct_serde_attrs(text, struct_name))
        if "deny_unknown_fields" not in attrs:
            raise ManifestTruthError(
                f"struct {struct_name} 缺少 #[serde(deny_unknown_fields)]——内核契约已变，本闸前提失效"
            )
        return _parse_struct_fields(text, struct_name)

    top = _load_struct("PluginManifest")
    caps = _load_struct("ManifestCapabilities")
    if not top >= _TOP_INVARIANT:
        raise ManifestTruthError(f"PluginManifest 最小字段集缺失: {sorted(_TOP_INVARIANT - top)}")
    if not caps >= _CAPS_INVARIANT:
        raise ManifestTruthError(f"ManifestCapabilities 最小字段集缺失: {sorted(_CAPS_INVARIANT - caps)}")
    return top, caps


@dataclass(frozen=True)
class Violation:
    """一条清单违规。kind ∈ unknown_top / unknown_cap / json_invalid。"""

    path: str
    kind: str
    detail: str


def _display_path(manifest_path: Path, scan_root: Path) -> str:
    try:
        return manifest_path.relative_to(ROOT).as_posix()
    except ValueError:
        return manifest_path.as_posix()


def scan_manifests(scan_root: Path, top_fields: frozenset[str], cap_fields: frozenset[str]) -> list[Violation]:
    """扫 `scan_root/*/plugin.json` 一层，返回违规清单（文件名序稳定）。"""
    violations: list[Violation] = []
    for manifest_path in sorted(scan_root.glob("*/plugin.json")):
        display = _display_path(manifest_path, scan_root)
        try:
            raw = manifest_path.read_text(encoding="utf-8")
        except OSError as exc:
            violations.append(Violation(display, "json_invalid", f"不可读: {exc}"))
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            violations.append(Violation(display, "json_invalid", f"JSON 解析失败: {exc}"))
            continue
        if not isinstance(data, dict):
            violations.append(Violation(display, "json_invalid", "顶层不是 JSON 对象"))
            continue
        unknown_top = sorted(set(data) - top_fields)
        if unknown_top:
            violations.append(Violation(display, "unknown_top", "未知顶层字段: " + ", ".join(unknown_top)))
        caps = data.get("capabilities")
        if caps is not None and not isinstance(caps, dict):
            violations.append(Violation(display, "json_invalid", "capabilities 不是 JSON 对象"))
            continue
        if isinstance(caps, dict):
            unknown_cap = sorted(set(caps) - cap_fields)
            if unknown_cap:
                violations.append(
                    Violation(display, "unknown_cap", "未知 capabilities 字段: " + ", ".join(unknown_cap))
                )
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="插件清单未知字段机械闸（deny_unknown_fields 真源镜像）",
    )
    parser.add_argument(
        "--scan-root",
        type=Path,
        default=DEFAULT_SCAN_ROOT,
        help="扫描根（含 */plugin.json 一层；默认 plugins/shared，红样本演练用）",
    )
    args = parser.parse_args(argv)

    try:
        top_fields, cap_fields = load_manifest_fields()
    except ManifestTruthError as exc:
        print(f"manifest-schema 闸：真源解析失败（fail-closed，不判红不判绿）：{exc}", file=sys.stderr)
        return 2
    if not args.scan_root.is_dir():
        print(f"manifest-schema 闸：扫描根不存在: {args.scan_root}", file=sys.stderr)
        return 2

    violations = scan_manifests(args.scan_root, top_fields, cap_fields)
    if violations:
        print(
            f"manifest-schema 闸：{len(violations)} 条违规（权威字段集 = manifest.rs "
            f"PluginManifest[{len(top_fields)}] / ManifestCapabilities[{len(cap_fields)}]，deny_unknown_fields 拒收）："
        )
        for v in violations:
            print(f"  [{v.kind}] {v.path}: {v.detail}")
        print("处置：未知键从清单移除或迁到权威位置（如 stop_reasons → capabilities.stop_reasons）。")
        return 1
    print(
        f"manifest-schema 闸通过：{len(list(args.scan_root.glob('*/plugin.json')))} 份清单全部字段合法"
        f"（真源 manifest.rs 顶层 {len(top_fields)} / capabilities {len(cap_fields)} 字段）。"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
