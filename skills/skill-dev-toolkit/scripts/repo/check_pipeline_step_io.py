#!/usr/bin/env python3
"""管道步骤插件「每轮全库聚合读 / 无谓查库」机械闸。

用户裁定（2026-11-25）：所有 IO 按需取用；常规插件不查库，本管道 state 只走
manifest ``state.reads`` 声明 + 引擎切片投喂；确需本管道以外数据的插件才读存储。
本闸把该裁定做成非零退出命令：步骤提供方包内凡经 capability / 存储读管道 state
——无参全量聚合与带 id 的点查一律算——都是存储读取调用点，默认违规。

判定三件套：
- **调用点**（分析核 pipeline_step_io_analysis.py）：直接 capability 调用 / 调 SDK 与
  共享库里的读取函数 / 经 setter-getter 注入链间接读取，三种连通形态同权；读取器
  定义在 on_load 里却每轮被调用的，按调用图判「每轮可达」。
- **显式豁免**（.github/pipeline-step-io-exemptions.txt，逐调用点登记，禁通配）：
  类一 ``non-round``（非每轮执行路径）必须 ``entry=<file>:<已注册非每轮入口>``，且该
  入口确实能到达该调用点、调用点不在每轮路径上；类二 ``cross-pipeline``（确需本管道
  以外数据且已按 id 点查）必须 ``external=<外部数据是什么>`` 与 ``id=<取哪个 id 的
  行>``，且调用点实参里确有该 id 键、调的不是全量聚合方法。空泛理由拒判。
- **基线**（.github/pipeline-step-io-baseline.txt）双向棘轮：基线外新增 = 红；基线
  条目对应的调用点已消除 = 红、须同刀摘除。每条基线必须写 ``owner=<归属修复线>`` 与
  ``remove_when=<摘除时机>``。两份账本都带 ``entries=<条数>`` 摘要行，检查器校验其与
  条数一致（基线总表据此取数）。

fail-closed（exit 2：无法判定不等于通过）：命名空间/方法名无法归约、来源不明的句柄
上调读方法、读属性多义的方法名、动态访问存储读面、每轮根定位不到、豁免/基线格式或
声明无效、内核服务表与读面清单漂移。

与相邻两闸的边界（并列不替代）：
- ``check_state_reads_declaration.py`` 管「投喂声明漏键」（读了未声明的 state 键）；
  本闸管「绕过投喂去读存储」——两个方向的缺口互不覆盖。
- ``check_kernel_db_direct_reads.py`` 管「插件自开 sqlite3 连接」；本闸管经内核
  capability 面（pipeline-state / db-read / db-admin / service-registry 等）的读取。

评估面 = HEAD + git 索引（ADR 2026-11-07-gate-evaluation-face-commit-scope）：未跟踪
文件不扫，未暂存改动的 tracked 文件按索引内容读——平行会话的 WIP 不污染判定。

用法：
    python scripts/check_pipeline_step_io.py             # 校验（CI / 本地）
    python scripts/check_pipeline_step_io.py --report    # 追加逐插件审计表与盲区披露
    python scripts/check_pipeline_step_io.py --init      # 以实测重建基线（保留已有归属；须单独 commit 留归因）
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import check_test_traceability as ctt  # noqa: E402
import gate_neighborhood as gn  # noqa: E402 —— 依赖目录形态判定单源（venv 变体剪枝）
import pipeline_step_io_analysis as psa  # noqa: E402
from check_service_declarations import parse_kernel_table  # noqa: E402
from pipeline_step_io_analysis import (  # noqa: E402
    FULL_SCAN_METHODS,
    AnalysisResult,
    Finding,
    TruthDriftError,
)

BASELINE_PATH = ROOT / ".github" / "pipeline-step-io-baseline.txt"
EXEMPTIONS_PATH = ROOT / ".github" / "pipeline-step-io-exemptions.txt"
NON_ROUND = "non-round"
CROSS_PIPELINE = "cross-pipeline"
CATEGORY_FIELDS: dict[str, frozenset[str]] = {
    NON_ROUND: frozenset({"entry"}),
    CROSS_PIPELINE: frozenset({"external", "id"}),
}
OPTIONAL_FIELDS = frozenset({"note"})
#: 基线条目的两个字段必填：欠账必须写明归属修复线与摘除时机（隐性技术债务须带触发条件）。
BASELINE_FIELDS = ("owner", "remove_when")
#: 基线条目的身份段（V-D-01）：把条目钉在被豁免的那次读取上——方法一变，旧条目判
#: 「已失效」、新读取判「新增违规」，两侧都红。faces= 直读读面（逗号分隔）；readers=
#: 经共享库读取器链（逗号分隔）；id= 点查实参里的 id 键（逗号分隔）。faces 与 readers
#: 二选一；id 必须与 faces/readers 同现。
BASELINE_IDENTITY_FIELDS = ("faces", "readers", "id")
#: 未写身份段的遗留条目只覆盖这一形态：存量基线的历史唯一债形（全量聚合、无 id 键）。
#: 这是迁移语义而非豁免口子——任何其他读取即使条目在场也判新增，恒为保守方向（红）；
#: 下次 ``--init`` 重建即补齐显式身份段。
LEGACY_COVERABLE = ("pipeline-state.list",)
UNASSIGNED_OWNER = "未指派"
UNASSIGNED_REMOVE = "待调度方指派修复线（指派后改写为具体的入库事件）"
UNASSIGNED = f"owner={UNASSIGNED_OWNER} | remove_when={UNASSIGNED_REMOVE}"
#: 空泛理由词（任何自由文本字段命中即拒判）：豁免必须指得到入口、说得出外部数据。
VAGUE_WORDS = (
    "历史原因",
    "历史遗留",
    "后续优化",
    "以后优化",
    "待优化",
    "暂时",
    "临时",
    "存量",
    "一直如此",
    "以前就",
    "legacy",
    "TODO",
    "FIXME",
)
#: V-D-03：external= 的可判定锚点 = 至少一个真实符号/键名/表名形态的拉丁标识符（≥3 字符）。
#: 纯描述性中文理由（「架构需要」「父管道的运行快照」）没有可核对的对象，一律拒判。
_DECIDABLE_ANCHOR_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]{2,}")
#: V-D-02：类二豁免不得自述为本管道自身的数据——external 命中这些自指标记即拒判。
#: id 的真实来源（lineage.parent_* 等）由 V-D-03 的锚点要求点名；分析核追到的「取自投喂
#: state 同名键」事实在 --report 里披露供人审核对。
EXTERNAL_SELF_MARKERS = ("本管道", "该管道", "自身")
_BASELINE_HEADER = (
    "# 管道步骤插件存储读取调用点存量基线（双向棘轮：基线外新增=红，条目失效=红须同刀摘除）",
    "# 执法器 scripts/check_pipeline_step_io.py；行格式：",
    "#   <插件>:<文件>:<函数>#<序号> | <身份段> | owner=<归属修复线> | remove_when=<摘除时机>",
    "# 身份段把条目钉在被豁免的那次读取上（V-D-01）：faces=<读面[,读面…]> 或 readers=<读取器[,读取器…]>",
    "#   二选一，点查另加 id=<id键[,id键…]>。调用点的方法一变，旧条目判「已失效」、新读取判「新增违规」，",
    "#   两侧都红。未写身份段的遗留条目只覆盖 pipeline-state.list 且无 id 键的形态（存量债历史唯一形态），",
    "#   其余读取一律判新增；下次 --init 重建即补齐身份段。",
    "# 语义：步骤插件读本管道 state 只走 manifest state.reads 声明 + 引擎切片投喂；下列调用点待所属修复线",
    "#       改写为「声明 + 投喂」后同刀摘除。设计上合法的非每轮路径走豁免名单，不进本基线。",
    "# entries=<条数> 是摘要行（检查器校验与条数一致；基线总表据此取数）——改条目须同步，或以 --init 重建。",
)


@dataclass(frozen=True)
class Exemption:
    line: int
    key: str
    category: str
    fields: dict[str, str]


@dataclass
class Verdict:
    exit_code: int  # 0 通过 / 1 违规（新增、失效）/ 2 无法判定（fail-closed）
    lines: list[str]
    violations: list[Finding] = field(default_factory=list)
    exempted_keys: set[str] = field(default_factory=set)


class CommitFaceProvider:
    """提交面源供给（HEAD + git 索引）：复用 check_test_traceability 的提交面读取，不另立口径。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.index = ctt.git_index_files()  # None = 非 git 环境，退化为全量磁盘
        self.changes = ctt.git_face_changes() if self.index is not None else None
        self.dirs = {parent for rel in self.index or () for parent in _parents(rel)}

    def _tracked(self, rel: str) -> bool:
        return self.index is None or rel in self.index

    def exists(self, rel: str) -> bool:
        return self._tracked(rel) and (self.root / rel).is_file()

    def is_dir(self, rel: str) -> bool:
        return (self.root / rel).is_dir() and (self.index is None or rel in self.dirs)

    def read(self, rel: str) -> str:
        if not self._tracked(rel):
            raise FileNotFoundError(rel)
        return ctt.read_commit_face_text(self.root / rel, rel, self.changes)

    def list_files(self, dir_rel: str, suffix: str) -> list[str]:
        found: list[str] = []
        for current, dirs, files in os.walk(self.root / dir_rel):
            # tests 域是本闸的语义排除（扫描面 = 包内非测试代码）；依赖目录形态剪枝
            # 单源 gate_neighborhood.is_dependency_dir（.venv-hindsight 等第二 venv
            # 有 2.1 万个未跟踪 .py，不剪会把整棵依赖树走一遍 os.walk）。
            dirs[:] = [d for d in dirs if d != "tests" and not gn.is_dependency_dir(d)]
            found.extend(
                (Path(current) / name).relative_to(self.root).as_posix() for name in files if name.endswith(suffix)
            )
        return sorted(rel for rel in found if self._tracked(rel))


def _parents(rel: str) -> Iterable[str]:
    parts = rel.split("/")
    return ("/".join(parts[:depth]) for depth in range(1, len(parts)))


def _vague(value: str) -> bool:
    lowered = value.lower()
    return any(word.lower() in lowered for word in VAGUE_WORDS)


def _parse_fields(parts: list[str], allowed: Collection[str], where: str, problems: list[str]) -> dict[str, str]:
    """账本行的 ``name=value`` 字段段：未知字段、重复、空值、空泛理由都记问题，只收合法字段。"""
    fields: dict[str, str] = {}
    for part in parts:
        name, sep, value = part.partition("=")
        if not sep or not value.strip():
            problems.append(f"{where}：字段 {part!r} 须写成 name=value 且值非空")
        elif name not in allowed:
            problems.append(f"{where}：不接受字段 {name!r}（可用：{sorted(allowed)}）")
        elif name in fields:
            problems.append(f"{where}：字段 {name!r} 重复")
        elif _vague(value):
            problems.append(f"{where}：字段 {name} 的值 {value!r} 是空泛理由（须可判定）")
        else:
            fields[name] = value.strip()
    return fields


def _summary_problem(text: str, actual: int, name: str) -> str:
    """账本须有且只有一行 ``entries=<条数>`` 且与实际条数一致——基线总表（生成物）据此取数。"""
    declared = [int(m.group(1)) for raw in text.splitlines() if (m := re.fullmatch(r"entries=(\d+)", raw.strip()))]
    if len(declared) != 1:
        return f"{name}：须有且只有一行 entries=<条数> 摘要"
    if declared[0] != actual:
        return f"{name}：摘要行 entries={declared[0]} 与实际条数 {actual} 不一致（改条目须同步摘要行；基线可用 --init 重建）"
    return ""


def parse_exemptions(text: str) -> tuple[list[Exemption], list[str]]:
    """逐行解析豁免名单；任何格式问题都拒判（返回问题清单）。"""
    exemptions: list[Exemption] = []
    problems: list[str] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#") or re.fullmatch(r"entries=\d+", line):
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 3:
            problems.append(f"豁免名单第 {number} 行：至少要有「调用点键 | 类别 | 字段」三段")
            continue
        key, category, *rest = parts
        where = f"豁免名单第 {number} 行"
        if category not in CATEGORY_FIELDS:
            problems.append(f"{where}：类别 {category!r} 非法（只能是 {sorted(CATEGORY_FIELDS)}）")
            continue
        fields = _parse_fields(rest, CATEGORY_FIELDS[category] | OPTIONAL_FIELDS, where, problems)
        if missing := CATEGORY_FIELDS[category] - fields.keys():
            problems.append(f"{where}：类 {category} 缺必填字段 {sorted(missing)}")
        if ":" not in key:
            problems.append(f"{where}：调用点键 {key!r} 须为 <插件>:<文件>:<函数>[#<序号>]")
        exemptions.append(Exemption(number, key, category, fields))
    if not problems and (summary := _summary_problem(text, len(exemptions), "豁免名单")):
        problems.append(summary)
    return exemptions, problems


def parse_baseline(text: str) -> tuple[dict[str, dict[str, str]], list[str]]:
    """基线：调用点键 → 字段表（owner/remove_when 必填 + 可选身份段 faces/readers/id）。

    身份段字段间互斥与依存在这里校验（faces 与 readers 同现、id 落单都是格式问题，
    exit 2）；「值本身是否与调用点一致」由 :func:`_covers_identity` 在判定期比对。
    """
    entries: dict[str, dict[str, str]] = {}
    problems: list[str] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#") or re.fullmatch(r"entries=\d+", line):
            continue
        key, sep, tail = (part.strip() for part in line.partition("|"))
        where = f"基线第 {number} 行"
        fields = (
            _parse_fields(
                [part.strip() for part in tail.split("|")],
                (*BASELINE_FIELDS, *BASELINE_IDENTITY_FIELDS),
                where,
                problems,
            )
            if sep
            else {}
        )
        if not sep:
            problems.append(f"{where}：须写成 <调用点键> | <身份段> | owner=<归属修复线> | remove_when=<摘除时机>")
        if missing := [name for name in BASELINE_FIELDS if name not in fields]:
            problems.append(f"{where}：缺必填字段 {missing}")
        if "faces" in fields and "readers" in fields:
            problems.append(f"{where}：faces= 与 readers= 二选一（直读读面与读取器链不同现）")
        if ("faces" in fields) != ("readers" in fields):
            if "id" in fields and "faces" not in fields:
                problems.append(f"{where}：id= 只随 faces=/readers= 的身份段出现（遗留形态无 id 键）")
        elif "id" in fields:
            problems.append(f"{where}：id= 只随 faces=/readers= 的身份段出现（遗留形态无 id 键）")
        if key in entries:
            problems.append(f"{where}：调用点键 {key!r} 重复")
        entries[key] = fields
    if not problems and (summary := _summary_problem(text, len(entries), "基线")):
        problems.append(summary)
    return entries, problems


def _covers_identity(entry_fields: dict[str, str], finding: Finding) -> bool:
    """条目是否覆盖这次读取：身份段与调用点身份逐一比对；遗留条目只覆盖历史唯一债形。"""
    if "faces" in entry_fields or "readers" in entry_fields:
        if "faces" in entry_fields and set(entry_fields["faces"].split(",")) != set(finding.faces):
            return False
        if "readers" in entry_fields and set(entry_fields["readers"].split(",")) != set(finding.readers):
            return False
        entry_ids = set(entry_fields["id"].split(",")) if "id" in entry_fields else set()
        return entry_ids == set(finding.id_keys)
    # 遗留条目（未写身份段）：只覆盖存量债的历史唯一形态（全量聚合、无 id 键）——
    # 「把全量聚合优化成点查」「换成整表读」等任何改写都不再被旧条目盖住，恒判新增。
    return tuple(finding.faces) == LEGACY_COVERABLE and not finding.id_keys


def _matches(finding: Finding, key: str) -> bool:
    """函数级键覆盖该函数全部调用点；带 #序号 的键只对应一个调用点。"""
    return key in {finding.key, finding.func_key}


def _claim_problem(exemption: Exemption, finding: Finding) -> str | None:
    where = f"豁免名单第 {exemption.line} 行（{finding.key}）"
    if exemption.category == NON_ROUND:
        if finding.per_round:
            return f"{where}：调用点每轮可达，不能申请类一豁免（非每轮执行路径）"
        entry = exemption.fields.get("entry", "")
        if entry not in finding.entries:
            return f"{where}：入口 {entry!r} 不是能到达该调用点的已注册非每轮入口（可达入口：{list(finding.entries)}）"
        return None
    if finding.kind != "direct":
        return f"{where}：类二豁免只认直接 capability 调用点（经注入链/共享库的间接读取须先改写为显式点查）"
    if set(finding.faces) & FULL_SCAN_METHODS:
        return f"{where}：{sorted(finding.faces)} 是无参全量聚合，不具备「按 id 点查」资格"
    id_key = exemption.fields.get("id")
    if id_key not in finding.id_keys:
        return f"{where}：调用点实参里没有 id 键 {id_key!r}（实参 id 键：{list(finding.id_keys)}）"
    external = exemption.fields.get("external", "")
    if any(marker in external for marker in EXTERNAL_SELF_MARKERS):
        return (
            f"{where}：external={external!r} 自述为本管道自身的数据——类二豁免只用于「本管道以外」的读取"
            "（V-D-02：本管道数据只走投喂；跨管道须用 lineage.parent_* 等父链键并在 external 里如实点名）"
        )
    if not _DECIDABLE_ANCHOR_RE.search(external):
        return (
            f"{where}：external={external!r} 没有可判定的锚点（须点名真实存在的符号/键名/表名，如 "
            "pipeline_runs / task.ws_meta / pipeline-state.list）——纯描述性理由拒判（V-D-03）"
        )
    return None


def apply_exemptions(exemptions: list[Exemption], findings: list[Finding]) -> tuple[set[str], list[str], list[str]]:
    """返回 (被豁免的调用点键, 声明无效问题, 已失效条目)。"""
    covered: set[str] = set()
    invalid: list[str] = []
    stale: list[str] = []
    for exemption in exemptions:
        matched = [finding for finding in findings if _matches(finding, exemption.key)]
        if not matched:
            stale.append(f"豁免名单第 {exemption.line} 行：{exemption.key} 对应的调用点不存在（已消除须同刀摘除）")
            continue
        invalid.extend(problem for finding in matched if (problem := _claim_problem(exemption, finding)) is not None)
        covered.update(finding.key for finding in matched)
    return covered, invalid, stale


def baseline_notes(text: str) -> list[str]:
    """基线里手写的注释行（固定表头之外）：摘除指引之类的人话，重建时原样保留。"""
    header = set(_BASELINE_HEADER)
    return [line for raw in text.splitlines() if (line := raw.strip()).startswith("#") and line not in header]


def render_baseline(
    violations: Iterable[Finding], previous: dict[str, dict[str, str]], notes: Iterable[str] = ()
) -> str:
    """以实测重建基线文本：固定表头 + 手写注释 + 摘要行；条目按键排序、带显式身份段。

    已有条目保留原 owner/remove_when；新条目记「未指派」。
    """
    by_key = {finding.key: finding for finding in violations}
    keys = sorted(by_key.keys())
    lines = [*_BASELINE_HEADER, *notes, f"entries={len(keys)}"]
    for key in keys:
        prev = previous.get(key, {})
        owner = prev.get("owner", UNASSIGNED_OWNER)
        remove_when = prev.get("remove_when", UNASSIGNED_REMOVE)
        lines.append(" | ".join([key, *_identity_fields(by_key[key]), f"owner={owner}", f"remove_when={remove_when}"]))
    return "\n".join([*lines, ""])


def _describe(finding: Finding) -> str:
    what = ",".join(finding.faces) if finding.faces else "经共享库读取器 " + ",".join(finding.readers)
    return f"[{'每轮可达' if finding.per_round else '非每轮'}] {what}"


def _identity_fields(finding: Finding) -> list[str]:
    """调用点的身份段（基线行 / 重建用）：faces= 或 readers=，点查另加 id=。"""
    if finding.faces:
        identity = [f"faces={','.join(sorted(finding.faces))}"]
    elif finding.readers:
        identity = [f"readers={','.join(finding.readers)}"]
    else:
        identity = []
    if finding.id_keys:
        identity.append(f"id={','.join(sorted(finding.id_keys))}")
    return identity


def evaluate(result: AnalysisResult, exemptions_text: str, baseline_text: str) -> Verdict:
    """纯判定：分析事实 + 豁免文本 + 基线文本 → 退出码与输出行（不碰文件系统）。"""
    if result.errors:
        return Verdict(
            2,
            [
                "pipeline-step-io 闸：存在解析不了的结构，无法判定（fail-closed）：",
                *[f"  - {e}" for e in result.errors],
            ],
        )
    exemptions, problems = parse_exemptions(exemptions_text)
    attributions, baseline_problems = parse_baseline(baseline_text)
    if problems or baseline_problems:  # 格式即拒判：不拿残缺的声明去套调用点
        return Verdict(
            2,
            [
                "pipeline-step-io 闸：豁免名单 / 基线无效，拒判：",
                *[f"  - {p}" for p in [*problems, *baseline_problems]],
            ],
        )
    exempted, invalid, stale_exemptions = apply_exemptions(exemptions, result.findings)
    if invalid:
        return Verdict(2, ["pipeline-step-io 闸：豁免声明不成立，拒判：", *[f"  - {p}" for p in invalid]])
    baseline_covered: set[str] = set()
    covered_entries: set[str] = set()
    for finding in result.findings:
        for entry_key, fields in attributions.items():
            if _matches(finding, entry_key) and _covers_identity(fields, finding):
                baseline_covered.add(finding.key)
                covered_entries.add(entry_key)
    violations = [finding for finding in result.findings if finding.key not in exempted]  # 债面（基线 + 未登记）
    by_key = {finding.key: finding for finding in violations}
    new = sorted(key for key in by_key if key not in baseline_covered)  # 新增违规 = 未被豁免也未被基线覆盖
    stale = sorted(attributions.keys() - covered_entries)
    lines: list[str] = []
    if new:
        lines.append(
            "pipeline-step-io 闸：发现基线外新增存储读取调用点（本管道 state 须经 state.reads 声明由引擎投喂，不得自行读存储）："
        )
        for key in new:
            note = (
                "（该位置已有基线条目但读取身份不符——旧条目已判失效，新读取按现状重新登记）"
                if key in attributions
                else ""
            )
            lines.append(f"  + {key} {_describe(by_key[key])}{note}")
    if stale:
        lines.append("pipeline-step-io 闸：基线条目已失效（调用点已消除或读取身份不符——须同刀摘除/重建，防基线腐化）：")
        lines.extend(f"  - {key}" for key in stale)
    if stale_exemptions:
        lines.append("pipeline-step-io 闸：豁免条目已失效（须同刀摘除）：")
        lines.extend(f"  - {entry}" for entry in stale_exemptions)
    if lines:
        return Verdict(1, lines, violations, exempted)
    summary = (
        f"pipeline-step-io 闸通过（步骤提供方 {len(result.scanned)} 个：存储读取调用点 {len(result.findings)} 处 = "
        f"豁免 {len(exempted)} 处 + 基线 {len(violations)} 处；native 未覆盖 {len(result.uncovered)} 个）。"
    )
    return Verdict(0, [summary], violations, exempted)


def render_report(result: AnalysisResult) -> list[str]:
    """逐插件审计表：调用点、每轮可达性、可达入口，以及分析宇宙外的盲区披露。"""
    lines = ["== pipeline-step-io 审计表 =="]
    for plugin in result.scanned:
        lines.append(f"{plugin}: 每轮根 {result.roots.get(plugin, [])}")
        for finding in (f for f in result.findings if f.plugin == plugin):
            self_note = f"（{','.join(finding.self_sourced)} 取自本管道 state 同名键）" if finding.self_sourced else ""
            lines.append(
                f"    {finding.key} {_describe(finding)}；可达非每轮入口 {list(finding.entries)}；"
                f"id 键 {list(finding.id_keys)}{self_note}"
            )
        for service in result.service_calls.get(plugin, []):
            lines.append(f"    [盲区·进程内服务] {service}")
        for call in result.ns_calls.get(plugin, []):
            lines.append(f"    [清单外命名空间] {call}")
        for imported in result.external_imports.get(plugin, []):
            lines.append(f"    [盲区·未分析 import] {imported}")
    lines.extend(f"{plugin}: 未覆盖——{reason}" for plugin, reason in result.uncovered.items())
    return lines


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="管道步骤插件存储读取机械闸")
    parser.add_argument("--report", action="store_true", help="追加逐插件审计表与盲区披露")
    parser.add_argument("--init", action="store_true", help="以实测重建基线（保留已有归属；须单独 commit 留归因）")
    ns = parser.parse_args(argv)
    try:
        result = psa.analyze(CommitFaceProvider(ROOT), parse_kernel_table())
    except TruthDriftError as exc:
        print(f"pipeline-step-io 闸：{exc}", file=sys.stderr)
        return 2
    exemptions_text = EXEMPTIONS_PATH.read_text(encoding="utf-8") if EXEMPTIONS_PATH.is_file() else ""
    baseline_text = BASELINE_PATH.read_text(encoding="utf-8") if BASELINE_PATH.is_file() else ""
    if ns.init:
        return _write_baseline(result, exemptions_text, baseline_text)
    verdict = evaluate(result, exemptions_text, baseline_text)
    for line in verdict.lines:
        print(line, file=sys.stderr if verdict.exit_code else sys.stdout)
    if ns.report:
        print("\n".join(render_report(result)))
    return verdict.exit_code


def _write_baseline(result: AnalysisResult, exemptions_text: str, baseline_text: str) -> int:
    """重建基线；无法判定（解析失败 / 豁免无效 / 旧基线残缺）时拒绝重建——不把判定不了的状态签收进账本。

    旧基线文件缺失或为空视为首次建立（没有可保留的归属），不算残缺。
    """
    exemptions, problems = parse_exemptions(exemptions_text)
    previous, previous_problems = parse_baseline(baseline_text)
    covered, invalid, _ = apply_exemptions(exemptions, result.findings)
    if not baseline_text.strip():
        previous_problems = []
    problems = [*result.errors, *problems, *previous_problems, *invalid]
    if problems:
        print(
            "\n".join(["pipeline-step-io 闸：无法判定，拒绝重建基线：", *[f"  - {p}" for p in problems]]),
            file=sys.stderr,
        )
        return 2
    violations = [finding for finding in result.findings if finding.key not in covered]
    notes = baseline_notes(baseline_text) if baseline_text.strip() else []
    BASELINE_PATH.write_text(render_baseline(violations, previous, notes), encoding="utf-8", newline="\n")
    print(f"pipeline-step-io 闸：基线已重建（{len(violations)} 条；已有归属保留，新条目记「未指派」）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
