#!/usr/bin/env python3
"""管道步骤插件存储读取分析的静态索引层（pipeline_step_io_analysis.py 的结构地基）。

只回答与值流无关的结构事实：哪些插件是步骤提供方、每个模块定义了哪些函数/类/
注册入口、import 与符号如何解析、模块级字符串常量是什么。值流、每轮可达与
fail-closed 判定在分析层。

分析宇宙 = 步骤提供方包（pkg）+ 其 import 可达的共享库（``plugins/shared`` 顶层
裸模块、无 manifest 的共享目录，libs）+ SDK（sdk）。其他插件的模块不进宇宙，只记
为「未分析的外部 import」供报表披露。
"""

from __future__ import annotations

import ast
import json
from collections import deque
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Protocol

SHARED_DIR = "plugins/shared"
SDK_ROOT = "plugins/sdk/src"
SDK_PACKAGE = "agentos_plugin_sdk"
MAX_MODULES = 900

_REG_DECOR: dict[str, str] = {
    "tool": "tool",
    "step": "step",
    "pipe_hook": "pipe_hook",
    "on_load": "lifecycle",
    "on_unload": "lifecycle",
    "on_config_changed": "lifecycle",
    "on_domain_event": "lifecycle",
}
_VALUED_BINDINGS = frozenset({"func", "class", "mod", "root", "sym"})
_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)

Val = tuple[str, str]


class SourceProvider(Protocol):
    """源码供给面（入口脚本注入提交面读取：HEAD + git 索引）。"""

    def exists(self, rel: str) -> bool: ...

    def is_dir(self, rel: str) -> bool: ...

    def read(self, rel: str) -> str: ...

    def list_files(self, dir_rel: str, suffix: str) -> list[str]: ...


class MemorySourceProvider:
    """内存源供给（自测与无 git 环境退化用）：仓库相对路径 → 源码。"""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    def exists(self, rel: str) -> bool:
        return rel in self.files

    def is_dir(self, rel: str) -> bool:
        return any(p.startswith(f"{rel}/") for p in self.files)

    def read(self, rel: str) -> str:
        return self.files[rel]

    def list_files(self, dir_rel: str, suffix: str) -> list[str]:
        prefix = f"{dir_rel}/"
        return sorted(p for p in self.files if p.startswith(prefix) and p.endswith(suffix) and not is_test_rel(p))


@dataclass
class FuncInfo:
    id: str
    module: str
    qualname: str
    body: Sequence[ast.AST]
    class_id: str | None = None
    parent: str | None = None
    params: list[str] = field(default_factory=list)
    kwonly: list[str] = field(default_factory=list)
    vararg: str | None = None
    kwarg: str | None = None
    defaults: dict[str, ast.expr] = field(default_factory=dict)
    annots: dict[str, ast.expr] = field(default_factory=dict)
    local_names: set[str] = field(default_factory=set)
    global_names: set[str] = field(default_factory=set)
    nonlocal_names: set[str] = field(default_factory=set)
    nested: dict[str, str] = field(default_factory=dict)
    nested_classes: dict[str, str] = field(default_factory=dict)
    local_table: dict[str, tuple] = field(default_factory=dict)  # 函数内 import 的名字绑定
    nodes: list[ast.AST] = field(default_factory=list)
    skip_first: bool = False
    is_module: bool = False
    stub: bool = False
    param_set: frozenset[str] = frozenset()

    @property
    def own_params(self) -> list[str]:
        return self.params[1:] if self.skip_first else list(self.params)


@dataclass
class ClassInfo:
    id: str
    module: str
    methods: dict[str, str] = field(default_factory=dict)
    base_ids: list[str] = field(default_factory=list)
    bases: list[ast.expr] = field(default_factory=list)
    assigns: dict[str, list[ast.expr]] = field(default_factory=dict)


@dataclass
class ModuleInfo:
    path: str
    kind: str  # pkg | libs | sdk
    owner: str | None  # pkg 模块 → 所属步骤提供方目录（相对 shared 根）
    init_id: str
    table: dict[str, tuple] = field(default_factory=dict)
    assigns: dict[str, list[ast.expr]] = field(default_factory=dict)
    imports: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Registration:
    plugin: str
    func: str
    kind: str  # tool | step | lifecycle | pipe_hook
    name: str | None


def walk_scope(nodes: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """当前词法作用域内的节点（嵌套函数/lambda/类体不进；嵌套定义的装饰器与默认值在外层求值）。"""
    stack: list[ast.AST] = list(nodes)
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, _SCOPE_NODES):
            yield from walk_scope(
                [
                    *getattr(node, "decorator_list", ()),
                    *node.args.defaults,
                    *(d for d in node.args.kw_defaults if d is not None),
                ]
            )
            continue
        if isinstance(node, ast.ClassDef):
            yield from walk_scope([*node.decorator_list, *node.bases, *(kw.value for kw in node.keywords)])
            continue
        stack.extend(ast.iter_child_nodes(node))


def is_stub_def(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """空实现（.../pass/仅 raise NotImplementedError）：Protocol/抽象基方法不可能是运行期目标。"""
    real = [s for s in node.body if not _is_docstring(s)]
    if not real or (len(real) == 1 and isinstance(real[0], ast.Pass)):
        return True
    if all(isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and s.value.value is Ellipsis for s in real):
        return True
    return all(
        isinstance(s, ast.Raise)
        and isinstance(s.exc, ast.Call)
        and isinstance(s.exc.func, ast.Name)
        and s.exc.func.id == "NotImplementedError"
        for s in real
    )


def is_test_rel(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    if name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py":
        return True
    return any(p in {"tests", "test", "__pycache__", "node_modules"} or p.startswith(".venv") for p in parts[1:-1])


def is_step_provider(manifest: dict) -> bool:
    """步骤提供方 = pipeline 型插件，或 manifest 声明了 invoke_entry / capabilities.steps。"""
    caps = manifest.get("capabilities") or {}
    return manifest.get("plugin_type") == "pipeline" or bool(manifest.get("invoke_entry")) or bool(caps.get("steps"))


def literal(expr: ast.expr | None) -> str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    return None


def literal_kw(call: ast.Call | None, key: str) -> str | None:
    if call is None:
        return None
    return next((literal(kw.value) for kw in call.keywords if kw.arg == key), None)


def literal_pos(call: ast.Call | None, index: int) -> str | None:
    if call is None or len(call.args) <= index:
        return None
    return literal(call.args[index])


def arg_exprs(call: ast.Call) -> Iterator[ast.expr]:
    for arg in call.args:
        yield arg.value if isinstance(arg, ast.Starred) else arg
    for keyword in call.keywords:
        yield keyword.value


def _is_docstring(stmt: ast.stmt) -> bool:
    return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)


def _covers(target: ast.expr, name: str) -> bool:
    if isinstance(target, ast.Name):
        return target.id == name
    if isinstance(target, ast.Starred):
        return _covers(target.value, name)
    if isinstance(target, (ast.Tuple, ast.List)):
        return any(_covers(elt, name) for elt in target.elts)
    return False


def bindings_for(target: ast.expr, value: ast.expr, name: str) -> list[ast.expr | None]:
    """``target = value`` 里落到名 ``name`` 上的值（元组解包按元素对位；None = 未知来源）。"""
    if isinstance(target, ast.Name):
        return [value] if target.id == name else []
    if isinstance(target, ast.Starred):
        return bindings_for(target.value, value, name)
    if not isinstance(target, (ast.Tuple, ast.List)):
        return []
    rows = value.elts if isinstance(value, (ast.Tuple, ast.List)) else None
    if rows is not None and all(isinstance(r, (ast.Tuple, ast.List)) and len(r.elts) == len(target.elts) for r in rows):
        return [row.elts[i] for i, sub in enumerate(target.elts) if _covers(sub, name) for row in rows]
    if rows is not None and len(rows) == len(target.elts):
        return [elt for elt, sub in zip(rows, target.elts, strict=True) if _covers(sub, name)]
    return [value] * sum(1 for sub in target.elts if _covers(sub, name))


def assignments_of(node: ast.AST, name: str) -> list[ast.expr | None]:
    """语句里绑定到名 ``name`` 的值表达式。"""
    if isinstance(node, ast.Assign):
        return [value for target in node.targets for value in bindings_for(target, node.value, name)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [node.value] if node.target.id == name and node.value is not None else []
    if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
        return [node.value] if node.target.id == name else []
    if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
        return [None] if node.target.id == name else []
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return bindings_for(node.target, node.iter, name)
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return [
            None for item in node.items if isinstance(item.optional_vars, ast.Name) and item.optional_vars.id == name
        ]
    return []


def assign_targets(stmt: ast.stmt, sink: dict[str, list[ast.expr]]) -> None:
    """模块级/类级单名赋值（常量表原料）：``X = <expr>`` / ``X: T = <expr>``。"""
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
        sink.setdefault(stmt.targets[0].id, []).append(stmt.value)
    elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
        sink.setdefault(stmt.target.id, []).append(stmt.value)


class SourceIndex:
    """对源码供给面建结构索引：模块/函数/类/注册入口/import 解析/模块常量。"""

    def __init__(self, provider: SourceProvider, shared_dir: str = SHARED_DIR, sdk_root: str = SDK_ROOT) -> None:
        self.provider = provider
        self.shared_dir = shared_dir.rstrip("/")
        self.sdk_root = sdk_root.rstrip("/")
        self.errors: set[str] = set()
        self.manifests: dict[str, dict] = {}
        self.scan_dirs: list[str] = []
        self.uncovered: dict[str, str] = {}
        self.modules: dict[str, ModuleInfo] = {}
        self.funcs: dict[str, FuncInfo] = {}
        self.classes: dict[str, ClassInfo] = {}
        self.methods_by_name: dict[str, set[str]] = {}
        self.lambda_ids: dict[int, str] = {}
        self.def_ids: dict[int, str] = {}
        self.registrations: list[Registration] = []
        self.services_used: dict[str, set[str]] = {}
        self.external_imports: dict[str, set[str]] = {}
        # 静态解析记忆（模块绑定表与文件系统事实在索引期后不变）
        self._module_cache: dict[tuple[str, tuple[str, ...]], str | None] = {}
        self._dotted_cache: dict[tuple[str, str], str | None] = {}
        self._submodule_cache: dict[tuple[str, str], list[str]] = {}
        self._mpath_cache: dict[tuple[str, int], list[str]] = {}

    def build(self) -> None:
        self._load_manifests()
        self._discover()
        self._resolve_bases()

    # ── 查询面 ────────────────────────────────────────────────────────
    @staticmethod
    def name_of(dir_path: str) -> str:
        return dir_path.rsplit("/", 1)[-1]

    def label(self, fid: str) -> str:
        info = self.funcs[fid]
        return f"{info.module.rsplit('/', 1)[1]}:{info.qualname}"

    def is_pkg(self, module: str) -> bool:
        info = self.modules.get(module)
        return info is not None and info.kind == "pkg"

    def plugin_dir(self, module: str) -> str | None:
        info = self.modules.get(module)
        return info.owner if info is not None and info.kind == "pkg" else None

    # ── manifest 与发现 ───────────────────────────────────────────────
    def _load_manifests(self) -> None:
        for rel in self.provider.list_files(self.shared_dir, "plugin.json"):
            try:
                manifest = json.loads(self.provider.read(rel))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                self.errors.add(f"E7 {rel}: manifest 不可解析（{exc}）")
                continue
            if not isinstance(manifest, dict):
                self.errors.add(f"E7 {rel}: manifest 顶层非对象")
                continue
            self.manifests[rel.rsplit("/", 1)[0]] = manifest
        for dir_path, manifest in sorted(self.manifests.items()):
            if not is_step_provider(manifest):
                continue
            if "language" not in manifest:
                # V-D-04：归不了类就拒判——缺 language 的步骤提供方既不能进 AST 扫描面
                # 也不能当 native 披露，静默放行 = 退出码 0 的漏判。
                self.errors.add(
                    f"E7 {dir_path}/plugin.json: 步骤提供方 manifest 缺 language（无法判定扫描面，fail-closed）"
                )
                continue
            if manifest.get("language") == "python":
                self.scan_dirs.append(dir_path)
            else:
                self.uncovered[dir_path] = f"language={manifest.get('language')}（native 源不在 AST 扫描面）"

    def _discover(self) -> None:
        queue: deque[tuple[str, str | None]] = deque()
        for dir_path in self.scan_dirs:
            queue.extend((rel, dir_path) for rel in self.provider.list_files(dir_path, ".py") if not is_test_rel(rel))
        seen: set[str] = set()
        while queue:
            rel, origin = queue.popleft()
            if rel in seen or is_test_rel(rel):
                continue
            seen.add(rel)
            if not rel.endswith(".py"):
                continue  # 命名空间目录（无 __init__ 的包）没有源，其子模块经符号引用另行发现
            kind, owner = self._classify(rel)
            if kind == "other":
                if origin is not None:
                    self.external_imports.setdefault(origin, set()).add(rel)
                continue
            if kind != "external" and rel not in self.modules and len(self.modules) < MAX_MODULES:
                queue.extend((imported, origin) for imported in self._index_module(rel, kind, owner))
        if len(self.modules) >= MAX_MODULES:
            self.errors.add(f"E8 分析宇宙超过 {MAX_MODULES} 模块上限")

    def _classify(self, rel: str) -> tuple[str, str | None]:
        if rel.startswith(f"{self.sdk_root}/{SDK_PACKAGE}/"):
            return "sdk", None
        if not rel.startswith(f"{self.shared_dir}/"):
            return "external", None
        parts = rel.split("/")
        for depth in range(len(parts) - 1, 2, -1):
            owner = "/".join(parts[:depth])
            if owner in self.manifests:
                return ("pkg" if owner in self.scan_dirs else "other"), owner
        return "libs", None

    # ── 模块索引 ──────────────────────────────────────────────────────
    def _index_module(self, rel: str, kind: str, owner: str | None) -> set[str]:
        try:
            source = self.provider.read(rel)
            tree = ast.parse(source, filename=rel)
        except SyntaxError as exc:
            self.errors.add(f"E7 {rel}: 语法解析失败（{exc}）")
            return set()
        except (OSError, UnicodeDecodeError) as exc:
            self.errors.add(f"E7 {rel}: 源不可读（{exc}）")
            return set()
        info = ModuleInfo(path=rel, kind=kind, owner=owner, init_id=f"{rel}::")
        self.modules[rel] = info
        init = FuncInfo(id=info.init_id, module=rel, qualname="", body=list(tree.body), is_module=True)
        self.funcs[init.id] = init
        init.nodes = list(walk_scope(init.body))
        self._index_body(rel, tree.body, None, init.id, "", info.table)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                info.imports |= self._import_targets(node, rel)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                self._index_call(rel, owner, node, node.func.attr)
        return info.imports

    def _index_call(self, module: str, owner: str | None, node: ast.Call, attr: str) -> None:
        if attr in {"register_tool", "on_lifecycle"}:
            self._register_statement(module, owner, node, attr)
        service = literal_pos(node, 0) if attr == "get_service" else None
        if service is not None and owner is not None:
            self.services_used.setdefault(owner, set()).add(service)

    def _index_body(
        self,
        module: str,
        body: list[ast.stmt],
        class_id: str | None,
        parent_fid: str | None,
        prefix: str,
        table: dict[str, tuple] | None,
        cls: ClassInfo | None = None,
    ) -> None:
        owner = self.modules[module].owner
        if table is not None:  # 模块作用域绑定：含 try/if 块内的顶层 import 与赋值（流程不敏感）
            for node in walk_scope(body):
                if isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign)):
                    self._module_binding(module, node, table)
        elif cls is not None:
            for stmt in body:
                assign_targets(stmt, cls.assigns)
        for node in walk_scope(body):  # 直接嵌套的作用域定义（含 try/for/if 块内的）
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                func = self._make_func(module, node, class_id, parent_fid, prefix)
                self.funcs[func.id] = func
                self.def_ids[id(node)] = func.id
                if parent_fid is not None and not self.funcs[parent_fid].is_module:
                    self.funcs[parent_fid].nested[node.name] = func.id
                if class_id is not None:
                    self.classes[class_id].methods[node.name] = func.id
                if table is not None:
                    table[node.name] = ("func", func.id)
                self._record_registration(module, owner, node, func.id)
                self._bind_local_imports(module, func)
                self._index_body(module, node.body, None, func.id, f"{func.qualname}.<locals>.", None)
            elif isinstance(node, ast.ClassDef):
                cid = f"{module}::{prefix}{node.name}"
                cls = ClassInfo(id=cid, module=module, bases=list(node.bases))
                self.classes[cid] = cls
                self.def_ids[id(node)] = cid
                if parent_fid is not None and not self.funcs[parent_fid].is_module:
                    self.funcs[parent_fid].nested_classes[node.name] = cid
                if table is not None:
                    table[node.name] = ("class", cid)
                self._index_body(module, node.body, cid, parent_fid, f"{prefix}{node.name}.", None, cls)
            elif isinstance(node, ast.Lambda):
                func = self._make_func(module, node, class_id, parent_fid, prefix)
                self.funcs[func.id] = func
                self.lambda_ids[id(node)] = func.id
                self.def_ids[id(node)] = func.id

    def _bind_local_imports(self, module: str, func: FuncInfo) -> None:
        """函数内 import（延迟导入习语）：绑定进函数自己的名字表，其目标同样纳入发现面。"""
        for node in walk_scope(func.body):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self._bind_import(node, module, func.local_table)
                self.modules[module].imports |= self._import_targets(node, module)

    def _make_func(
        self,
        module: str,
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
        class_id: str | None,
        parent_fid: str | None,
        prefix: str,
    ) -> FuncInfo:
        if isinstance(node, ast.Lambda):
            name, stub = f"<lambda>#{node.lineno}", False
            body: Sequence[ast.AST] = [node.body]
        else:
            name, stub, body = node.name, is_stub_def(node), list(node.body)
        args = node.args
        pos = [a.arg for a in (*args.posonlyargs, *args.args)]
        kwonly = [a.arg for a in args.kwonlyargs]
        defaults = dict(zip(pos[len(pos) - len(args.defaults) :], args.defaults, strict=False))
        defaults.update({name_: d for name_, d in zip(kwonly, args.kw_defaults, strict=False) if d is not None})
        annots = {a.arg: a.annotation for a in (*args.posonlyargs, *args.args, *args.kwonlyargs) if a.annotation}
        decorators = getattr(node, "decorator_list", [])
        names: set[str] = set()
        globals_: set[str] = set()
        nonlocals_: set[str] = set()
        for inner in walk_scope(body):
            if isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Store):
                names.add(inner.id)
            elif isinstance(inner, ast.ExceptHandler) and inner.name:
                names.add(inner.name)
            elif isinstance(inner, ast.Import):
                names.update(a.asname or a.name.split(".")[0] for a in inner.names)
            elif isinstance(inner, ast.ImportFrom):
                names.update(a.asname or a.name for a in inner.names)
            elif isinstance(inner, ast.Global):
                globals_.update(inner.names)
            elif isinstance(inner, ast.Nonlocal):
                nonlocals_.update(inner.names)
        vararg = args.vararg.arg if args.vararg else None
        kwarg = args.kwarg.arg if args.kwarg else None
        info = FuncInfo(
            id=f"{module}::{prefix}{name}",
            module=module,
            qualname=f"{prefix}{name}",
            body=body,
            class_id=class_id,
            parent=parent_fid,
            params=pos,
            kwonly=kwonly,
            vararg=vararg,
            kwarg=kwarg,
            defaults=defaults,
            annots=annots,
            local_names=names,
            global_names=globals_,
            nonlocal_names=nonlocals_,
            skip_first=class_id is not None
            and not any(isinstance(d, ast.Name) and d.id == "staticmethod" for d in decorators),
            stub=stub,
            param_set=frozenset(pos) | frozenset(kwonly) | {v for v in (vararg, kwarg) if v},
        )
        info.nodes = list(walk_scope(info.body))
        return info

    # ── 注册入口 ──────────────────────────────────────────────────────
    def _record_registration(self, module: str, owner: str | None, node: ast.AST, fid: str) -> None:
        for dec in getattr(node, "decorator_list", []):
            call = dec if isinstance(dec, ast.Call) else None
            target = call.func if call is not None else dec
            if isinstance(target, ast.Attribute) and target.attr in _REG_DECOR:
                kind = _REG_DECOR[target.attr]
            elif isinstance(target, ast.Name) and target.id in {"tool", "step"}:
                kind = target.id
            else:
                continue
            name: str | None
            if kind == "tool":
                name = literal_kw(call, "name") or literal_pos(call, 0)
            elif kind in {"step", "pipe_hook"}:
                name = literal_pos(call, 0)
            elif isinstance(target, ast.Attribute):
                name = target.attr
            else:
                name = None
            self.registrations.append(Registration(owner or "", fid, kind, name))

    def _register_statement(self, module: str, owner: str | None, node: ast.Call, attr: str) -> None:
        handler = next((kw.value for kw in node.keywords if kw.arg == "handler"), None)
        if handler is None and attr == "register_tool" and len(node.args) > 2:
            handler = node.args[2]
        binding = self.modules[module].table.get(handler.id) if isinstance(handler, ast.Name) else None
        if binding is not None and binding[0] == "func":
            name = literal_kw(node, "name") or literal_pos(node, 0)
            self.registrations.append(
                Registration(owner or "", binding[1], "lifecycle" if attr == "on_lifecycle" else "tool", name)
            )

    def regs(self, plugin: str, kind: str, name: str | None = None) -> list[Registration]:
        return [
            r for r in self.registrations if r.plugin == plugin and r.kind == kind and (name is None or r.name == name)
        ]

    # ── 模块绑定与 import 解析 ────────────────────────────────────────
    def _module_binding(self, module: str, stmt: ast.stmt, table: dict[str, tuple]) -> None:
        info = self.modules[module]
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            self._bind_import(stmt, module, table)
            info.imports |= self._import_targets(stmt, module)
            return
        assign_targets(stmt, info.assigns)
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Name):
            source = table.get(stmt.value.id)
            if source is not None and source[0] in _VALUED_BINDINGS:
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        table[target.id] = source

    def _bind_import(self, node: ast.Import | ast.ImportFrom, module: str, table: dict[str, tuple]) -> None:
        """模块作用域的 import 绑定：``import a.b`` 绑顶层名，``from X import y`` 绑符号引用。"""
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    path = self._resolve_dotted(alias.name, module)
                    table[alias.asname] = ("mod", path) if path else ("ext",)
                    continue
                table[alias.name.split(".")[0]] = ("root", alias.name)
            return
        path = self._import_from_path(node, module)
        for alias in node.names:
            if alias.name != "*":
                table[alias.asname or alias.name] = ("sym", path, alias.name) if path else ("ext",)

    def _import_targets(self, node: ast.Import | ast.ImportFrom, module: str) -> set[str]:
        """import 语句指向的宇宙内模块路径（模块级与函数级 import 同款；函数级只发现不绑定）。"""
        targets: set[str] = set()
        if isinstance(node, ast.Import):
            for alias in node.names:
                found = self._resolve_dotted(alias.name if alias.asname else alias.name.split(".")[0], module)
                if found:
                    targets.add(found)
            return targets
        path = self._import_from_path(node, module)
        if path is None:
            return targets
        targets.add(path)
        for alias in node.names:
            if alias.name != "*":
                targets.update(self.submodule_paths(path, alias.name))
        return targets

    def _import_from_path(self, node: ast.ImportFrom, module: str) -> str | None:
        if node.level == 0:
            return self._resolve_dotted(node.module or "", module)
        base = module.rsplit("/", 1)[0]
        for _ in range(node.level - 1):
            base = base.rsplit("/", 1)[0]
        parts = node.module.split(".") if node.module else []
        return self._module_candidates(base, parts) if parts else base

    def _module_candidates(self, base_dir: str, parts: list[str]) -> str | None:
        if not parts or not parts[0]:
            return None
        key: tuple[str, tuple[str, ...]] = (base_dir, tuple(parts))
        if key not in self._module_cache:
            stem = "/".join([base_dir, *parts])
            found = next((cand for cand in (f"{stem}.py", f"{stem}/__init__.py") if self.provider.exists(cand)), None)
            self._module_cache[key] = found or (stem if self.provider.is_dir(stem) else None)
        return self._module_cache[key]

    def _resolve_dotted(self, dotted: str, importer: str) -> str | None:
        """点分模块名 → 文件路径：先导入方同目录，再共享根，再 SDK 根（命名空间目录亦认）。"""
        base = importer.rsplit("/", 1)[0]
        key = (dotted, base)
        if key not in self._dotted_cache:
            parts = dotted.split(".")
            bases = [base] + [b for b in (self.shared_dir, self.sdk_root) if b != base]
            self._dotted_cache[key] = next(
                (found for cand in bases if (found := self._module_candidates(cand, parts)) is not None), None
            )
        return self._dotted_cache[key]

    @staticmethod
    def _dir_of(path: str) -> str:
        return path.rsplit("/", 1)[0] if path.endswith(".py") else path

    def submodule_paths(self, path: str, name: str) -> list[str]:
        key = (path, name)
        if key not in self._submodule_cache:
            stem = f"{self._dir_of(path)}/{name}"
            found = [cand for cand in (f"{stem}.py", f"{stem}/__init__.py") if self.provider.exists(cand)]
            self._submodule_cache[key] = found or ([stem] if self.provider.is_dir(stem) else [])
        return self._submodule_cache[key]

    def module_paths_of(self, expr: ast.expr, module: str) -> list[str]:
        """表达式作为模块引用时可能指向的模块路径（``import a.b`` 绑定的是顶层 ``a``）。

        只依赖模块绑定表与文件系统事实（静态），按 (模块, 表达式节点) 记忆。
        """
        key = (module, id(expr))
        if key not in self._mpath_cache:
            self._mpath_cache[key] = self._uncached_module_paths(expr, module)
        return self._mpath_cache[key]

    def _uncached_module_paths(self, expr: ast.expr, module: str) -> list[str]:
        if isinstance(expr, ast.Name):
            binding = self.modules[module].table.get(expr.id)
            if binding is None:
                return []
            if binding[0] == "mod":
                return [binding[1]]
            if binding[0] == "root":
                top = self._resolve_dotted(expr.id, module)
                return [top] if top else []
            return self.submodule_paths(binding[1], binding[2]) if binding[0] == "sym" else []
        if isinstance(expr, ast.Attribute):
            return [
                sub
                for parent in self.module_paths_of(expr.value, module)
                for sub in self.submodule_paths(parent, expr.attr)
            ]
        return []

    def resolve_symbol(self, path: str, name: str, depth: int = 0) -> tuple | None:
        info = self.modules.get(path)
        binding = info.table.get(name) if info is not None else None
        if binding is None:
            subs = self.submodule_paths(path, name)
            return ("mod", subs[0]) if subs else None
        if binding[0] == "sym":
            return self.resolve_symbol(binding[1], binding[2], depth + 1) if depth < 6 else None
        return binding

    def binding_vals(self, binding: tuple | None) -> set[Val]:
        if binding is None:
            return set()
        if binding[0] == "sym":
            return self.binding_vals(self.resolve_symbol(binding[1], binding[2]))
        return {(binding[0], binding[1])} if binding[0] in _VALUED_BINDINGS else set()

    def resolve_class(self, expr: ast.expr, module: str) -> str | None:
        """名称/属性表达式解析为宇宙内的类 id（不是则 None）。"""
        if isinstance(expr, ast.Name):
            binding = self.resolve_symbol(module, expr.id)
        elif isinstance(expr, ast.Attribute):
            paths = self.module_paths_of(expr.value, module)
            binding = next(
                (found for path in paths if (found := self.resolve_symbol(path, expr.attr)) and found[0] == "class"),
                None,
            )
        else:
            return None
        return binding[1] if binding is not None and binding[0] == "class" and binding[1] in self.classes else None

    def _resolve_bases(self) -> None:
        for cid, cls in self.classes.items():
            cls.base_ids.extend(
                base for base in (self.resolve_class(expr, cls.module) for expr in cls.bases) if base and base != cid
            )
        for cls in self.classes.values():
            for fid in cls.methods.values():
                self.methods_by_name.setdefault(fid.rsplit(".", 1)[-1], set()).add(fid)
        self.methods_by_name = {
            name: {f for f in fids if not self.funcs[f].stub} for name, fids in self.methods_by_name.items()
        }

    def mro_lookup(self, class_id: str, name: str, _seen: set[str] | None = None) -> str | None:
        """类层次里第一个非存根实现（自身优先，随后基类）；只有存根则返回该存根。"""
        seen = _seen if _seen is not None else set()
        cls = self.classes.get(class_id)
        if cls is None or class_id in seen:
            return None
        seen.add(class_id)
        own = cls.methods.get(name)
        if own is not None and not self.funcs[own].stub:
            return own
        for base in cls.base_ids:
            found = self.mro_lookup(base, name, seen)
            if found is not None:
                return found
        return own
