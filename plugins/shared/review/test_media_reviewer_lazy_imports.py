# @feature: FP-0.2.二 review 契约补测 | @ci: python-coverage
"""media_reviewer 重依赖惰性导入契约测试（Q23 宿主内存优化）。

结构性契约（子进程全新解释器，隔离 sys.modules）：
- 装载 media_reviewer / media_review_service 本体不把 av / PIL 带进 sys.modules
  （Q17 §3 懒导入候选 1：宿主「装载了但从不调用」的重包不再白付）；
- 模块槽位在装载期为 None（沿用「缺失时置 None」降级契约）。

行为契约（进程内，真实依赖）：
- 槽位复位后首调解析器回填真实模块（惰性取用返回真实模块对象）；
- 首调真实审阅与模块级导入时代结果同构（成功 valid / 超限 invalid）；
- 依赖在首调时缺失 → 审阅降级 invalid / 元数据 None / 抽帧上抛
  （报错时点从装载期挪到首调期，处理链不变）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import media_reviewer  # noqa: E402
import pytest
from media_reviewer import ImageReviewer, VideoReviewer  # noqa: E402
from models import MediaReviewConfig  # noqa: E402
from PIL import Image as PILImage  # noqa: E402

pytestmark = pytest.mark.unit

_PLUGIN_DIR = Path(__file__).resolve().parent
_HEAVY_TARGETS = ("av", "PIL")

# 全新解释器探针：复刻 test_review_gaps 的 spec_from_file_location 唯一名
# 全新导入，但放子进程里跑——sys.modules 断言必须不被本进程已导入的包污染。
_PROBE_CODE = r"""
import importlib.util, json, sys
from pathlib import Path

plugin_dir = Path(sys.argv[1])
target_file = sys.argv[2]
targets = sys.argv[3:]

if str(plugin_dir) not in sys.path:
    sys.path.insert(0, str(plugin_dir))

unique = "q23_review_probe_" + target_file.replace(".", "_")
spec = importlib.util.spec_from_file_location(unique, plugin_dir / target_file)
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
sys.modules[unique] = module
spec.loader.exec_module(module)

payload = {
    "present": [t for t in targets if t in sys.modules],
    "slots_none": {
        name: getattr(module, name) is None
        for name in ("av", "Image")
        if hasattr(module, name)
    },
}
print(json.dumps(payload))
"""


def _probe(target_file: str) -> dict[str, Any]:
    result = subprocess.run(
        [sys.executable, "-I", "-c", _PROBE_CODE, str(_PLUGIN_DIR), target_file, *_HEAVY_TARGETS],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"探针子进程失败: {result.stderr}"
    return dict(json.loads(result.stdout.strip().splitlines()[-1]))


def _reset_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    """槽位复位为 None：强制下一轮真实走「首调导入」分支。"""
    monkeypatch.setattr(media_reviewer, "Image", None)
    monkeypatch.setattr(media_reviewer, "av", None)


class TestStructuralLazyImport:
    """装载期结构契约：导入成员模块不带重包。"""

    def test_media_reviewer_import_does_not_load_av_or_pil(self) -> None:
        payload = _probe("media_reviewer.py")

        assert payload["present"] == [], f"重包在装载期进 sys.modules: {payload['present']}"
        assert payload["slots_none"] == {"av": True, "Image": True}, "缺失哨兵槽位必须为 None（降级契约）"

    def test_media_review_service_import_does_not_load_av_or_pil(self) -> None:
        payload = _probe("media_review_service.py")

        assert payload["present"] == [], f"重包在装载期进 sys.modules: {payload['present']}"


class TestLazyResolveRealDependency:
    """首调解析：惰性取用回填真实模块并完成真实审阅。"""

    def test_lazy_resolve_backfills_real_modules(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _reset_slots(monkeypatch)

        image_module = media_reviewer._resolve_image()
        av_module = media_reviewer._resolve_av()

        assert getattr(image_module, "__name__", "") == "PIL.Image", "惰性取用返回真实 PIL.Image"
        assert getattr(av_module, "__name__", "") == "av", "惰性取用返回真实 PyAV"
        assert media_reviewer.Image is image_module, "槽位回填"
        assert media_reviewer.av is av_module, "槽位回填"

    def test_first_image_review_after_slot_reset_matches_module_level_semantics(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """区分度双输入：合规尺寸 valid 且槽位已回填真实模块；超限尺寸逐维报错。"""
        _reset_slots(monkeypatch)
        compliant = tmp_path / "ok.png"
        oversized = tmp_path / "big.png"
        PILImage.new("RGB", (10, 20)).save(compliant)
        PILImage.new("RGB", (100, 50)).save(oversized)

        ok = ImageReviewer.review(str(compliant), MediaReviewConfig(image_min_width=5))
        big = ImageReviewer.review(str(oversized), MediaReviewConfig(image_max_width=50))

        assert ok.is_valid is True
        assert media_reviewer.Image is PILImage, "首调后槽位持有真实模块"
        assert big.is_valid is False
        assert any("图片宽度 100px 超过最大限制" in e for e in big.errors)


class TestMissingDependencyAtCallTime:
    """依赖在首调时缺失：降级处理链不变（时点从装载期挪到首调期）。"""

    def test_image_review_degrades_when_pillow_missing(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        media = tmp_path / "a.png"
        PILImage.new("RGB", (10, 20)).save(media)
        monkeypatch.setitem(sys.modules, "PIL", None)
        _reset_slots(monkeypatch)

        result = ImageReviewer.review(str(media))

        assert result.is_valid is False
        assert result.errors
        assert "无法识别的图片文件" in result.errors[0]

    def test_video_metadata_degrades_when_pyav_missing(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setitem(sys.modules, "av", None)
        _reset_slots(monkeypatch)
        media = tmp_path / "a.mp4"
        media.write_bytes(b"not-a-real-video")

        result = VideoReviewer.review(str(media))

        assert result.is_valid is False
        assert result.errors == ["无法解析视频文件"]

    def test_keyframes_raise_when_pyav_missing(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setitem(sys.modules, "av", None)
        _reset_slots(monkeypatch)
        media = tmp_path / "a.mp4"
        media.write_bytes(b"not-a-real-video")

        with pytest.raises(ImportError, match="PyAV"):
            VideoReviewer.extract_keyframes(str(media))
