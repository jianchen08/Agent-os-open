# @feature: FP-0.2.六 记忆检索 | @vision: V1 可进化 | @ci: none-local
"""hindsight-api 真启动冒烟（重型豁免套件，coverage_exempt.EXEMPT_SUITES 登记）。

覆盖单元 mock 面之外的真实启动契约：以真实 aux venv 解释器 spawn hindsight-api
子进程（stdout/stderr 双 PIPE + Job 钉死 + 双流排空，与生产 _start_api_server
全同款），断言 /health 200。真实子进程 × 真实环境层的历史事故——GBK 代码页横幅
秒死（装机 2026-10-21 实证 stderr 41 次）与 venv 包缺失 ModuleNotFoundError
（同日同步残骸）——都发生在单元测试 mock 掉的这一层，本套件是它们的回归门。

- GBK 最劣构造：spawn 前删净 PYTHONUTF8/PYTHONIOENCODING，zh-CN Windows
  ANSI 代码页下旧实现（无 PYTHONUTF8 钳制）必死于 print_banner 的方块字符
  UnicodeEncodeError；修复后 PYTHONUTF8=1 由 _build_api_env setdefault 注入。
- venv 残缺判活（解释器在、包缺 → 路由进自愈）由 _aux_venv_usable 承载，
  行为测试见 test_hindsight_aux_provision；本套件只在可用 venv 上运行。

隔离（ISO-1，tests/_hindsight_test_isolation 单源）：本机装机版常驻生产记忆库
（pg0 全局实例 hindsight / 8420 API），默认形态 spawn 必连生产（WP-K §二 H1–H7）。
本套件经 run_isolated 注入 HINDSIGHT_API_DATABASE_URL=pg0://<唯一实例>:<PG端口>
（远离 8420/5432 的独立端口）+ 独立数据目录，预检不过即 skip（可见原因），绝不
回落默认坐标；清场（kill 自己的 API 树 + pg0 drop 自己的实例）在异常路径也执行，
实例目录「先建后清」同时是隔离生效的行为断言。

无 aux venv 的环境（Linux CI、未供给的开发机）模块级 skip。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _PLUGIN_DIR.parents[2]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from tests._hindsight_test_isolation import (  # noqa: E402 —— 仓根入 path 后才能包导入
    HindsightIsolationPlan,
    assert_env_injected,
    run_isolated,
)

if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))


def _load_module() -> object:
    """动态加载 server.py（新建模块名，避免与其他套件的模块级状态串扰）。"""
    mod_name = "hindsight_api_smoke_test"
    path = _PLUGIN_DIR / "server.py"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None, "Cannot load server.py"
    assert spec.loader is not None, "Cannot load server.py"
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


_mod = _load_module()
if not _mod._aux_venv_usable(str(_PLUGIN_DIR)):
    pytest.skip(
        "aux venv（.venv-hindsight）不可用——真启动冒烟只在已供给的开发机运行"
        "（Linux CI / 未供给环境跳过，缺失判活行为见 test_hindsight_aux_provision）",
        allow_module_level=True,
    )


def test_api_real_spawn_reaches_health(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """真实 spawn → /health 200：启动契约（编码免疫 + 包在位 + PG 嵌入式初始化）全链。

    spawn 前删净 UTF-8 环境指令 = zh-CN Windows 最劣形态；LLM 段用哑值（启动链
    只验 key 在位，不发起调用——装机 2026-10-21 缺 key 即 ValueError 退出的启动
    契约实证）。

    Embedding 段用 openai 哑值 + 显式维度（上游 initialize 只建客户端不探测维度
    = 启动零网络、零向量模型加载）：本套件只验进程/端点契约，不验向量语义，
    按任务书口径优先不加载 bge-m3（峰值约 2 GB、就绪 22–74 s）；GBK 横幅与 venv
    残缺两类回归目标都不依赖 embedding 选型，base_url 指向本机不可达端口保证
    即便误用也不会外发请求。
    """

    def body(plan: HindsightIsolationPlan) -> None:
        # 隔离预检断言：全新实例（目录尚不存在），绝非复用任何既有实例
        assert not plan.instance_data_dir.exists(), (
            f"隔离实例目录 {plan.instance_data_dir} 已存在——实例名应全新随机，不得复用"
        )
        monkeypatch.delenv("PYTHONUTF8", raising=False)
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)
        # 隔离三要件注入子进程 env（_build_api_env = os.environ.copy()，单源继承）
        for env_key, value in plan.env_vars().items():
            monkeypatch.setenv(env_key, value)
        assert_env_injected(os.environ, plan)
        monkeypatch.setenv("HINDSIGHT_API_EMBEDDINGS_PROVIDER", "openai")
        monkeypatch.setenv("HINDSIGHT_API_EMBEDDINGS_OPENAI_MODEL", "smoke-dummy-embedding")
        monkeypatch.setenv("HINDSIGHT_API_EMBEDDINGS_OPENAI_API_KEY", "sk-smoke-dummy-key")
        monkeypatch.setenv("HINDSIGHT_API_EMBEDDINGS_OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
        monkeypatch.setenv("HINDSIGHT_API_EMBEDDINGS_OPENAI_DIMENSIONS", "1024")
        monkeypatch.setenv("HINDSIGHT_API_RERANKER_PROVIDER", "rrf")
        monkeypatch.setenv("HINDSIGHT_API_LLM_PROVIDER", "openai")
        monkeypatch.setenv("HINDSIGHT_API_LLM_API_KEY", "sk-smoke-dummy-key")
        monkeypatch.setenv("HINDSIGHT_API_LLM_MODEL", "smoke-dummy-model")
        # 零外联兜底（ISO-1 遗留加固）：LLM 段 base_url 钉不可达本地口——启动链
        # 只验 key 在位不发起调用，即便误用也不会外发真实端点（同上方 Embedding
        # 段 127.0.0.1:9 口径）。
        monkeypatch.setenv("HINDSIGHT_API_LLM_BASE_URL", "http://127.0.0.1:9/v1")

        proc, stderr_path = _mod._start_api_server(plan.api_port, str(plan.data_dir))
        try:
            asyncio.run(_mod._wait_api_ready(f"http://127.0.0.1:{plan.api_port}", proc, str(stderr_path)))
            with urllib.request.urlopen(f"http://127.0.0.1:{plan.api_port}/health", timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            assert payload.get("status") == "healthy", f"health 形态异常: {payload}"
            assert payload.get("database") == "connected", f"嵌入式 PG 未连接: {payload}"
            # 隔离生效的行为证据：连的是按名隔离实例，目录已由 pg0 创建
            assert plan.instance_data_dir.is_dir(), (
                f"隔离实例目录 {plan.instance_data_dir} 未创建——库 URL 未生效，"
                "疑似连了默认坐标（红线：不得连生产实例 hindsight）"
            )
        finally:
            _mod.kill_process_tree(proc.pid)

    run_isolated(
        "smoke",
        tmp_path / "hindsight_api_data",
        _PLUGIN_DIR,
        body,
        # 18421=历史冒烟口（与 8420 生产口/常用调试口错开）；被占用时自动换随机空闲口
        api_port_candidates=[18421],
        pg_port_candidates=[55432],
    )
