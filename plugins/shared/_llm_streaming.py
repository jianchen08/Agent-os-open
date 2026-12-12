"""流式协议翻译共享根裸模块——DSH 8 事件形态（块索引化）。

真源单源：本文件由 plugins/shared/llm/streaming.py 迁入（2026-11-04 网关化
第二步），llm 侧同名件退化为 re-export shim。消费者=网关（llm_service）与
provider 插件（llm_provider.* 契约方，如 llm_provider_sample/dsh_adapter），
双方经共享根裸名 import（bootstrap 注入 plugins/shared 根可达）。

—— 以下为原 streaming.py docstring ——
llm.complete_stream 流式协议翻译——DSH 8 事件形态（块索引化）。

把 adapter 归一化 chunk（``on_chunk`` 契约：``{"type", "content"}`` 与
``{"type": "tool_call", "tool_calls": [...]}``）翻译为块索引化事件序列：

- ``block_start{index, block_type}`` / ``text_delta{index, text}`` /
  ``reasoning_delta{index, text}`` / ``tool_call_delta{index, id?, name?,
  arguments_delta}`` / ``block_end{index, block}`` / ``usage{input_tokens,
  output_tokens, ...}`` / ``finish{reason}`` / ``keepalive``。
- 每个 text/reasoning/tool-call 块独立 index，增量按 index 归组；类型切换先
  闭旧块再开新块。并行 tool_call 块（不同流 index）同时保持打开，增量按各自
  块索引发出，收尾统一闭合。
- tool 参数 ``arguments_delta`` 为原始 JSON 字符串增量累积，不中途解析。
- ``finish`` 幂等：断流兜底（finish 前异常）由调用方补发 ``finish{reason:
  error}``，重复触发安全。

事件词汇为 DSH 形态定稿（方案 2026-08-26 变更#1），旧名
``thinking_start/thinking_chunk/thinking_end/stream_chunk/stream_keepalive``
退役，本模块不产出旧事件。
"""
from __future__ import annotations

import os
import zlib
from dataclasses import dataclass, field
from typing import Any

# OpenBLAS 线程数须在 numpy 首次导入前定下（本模块经 simurg 引入 numpy，是进程内
# 首个 numpy 导入点）：OpenBLAS 装载时按逻辑核数起工作线程，每个线程提交一块
# 从不触碰的 32 MB 缓冲，只占提交额不占物理内存。流式退化检测是单线程运算，
# 1 个线程足够；用户已显式设置时不覆盖。
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

from simurg import CORRUPT, SUSPECT, Simurg, features as _simurg_features  # noqa: E402
from simurg.core import REGISTRY  # noqa: E402

# ── simurg 运行期补丁：装饰字符游程排除（2026-11-24 误杀根因）────────────
# 上游 `_RUN_EXCLUDE` 只排单线制表符（─ U+2500 / │ U+2502）与少量 ASCII 装饰，
# 同属 Unicode Box Drawing 的双线制表符（═ 等）未排。模型画双线拓扑图时
# `════════...`（≥20 连发）命中 rules 的 `max_char_run >= 0.5` 分支（0.7 分
# 单飞越过杀线 0.600001）；且 max_char_run 在引擎内单调累积——一次 `═` 游程
# 之后每个检查点都复报 `long same-char run`，同流后续合法内容（Markdown 表格
# 等）随下一检查点被整段截断。2026-11-24 装机会话 7fb38fe89e82 一天 19 次
# 零产出失败、23 条截断留证，正文留证 `channel=text chars=355
# reasons="long same-char run"`，原文为 `├═══ S0 产品层 ═══...`。
# 排除语义与上游对 ─/│ 的处理同构：装饰线游程不是退化证据；真退化仍由
# repeat_rate+zlib 硬复读线与其余四检测器兜底，emoji/字母/数字游程不受影响。
_RUN_DECOR_CHARS = frozenset(chr(cp) for cp in range(0x2500, 0x2580)) | frozenset("+")
"""Unicode Box Drawing 全块（U+2500–U+257F）与 diff 统计条 `+`：装饰性线条，不计退化游程。

`simurg._RUN_EXCLUDE` 已含 `-`/`=`/`─`/`│`，漏 `+` 导致 `git diff --stat` 的
`+++++`（≥20 连发）永久锁死 `max_char_run` 并在收尾误杀（2026-12-02 装机
7fb38fe89e82 seq=4427 现场）。"""


def _extend_simurg_run_exclude() -> None:
    """把装饰字符并入 simurg 游程排除集（幂等；上游集缺失即 fail-fast）。"""
    excluded = getattr(_simurg_features, "_RUN_EXCLUDE", None)
    if not isinstance(excluded, set):
        raise RuntimeError(
            "simurg._RUN_EXCLUDE 缺失或非 set：退化检测游程口径契约漂移，拒绝静默降级"
        )
    excluded |= _RUN_DECOR_CHARS


_extend_simurg_run_exclude()


@dataclass(frozen=True)
class StreamEvent:
    """一个待推送的流式事件（event 名 + 载荷）。"""

    event: str
    payload: dict[str, Any]


# finish reason 词汇收敛：LLM 返回的未知结束原因（如 content_filter）映射 stop，
# 消费端只按 stop/length/tool_calls/error/interrupted 五值渲染（interrupted =
# 调用方停止，llm_core 取消路径的半截返回语义）。
_FINISH_REASON_MAP: dict[str | None, str] = {
    None: "stop",
    "stop": "stop",
    "length": "length",
    "tool_calls": "tool_calls",
    "error": "error",
    "interrupted": "interrupted",
}


def map_finish_reason(reason: str | None) -> str:
    """把 adapter 返回的 finish_reason 收敛为协议五值之一（stop/length/tool_calls/error/interrupted）。"""
    return _FINISH_REASON_MAP.get(reason, "stop")


# ── 流式退化循环检测（单点真源）────────────────────────────────────────
# 落点：协议翻译器，不是某个 provider 的消费回调。网关（llm_service）与所有
# provider 插件（llm_provider.<type>.complete_stream）都经 StreamTranslator 产出
# DSH 事件，检测器放在这里才是一次覆盖两条路径（2026-11-07 事故：思考通道原地
# 刷同一 emoji 452 次，13 分钟无任何一层拦截）。
#
# 引擎 = 成熟件 SIMURG 1.0.4（Apache-2.0，流中截断 LLM 解码退化的 conformal
# 五检测器融合，自带 reasons/onset），自研四信号 RepetitionGuard 整体退役
# （2026-11-12 装机 12bb 会话一天 14 次误判、ev06 留证四信号重放全不命中=
# 不可自证，换件裁定见 ADR 2026-11-12-degen-detector-simurg-adoption）。
# 必带配置两条（调研文档 §3 vetting 实测，缺一必炸）：
_EXPECTED_SCRIPTS = ("latin", "cjk")
"""默认 ``('latin','cyrillic')`` 不含汉字 → 中英混排被 foreign-script 规则
误杀（实测 8/14 真实留证误杀）。必须显式带 cjk。"""
_SIMURG_DETECTORS = ("rules", "ngram", "sketch", "simhash", "entropy")
"""显式剔除 pulse 深度分层：环境有 torch 时它自动激活且不受 corrupt_at 控制
（实测融合 p 恒 1.00 乱报）。显式列表同时杜绝「生产 numpy-only 静默降级 vs
开发环境 torch 在场」的环境差异。"""
_HOLD_CHARS = 350
"""首检前滞留字符数（引擎默认）：simurg 的零泄漏 hold 语义不启用（Verdict
的 released 面不被消费，流式 UX 照常直出），此值只决定首个检查点位置——
350 字符处做首检并冻结干净前缀基线。"""
_CHECK_EVERY_CHARS = 400
"""检查点间隔（引擎默认，字符）：检测延迟上界。"""
_CORRUPT_AT = 0.85
"""融合杀线覆盖值（覆盖校准件默认 0.600001）。

融合 p = 最强单检测器分 + 双路独立佐证 0.12（simurg ``ConformalEnsemble.fuse``）。
0.85 的取值语义：**单一中等信号（≤0.75）与弱双路（0.70+0.12=0.82）只标 suspect、
不杀；强佐证（≥0.73+0.12=0.85）或 rules 硬线（≥0.85）才进仲裁**。校准件
learned_weight 等其余参数保持默认（Simurg 构造后改 fusion 属性生效；构造参数会被
校准件覆盖）。"""
_ENGINE_ROTATE_CHARS = 4000
"""单引擎实例最大喂入字符数（防 CMS 哈希桶饱和）：simurg ``CountMinSketch`` 宽
2048、无滑窗无衰减，38K~50K 字符长思考上纯唯一文本碰撞率也会把 ``repeat_rate``
推到 0.56~0.66。每 4,000 字符（≈1,000 shingle，桶碰撞率 <5%）带重叠尾窗平滑轮换，
既清历史碰撞又防干净前缀稀释中段爆发的真循环。"""
_ENGINE_ROTATE_OVERLAP = 1200
"""轮换与持续确认预热的重叠尾窗长度（字符）：保留近期 1,200 字符使跨界循环无缝
承接，且下个检查点落在 +400 新字符处。"""
_WIDE_ZLIB_WINDOW_CHARS = 1800
"""宽尾窗压缩比窗口（字符）：600 字符窗装不下 200+ 字符长块的 5~6 轮重复；双窗
取 min(600, 1800) 使 2~3 轮正常相似（≥0.24）与 5~6+ 轮真退化（≤0.20）清晰分离。"""
_REPEAT_ZLIB_KILL_BAR = 0.23
"""复读类判杀的实时双窗压缩比上限（允许 2~3 轮内合理相似，5~6 轮以上确定退化）。
分离契约：2~3 轮块/模板/代码对比落在 0.248~0.650；5~6+ 轮真退化环落在 0.013~0.227。
实时计算同时绕开 simurg `_zlib_ratio` 每 200 字符才刷新的滞后缓存。"""
_REPEAT_ZLIB_INSTANT_BAR = 0.10
"""极低熵立判门槛：尾部压缩比 <0.10（emoji 刷屏 0.017 / 13 字短语 0.058 /
短应答 60 轮 0.053）单窗已坐实十余轮以上死循环，无需等待二次确认。"""
_REPEAT_ZLIB_FINISH_BAR = 0.15
"""流收尾 ``finish()`` 终判的未确认复读门槛：流已自然结束、无后续字符可复验，
仅极低熵退化（如短应答重复×60）补拦，不误杀正常完成回复。"""
_CONFIRM_STRIKES = 2
"""流中复读持续确认次数（压缩比落在 0.10~0.23 区间时）：首次命中降级 suspect
并带 1,200 字符重叠续跑 +400 新字符，连续第二次仍命中才确认截断；若新内容推进
回到 clean 则计数归零。"""

# ── 结构豁免仲裁（旧守卫唯一保留资产）───────────────────────────────
# simurg 无结构内容豁免：schema/代码模板倾倒（合法重复）会被拦（调研文档 §D，
# 11-10 误判回归的教训形态）。仲裁：corrupt ∧ 主因含 repetition ∧ 重复单元
# 结构符号密集 → 降级 suspect 放行 + 留证注明豁免。粒度=重复单元级（容忍数字
# 漂移的最优周期对齐导出单元），勿用窗级粗比替代语义——窗级在混合流（干净
# 前缀+退化尾部）会把前缀的结构密度错记到退化段头上。
_STRUCTURAL_CHARS = frozenset('=(){}[]<>|&;"\':-*#')
"""结构符号集（旧守卫 ``_REPETITION_LINE_STRUCTURAL_CHARS`` 原样继承——经
生产回归验证的资产）。"""
_THINKING_SOFT_REASONS = (
    "numeric dump",
    "semantic drift",
    "structural artifacts",
    "surprise collapse",
)
"""思考通道只标记不杀的判定原因（非复读统计信号）。

思考通道常含编号清单、哈希/计数、代码/脚本片段与技术英文说明，simurg 的
``digit_frac > 0.28`` 数字倾倒线、semantic drift、``structural_density > 1.2``
结构符号线与 surprise collapse 会在这些合法内容上触发：

- 2026-11-12 装机 15:19~15:42 六例 ``digit_frac 0.29~0.37``（编号核验清单）；
- 17:58 一例 371 字符技术英文（凭据/端口排查）被 ``structural artifacts
  density=1.3`` 杀断，原文无任何重复；
- 19:01 一例构建脚本内容被 ``surprise collapse low_frac=0.96; semantic drift
  hamming=0.56`` 杀断，原文是 ``deploy/build_mobile.sh`` 的 for 循环片段。

思考面不面向用户，这些非复读统计信号单独出现时降级 suspect；复读/词汇崩塌/
同字符长串仍按原判据杀断。
"""
_TEXT_SOFT_REASONS = ("semantic drift", "structural artifacts", "surprise collapse")
"""正文通道只标记不杀的非复读统计信号（须另过 ``_TEXT_SOFT_ZLIB_BAR`` 尾部门槛）。

正文通道此前对软信号一律不豁免：两路软信号同时过 0.5 即凑成「双路独立佐证」
（+0.12）越线判杀，而这两路在正常的技术内容上会一起亮——

- 2026-12-08 装机 11:24（``7fb38fe89e82``）：压缩输出被 ``structural artifacts
  density=3.3; semantic drift hamming=0.58`` 杀断（p=0.87），无重复单元、尾部
  压缩比 0.42。``structural artifacts`` 数的是 ``.py``/``.json``/``https://``/
  ``###`` 每百字符出现次数，快照实体清单本就是一串文件路径与 URL；
  ``semantic drift`` 是尾部与开头基线的词汇差异，输出从中文叙述转到路径清单
  自然就大。

数字倾倒不在其内：正文数字倾倒是真退化形态（回归矩阵正例），保持判杀。
"""
_THINKING_HARD_REPEAT_MARKS = (
    "repetition loop",
    "vocabulary collapse",
    "long same-char run",
)
"""思考通道硬复读判据标记（rules 检测器，全部带 zlib/词汇佐证）：命中任一
即真退化，不适用统计类豁免。"""
_TAIL_ZLIB_WINDOW_CHARS = 600
"""豁免压缩比测量窗（与 simurg StreamFeatures 尾窗同宽 600 字符）。"""
_TAIL_ZLIB_MIN_CHARS = 120
"""压缩比测量最小字符数（features.py 的 zlib 下限同款；不足按 0=不豁免）。"""
_THINKING_SKETCH_ZLIB_BAR = 0.25
"""thinking 通道统计类信号（sketch 累计 + rules 中等复读）判杀豁免的尾部压缩比下限。

实测分界（2026-11-22 dev 留证 + 合成对照，zlib level 6 / 600 字符窗）：
真退化环 0.03~0.18（emoji 0.03 / 13 字符短语 0.058 / 时间戳模板 0.149 /
中文逐字环 0.18）；枚举型长思考 0.317~0.482（ev15/ev16 同族尾部 + 合成
枚举流 kill 点 0.357）。0.25 居中：漏放真退化余量 ~0.07，误杀枚举余量
~0.067。判据语义与 rules 硬复读线的 ``zlib < 0.32`` 佐证同构——sketch
检测器缺这层佐证是本次误判根因。"""
_TEXT_SOFT_ZLIB_BAR = 0.25
"""正文通道软信号判杀豁免的尾部压缩比下限。

软信号本身不证明原地打转，只有尾部确实低熵（真有重复）才保留判杀。取值与
``_THINKING_SKETCH_ZLIB_BAR`` 同口径：真退化环 0.03~0.18，路径清单等正常技术
内容 0.32 以上（2026-12-08 装机现场 0.42）。两个门槛各管一个通道的裁决，
调其中一个不应带动另一个。"""
_VETO_THRESHOLD = 0.10
"""重复单元结构符号占比的豁免线（可调）。实测分开线：schema 单元 ~0.19 /
代码单元 ~0.13 要放，模板 ~0.05 / 块复读 ~0.02 / emoji 0.000 要拦。"""
_UNIT_MIN_PERIOD = 8
"""重复单元的最小周期（1-7 字符周期属字符级倾倒，不是结构内容，不适用豁免）。"""
_UNIT_MAX_PERIOD = 240
"""重复单元的最大周期（更长周期由 simurg 引擎直接判，结构豁免不适用）。"""
_UNIT_AGREE_BAR = 0.55
"""周期确认线：末窗对该周期的全窗一致率下限（容忍数字漂移——schema 的
``field_9``→``field_10``、模板的时间戳递增都靠它放行单元导出）。"""
_VETO_NEIGHBORHOOD_CHARS = 480
"""豁免分析的 onset 邻域长度（任务口径 ~400 字符；取 480 = 2×最大周期，
保证窗口装得下两个完整周期做对齐）。"""
_REPETITION_EVIDENCE_CHARS = 2000
"""判定退化时留证落日志的原文尾部长度（字符）。"""
_STREAM_BUFFER_CHARS = 4000
"""每通道滚动缓冲长度（宽尾窗压缩比 1800 / 重叠预热 1200 / 留证尾部 2000 共用）。"""


def _structural_ratio(text: str) -> float:
    """结构符号字符占比（JSON/代码排版判据的度量）。"""
    if not text:
        return 0.0
    hits = sum(1 for ch in text if ch in _STRUCTURAL_CHARS)
    return hits / len(text)


def _repetition_unit(tail: str) -> tuple[str | None, int | None, float]:
    """从 onset 邻域导出重复单元（容忍数字漂移的最优周期对齐）。

    两阶段：先全窗一致率选主导周期（schema 的 ``field_N`` 下标递增、模板的
    时间戳递增只差个别字符，一致率仍高），再在窗内找该周期的最优对齐窗，
    取一个完整周期作为重复单元。严格精确匹配（simurg 自带
    ``find_loop_onset`` 的第二阶段）会被数字漂移击碎——实测代码/schema 夹具
    全数失配，故自持容忍对齐。

    Returns:
        (重复单元文本或 None, 周期或 None, 最优对齐窗一致率)。
        无可确认周期（一致率低于 ``_UNIT_AGREE_BAR`` 或窗太短）时单元为 None
        ——豁免不适用，corrupt 照常生效。
    """
    n = len(tail)
    if n < _UNIT_MIN_PERIOD * 3:
        return None, None, 0.0
    best_p, best_agree = None, 0.0
    for p in range(_UNIT_MIN_PERIOD, min(_UNIT_MAX_PERIOD, n // 2) + 1):
        agree = sum(tail[i] == tail[i + p] for i in range(n - p)) / (n - p)
        if agree > best_agree:
            best_p, best_agree = p, agree
    if best_p is None or best_agree < _UNIT_AGREE_BAR:
        return None, None, best_agree
    p = best_p
    best_j, best_matches = 0, -1
    for j in range(0, n - 2 * p + 1):
        matches = sum(tail[j + k] == tail[j + p + k] for k in range(p))
        if matches > best_matches:
            best_j, best_matches = j, matches
    return tail[best_j : best_j + p], p, best_matches / p


def _soft_verdict(reasons: list[str], tags: tuple[str, ...]) -> bool:
    """判定是否只由给定的非复读统计软信号构成（不含复读/词汇崩塌等硬信号）。"""
    return bool(reasons) and all(any(tag in reason for tag in tags) for reason in reasons)


def _thinking_soft_verdict(reasons: list[str]) -> bool:
    """思考通道判定是否只由非复读统计信号构成（不含复读/词汇崩塌）。"""
    return _soft_verdict(reasons, _THINKING_SOFT_REASONS)


def _text_soft_verdict(reasons: list[str]) -> bool:
    """正文通道判定是否只由非复读、非数字倾倒的统计软信号构成。"""
    return _soft_verdict(reasons, _TEXT_SOFT_REASONS)


def _thinking_stat_soft_verdict(reasons: list[str]) -> bool:
    """思考通道判定是否只含统计类复读信号与软信号（无硬复读佐证）。

    统计类信号两类（都缺压缩比佐证，都可能被枚举型长内容自然触发）：
    - sketch 检测器的 Count-Min 计数只增不减，12 字符 shingle 在逐项核对式
      长思考（枚举坐标/文件/条目）中自然复现（2026-11-16 dev ev15/ev16 与
      装机 74835 同族误杀现场）；reason 恒带 ``maxcount`` 标记。
    - rules 的中等复读分支 ``repetition rate=0.7x``（不带 zlib/maxcount）：
      长枚举流上 repeat_rate 同样会自然爬过 0.72（2026-11-24 合成枚举实测
      rate=0.72、尾部 zlib=0.383 仍属健康内容），且 0.80 杀线下它只在与
      sketch 双路佐证时才 kill。

    判别面：``_THINKING_HARD_REPEAT_MARKS`` 三类（含 ``repetition loop`` 的
    zlib 佐证线）与未知硬信号（foreign-script 等）出现即不豁免；通过者还要
    过 ``_THINKING_SKETCH_ZLIB_BAR`` 尾部压缩比门槛才降级 suspect。
    """
    if not reasons:
        return False
    for reason in reasons:
        if any(mark in reason for mark in _THINKING_HARD_REPEAT_MARKS):
            return False
        if "repetition" in reason and "maxcount" not in reason:
            continue  # rules 中等复读分支：统计类，交 zlib 门槛裁决
        if "maxcount" not in reason and not any(
            tag in reason for tag in _THINKING_SOFT_REASONS
        ):
            return False
    return True


def _tail_compress_ratio(buffer: str, window: int = _TAIL_ZLIB_WINDOW_CHARS) -> float:
    """尾部压缩比（zlib level 6；窗宽与最小长度见常量）。

    低熵逐字环的尾部高度可压缩（<0.2），枚举/推敲型长思考的信息密度健康
    （>0.3）——两者在该度量上天然分离，是区分「真退化」与「正常长思考」
    的主判据（rules 硬复读线同款思路：repeat_rate 佐证 zlib < 0.32）。
    """
    raw = buffer[-window:].encode("utf-8", "ignore")
    if len(raw) < _TAIL_ZLIB_MIN_CHARS:
        return 0.0
    return len(zlib.compress(raw, 6)) / max(1, len(raw))


def _effective_tail_zlib(buffer: str) -> float:
    """实时双窗尾部压缩比 ``min(600 窗, 1800 窗)``。

    600 字符窗快速捕捉短周期高频复读，1800 字符窗覆盖 200+ 字符长块的 5~6+ 轮
    重复；取较小值既保留短周期灵敏度，又让 2~3 轮局部相似与 5~6+ 轮真退化分离。
    """
    short = _tail_compress_ratio(buffer, _TAIL_ZLIB_WINDOW_CHARS)
    if short == 0.0 or len(buffer) <= _TAIL_ZLIB_WINDOW_CHARS:
        return short
    wide = _tail_compress_ratio(buffer, _WIDE_ZLIB_WINDOW_CHARS)
    return min(short, wide) if wide > 0.0 else short


def _apply_kill_line(fusion: Any) -> None:
    """覆盖融合杀线为 ``_CORRUPT_AT``，并保证 suspect 带在杀线以下。

    必须在引擎实例化后改 fusion 属性：Simurg 构造参数会被自动加载的校准件
    覆盖（死参数，ADR 2026-11-12 已记录）。
    """
    fusion.corrupt_at = _CORRUPT_AT
    if fusion.suspect_at >= _CORRUPT_AT:
        fusion.suspect_at = _CORRUPT_AT - 0.05


def _make_engine() -> Simurg:
    """构造一个 simurg 引擎实例（必带配置在此单点收敛）。"""
    engine = Simurg(
        expected_scripts=_EXPECTED_SCRIPTS,
        hold=_HOLD_CHARS,
        check_every=_CHECK_EVERY_CHARS,
        detectors=REGISTRY.build(list(_SIMURG_DETECTORS)),
    )
    _apply_kill_line(engine.fusion)
    return engine


def _preseed_engine(overlap: str) -> Simurg:
    """构造带重叠尾窗预热的引擎（CMS 轮换与持续确认复用）：不触发重叠区首检，
    下一次检查点落在后续 ``_CHECK_EVERY_CHARS`` 新字符处。"""
    engine = _make_engine()
    if overlap:
        engine.f.feed(overlap)
        engine.f.freeze_baseline()
        # 显性技术债（simurg 1.0.4）：
        # (1) 妥协：直接写私有属性 _released / _next_check 实现带重叠尾窗预热；
        # (2) 升级触发：simurg 上游提供公共 preseed/warm-start 接口或升级至 1.1+/2.x 时替换；
        # (3) 复核期限：下次升级 simurg 依赖时同步复核（由单元测试锁两属性在位）。
        engine._released = True  # noqa: SLF001
        engine._next_check = engine.f.total_len + _CHECK_EVERY_CHARS  # noqa: SLF001
    return engine


@dataclass
class _ChannelVerdict:
    """单通道最近一次判定快照（留证与 suspect 标记的数据面）。"""

    state: str = "clean"
    p_corrupt: float = 0.0
    reasons: list[str] = field(default_factory=list)
    onset_char: int | None = None
    """环起点（绝对字符位：通道已收字符 + 引擎相对位）。"""
    exempted: bool = False
    """豁免是否生效（结构豁免或思考通道软信号降级时均为真）。"""
    unit_structural_ratio: float | None = None
    """重复单元结构符号占比（豁免度量；未导出单元时为 None）。"""
    unit_period: int | None = None
    """重复单元周期（字符）。"""
    tail_zlib: float | None = None
    """corrupt 判定点的尾部压缩比（sketch 豁免门槛度量；仅 corrupt 仲裁填写）。"""


class DegenerationDetector:
    """流式输出退化循环检测（正文/思考双通道，simurg 引擎 + 结构豁免仲裁）。

    退化形态 = 模型在同一次调用内部原地打转。判定三态：

    - **clean**：照常。
    - **suspect**：融合分越过 suspect 线（或 corrupt 被结构豁免降级）——只
      标记不杀（流照常产出，``suspect_channels`` 留痕供结果面携带）。
    - **corrupt**（未被豁免）：判退化，调用方应停止生成。

    结构豁免仲裁：corrupt ∧ 判定原因含 repetition ∧ 重复单元结构符号密集
    （≥ ``_VETO_THRESHOLD``）→ 降级 suspect 放行。schema/代码模板倾倒属
    合法重复，simurg 裸判定会拦（11-10 误判回归教训），仲裁放行后旧引擎已
    终态不可逆，换新引擎续跑（基线重冻结，等价旧守卫的 streak 复位）。

    思考通道软信号豁免：corrupt 原因仅由非复读统计信号（numeric dump /
    semantic drift / structural artifacts / surprise collapse）构成 → 降级
    suspect 放行（编号清单/哈希/技术英文/构建脚本属合法思考内容，2026-11-12
    装机误杀现场）；复读/词汇崩塌/同字符长串仍杀。

    正文通道软信号豁免：corrupt 原因仅由 semantic drift / structural artifacts /
    surprise collapse 构成、且尾部压缩比 ≥ ``_TEXT_SOFT_ZLIB_BAR`` → 降级
    suspect 放行（路径密集的技术内容会被这两路统计信号同时点亮，2026-12-08
    装机压缩输出误杀现场）；尾部低熵、数字倾倒、复读/词汇崩塌/同字符长串仍杀。

    思考通道 sketch 累计豁免：corrupt 原因只含 sketch 计数信号（maxcount）
    与软信号、且尾部压缩比 ≥ ``_THINKING_SKETCH_ZLIB_BAR`` → 降级 suspect
    放行（CMS 计数器在长流上自然累积，逐项核对式长思考被误杀，2026-11-16
    dev ev15/ev16 与装机 74835 同族现场）；硬复读佐证在场或压缩比低于门槛
    （低熵逐字环）仍杀。

    按通道独立计度（思考先退化不代表正文退化），每通道一个 simurg 实例。
    检测器只判不杀：kill 位置由路径决定——网关侧 on_chunk 返回 ``"stop"``
    由 adapter 截断；provider 插件侧读 ``StreamTranslator.stopped`` 自行收流。
    """

    def __init__(
        self,
        *,
        corrupt_at: float = 0.7,
        suspect_at: float = 0.5,
    ) -> None:
        self._corrupt_at = corrupt_at
        self._suspect_at = suspect_at
        self._engines: dict[str, Simurg] = {}
        self._rebase: dict[str, int] = {}
        """当前引擎出生时的通道已收字符数（引擎相对 onset → 绝对位换算）。"""
        self._buffers: dict[str, str] = {}
        self._seen: dict[str, int] = {}
        self._verdicts: dict[str, _ChannelVerdict] = {}
        self._suspects: dict[str, _ChannelVerdict] = {}
        self._confirm_strikes: dict[str, int] = {}

    # ── 判定入口 ──────────────────────────────────────────

    def feed(self, channel: str, text: str) -> bool:
        """喂入一段增量文本，返回该通道是否已判退化（corrupt 且未豁免）。

        Args:
            channel: 通道标识（``text`` 正文 / ``thinking`` 思考）——各自独立计度。
            text: 本次增量（可为空串，空串不参与判定）。

        Returns:
            True = 该通道 corrupt 判定未被豁免且通过持续确认，调用方应停止生成。
        """
        if not text:
            return False
        prev_buf = self._buffers.get(channel, "")
        self._buffers[channel] = (prev_buf + text)[-_STREAM_BUFFER_CHARS:]
        seen = self._seen.get(channel, 0) + len(text)
        self._seen[channel] = seen
        engine = self._engines.get(channel)
        if engine is None:
            engine = _make_engine()
            self._engines[channel] = engine
            self._rebase[channel] = seen - len(text)
        elif (
            engine.f.total_len >= _ENGINE_ROTATE_CHARS
            and self._confirm_strikes.get(channel, 0) == 0
        ):
            overlap = prev_buf[-_ENGINE_ROTATE_OVERLAP:]
            engine = _preseed_engine(overlap)
            self._engines[channel] = engine
            self._rebase[channel] = max(0, seen - len(text) - len(overlap))
        return self._arbitrate(channel, engine.feed(text), from_finish=False)

    def finish(self, channel: str) -> bool:
        """流收尾终判：返回该通道是否判退化（corrupt 且未豁免）。

        短应答连发不足首个检查点长度（``_HOLD_CHARS``），流中永不触发；引擎
        的 finish 终判补上拦口径（「重复×60」确属退化内容，2026-11-12 裁定）。
        通道从未喂过文本时恒 False。
        """
        engine = self._engines.get(channel)
        if engine is None:
            return False
        return self._arbitrate(channel, engine.finish(), from_finish=True)

    # ── 仲裁 ──────────────────────────────────────────────

    def _reset_engine(self, channel: str, *, with_overlap: bool) -> None:
        """重建通道引擎：结构/软豁免清空上下文；低熵观望/持续确认带重叠尾窗续跑。"""
        if with_overlap:
            overlap = self._buffers.get(channel, "")[-_ENGINE_ROTATE_OVERLAP:]
            self._engines[channel] = _preseed_engine(overlap)
            self._rebase[channel] = max(0, self._seen.get(channel, 0) - len(overlap))
        else:
            self._engines[channel] = _make_engine()
            self._rebase[channel] = self._seen.get(channel, 0)

    def _arbitrate(self, channel: str, verdict: Any, *, from_finish: bool = False) -> bool:
        """引擎判定 → 豁免与持续确认仲裁 → 三态落账。返回是否应杀。"""
        reasons = [str(r) for r in (verdict.reasons or [])]
        state = str(verdict.state)
        if state != CORRUPT:
            info = _ChannelVerdict(
                state=state,
                p_corrupt=float(verdict.p_corrupt),
                reasons=reasons,
                onset_char=self._absolute_onset(channel, verdict),
            )
            self._verdicts[channel] = info
            if state == SUSPECT:
                self._suspects[channel] = info
            elif verdict.p_corrupt > 0:
                self._confirm_strikes[channel] = 0
            return False

        buf = self._buffers.get(channel, "")
        unit, period, _unit_agree = _repetition_unit(buf[-_VETO_NEIGHBORHOOD_CHARS:])
        unit_ratio = _structural_ratio(unit) if unit is not None else None
        repetition_driven = any("repetition" in r for r in reasons)
        soft_thinking = channel == "thinking" and _thinking_soft_verdict(reasons)
        tail_ratio = _effective_tail_zlib(buf)
        soft_text = (
            channel == "text"
            and _text_soft_verdict(reasons)
            and tail_ratio >= _TEXT_SOFT_ZLIB_BAR
        )
        stat_soft_thinking = (
            channel == "thinking"
            and _thinking_stat_soft_verdict(reasons)
            and tail_ratio >= _THINKING_SKETCH_ZLIB_BAR
        )
        struct_exempt = bool(
            repetition_driven
            and unit is not None
            and unit_ratio is not None
            and unit_ratio >= _VETO_THRESHOLD
        )
        entropy_exempt = bool(repetition_driven and tail_ratio >= _REPEAT_ZLIB_KILL_BAR)
        finish_exempt = bool(
            from_finish
            and repetition_driven
            and self._confirm_strikes.get(channel, 0) < _CONFIRM_STRIKES - 1
            and tail_ratio >= _REPEAT_ZLIB_FINISH_BAR
        )
        # 持续确认：0.10..0.23 区间复读需流中连续两次命中（跨 +400 新字符仍重复）才确认。
        pending_confirm = False
        if (
            not (
                struct_exempt
                or soft_thinking
                or soft_text
                or stat_soft_thinking
                or entropy_exempt
                or finish_exempt
            )
            and not from_finish
            and repetition_driven
            and tail_ratio >= _REPEAT_ZLIB_INSTANT_BAR
        ):
            strikes = self._confirm_strikes.get(channel, 0) + 1
            self._confirm_strikes[channel] = strikes
            pending_confirm = strikes < _CONFIRM_STRIKES

        exempted = bool(
            struct_exempt
            or soft_thinking
            or soft_text
            or stat_soft_thinking
            or entropy_exempt
            or finish_exempt
            or pending_confirm
        )
        info = _ChannelVerdict(
            state=SUSPECT if exempted else CORRUPT,
            p_corrupt=float(verdict.p_corrupt),
            reasons=reasons,
            onset_char=self._absolute_onset(channel, verdict),
            exempted=exempted,
            unit_structural_ratio=unit_ratio,
            unit_period=period,
            tail_zlib=tail_ratio,
        )
        self._verdicts[channel] = info
        if exempted:
            # 降级 suspect 放行 + 豁免留痕；旧引擎 corrupt 终态不可逆，换新续跑
            self._suspects[channel] = info
            if not pending_confirm:
                self._confirm_strikes[channel] = 0
            self._reset_engine(
                channel,
                with_overlap=bool(entropy_exempt or pending_confirm),
            )
            return False
        return True

    def _absolute_onset(self, channel: str, verdict: Any) -> int | None:
        """引擎相对环起点 → 通道绝对字符位（跨引擎重建换算）。"""
        onset = verdict.onset_char
        if onset is None:
            return None
        return self._rebase.get(channel, 0) + int(onset)

    # ── 状态查询（translator 留证/结果面消费）────────────────

    def seen(self, channel: str) -> int:
        """该通道累计字符数（截断留证用）。"""
        return self._seen.get(channel, 0)

    def recent(self, channel: str, limit: int = _REPETITION_EVIDENCE_CHARS) -> str:
        """该通道最近 ``limit`` 字符原文（截断留证；与判定同源同缓冲）。"""
        return self._buffers.get(channel, "")[-max(0, limit) :]

    def verdict(self, channel: str) -> _ChannelVerdict | None:
        """该通道最近一次判定快照（无判定记录返回 None）。"""
        return self._verdicts.get(channel)

    def suspect_channels(self) -> dict[str, _ChannelVerdict]:
        """suspect 态通道快照（只标记不杀；含结构豁免降级的通道）。"""
        return dict(self._suspects)


@dataclass
class _ToolBlockState:
    """单个 tool_call 块的累积状态（按块索引独立，并行工具互不污染）。"""

    id: str = ""
    name: str = ""
    arguments: list[str] = field(default_factory=list)


class StreamTranslator:
    """chunk → 块索引化事件 的纯翻译器（无 IO，可独立单测）。

    状态：当前活动的块（类型 + 索引）与各块累积内容。块索引按开块顺序分配
    （text/reasoning/tool_call 共享同一递增序列——DSH 形态块索引化）。
    并行 tool_call 块保持打开直到类型切换或 finish 统一闭合。
    """

    def __init__(
        self,
        degeneration_detector: DegenerationDetector | None = None,
    ) -> None:
        self._next_index = 0
        # 当前活动块（最近写入的块）
        self._open_type: str | None = None
        self._open_index = -1
        self._open_text: list[str] = []
        # tool_call 块：流 index → 块索引；块索引 → 累积状态；打开顺序表
        self._tool_stream_to_block: dict[int, int] = {}
        self._tool_blocks: dict[int, _ToolBlockState] = {}
        self._open_tool_indices: list[int] = []
        self.finished = False
        # 退化循环检测器：缺省启用（显式传 None 也用默认档；测试注入口子保留）
        self._degeneration = degeneration_detector or DegenerationDetector()
        self.stopped = False
        """判定退化循环后置真：此后 translate 不再产出事件，调用方应停止生成。"""
        self.stop_reason: str | None = None
        """停止原因（现役仅 ``repetition``；None = 未触发）。"""
        self.stop_channel: str | None = None
        """命中退化的通道（``text`` / ``thinking``；None = 未触发）。"""

    # ── 块管理 ────────────────────────────────────────────

    def _tool_block_end(self, index: int) -> StreamEvent:
        """构造 tool_call 块的 block_end（块索引 → 累积 payload）。"""
        state = self._tool_blocks.get(index, _ToolBlockState())
        return StreamEvent(
            "block_end",
            {
                "index": index,
                "block": {
                    "block_type": "tool_call",
                    "id": state.id,
                    "name": state.name,
                    "arguments": "".join(state.arguments),
                },
            },
        )

    def _close_block(self) -> list[StreamEvent]:
        """闭当前活动块：产出 block_end{index, block}。无活动块返回空。"""
        if self._open_type is None:
            return []
        if self._open_type == "tool_call":
            index = self._open_index
            event = self._tool_block_end(index)
            self._open_tool_indices = [i for i in self._open_tool_indices if i != index]
        else:
            event = StreamEvent(
                "block_end",
                {
                    "index": self._open_index,
                    "block": {"block_type": self._open_type, "text": "".join(self._open_text)},
                },
            )
        self._open_type = None
        self._open_text = []
        return [event]

    def _close_all_tool_blocks(self) -> list[StreamEvent]:
        """闭全部仍打开的 tool_call 块（类型切换离开 tool_call 族时）。"""
        events = self._close_block()  # 活动块若是 tool_call 先闭
        for index in list(self._open_tool_indices):
            events.append(self._tool_block_end(index))
        self._open_tool_indices = []
        return events

    def _open_block(self, block_type: str) -> list[StreamEvent]:
        """开新块：先闭旧块（类型切换闭旧块），再产出 block_start。"""
        if self._open_type == "tool_call":
            # 离开 tool_call 族：闭全部打开的 tool 块（并行块不残留）
            events = self._close_all_tool_blocks()
        else:
            events = self._close_block()
        self._open_type = block_type
        self._open_index = self._next_index
        self._next_index += 1
        events.append(StreamEvent("block_start", {"index": self._open_index, "block_type": block_type}))
        return events

    # ── 事件翻译 ──────────────────────────────────────────

    def translate(self, chunk: dict[str, Any]) -> list[StreamEvent]:
        """翻译单个归一化 chunk 为事件列表（可为空）。

        退化循环判定内联在正文/思考两条增量通道上：corrupt（未豁免）即闭
        当前块并置 ``stopped``，此后本实例不再产出事件（调用方据 ``stopped``
        收流）。suspect 只标记（``suspect``/``suspect_channels``），流照常。
        """
        if self.finished or self.stopped:
            return []
        chunk_type = chunk.get("type", "text")
        if chunk_type == "thinking":
            content = chunk.get("content", "")
            if not content:
                return []
            events = self._open_block("reasoning") if self._open_type != "reasoning" else []
            self._open_text.append(content)
            events.append(
                StreamEvent("reasoning_delta", {"index": self._open_index, "text": content})
            )
            if self._degeneration.feed("thinking", content):
                self._trip("thinking")
                events.extend(self._close_block())
            return events
        if chunk_type == "thinking_end":
            # 思考块由 block_end 闭合
            if self._open_type == "reasoning":
                return self._close_block()
            return []
        if chunk_type == "tool_call":
            return self._translate_tool_call(chunk)
        # text：正文增量
        content = chunk.get("content", "")
        if not content:
            return []
        events = self._open_block("text") if self._open_type != "text" else []
        self._open_text.append(content)
        events.append(StreamEvent("text_delta", {"index": self._open_index, "text": content}))
        if self._degeneration.feed("text", content):
            self._trip("text")
            events.extend(self._close_block())
        return events

    def _trip(self, channel: str) -> None:
        """置退化停止标记（finish 事件仍由 finish() 按调用方给的 reason 产出）。"""
        self.stopped = True
        self.stop_reason = "repetition"
        self.stop_channel = channel

    @property
    def suspect(self) -> bool:
        """是否存在 suspect 态通道（只标记不杀；含结构豁免降级）。"""
        return bool(self._degeneration.suspect_channels())

    @property
    def suspect_channels(self) -> dict[str, _ChannelVerdict]:
        """suspect 态通道快照（通道 → 判定信息）。"""
        return self._degeneration.suspect_channels()

    def repetition_evidence(self, limit: int = _REPETITION_EVIDENCE_CHARS) -> dict[str, Any]:
        """退化截断现场（命中通道 + 判定信息 + 原文尾部），供调用方落日志。

        被截断的内容不会进 assistant 消息（零产出轮 llm_core 直接抛错），不留
        证则事后无法判断是真退化还是守卫误判——2026-11-10 实测 8 次命中全部
        无现场，只能靠猜。旧自研守卫的分析窗（3000）大于留证窗（2000），触发
        指纹可落在留证窗外（自证缺口）；现判定即分析即留证，同一缓冲同源。
        """
        channel = self.stop_channel or "text"
        info = self._degeneration.verdict(channel)
        evidence: dict[str, Any] = {
            "channel": channel,
            "chars": self._degeneration.seen(channel),
            "tail": self._degeneration.recent(channel, limit),
            "state": info.state if info else None,
            "p_corrupt": info.p_corrupt if info else None,
            "reasons": list(info.reasons) if info else [],
            "onset_char": info.onset_char if info else None,
            "exempted": info.exempted if info else False,
            "tail_zlib": info.tail_zlib if info else None,
            "unit_structural_ratio": info.unit_structural_ratio if info else None,
            "unit_period": info.unit_period if info else None,
            "suspect_channels": {
                ch: v.state for ch, v in self._degeneration.suspect_channels().items()
            },
        }
        return evidence

    def _translate_tool_call(self, chunk: dict[str, Any]) -> list[StreamEvent]:
        """工具调用增量：按流 index 归组累积，arguments_delta 原始字符串。"""
        events: list[StreamEvent] = []
        for tc in chunk.get("tool_calls", []):
            stream_idx = max(int(getattr(tc, "index", 0)), 0)
            # 流 index 首次出现 → 分配新块（并行工具块同时保持打开）
            if stream_idx not in self._tool_stream_to_block:
                if self._open_type is not None and self._open_type != "tool_call":
                    events.extend(self._close_block())
                block_index = self._next_index
                self._next_index += 1
                self._tool_stream_to_block[stream_idx] = block_index
                self._tool_blocks[block_index] = _ToolBlockState()
                self._open_tool_indices.append(block_index)
                self._open_type = "tool_call"
                self._open_index = block_index
                events.append(
                    StreamEvent("block_start", {"index": block_index, "block_type": "tool_call"})
                )
            block_index = self._tool_stream_to_block[stream_idx]
            state = self._tool_blocks[block_index]
            delta: dict[str, Any] = {"index": block_index}
            function = getattr(tc, "function", None)
            if function is not None:
                tc_id = getattr(tc, "id", None) or ""
                if tc_id and not state.id:
                    state.id = tc_id
                    delta["id"] = tc_id
                name = getattr(function, "name", "") or ""
                if name and not state.name:
                    state.name = name
                    delta["name"] = name
                arguments = getattr(function, "arguments", "") or ""
                if arguments:
                    state.arguments.append(arguments)
                    delta["arguments_delta"] = arguments
            if set(delta.keys()) != {"index"}:
                events.append(StreamEvent("tool_call_delta", delta))
        return events

    # ── 收尾 ──────────────────────────────────────────────

    def finish(self, reason: str, usage: dict[str, Any] | None = None) -> list[StreamEvent]:
        """收尾：终判 → 闭全部块 → usage → finish。幂等：已 finish 返回空。

        终判（检测器 finish）：短于首检长度的退化流（如「重复×60」短应答）
        流中永不触发，引擎收尾终判补拦——置 ``stopped``/``stop_reason``，
        调用方结果面据此把本轮判为退化轮（finish 事件 reason 仍按调用方
        传入值产出，协议词汇不变）。
        """
        if self.finished:
            return []
        if not self.stopped:
            for channel in ("thinking", "text"):
                if self._degeneration.finish(channel):
                    self._trip(channel)
                    break
        self.finished = True
        events = self._close_all_tool_blocks() if self._open_type == "tool_call" else self._close_block()
        if usage:
            events.append(
                StreamEvent(
                    "usage",
                    {
                        "input_tokens": int(usage.get("prompt_tokens", 0) or 0),
                        "output_tokens": int(usage.get("completion_tokens", 0) or 0),
                        "total_tokens": int(usage.get("total_tokens", 0) or 0),
                        "cached_tokens": int(usage.get("cached_tokens", 0) or 0),
                    },
                )
            )
        events.append(StreamEvent("finish", {"reason": reason}))
        return events
