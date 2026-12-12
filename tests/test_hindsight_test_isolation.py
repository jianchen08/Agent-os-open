# @feature: FP-0.2.六 记忆检索 | @vision: V1 可进化 | @ci: python-heavy-suites
"""tests/_hindsight_test_isolation 单元测试（纯桩，不 spawn、不连库）。

断行为不断实现：合格输入产出隔离三要件并双侧守卫生产实例名；不合格输入
（撞生产实例目录 / 数据目录成生产实例祖先 / 端口全忙 / 相对路径 / 环境变量
未注入）一律拒绝而非回落；桩验证「预检不过必 skip 且 body 不起跑」「清场在
异常路径也执行」「清场命令永不触及生产实例」。mock 仅限外部依赖（端口占用
探测 / pg0 子进程），无任何真实 hindsight / pg0 / 网络参与。
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._hindsight_test_isolation import (
    ENV_DATA_DIR,
    ENV_DATABASE_URL,
    ENV_PORT,
    FORBIDDEN_PORTS,
    HindsightIsolationPlan,
    IsolationPrecheckError,
    _pg0_cmd,
    assert_env_injected,
    cleanup_instance,
    create_plan,
    guard_instance_name,
    run_isolated,
)


def _free_ports(busy: bool = False):
    """桩端口探测器：全空闲或全忙（可区分度输入的两种形态）。禁区恒视为占用。"""
    return lambda port: port in FORBIDDEN_PORTS or busy


class _RecordingRunner:
    """pg0 子进程替身：记录每次命令，恒返回退出码 0。"""

    def __init__(self) -> None:
        self.cmds: list[list[str]] = []

    def __call__(self, cmd, timeout_s):  # noqa: ANN001, ANN202 —— 测试替身
        self.cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stderr=b"")


# ── 合格输入（两种有区分度形态：指定候选端口 / 随机兜底；不同 lane）──


class TestCreatePlanHappyPath:
    def test_plan_with_preferred_ports_is_isolated(self, tmp_path: Path) -> None:
        plan = create_plan(
            "smoke",
            tmp_path / "data",
            api_port_candidates=[18421],
            pg_port_candidates=[55432],
            port_in_use=_free_ports(),
        )
        assert plan.instance_name != "hindsight"
        assert plan.instance_name.startswith("hindsight-smoke-")
        assert plan.api_port == 18421
        assert plan.pg_port == 55432
        assert plan.database_url == f"pg0://{plan.instance_name}:{plan.pg_port}"
        prod = Path.home() / ".pg0" / "instances" / "hindsight"
        assert not str(plan.data_dir).startswith(str(prod))
        env = plan.env_vars()
        assert env[ENV_DATABASE_URL] == plan.database_url
        assert env[ENV_PORT] == str(plan.api_port)
        assert env[ENV_DATA_DIR] == str(plan.data_dir)
        assert plan.data_dir.is_dir()

    def test_two_lanes_get_distinct_names(self, tmp_path: Path) -> None:
        plan_a = create_plan("smoke", tmp_path / "a", port_in_use=_free_ports())
        plan_b = create_plan("review-e2e", tmp_path / "b", port_in_use=_free_ports())
        assert plan_a.instance_name != plan_b.instance_name
        assert plan_a.lane == "smoke"
        assert plan_b.lane == "review-e2e"
        assert plan_b.instance_name.startswith("hindsight-review-e2e-")

    def test_forbidden_port_candidates_are_skipped_even_when_free(self, tmp_path: Path) -> None:
        # 禁区（8420/5432）即使空闲也绝不取，走随机兜底落到非禁区高位口
        plan = create_plan(
            "smoke",
            tmp_path / "data",
            api_port_candidates=[8420],
            pg_port_candidates=[5432],
            port_in_use=_free_ports(),
        )
        assert plan.api_port not in FORBIDDEN_PORTS
        assert plan.pg_port not in FORBIDDEN_PORTS
        assert plan.api_port != plan.pg_port


# ── 不合格输入（一律拒绝，绝不回落默认坐标）─────────────────────


class TestCreatePlanPrecheckRejections:
    def test_reject_data_dir_inside_production_instance_dir(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        prod = home / ".pg0" / "instances" / "hindsight"
        with pytest.raises(IsolationPrecheckError, match="生产实例目录"):
            create_plan("smoke", prod / "sub", home=home, port_in_use=_free_ports())

    def test_reject_data_dir_ancestor_of_production(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        # 数据目录 = ~/.pg0/instances：是生产实例目录的祖先，临时区清理会误删生产数据
        with pytest.raises(IsolationPrecheckError, match="祖先"):
            create_plan(
                "smoke",
                home / ".pg0" / "instances",
                home=home,
                port_in_use=_free_ports(),
            )

    def test_reject_when_all_ports_busy(self, tmp_path: Path) -> None:
        with pytest.raises(IsolationPrecheckError, match="端口无空闲"):
            create_plan(
                "smoke",
                tmp_path / "data",
                api_port_candidates=[18421],
                pg_port_candidates=[55432],
                port_in_use=_free_ports(busy=True),
            )

    def test_reject_relative_data_dir(self, tmp_path: Path) -> None:
        with pytest.raises(IsolationPrecheckError, match="绝对路径"):
            create_plan("smoke", Path("relative/dir"), port_in_use=_free_ports())


class TestGuardInstanceName:
    def test_accepts_isolated_name(self) -> None:
        guard_instance_name("hindsight-smoke-abc123")

    def test_rejects_production_name(self) -> None:
        with pytest.raises(IsolationPrecheckError, match="红线拒绝"):
            guard_instance_name("hindsight")

    def test_rejects_non_contract_name(self) -> None:
        with pytest.raises(IsolationPrecheckError, match="隔离命名"):
            guard_instance_name("hindsight-foo")


# ── 桩验证：skip / 清场行为 ─────────────────────────────────────


class TestRunIsolated:
    def test_precheck_failure_skips_and_never_calls_body(self, tmp_path: Path) -> None:
        body_called: list[HindsightIsolationPlan] = []

        def body(plan: HindsightIsolationPlan) -> None:
            body_called.append(plan)

        with pytest.raises(pytest.skip.Exception, match="预检未过"):
            run_isolated(
                "smoke",
                tmp_path / "data",
                tmp_path,  # plugin_dir（替身路径，aux venv 缺失不影响 skip 路径）
                body,
                port_in_use=_free_ports(busy=True),
            )
        assert body_called == [], "预检不过时 body 必须根本不执行（绝不带默认坐标起跑）"

    def test_cleanup_runs_when_body_raises(self, tmp_path: Path) -> None:
        runner = _RecordingRunner()
        seen: list[HindsightIsolationPlan] = []

        def body(plan: HindsightIsolationPlan) -> None:
            seen.append(plan)
            raise RuntimeError("body 炸了（模拟 spawn/断言失败路径）")

        with pytest.raises(RuntimeError, match="body 炸了"):
            run_isolated(
                "smoke",
                tmp_path / "data",
                tmp_path,
                body,
                port_in_use=_free_ports(),
                aux_python="stub-python",
                runner=runner,
            )
        assert len(seen) == 1
        assert runner.cmds, "body 异常路径也必须执行清场"
        assert "pg0.drop" in runner.cmds[0][2]
        assert runner.cmds[0][3] == seen[0].instance_name

    def test_cleanup_runs_on_success(self, tmp_path: Path) -> None:
        runner = _RecordingRunner()
        seen: list[HindsightIsolationPlan] = []
        run_isolated(
            "smoke",
            tmp_path / "data",
            tmp_path,
            seen.append,
            port_in_use=_free_ports(),
            aux_python="stub-python",
            runner=runner,
        )
        assert len(seen) == 1
        assert runner.cmds, "正常出口同样清场"
        assert runner.cmds[0][3] == seen[0].instance_name


class TestCleanupInstanceGuards:
    def test_never_touches_production_instance(self, tmp_path: Path) -> None:
        plan = create_plan("smoke", tmp_path / "data", port_in_use=_free_ports())
        forged = dataclasses.replace(plan, instance_name="hindsight")
        runner = _RecordingRunner()
        with pytest.raises(IsolationPrecheckError, match="红线拒绝"):
            cleanup_instance(forged, aux_python="stub-python", runner=runner)
        assert runner.cmds == [], "守卫必须先于任何 pg0 命令触发"

    def test_pg0_absent_reports_without_raising(self, tmp_path: Path) -> None:
        plan = create_plan("smoke", tmp_path / "data", port_in_use=_free_ports())
        runner = _RecordingRunner()
        report = cleanup_instance(plan, aux_python="", runner=runner)
        assert report["pg0_ran"] is False
        assert runner.cmds == []
        assert report["instance_name"] == plan.instance_name

    def test_drop_cmd_targets_own_instance_only(self, tmp_path: Path) -> None:
        plan = create_plan("smoke", tmp_path / "data", port_in_use=_free_ports())
        runner = _RecordingRunner()
        report = cleanup_instance(plan, aux_python="stub-python", runner=runner)
        assert runner.cmds[0][0] == "stub-python"
        assert "pg0.drop" in runner.cmds[0][2]
        assert runner.cmds[0][3] == plan.instance_name
        joined = "\n".join(" ".join(cmd) for cmd in runner.cmds)
        assert plan.instance_name in joined
        assert "hindsight " not in joined.replace(plan.instance_name, ""), "清场命令面绝不出现裸的生产实例名 hindsight"
        assert report["pg0_ran"] is True


class TestAssertEnvInjected:
    def test_passes_when_env_matches(self, tmp_path: Path) -> None:
        plan = create_plan("smoke", tmp_path / "data", port_in_use=_free_ports())
        assert_env_injected(plan.env_vars(), plan)

    def test_rejects_missing_key(self, tmp_path: Path) -> None:
        plan = create_plan("smoke", tmp_path / "data", port_in_use=_free_ports())
        env = plan.env_vars()
        env.pop(ENV_DATABASE_URL)
        with pytest.raises(IsolationPrecheckError, match=ENV_DATABASE_URL):
            assert_env_injected(env, plan)

    def test_rejects_wrong_value(self, tmp_path: Path) -> None:
        plan = create_plan("smoke", tmp_path / "data", port_in_use=_free_ports())
        wrong = plan.env_vars()
        wrong[ENV_PORT] = "8420"
        with pytest.raises(IsolationPrecheckError, match="8420"):
            assert_env_injected(wrong, plan)


class TestPg0Command:
    def test_drop_targets_named_instance_only(self) -> None:
        drop = _pg0_cmd("py", "drop", "hindsight-lane-abc123")
        assert drop[0] == "py"
        assert "pg0.drop" in drop[2]
        assert drop[3] == "hindsight-lane-abc123"
