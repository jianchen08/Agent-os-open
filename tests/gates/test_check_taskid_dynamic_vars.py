# @feature: FP-0.2.〇 管道引擎 | @vision: V3 可嵌入 | @ci: python-coverage
"""check_taskid_dynamic_vars.py 单测（执行侧 dynamic_vars 注入面覆盖门禁）。

行为契约（断输入→输出，不钉实现）：
- 红条件 A（自引用轨）：agent yaml 非注释文本含 {{task_id}} 却未声明
  {{state:context.task_id}} → exit 1，违规行报 file 与缺失声明；
- 红条件 B（基线棘轮轨）：基线内已声明配置被移除声明 → exit 1（禁回退）；
- 绿条件：声明在位（字符串 items 项）→ exit 0；
- 性质：只认 {{state:context.task_id}} 精确声明，其他 {{...}} 形态不充数；
- fail-closed：yaml 解析失败判红；基线文件缺失判红（棘轮轨不许静默失效）；
- 负控制（防恒绿）：真实仓检查器子进程实跑 exit 0（修复后全量绿基线）。

tmp 树形态：把检查器脚本复制进 tmp 树 scripts/（ROOT 取脚本 parent.parent，
即 tmp 根），agent 配置按 config/agents 与 plugins/shared/<插件>/agents 落位；
.github/taskid-dynamic-vars-baseline.txt 默认落仅含表头的空基线（基线缺失
自 4e66f01bd845 复验起 fail-closed 判红），需要具体基线的用例自行覆写。

运行前提：本地直跑需 PYTHONPATH=plugins/sdk/src（conftest 依赖
agentos_plugin_sdk；CI 车道经 uv 环境自带，无需手动设置）。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_taskid_dynamic_vars.py"

pytestmark = pytest.mark.unit

DECL = "- '任务ID: {{state:context.task_id}}'"


def _make_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    """tmp 仓树：复制检查器脚本 + 按相对路径落 agent 配置，返回 tmp 根。"""
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SCRIPT, scripts / SCRIPT.name)
    # 基线缺失自 4e66f01bd845 复验起 fail-closed 判红：tmp 树默认落仅含表头的
    # 空基线（空集 = 棘轮轨无既有声明），需要具体基线的用例自行覆写。
    gh = tmp_path / ".github"
    gh.mkdir(parents=True, exist_ok=True)
    (gh / "taskid-dynamic-vars-baseline.txt").write_text(
        "# 已声明 {{state:context.task_id}} 的 agent 配置棘轮基线\n",
        encoding="utf-8",
    )
    for rel, text in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return tmp_path


def _run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(root / "scripts" / SCRIPT.name), *args],
        capture_output=True,
        text=True,
        cwd=root,
        timeout=120,
        check=False,
    )


def _agent_yaml(decl: bool = True, extra: str = "") -> str:
    lines = [
        "config_id: some_agent",
        "name: 某执行者",
        "dynamic_vars:",
        "  enabled: true",
        "  items:",
        "  - '{{timestamp:%Y-%m-%d %H:%M:%S}}'",
    ]
    if decl:
        lines.append(f"  {DECL}")
    if extra:
        lines.append(extra)
    return "\n".join(lines) + "\n"


class TestSelfReferenceTrack:
    def test_output_path_template_without_decl_is_red(self, tmp_path: Path) -> None:
        """红 A-1：deliverables output_path 含 {{task_id}} 模板却无声明 → exit 1。"""
        root = _make_repo(
            tmp_path,
            {
                "plugins/shared/mode_x/agents/worker.yaml": _agent_yaml(
                    decl=False,
                    extra="deliverables:",
                )
                + "  output_path: '{{workspace}}/reports/{{task_id}}_report.md'\n"
                + "  type: markdown\n",
            },
        )
        r = _run(root)
        assert r.returncode == 1
        assert "mode_x/agents/worker.yaml" in r.stdout
        assert "{{state:context.task_id}}" in r.stdout

    def test_goal_text_template_without_decl_is_red(self, tmp_path: Path) -> None:
        """红 A-2（区分度输入）：system_prompt 文本面引用 {{task_id}} 同样判红。"""
        root = _make_repo(
            tmp_path,
            {
                "config/agents/executor/helper.yaml": (
                    "config_id: helper\n"
                    "system_prompt: |-\n"
                    "  报告写 {{task_id}}_报告.md\n"
                    "dynamic_vars:\n"
                    "  enabled: true\n"
                    "  items:\n"
                    "  - '{{timestamp}}'\n"
                ),
            },
        )
        r = _run(root)
        assert r.returncode == 1
        assert "executor/helper.yaml" in r.stdout

    def test_decl_in_place_is_green(self, tmp_path: Path) -> None:
        """绿：同形态 yaml 带声明 → exit 0（对照红 A-1/A-2 的最小差异只有声明行）。"""
        root = _make_repo(
            tmp_path,
            {
                "plugins/shared/mode_x/agents/worker.yaml": _agent_yaml(
                    decl=True,
                    extra="deliverables:",
                )
                + "  output_path: '{{workspace}}/reports/{{task_id}}_report.md'\n"
                + "  type: markdown\n",
            },
        )
        r = _run(root)
        assert r.returncode == 0, r.stdout
        assert "1 个已声明" in r.stdout

    def test_comment_only_template_ignored(self, tmp_path: Path) -> None:
        """注释行里的 {{task_id}} 不触发自引用轨（值面才执法）。"""
        root = _make_repo(
            tmp_path,
            {
                "config/agents/executor/note.yaml": (
                    "# 参考：{{task_id}} 模板说明\n"
                    "config_id: note\n"
                    "dynamic_vars:\n"
                    "  enabled: true\n"
                    "  items:\n"
                    "  - '{{timestamp}}'\n"
                ),
            },
        )
        r = _run(root)
        assert r.returncode == 0, r.stdout


class TestPropertyExactVarOnly:
    def test_wrong_state_var_does_not_count(self, tmp_path: Path) -> None:
        """性质：声明了别的 {{state:...}} 键不算数——只认 context.task_id 精确键。"""
        root = _make_repo(
            tmp_path,
            {
                "config/agents/executor/wrong.yaml": (
                    "config_id: wrong\n"
                    "system_prompt: |-\n"
                    "  报告写 {{task_id}}_报告.md\n"
                    "dynamic_vars:\n"
                    "  enabled: true\n"
                    "  items:\n"
                    "  - '任务ID: {{state:context.session_id}}'\n"
                ),
            },
        )
        r = _run(root)
        assert r.returncode == 1

    def test_disabled_block_does_not_count(self, tmp_path: Path) -> None:
        """性质：dynamic_vars.enabled=false 时声明无效（装载器会丢弃整块）。"""
        root = _make_repo(
            tmp_path,
            {
                "config/agents/executor/off.yaml": (
                    "config_id: off\n"
                    "system_prompt: |-\n"
                    "  报告写 {{task_id}}_报告.md\n"
                    "dynamic_vars:\n"
                    "  enabled: false\n"
                    "  items:\n"
                    f"  {DECL}\n"
                ),
            },
        )
        r = _run(root)
        assert r.returncode == 1


class TestUniformRuleAndFailClosed:
    def test_main_agentos_no_longer_exempt(self, tmp_path: Path) -> None:
        """豁免已移除（4e66f01bd845 复验收敛单轨）：main/agentos.yaml 含
        {{task_id}} 无声明同样判红——口径回归「含模板即须声明」单一规则。"""
        root = _make_repo(
            tmp_path,
            {
                "config/agents/main/agentos.yaml": (
                    "config_id: agentos\n"
                    "system_prompt: |-\n"
                    "  参考 {{task_id}} 旧模板\n"
                ),
            },
        )
        r = _run(root)
        assert r.returncode == 1
        assert "main/agentos.yaml" in r.stdout

    def test_missing_baseline_is_red(self, tmp_path: Path) -> None:
        """基线缺失 fail-closed：棘轮轨不许静默失效（4e66f01bd845 Should Fix）。"""
        root = _make_repo(
            tmp_path,
            {"config/agents/executor/keep.yaml": _agent_yaml(decl=True)},
        )
        (root / ".github" / "taskid-dynamic-vars-baseline.txt").unlink()
        r = _run(root)
        assert r.returncode == 1
        assert "基线缺失" in r.stdout

    def test_broken_yaml_is_red(self, tmp_path: Path) -> None:
        """fail-closed：yaml 解析失败判红，不放行。"""
        root = _make_repo(
            tmp_path,
            {
                "config/agents/executor/broken.yaml": "dynamic_vars: [unclosed\n",
            },
        )
        r = _run(root)
        assert r.returncode == 1
        assert "解析失败" in r.stdout


class TestBaselineRatchet:
    def test_removing_declared_entry_is_red(self, tmp_path: Path) -> None:
        """红 B：基线内已声明配置被移除声明 → exit 1（棘轮只减不增）。"""
        yaml_text = _agent_yaml(decl=True)
        root = _make_repo(
            tmp_path,
            {"config/agents/executor/keep.yaml": yaml_text},
        )
        # 先实跑确认绿，再写基线（等价 --init 的产物形态）
        assert _run(root).returncode == 0
        baseline = root / ".github" / "taskid-dynamic-vars-baseline.txt"
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.write_text(
            "# 已声明 {{state:context.task_id}} 的 agent 配置棘轮基线（只减不增）\n"
            "config/agents/executor/keep.yaml\n",
            encoding="utf-8",
        )
        # 回退：移除声明行
        (root / "config/agents/executor/keep.yaml").write_text(
            _agent_yaml(decl=False), encoding="utf-8"
        )
        r = _run(root)
        assert r.returncode == 1
        assert "被移除声明" in r.stdout

    def test_init_regenerates_baseline_and_stays_green(self, tmp_path: Path) -> None:
        """--init 按当前已声明清单再生基线；基线在位后复跑仍绿。"""
        root = _make_repo(
            tmp_path,
            {"config/agents/executor/keep.yaml": _agent_yaml(decl=True)},
        )
        r = _run(root, "--init")
        assert r.returncode == 0, r.stdout
        baseline = root / ".github" / "taskid-dynamic-vars-baseline.txt"
        assert baseline.is_file()
        assert "config/agents/executor/keep.yaml" in baseline.read_text(encoding="utf-8")
        assert _run(root).returncode == 0

    def test_unknown_new_agent_without_decl_not_red(self, tmp_path: Path) -> None:
        """棘轮漏报方向：新增 agent 无声明不因基线红（自引用轨未触发即绿）。"""
        root = _make_repo(
            tmp_path,
            {"config/agents/executor/new_no_decl.yaml": _agent_yaml(decl=False)},
        )
        (root / ".github").mkdir(parents=True, exist_ok=True)
        (root / ".github" / "taskid-dynamic-vars-baseline.txt").write_text(
            "config/agents/executor/other.yaml\n", encoding="utf-8"
        )
        r = _run(root)
        assert r.returncode == 0, r.stdout


class TestRealRepoNegativeControl:
    def test_real_repo_gate_green(self) -> None:
        """负控制（防恒绿）：真实仓修复后全量绿（子进程实跑 exit 0）。"""
        r = subprocess.run(
            [sys.executable, str(SCRIPT)],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
            timeout=600,
            check=False,
        )
        assert r.returncode == 0, f"真实仓门禁红：\n{r.stdout}\n{r.stderr}"
