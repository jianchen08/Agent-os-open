# @feature: FP-0.2.二 角色扮演成熟化 Wave A（card_io 共享库） | @ci: python-coverage
"""card_io 重依赖（Pillow）惰性导入结构契约（Q23 宿主内存优化批二）。

card_io 的 JSON 面（load_card/save_card_json）与手写 chunk PNG 面
（write_png_card，struct/zlib 零第三方依赖）不需要 Pillow；只有
save_card_png（Pillow 写面）与 _load_from_png（Pillow 读面）用——模块级
from PIL import Image 使「装载了角色卡库但只走 JSON/零依赖 PNG」的进程
白付 Pillow（Q17 §3 同口径）。

结构性契约（子进程全新解释器，隔离 sys.modules）：
- 装载 card_io 本体不把 PIL 带进 sys.modules，且零依赖面
  （write_png_card → load_card round-trip）照常可用；
- 区分度对照（真依赖，两组输入）：save_card_png 占位图与真立绘底图两条
  路径各写出真实 PNG、load_card 用真实 Pillow 读回并逐字段相等，且 PIL
  在调用后才进 sys.modules（缺席源于惰性而非坏依赖）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SHARED = _REPO_ROOT / "plugins" / "shared"
_PLUGIN_DIR = _SHARED / "mode_roleplay"

# 探针：argv[1]=mode_roleplay 目录 argv[2]=shared 目录。
_CHILD_CODE = r"""
import importlib.util, json, sys, tempfile
from pathlib import Path

plugin_dir = Path(sys.argv[1])
shared_dir = Path(sys.argv[2])

sys.path.insert(0, str(plugin_dir))
if str(shared_dir) not in sys.path:
    sys.path.append(str(shared_dir))

unique = "q23_card_io_probe"
spec = importlib.util.spec_from_file_location(unique, plugin_dir / "card_io.py")
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
sys.modules[unique] = module
spec.loader.exec_module(module)

pil_absent_after_import = "PIL" not in sys.modules

card = {
    "spec": "chara_card_v3",
    "spec_version": "3.0",
    "data": {"name": "青岚", "description": "惰性导入契约测试卡", "tags": ["q23"], "extensions": {"x": 1}},
}

# 零依赖面（手写 chunk PNG，struct/zlib）：装载后即应可用
zero_dep_roundtrip = module.load_card(module.write_png_card(card)) == card

# 真依赖面（Pillow）：占位图与真立绘底图两组输入
out_dir = Path(tempfile.mkdtemp(prefix="q23_card_io_"))
placeholder_path = out_dir / "placeholder.png"
module.save_card_png(card, placeholder_path)  # cover=None → 真实 PIL Image.new
placeholder_loaded = module.load_card(placeholder_path.read_bytes())

cover_path = out_dir / "cover.png"
module.save_card_png(card, cover_path, cover_png_bytes=module.write_png_card(card))  # 真底图重编码
cover_loaded = module.load_card(cover_path.read_bytes())

print(json.dumps({
    "pil_absent_after_import": pil_absent_after_import,
    "zero_dep_roundtrip": zero_dep_roundtrip,
    "placeholder_roundtrip": placeholder_loaded == card,
    "cover_roundtrip": cover_loaded == card,
    "pil_present_after_call": "PIL" in sys.modules,
}, ensure_ascii=False))
"""


def _probe() -> dict[str, Any]:
    result = subprocess.run(
        [sys.executable, "-I", "-c", _CHILD_CODE, str(_PLUGIN_DIR), str(_SHARED)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"探针子进程失败: {result.stderr}"
    return dict(json.loads(result.stdout.strip().splitlines()[-1]))


class TestCardIoImportDoesNotLoadPillow:
    """装载期结构契约：导入 card_io 不带 Pillow；真读写时才惰性导入。"""

    def test_card_io_import_keeps_pillow_out_until_first_png_io(self) -> None:
        payload = _probe()

        assert payload["pil_absent_after_import"] is True, "装载 card_io 不得把 PIL 带进 sys.modules"
        assert payload["zero_dep_roundtrip"] is True, "零依赖 PNG 面（write_png_card/load_card）不依赖 Pillow"
        assert payload["placeholder_roundtrip"] is True, "真依赖：占位图路径真实 Pillow 写出且读回逐字段相等"
        assert payload["cover_roundtrip"] is True, "真依赖：真立绘底图路径真实 Pillow 重编码且读回逐字段相等"
        assert payload["pil_present_after_call"] is True, "真调用后 PIL 已进 sys.modules（惰性生效）"
