#!/usr/bin/env python3
"""管道步骤插件「存储读取」静态分析核——scripts/check_pipeline_step_io.py 的判定引擎。

判定口径（用户裁定 2026-11-25，ADR docs/decisions/2026-11-25-pipeline-step-io-on-demand-gate.md）：
管道步骤插件读「本管道」state 的唯一合法路径 = manifest ``state.reads`` 声明 + 引擎
切片投喂；步骤插件包内非测试代码凡经 capability / 存储读管道 state——无参全量聚合
或带 id 的点查——都是存储读取调用点。违规定性与豁免归类由入口脚本裁决，本模块只
回答三个事实：

1. **哪些调用点会触发存储读取**。三种连通形态同权：直接 capability 调用；调用 SDK /
   共享库里的读取函数；经注入链间接读取（读取器函数经 setter 写入模块全局/属性槽，
   再经 getter / 参数 / 局部别名 / 回调对象被调用）。包内中转调用点（读取器就定义在
   本包）不单列，存储读取事实落在链尾的直接调用点上。
2. **调用点是否每轮可达**。从 manifest 步骤入口（每轮根，映射规则同内核
   ``build_step_service_index``：步骤名 == 插件 id → invoke_entry 处理函数，异名步骤 →
   ``@plugin.step`` 处理函数）沿调用图可达即每轮路径——「读取器定义在 on_load 里、却
   每轮被调用」因此仍判每轮；不可达时给出能到达它的已注册非每轮入口（生命周期钩子 /
   tool handler），供豁免条目机械校验。
3. **解析不了的结构**（E1–E8）一律报错，不静默跳过：命名空间或方法名无法归约为字面量、
   来源不明的句柄上调读方法、读属性多义的方法名、动态访问存储读面字面量、有调用点
   却定位不到每轮根、源不可解析、规模/收敛越界。

存储读面 = 内核内建服务表（``KERNEL_PROVIDED_SERVICES``）里读写内核持久存储的命名
空间；读方法集合 = 表内方法 − 写方法（表为真源：新增方法默认按读处理）。内存寄存器
（transient）、领域服务（memory）、指标读面（metrics-admin）与进程内服务对象
（``ctx.get_service``）不在读面清单内，后者与「其他插件模块的 import」一并记为盲区
供报表披露。
"""

from __future__ import annotations

import ast
import sys
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from pipeline_step_io_index import (  # noqa: E402
    SDK_ROOT,
    SHARED_DIR,
    FuncInfo,
    MemorySourceProvider,
    SourceIndex,
    SourceProvider,
    Val,
    arg_exprs,
    assignments_of,
    is_test_rel,
)

K = TypeVar("K")

MAX_SCANS_PER_FUNC = 80
#: 存储读面 → 写方法集。读方法 = 内核服务表内该面方法 − 写方法（新方法默认按读）。
KERNEL_STORAGE_WRITES: dict[str, frozenset[str]] = {
    "pipeline-state": frozenset({"update"}),
    "pipeline-runs": frozenset(),
    "pipeline-summaries": frozenset({"save", "update"}),
    "traces": frozenset(),
    "messages": frozenset(),
    "service-registry": frozenset(),
    "execution-records": frozenset({"append", "delete_by_session"}),
    "db-read": frozenset({"faces"}),
    "db-admin": frozenset({"table_insert", "table_update_row", "table_delete_row", "execute", "clear_execution_data"}),
    "user-admin": frozenset({"update_role", "update_tenant", "delete_user"}),
}
#: 内核实现为无参全量聚合的方法（capability_router.rs ``handle_pipeline_state_list``）：
#: 实参再像点查也不具备「按 id 点查」资格。
FULL_SCAN_METHODS = frozenset({"pipeline-state.list"})
#: 「按 id 点查」认可的 id 键（闭合集；扩展须随 ADR 同批）。
ID_KEYS = frozenset(
    {"pipeline_id", "task_id", "run_id", "thread_id", "session_id", "parent_pipeline_id", "parent_task_id"}
)
#: 接收者类型未知时不做按名解析的方法名：容器/IO/协议通用名，命中宇宙内同名方法纯属巧合。
_LOOSE_STOP = frozenset(
    {
        "__init__", "__call__", "__enter__", "__exit__", "__getitem__", "__iter__", "__len__", "__str__", "__repr__",
        "get", "items", "keys", "values", "append", "extend", "pop", "update", "copy", "add", "discard", "clear", "set",
        "execute", "read", "write", "close", "open", "seek", "flush", "send", "recv", "wait", "poll", "acquire", "release",
        "format", "join", "split", "strip", "replace", "startswith", "endswith", "lower", "upper", "encode", "decode",
        "match", "search", "findall", "group", "dump", "dumps", "load", "loads", "exists", "mkdir", "unlink", "rename",
        "resolve", "is_file", "is_dir", "stat", "kill", "terminate", "communicate", "info", "debug", "warning", "error",
    }
)  # fmt: skip
Slot = tuple[str, ...]
EXT: Val = ("ext", "")  # 宇宙外对象（标准库/三方/其他插件实例）：其属性不在分析宇宙内


class TruthDriftError(RuntimeError):
    """内核服务表缺少存储读面：读面清单与内核真源漂移，检查器须同步。"""


@dataclass(frozen=True)
class Vals:
    """表达式可能取到的值：('func', 函数id) / ('cap', 命名空间) / ('capcall', 命名空间) /
    ('inst', 类id) / ('class', 类id) / ('mod', 模块路径) / ('root', 顶层模块名) / ('ext', '')。"""

    items: frozenset[Val] = frozenset()
    deps: frozenset[str] = frozenset()
    ambig: bool = False
    loose: bool = False


@dataclass
class Site:
    key: tuple[str, int, int, str]
    func: str
    line: int
    col: int
    kind: str  # direct | call | arg
    id_keys: frozenset[str] = frozenset()
    id_sources: dict[str, str] = field(default_factory=dict)  # id 键 → 取值来源键（来自投喂 state 时记录）
    readers: set[str] = field(default_factory=set)  # 触发读取的读取器函数
    conduits: set[str] = field(default_factory=set)  # arg 类：接收读取器并代为调用的被调方
    deps: set[str] = field(default_factory=set)
    faces: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Finding:
    """包内一个存储读取调用点（入报表/基线/豁免的最小单元）。"""

    plugin: str
    file: str
    qualname: str
    ordinal: int
    key: str
    line: int
    kind: str
    faces: tuple[str, ...]
    readers: tuple[str, ...]
    per_round: bool
    roots: tuple[str, ...]
    entries: tuple[str, ...]
    id_keys: tuple[str, ...]
    self_sourced: tuple[str, ...] = ()  # id 键取自投喂 state 的同名键 = 本管道自己的行（V-D-02）

    @property
    def func_key(self) -> str:
        return f"{self.plugin}:{self.file}:{self.qualname}"


@dataclass
class AnalysisResult:
    findings: list[Finding]
    errors: list[str]
    scanned: list[str]
    uncovered: dict[str, str]
    services_used: dict[str, list[str]]
    service_calls: dict[str, list[str]]
    ns_calls: dict[str, list[str]]
    external_imports: dict[str, list[str]]
    roots: dict[str, list[str]]
    root_problems: dict[str, list[str]]

    def finding(self, key: str) -> Finding | None:
        return next((f for f in self.findings if f.key == key), None)


def _merge(*values: Vals) -> Vals:
    return Vals(
        frozenset().union(*(v.items for v in values)),
        frozenset().union(*(v.deps for v in values)),
        any(v.ambig for v in values),
        any(v.loose for v in values),
    )


def _id_key_values(params: ast.expr | None) -> dict[str, ast.expr | None]:
    """点查实参字典里 id 键 → 值表达式（非字典或非字面键不认）。"""
    if not isinstance(params, ast.Dict):
        return {}
    return {
        key.value: value
        for key, value in zip(params.keys, params.values, strict=True)
        if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value in ID_KEYS
    }


def _id_keys_of(params: ast.expr | None) -> frozenset[str]:
    return frozenset(_id_key_values(params))


@dataclass
class _ReachCtx:
    """定稿期的可达性上下文：每轮根 / 非每轮入口各自能到达的函数集合。"""

    roots: dict[str, list[str]]
    root_reach: dict[str, frozenset[str]]
    per_round: frozenset[str]
    entries: dict[str, dict[str, str]]
    entry_reach: dict[str, frozenset[str]]
    root_problems: dict[str, list[str]]


class StepIoAnalyzer:
    """值流不动点（工作表算法）+ 每轮可达；输入 SourceIndex 与内核服务表，输出事实。"""

    def __init__(self, index: SourceIndex, kernel_services: dict[str, set[str]]) -> None:
        missing = sorted(ns for ns in KERNEL_STORAGE_WRITES if ns not in kernel_services)
        if missing:
            raise TruthDriftError(f"内核服务表缺少存储读面 {missing}（读面清单与 registry.rs 漂移）")
        self.index = index
        self.kernel = {ns: set(methods) for ns, methods in kernel_services.items()}
        self.read_methods = {ns: frozenset(self.kernel[ns] - writes) for ns, writes in KERNEL_STORAGE_WRITES.items()}
        self.read_method_names = frozenset().union(*self.read_methods.values())
        # 读面字面量全库：命名空间、读方法名、以及 <命名空间>.<方法> 全写形式
        self.face_literals = (
            frozenset(self.read_methods)
            | self.read_method_names
            | {f"{ns}.{method}" for ns, methods in self.read_methods.items() for method in methods}
        )
        # 只能是读面标识、不会与 state 键同形的字面量（带连字符的命名空间 + 带点方法名）
        self.hard_face_literals = {lit for lit in self.face_literals if "-" in lit or "." in lit}
        # 值流事实（只增不减）
        self.param_f: dict[tuple[str, str], set[Val]] = {}
        self.default_f: dict[tuple[str, str], set[Val]] = {}
        self.local_f: dict[tuple[str, str], set[Val]] = {}
        self.slot_f: dict[Slot, set[Val]] = {}
        self.ret_f: dict[str, set[Val]] = {}
        self.ret_dep: dict[str, set[str]] = {}
        self.explicit_args: set[tuple[str, str]] = set()
        self.edges: dict[str, set[str]] = {}
        self.callers: dict[str, set[str]] = {}
        self.slot_readers: dict[Slot, set[str]] = {}
        self.sites: dict[tuple[str, int, int, str], Site] = {}
        self.rdr: set[str] = set()
        self.crp: dict[str, set[str]] = {}
        self.ns_calls: dict[tuple[str, str], set[str]] = {}
        self.ambig_calls: list[tuple[FuncInfo, ast.Call, frozenset[str]]] = []
        self.errors: set[str] = set()
        self._final = False
        self._scans = 0
        self._scan_changed = False
        self._own_changed = False
        self.sites_by_func: dict[str, list[Site]] = {}
        self.service_calls: dict[tuple[str, str], set[str]] = {}
        self._dirty: set[str] = set()
        self._dirty_slots: set[Slot] = set()
        self._str_memo: dict[tuple[str, int], frozenset[str] | None] = {}
        self._local_str_memo: dict[tuple[str, str], frozenset[str] | None] = {}
        self._annot_cache: dict[tuple[str, str], frozenset[Val]] = {}

    def run(self) -> AnalysisResult:
        self._solve()
        return self._finalize()

    @staticmethod
    def _grow(table: dict[K, set[Val]], key: K, items: Iterable[Val]) -> bool:
        """并集式增长；返回是否有新增（无新增 = 事实未变，工作表不重扫）。"""
        bucket = table.setdefault(key, set())
        before = len(bucket)
        bucket.update(items)
        return len(bucket) != before

    # ── 字面量表（命名空间 / 方法名归约）──────────────────────────────
    def strvals(self, expr: ast.expr, scope: FuncInfo) -> frozenset[str] | None:
        """表达式可能取到的字符串集合；None = 无法归约（动态）。"""
        key = (scope.id, id(expr))
        if key not in self._str_memo:
            self._str_memo[key] = None  # 自引用守卫：求值中的名按未知处理
            self._str_memo[key] = self._strvals(expr, scope)
        return self._str_memo[key]

    def _strvals(self, expr: ast.expr, scope: FuncInfo) -> frozenset[str] | None:
        if isinstance(expr, ast.Constant):
            return frozenset({expr.value}) if isinstance(expr.value, str) else frozenset()
        if isinstance(expr, ast.Name):
            return self._str_name(expr.id, scope)
        if isinstance(expr, ast.Attribute):
            for path in self.index.module_paths_of(expr.value, scope.module):
                found = self._const_str(path, expr.attr)
                if found is not None:
                    return found
            return None
        if isinstance(expr, ast.IfExp):
            left, right = self.strvals(expr.body, scope), self.strvals(expr.orelse, scope)
            return None if left is None or right is None else left | right
        return None

    def _str_name(self, name: str, scope: FuncInfo) -> frozenset[str] | None:
        current: FuncInfo | None = scope
        while current is not None and not current.is_module:
            if name in current.local_names and name not in current.global_names:
                return self._local_str(current, name)
            if name in current.param_set:
                return self._param_str(current, name)
            current = self.funcs.get(current.parent) if current.parent else None
        info = self.index.modules[scope.module]
        if name in info.assigns:
            return self._union_str(info.assigns[name], info.init_id)
        return frozenset() if name in info.table else None

    def _const_str(self, path: str, name: str) -> frozenset[str] | None:
        info = self.index.modules.get(path)
        return self._union_str(info.assigns[name], info.init_id) if info is not None and name in info.assigns else None

    def _union_str(self, exprs: list[ast.expr], scope_id: str) -> frozenset[str] | None:
        out: set[str] = set()
        for expr in exprs:
            vals = self.strvals(expr, self.funcs[scope_id])
            if vals is None:
                return None
            out |= vals
        return frozenset(out)

    def _local_str(self, fi: FuncInfo, name: str) -> frozenset[str] | None:
        """函数内某名所有赋值的字符串值并集（含 for 元组解包逐元素投影）；任一来源未知即未知。"""
        memo_key = (fi.id, name)
        if memo_key not in self._local_str_memo:
            self._local_str_memo[memo_key] = None  # 自引用守卫
            out: set[str] = set()
            unknown = False
            for node in fi.nodes:
                for value in assignments_of(node, name):
                    vals = None if value is None else self.strvals(value, fi)
                    unknown = unknown or vals is None
                    out |= vals or frozenset()
            self._local_str_memo[memo_key] = None if unknown else frozenset(out)
        return self._local_str_memo[memo_key]

    def _param_str(self, fi: FuncInfo, name: str) -> frozenset[str] | None:
        """参数的字面量来源只有「默认值且所有已知调用点都未显式传参」（闭包式默认值绑定）。"""
        if (fi.id, name) in self.explicit_args or name not in fi.defaults:
            return None
        scope = self.funcs.get(fi.parent) if fi.parent else None
        return self.strvals(fi.defaults[name], scope or self.index.funcs[self.index.modules[fi.module].init_id])

    @property
    def funcs(self) -> dict[str, FuncInfo]:
        return self.index.funcs

    # ── 值求值 ────────────────────────────────────────────────────────
    def _eval(self, expr: ast.expr, fi: FuncInfo) -> Vals:
        if isinstance(expr, ast.Name):
            return self._eval_name(expr.id, fi)
        if isinstance(expr, ast.Attribute):
            return self._attr_values(expr.value, expr.attr, fi, expr.lineno)
        if isinstance(expr, ast.Call):
            return self._handle_call(fi, expr)
        if isinstance(expr, ast.Lambda):
            return Vals(frozenset({("func", self.index.lambda_ids[id(expr)])}))
        if isinstance(expr, ast.IfExp):
            return _merge(self._eval(expr.body, fi), self._eval(expr.orelse, fi))
        if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
            return _merge(*(self._eval(elt, fi) for elt in expr.elts))
        if isinstance(expr, ast.BoolOp):
            return _merge(*(self._eval(value, fi) for value in expr.values))
        if isinstance(expr, (ast.Subscript, ast.Starred, ast.Await)):
            return self._eval(expr.value, fi)
        if isinstance(expr, ast.NamedExpr):
            value = self._eval(expr.value, fi)
            self._store(fi, expr.target, value)
            return value
        return Vals()

    def _eval_name(self, name: str, fi: FuncInfo) -> Vals:
        scope: FuncInfo | None = fi
        binding: tuple | None = None
        while scope is not None and not scope.is_module:
            if name in scope.nested:
                return Vals(frozenset({("func", scope.nested[name])}))
            if name in scope.nested_classes:
                return Vals(frozenset({("class", scope.nested_classes[name])}))
            if name in scope.local_table:  # 函数内 import 遮蔽模块级同名绑定
                binding = scope.local_table[name]
                break
            scope = self.funcs.get(scope.parent) if scope.parent else None
        items = self.index.binding_vals(binding or self.index.modules[fi.module].table.get(name))
        global_slot: Slot = ("g", fi.module, name)
        if fi.is_module:
            return Vals(frozenset(items | self.slot_f.get(global_slot, set())))
        deps: set[str] = set()
        if name in fi.param_set:
            items.update(self.param_f.get((fi.id, name), set()))
            items.update(self.default_f.get((fi.id, name), set()))
            items.update(self._annot_base(fi, name))
            deps.add(name)
        local = name in fi.local_names and name not in fi.global_names
        if not local:
            items |= self._read_slot(global_slot, fi)
        elif name in fi.nonlocal_names and fi.parent:
            items |= self.local_f.get((fi.parent, name), set())
        else:
            items |= self.local_f.get((fi.id, name), set())
        return Vals(frozenset(items), frozenset(deps))

    def _local_binding(self, fi: FuncInfo, name: str) -> tuple | None:
        """函数内 import 绑定的名字（沿词法作用域链向 外层找）。"""
        scope: FuncInfo | None = fi
        while scope is not None and not scope.is_module:
            if name in scope.local_table:
                return scope.local_table[name]
            scope = self.funcs.get(scope.parent) if scope.parent else None
        return None

    def _note_service_call(self, fi: FuncInfo, services: set[str], method: str, line: int) -> None:
        """进程内服务对象上的方法调用：记入盲区台账（供报表披露），不参与读判定。"""
        plugin = self.index.plugin_dir(fi.module)
        if plugin is not None:
            where = f"{fi.module.rsplit('/', 1)[1]}:{line}"
            for service in services:
                self.service_calls.setdefault((plugin, f"{service}.{method}"), set()).add(where)

    def _read_slot(self, slot: Slot, fi: FuncInfo) -> set[Val]:
        self.slot_readers.setdefault(slot, set()).add(fi.id)
        return self.slot_f.get(slot, set())

    def _annot_base(self, fi: FuncInfo, name: str) -> frozenset[Val]:
        """参数注解给出的类型事实：宇宙内类 → 实例；其余具体类型 → 宇宙外；Any → 未知。"""
        key = (fi.id, name)
        if key not in self._annot_cache:
            annotation = fi.annots.get(name)
            self._annot_cache[key] = frozenset() if annotation is None else self._annot_vals(annotation, fi)
        return self._annot_cache[key]

    def _annot_vals(self, expr: ast.expr, fi: FuncInfo) -> frozenset[Val]:
        if isinstance(expr, ast.Constant):
            return frozenset()
        if isinstance(expr, ast.BinOp):
            return self._annot_vals(expr.left, fi) | self._annot_vals(expr.right, fi)
        if isinstance(expr, ast.Subscript):
            if isinstance(expr.value, ast.Name) and expr.value.id in {"Optional", "Union"}:
                members = expr.slice.elts if isinstance(expr.slice, ast.Tuple) else [expr.slice]
                return frozenset().union(*(self._annot_vals(member, fi) for member in members))
            return self._annot_vals(expr.value, fi)
        root = expr
        while isinstance(root, ast.Attribute):
            root = root.value
        if isinstance(root, ast.Name) and root.id in {"Any", "object"}:
            return frozenset()
        class_id = self.index.resolve_class(expr, fi.module)
        return frozenset({("inst", class_id)}) if class_id else frozenset({EXT})

    def _attr_values(self, base: ast.expr, name: str, fi: FuncInfo, line: int = 0) -> Vals:
        """``base.name`` 的值：self/super 的方法解析 → 模块符号 → 已类型化对象 → 按名兜底。"""
        if isinstance(base, ast.Name) and fi.class_id is not None and base.id in {"self", "cls"}:
            method = self.index.mro_lookup(fi.class_id, name)
            if method is not None:
                return Vals(frozenset({("func", method)}))
            return Vals(frozenset(self._read_slot(("a", fi.class_id, name), fi)))
        if (
            isinstance(base, ast.Call)
            and isinstance(base.func, ast.Name)
            and base.func.id == "super"
            and fi.class_id is not None
        ):
            for base_id in self.index.classes[fi.class_id].base_ids:
                method = self.index.mro_lookup(base_id, name)
                if method is not None:
                    return Vals(frozenset({("func", method)}))
            return Vals()
        local = self._local_binding(fi, base.id) if isinstance(base, ast.Name) else None
        if local is not None and local[0] == "mod":
            found = self.index.binding_vals(self.index.resolve_symbol(local[1], name))
            if found:
                return Vals(frozenset(found))
        for path in self.index.module_paths_of(base, fi.module):
            found = self.index.binding_vals(self.index.resolve_symbol(path, name))
            if found:
                return Vals(frozenset(found))
        base_vals = self._eval(base, fi)
        services = {v[1] for v in base_vals.items if v[0] == "svc"}
        if services:
            self._note_service_call(fi, services, name, line)
            return Vals()
        caps = {v[1] for v in base_vals.items if v[0] == "cap"}
        if caps and name == "call":
            # 能力句柄的 call 方法被取引用（f = handle.call）：值携带命名空间，
            # 后续对 f 的调用按直接 capability 调用判定（V-D-06，别名连通）。
            return Vals(frozenset({("capcall", ns) for ns in caps}))
        typed = {v[1] for v in base_vals.items if v[0] in {"inst", "class"}}
        if typed:
            methods = {m for m in (self.index.mro_lookup(c, name) for c in typed) if m is not None}
            if methods:
                return Vals(frozenset({("func", m) for m in methods}), base_vals.deps)
            slots = frozenset().union(*(self._read_slot(("a", c, name), fi) for c in typed))
            return Vals(slots, base_vals.deps)
        if base_vals.items or name in _LOOSE_STOP:
            return Vals()
        candidates = self.index.methods_by_name.get(name, set())
        return Vals(frozenset({("func", c) for c in candidates}), frozenset(), len(candidates) > 1, bool(candidates))

    # ── 作用域扫描（单次）─────────────────────────────────────────────
    def _scan_scope(self, fi: FuncInfo) -> None:
        for node in fi.nodes:
            if isinstance(node, ast.Call):
                self._dynamic_check(fi, node)
                self._handle_call(fi, node)
            elif isinstance(node, ast.Subscript):
                self._dynamic_check(fi, node)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                self._bind_defaults(node, fi)
            elif isinstance(node, ast.Assign):
                elements = self._literal_elements(node.value, fi)
                value = _merge(*elements) if elements else self._eval(node.value, fi)
                for target in node.targets:
                    self._store(fi, target, value, elements)
            elif isinstance(node, ast.AnnAssign):
                self._scan_annotated(fi, node)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                elements = self._literal_elements(node.iter, fi)
                self._store(fi, node.target, _merge(*elements) if elements else self._eval(node.iter, fi), elements)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        self._store(fi, item.optional_vars, self._eval(item.context_expr, fi))
            elif isinstance(node, (ast.AugAssign, ast.NamedExpr)) and node.value is not None:
                self._store(fi, node.target, self._eval(node.value, fi))
            elif isinstance(node, ast.Return) and node.value is not None:
                value = self._eval(node.value, fi)
                if self._grow(self.ret_f, fi.id, value.items) or self._grow_str(self.ret_dep, fi.id, value.deps):
                    self._dirty.add(fi.id)

    def _scan_annotated(self, fi: FuncInfo, node: ast.AnnAssign) -> None:
        value = self._eval(node.value, fi) if node.value is not None else Vals()
        if isinstance(node.target, ast.Name):
            value = _merge(value, Vals(self._annot_vals(node.annotation, fi)))
        if node.value is not None or value.items:
            self._store(fi, node.target, value)

    def _literal_elements(self, expr: ast.expr, fi: FuncInfo) -> list[Vals] | None:
        """字面量元组/列表的逐元素值（供元组解包对位）；非字面量序列返回 None。"""
        if isinstance(expr, (ast.Tuple, ast.List)):
            return [self._eval(elt, fi) for elt in expr.elts]
        return None

    def _bind_defaults(self, node: ast.AST, fi: FuncInfo) -> None:
        """嵌套定义的默认值在外层求值：把默认值取值并入嵌套函数对应参数的值集。"""
        nested_id = self.index.def_ids.get(id(node))
        nested = self.funcs.get(nested_id) if nested_id else None
        if nested is None:
            return
        for param, default in nested.defaults.items():
            if self._grow(self.default_f, (nested.id, param), self._eval(default, fi).items):
                self._dirty.add(nested.id)

    def _store(self, fi: FuncInfo, target: ast.expr, value: Vals, elements: list[Vals] | None = None) -> None:
        if isinstance(target, ast.Name):
            self._store_name(fi, target.id, value.items)
        elif isinstance(target, ast.Attribute):
            for owner in self._attr_owners(fi, target.value):
                slot: Slot = ("a", owner, target.attr)
                if self._grow(self.slot_f, slot, value.items):
                    self._dirty_slots.add(slot)
        elif isinstance(target, ast.Starred):
            self._store(fi, target.value, value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            if elements is not None and len(elements) == len(target.elts):
                for element, element_value in zip(target.elts, elements, strict=True):
                    self._store(fi, element, element_value)
            else:
                for element in target.elts:
                    self._store(fi, element, value)

    def _attr_owners(self, fi: FuncInfo, base: ast.expr) -> set[str]:
        if isinstance(base, ast.Name) and fi.class_id is not None and base.id in {"self", "cls"}:
            return {fi.class_id}
        return {v[1] for v in self._eval(base, fi).items if v[0] in {"inst", "class"}}

    def _store_name(self, fi: FuncInfo, name: str, items: frozenset[Val]) -> None:
        if fi.is_module or name in fi.global_names:
            slot: Slot = ("g", fi.module, name)
            if self._grow(self.slot_f, slot, items):
                self._dirty_slots.add(slot)
        elif name in fi.nonlocal_names and fi.parent:
            self._grow(self.local_f, (fi.parent, name), items)
        elif self._grow(self.local_f, (fi.id, name), items):
            self._dirty.add(fi.id)

    @staticmethod
    def _grow_str(table: dict[str, set[str]], key: str, items: Iterable[str]) -> bool:
        bucket = table.setdefault(key, set())
        before = len(bucket)
        bucket.update(items)
        return len(bucket) != before

    # ── 调用点处理 ────────────────────────────────────────────────────
    def _handle_call(self, fi: FuncInfo, call: ast.Call) -> Vals:
        func = call.func
        if isinstance(func, ast.Attribute) and func.attr.endswith("get_capability"):
            return self._acquire(fi, call)
        service = self._method_arg(call) if isinstance(func, ast.Attribute) and func.attr == "get_service" else None
        if isinstance(service, ast.Constant) and isinstance(service.value, str):
            return Vals(frozenset({("svc", service.value)}))  # 进程内服务对象：实现不在分析宇宙内（盲区，只记账）
        if isinstance(func, ast.Attribute) and func.attr == "call":
            caps = frozenset(v[1] for v in self._eval(func.value, fi).items if v[0] == "cap")
            if caps:
                self._judge_cap_call(fi, call, caps)
                return Vals()
            if not self._is_plain_method_call(fi, func.value):
                self._unknown_handle_call(fi, call)
                return Vals()
        if isinstance(func, ast.Name) and func.id == "getattr" and len(call.args) >= 2:
            name = call.args[1]
            if isinstance(name, ast.Constant) and isinstance(name.value, str):
                extra = self._eval(call.args[2], fi) if len(call.args) > 2 else Vals()
                return _merge(self._attr_values(call.args[0], name.value, fi, call.lineno), extra)
        callee = self._eval(func, fi)
        capcalls = {v[1] for v in callee.items if v[0] == "capcall"}
        if capcalls:
            # 别名调用（f = handle.call; await f(...)）：与直接 handle.call 同权判定（V-D-06）。
            self._judge_cap_call(fi, call, frozenset(capcalls))
            return Vals()
        targets = {v[1] for v in callee.items if v[0] == "func"} | {
            f"{v[1]}.__init__" for v in callee.items if v[0] == "class"
        }
        targets &= self.funcs.keys()
        if callee.loose:
            targets = {t for t in targets if self._arity_ok(self.funcs[t], call)}
        if callee.ambig and targets:
            self.ambig_calls.append((fi, call, frozenset(targets)))
        instances = {("inst", v[1]) for v in callee.items if v[0] == "class"}
        return self._dispatch(fi, call, targets, instances, callee.deps)

    def _is_plain_method_call(self, fi: FuncInfo, receiver: ast.expr) -> bool:
        """``x.call(...)`` 的 x 是函数值或定义了 call 方法的对象（非能力句柄）。"""
        values = self._eval(receiver, fi).items
        if any(v[0] == "cap" for v in values):
            return False
        if any(v[0] == "func" for v in values):
            return True
        return any(self.index.mro_lookup(v[1], "call") is not None for v in values if v[0] in {"inst", "class"})

    @staticmethod
    def _method_arg(call: ast.Call) -> ast.expr | None:
        return None if not call.args or isinstance(call.args[0], ast.Starred) else call.args[0]

    def _acquire(self, fi: FuncInfo, call: ast.Call) -> Vals:
        arg = self._method_arg(call)
        namespaces = self.strvals(arg, fi) if arg is not None else None
        if namespaces is None:
            self._err(fi, call, "E1", "get_capability 的命名空间无法归约为字面量（无法判定是否存储读面）")
            return Vals()
        return Vals(frozenset({("cap", ns) for ns in namespaces}))

    def _unknown_handle_call(self, fi: FuncInfo, call: ast.Call) -> None:
        arg = self._method_arg(call)
        methods = self.strvals(arg, fi) if arg is not None else None
        if methods is None or any(m in self.read_method_names for m in methods):
            self._err(fi, call, "E3", "句柄命名空间来源不明，且方法名是存储读方法或无法归约（无法判定是否存储读取）")

    def _judge_cap_call(self, fi: FuncInfo, call: ast.Call, caps: frozenset[str]) -> None:
        arg = self._method_arg(call)
        methods = self.strvals(arg, fi) if arg is not None else None
        faces: set[str] = set()
        invalid: set[str] = set()
        if methods is not None:
            self._note_listed_ns_calls(fi, call, caps, methods)
        if methods is not None and "db-admin" in caps and "execute" in methods:
            self._judge_sql_execute(fi, call)
        for ns in sorted(caps & frozenset(self.read_methods)):
            if methods is None:
                self._err(fi, call, "E2", f"存储读面 {ns} 的方法名无法归约为字面量")
                continue
            faces.update(f"{ns}.{m}" for m in methods if m in self.read_methods[ns])
            invalid.update(f"{ns}.{m}" for m in methods if m not in self.kernel[ns])
        if faces:
            self._site(fi, call, "direct", frozenset(), frozenset(), frozenset(faces))
        elif invalid:
            self._err(fi, call, "E2", f"存储读面调用了内核服务表不存在的方法 {sorted(invalid)}（真源漂移或拼写错误）")

    def _judge_sql_execute(self, fi: FuncInfo, call: ast.Call) -> None:
        """db-admin.execute 按 SQL 字面量判读写（V-D-05）：select/with 开头计为读；归约不了即拒判。"""
        params = call.args[1] if len(call.args) > 1 else None
        sqls: frozenset[str] | None = None
        if isinstance(params, ast.Dict):
            for key, value in zip(params.keys, params.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == "sql":
                    sqls = self.strvals(value, fi)
                    break
        if not sqls:
            self._err(fi, call, "E2", "db-admin.execute 的 sql 实参无法归约为字面量（无法判定是读是写）")
            return
        shaped = {sql.strip().lower() for sql in sqls}
        reads = {sql for sql in shaped if sql.startswith(("select", "with"))}
        if reads and reads != shaped:
            self._err(fi, call, "E2", f"db-admin.execute 的 sql 字面量读写混合（{sorted(shaped)}，无法判定）")
        elif reads:
            self._site(fi, call, "direct", frozenset(), frozenset(), frozenset({"db-admin.execute"}))

    def _note_listed_ns_calls(
        self, fi: FuncInfo, call: ast.Call, caps: frozenset[str], methods: frozenset[str]
    ) -> None:
        """存储读面清单外命名空间的调用（transient / pipeline-executor / memory 等）：不判定，
        按插件记账供 ``--report`` 披露（V-D-07，ADR §二.1「记为盲区、--report 披露」）。"""
        outside = sorted(caps - KERNEL_STORAGE_WRITES.keys())
        if not outside:
            return
        plugin = self.index.plugin_dir(fi.module)
        if plugin is None:
            return
        where = f"{fi.module.rsplit('/', 1)[1]}:{call.lineno}"
        for ns in outside:
            for method in sorted(methods):
                self.ns_calls.setdefault((plugin, f"{ns}.{method}"), set()).add(where)

    def _dispatch(
        self,
        fi: FuncInfo,
        call: ast.Call,
        targets: set[str],
        instances: set[Val],
        callee_deps: frozenset[str],
    ) -> Vals:
        """普通调用：建调用边、累参数值流、记读取调用点、汇总返回值。

        读取调用点两种：被调方自身就是读取器（call）；把读取器作为实参送进被调方的
        读取器形参（arg，被调方是「管道」，读发生在它调用该形参时）。两者的条件性都随
        对应值所依赖的外围形参（deps）——同一共享读取器被「传读取器」「不传」两处调用时，
        只有传的那处成立。
        """
        cache: dict[int, Vals] = {}

        def value_of(arg: ast.expr) -> Vals:
            return cache.setdefault(id(arg), self._eval(arg, fi))

        result: set[Val] = set(instances)
        deps: set[str] = set()
        for target in sorted(targets):
            info = self.funcs[target]
            self.edges.setdefault(fi.id, set()).add(target)
            self.callers.setdefault(target, set()).add(fi.id)
            if target in self.rdr:
                self._site(fi, call, "call", frozenset({target}), callee_deps, frozenset())
            by_param = self._bind_values(info, call, value_of)
            for param, arg_values in by_param.items():
                if param not in self.crp.get(target, frozenset()):
                    continue
                passed = {v[1] for av in arg_values for v in av.items if v[0] == "func"}
                readers = passed & self.rdr
                if readers:
                    arg_deps = frozenset().union(*(av.deps for av in arg_values))
                    self._site(fi, call, "arg", readers, arg_deps, frozenset(), {target})
                elif any(self.crp.get(fid) for fid in passed):
                    self._err(
                        fi, call, "E9", "把带读取器形参的函数对象再传给别处的读取器形参（二阶间接读取）——无法判定"
                    )
            result |= self.ret_f.get(target, set())
            for param in self.ret_dep.get(target, set()):
                deps.update(dep for av in by_param.get(param, []) for dep in av.deps)
        for arg in arg_exprs(call):
            passed = {item[1] for item in value_of(arg).items if item[0] == "func"}
            self.edges.setdefault(fi.id, set()).update(passed)  # 传出去的回调按「可达」计（保守）
            for callee in passed:
                self.callers.setdefault(callee, set()).add(fi.id)
        if not targets:
            result.add(EXT)
        return Vals(frozenset(result), frozenset(deps))

    def _bind_values(
        self,
        target: FuncInfo,
        call: ast.Call,
        value_of: Callable[[ast.expr], Vals],
    ) -> dict[str, list[Vals]]:
        """实参按形参归集（同时累入参数值流事实并标记受影响方）。"""
        by_param: dict[str, list[Vals]] = {}
        for param, arg in self._bind_args(target, call):
            arg_value = value_of(arg)
            key = (target.id, param)
            grew = self._grow(self.param_f, key, arg_value.items)
            newly_explicit = key not in self.explicit_args
            if newly_explicit:
                self.explicit_args.add(key)
                self._str_memo.clear()  # 显式传参会让「默认值字面量」失效
                self._local_str_memo.clear()
            if grew or newly_explicit:
                self._dirty.add(target.id)
            by_param.setdefault(param, []).append(arg_value)
        return by_param

    @staticmethod
    def _bind_args(target: FuncInfo, call: ast.Call) -> list[tuple[str, ast.expr]]:
        params = target.own_params
        known = frozenset(params) | frozenset(target.kwonly)
        bindings: list[tuple[str, ast.expr]] = []
        index = 0
        for arg in call.args:
            if isinstance(arg, ast.Starred):
                if target.vararg:
                    bindings.append((target.vararg, arg.value))
                continue
            if index < len(params):
                bindings.append((params[index], arg))
            elif target.vararg:
                bindings.append((target.vararg, arg))
            index += 1
        for keyword in call.keywords:
            if keyword.arg is not None and keyword.arg in known:
                bindings.append((keyword.arg, keyword.value))
            elif target.kwarg is not None:
                bindings.append((target.kwarg, keyword.value))
        return bindings

    @staticmethod
    def _arity_ok(target: FuncInfo, call: ast.Call) -> bool:
        """按方法名（接收者类型未知）解析出的候选须与调用处实参形态相容才成立。"""
        positional = [a for a in call.args if not isinstance(a, ast.Starred)]
        keywords = {kw.arg for kw in call.keywords if kw.arg is not None}
        if len(positional) != len(call.args) or any(kw.arg is None for kw in call.keywords):
            return True
        params = target.own_params
        if len(positional) > len(params) and target.vararg is None:
            return False
        missing = any(
            i >= len(positional) and p not in keywords and p not in target.defaults for i, p in enumerate(params)
        )
        return not missing and all(k in params or k in target.kwonly or target.kwarg is not None for k in keywords)

    def _fed_state_key(self, fi: FuncInfo, expr: ast.expr, depth: int = 0) -> str | None:
        """expr 的取值若来自投喂 ``state`` 的字面键则返回该键名；经局部名中转也追（V-D-02）。

        返回 "?" 表示来自 state 但键名归约不了；None 表示取值与投喂 state 无关。
        """
        if depth > 4:
            return "?"
        if isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Name) and expr.value.id == "state":
            if isinstance(expr.slice, ast.Constant) and isinstance(expr.slice.value, str):
                return expr.slice.value
            return "?"
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "get"
            and isinstance(expr.func.value, ast.Name)
            and expr.func.value.id == "state"
            and expr.args
            and isinstance(expr.args[0], ast.Constant)
            and isinstance(expr.args[0].value, str)
        ):
            return expr.args[0].value
        if isinstance(expr, ast.Name):
            for node in fi.nodes:
                for value in assignments_of(node, expr.id):
                    if value is not None:
                        found = self._fed_state_key(fi, value, depth + 1)
                        if found is not None:
                            return found
        if isinstance(expr, ast.IfExp):
            left = self._fed_state_key(fi, expr.body, depth + 1)
            right = self._fed_state_key(fi, expr.orelse, depth + 1)
            return left if left is not None and left == right else ("?" if "?" in {left, right} else None)
        return None

    def _id_sources_of(self, fi: FuncInfo, call: ast.Call) -> dict[str, str]:
        params = call.args[1] if len(call.args) > 1 else None
        out: dict[str, str] = {}
        for key, value in _id_key_values(params).items():
            if value is None:
                continue
            source = self._fed_state_key(fi, value)
            if source is not None:
                out[key] = source
        return out

    def _site(
        self,
        fi: FuncInfo,
        call: ast.Call,
        kind: str,
        readers: Iterable[str],
        deps: Iterable[str],
        faces: Iterable[str],
        conduits: Iterable[str] = (),
    ) -> None:
        key = (fi.id, call.lineno, call.col_offset, kind)
        site = self.sites.get(key)
        if site is None:
            site = Site(
                key=key,
                func=fi.id,
                line=call.lineno,
                col=call.col_offset,
                kind=kind,
                id_keys=_id_keys_of(call.args[1] if len(call.args) > 1 else None),
            )
            self.sites[key] = site
            self.sites_by_func.setdefault(fi.id, []).append(site)
        for source_key, source in self._id_sources_of(fi, call).items():
            site.id_sources.setdefault(source_key, source)
        site.readers.update(readers)
        site.conduits.update(conduits)
        site.deps.update(deps)
        site.faces.update(faces)

    def _dynamic_check(self, fi: FuncInfo, node: ast.Call | ast.Subscript) -> None:
        if isinstance(node, ast.Subscript):
            hit = isinstance(node.slice, ast.Constant) and node.slice.value in self.hard_face_literals
        else:
            hit = (
                isinstance(node.func, ast.Name)
                and node.func.id in {"eval", "exec"}
                and any(isinstance(a, ast.Constant) and a.value in self.face_literals for a in arg_exprs(node))
            )
        if hit:
            self._err(fi, node, "E4", "存储读面标识经动态访问（eval/exec/下标）取得——无法判定调用形态")

    def _err(self, fi: FuncInfo, node: ast.AST, code: str, message: str) -> None:
        if self._final and self.index.is_pkg(fi.module):
            where = f"{fi.module}:{getattr(node, 'lineno', 0)}"
            self.errors.add(f"{code} {where} [{fi.qualname or '<module>'}] {message}")

    # ── 不动点求解（工作表：只重扫事实受影响的函数）───────────────────
    def _solve(self) -> None:
        pending: deque[str] = deque(self.funcs)
        queued = set(pending)
        budget = MAX_SCANS_PER_FUNC * len(pending) + 1000
        while pending:
            fid = pending.popleft()
            queued.discard(fid)
            self._dirty.clear()
            self._dirty_slots.clear()
            self._scan_one(self.funcs[fid])
            self._scans += 1
            if self._scans > budget:
                self.errors.add(f"E8 值流不动点超过扫描预算（{budget} 次）未收敛")
                return
            if not self._scan_changed:
                continue
            dependents = set(self._dirty)
            if self._own_changed:
                dependents |= self.callers.get(fid, set())
            for slot in self._dirty_slots:
                dependents |= self.slot_readers.get(slot, set())
            for dep in dependents:
                if dep not in queued:
                    queued.add(dep)
                    pending.append(dep)
        self._final = True  # 定稿轮：事实已稳定，只对包内函数收集 fail-closed 报错
        self.ambig_calls.clear()
        for fi in self.funcs.values():
            if self.index.is_pkg(fi.module):
                self._scan_one(fi)

    def _scan_one(self, fi: FuncInfo) -> None:
        """扫一次函数：先记摘要，扫完按其调用点刷新读取摘要，再比对事实是否变化。

        两种变化分别记账：自身摘要（返回值/读取摘要/局部值）变化 → 重扫调用它的函数；
        本扫描改变了别处的事实（callee 参数值集、槽值）→ 重扫对应依赖方。
        """
        before = self._summary(fi.id)
        self._scan_scope(fi)
        for site in self.sites_by_func.get(fi.id, ()):
            if site.deps:  # 读取取决于外围形参是否拿到读取器 → 条件读取（形参进 CRP）
                self.crp.setdefault(fi.id, set()).update(site.deps)
            else:
                self.rdr.add(fi.id)
        self._own_changed = before != self._summary(fi.id) or fi.id in self._dirty
        self._scan_changed = self._own_changed or bool(self._dirty) or bool(self._dirty_slots)

    def _summary(self, fid: str) -> tuple[int, int, bool, int]:
        return (
            len(self.ret_f.get(fid, ())),
            len(self.ret_dep.get(fid, ())),
            fid in self.rdr,
            len(self.crp.get(fid, ())),
        )

    # ── 每轮根与结论 ──────────────────────────────────────────────────
    def _roots(self) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        roots: dict[str, list[str]] = {}
        problems: dict[str, list[str]] = {}
        for plugin in self.index.scan_dirs:
            manifest = self.index.manifests[plugin]
            plugin_id = manifest.get("id")
            entry = manifest.get("invoke_entry")
            caps = manifest.get("capabilities") or {}
            steps = [s.get("name") if isinstance(s, dict) else s for s in caps.get("steps") or []]
            found: list[str] = []
            issues: list[str] = []
            for step in steps or [plugin_id]:
                if step == plugin_id:
                    handlers = self.index.regs(plugin, "tool", entry) if entry else []
                    issues.extend([] if handlers else [f"步骤 {step}（自名）的 invoke_entry={entry!r} 未在包内注册"])
                else:
                    handlers = self.index.regs(plugin, "step", step)
                    issues.extend([] if handlers else [f"异名步骤 {step!r} 无 @plugin.step 处理函数"])
                found.extend(r.func for r in handlers)
            found.extend(r.func for r in self.index.regs(plugin, "pipe_hook"))
            roots[plugin] = found
            problems[plugin] = issues
        return roots, problems

    def _reach(self, starts: Iterable[str]) -> frozenset[str]:
        seen: set[str] = set()
        queue = deque(starts)
        while queue:
            fid = queue.popleft()
            if fid not in seen:
                seen.add(fid)
                queue.extend(self.edges.get(fid, ()))
        return frozenset(seen)

    def _finalize(self) -> AnalysisResult:
        roots, root_problems = self._roots()
        root_reach = {root: self._reach([root]) for fids in roots.values() for root in fids}
        entries: dict[str, dict[str, str]] = {}
        entry_reach: dict[str, frozenset[str]] = {}
        for plugin in self.index.scan_dirs:
            handlers = {
                self.index.label(r.func): r.func
                for r in self.index.registrations
                if r.plugin == plugin and (r.kind == "lifecycle" or (r.kind == "tool" and r.func not in roots[plugin]))
            }
            entries[plugin] = handlers
            entry_reach.update({fid: self._reach([fid]) for fid in handlers.values()})
        ctx = _ReachCtx(roots, root_reach, frozenset().union(*root_reach.values()), entries, entry_reach, root_problems)
        findings: list[Finding] = []
        counter: dict[tuple[str, str], int] = {}
        for key in sorted(
            self.sites, key=lambda k: (self.funcs[k[0]].module, self.sites[k].line, self.sites[k].col, k[3])
        ):
            finding = self._finding(self.sites[key], ctx, counter)
            if finding is not None:
                findings.append(finding)
        for fi, call, targets in self.ambig_calls:
            readers = {t for t in targets if t in self.rdr or self.crp.get(t)}
            if readers and readers != targets:
                self._err(
                    fi,
                    call,
                    "E6",
                    f"方法名多义（{len(targets)} 个候选，其中 {len(readers)} 个会读存储）且接收者类型未知",
                )
        index = self.index
        service_calls: dict[str, list[str]] = {}
        for (plugin, service_call), lines in self.service_calls.items():
            service_calls.setdefault(index.name_of(plugin), []).append(f"{service_call} @ {' '.join(sorted(lines))}")
        ns_calls: dict[str, list[str]] = {}
        for (plugin, ns_call), lines in self.ns_calls.items():
            ns_calls.setdefault(index.name_of(plugin), []).append(f"{ns_call} @ {' '.join(sorted(lines))}")
        return AnalysisResult(
            findings=findings,
            errors=sorted(self.errors | index.errors),
            scanned=[index.name_of(p) for p in index.scan_dirs],
            uncovered={index.name_of(p): reason for p, reason in index.uncovered.items()},
            services_used={index.name_of(p): sorted(s) for p, s in sorted(index.services_used.items())},
            service_calls=dict(sorted(service_calls.items())),
            ns_calls={p: sorted(calls) for p, calls in sorted(ns_calls.items())},
            external_imports={index.name_of(p): sorted(s) for p, s in sorted(index.external_imports.items())},
            roots={index.name_of(p): sorted(index.label(root) for root in roots[p]) for p in index.scan_dirs},
            root_problems={index.name_of(p): issues for p, issues in root_problems.items() if issues},
        )

    def _finding(self, site: Site, ctx: _ReachCtx, counter: dict[tuple[str, str], int]) -> Finding | None:
        """包外模块的调用点不报；读取器与「管道」都在本包内的中转调用点不单列（事实落在链尾）。"""
        info = self.funcs[site.func]
        plugin = self.index.plugin_dir(info.module)
        if plugin is None:
            return None
        involved = site.readers | site.conduits
        if site.kind != "direct" and all(self.index.plugin_dir(self.funcs[r].module) is not None for r in involved):
            return None
        if not ctx.roots[plugin]:
            detail = ctx.root_problems.get(plugin) or ["包内未识别到任何步骤入口注册"]
            self.errors.add(f"E5 {plugin}: 存在存储读取调用点但每轮根无法定位（{detail}）")
        ordinal = counter.get((plugin, site.func), 0) + 1
        counter[(plugin, site.func)] = ordinal
        file = info.module[len(f"{plugin}/") :]
        name = self.index.name_of(plugin)
        return Finding(
            plugin=name,
            file=file,
            qualname=info.qualname,
            ordinal=ordinal,
            key=f"{name}:{file}:{info.qualname}#{ordinal}",
            line=site.line,
            kind=site.kind,
            faces=tuple(sorted(site.faces)),
            readers=tuple(sorted(self.index.label(r) for r in involved)),
            per_round=site.func in ctx.per_round,
            roots=tuple(
                sorted(self.index.label(root) for root in ctx.roots[plugin] if site.func in ctx.root_reach[root])
            ),
            entries=tuple(
                sorted(label for label, fid in ctx.entries[plugin].items() if site.func in ctx.entry_reach[fid])
            ),
            id_keys=tuple(sorted(site.id_keys)),
            self_sourced=tuple(sorted(key for key, source in site.id_sources.items() if key == source)),
        )


def analyze(
    provider: SourceProvider,
    kernel_services: dict[str, set[str]],
    shared_dir: str = SHARED_DIR,
    sdk_root: str = SDK_ROOT,
) -> AnalysisResult:
    """一步到位：建索引 → 跑分析。"""
    index = SourceIndex(provider, shared_dir, sdk_root)
    index.build()
    return StepIoAnalyzer(index, kernel_services).run()


__all__ = [
    "FULL_SCAN_METHODS",
    "ID_KEYS",
    "KERNEL_STORAGE_WRITES",
    "AnalysisResult",
    "Finding",
    "MemorySourceProvider",
    "SourceProvider",
    "StepIoAnalyzer",
    "TruthDriftError",
    "analyze",
    "is_test_rel",
]
