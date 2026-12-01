"""开发产物分类规则单源（真值 docs/working/开发产物治理规则.md）。

三类判定：
- KEEP   纳管保留：md 报告（验收证据）、archive/ 归档位、任务现场子目录、
         private/ 个人域——豁免不随 age 变化（归档即终态）。
- EXPIRE 超期过程产物：docs/working 顶层散落非 md 产物 > 90 天；tmp/ > 7 天；
         logs/ > 14 天。
- JUNK   无用立即清：.bak 后缀变体、{{task_id}} 字面名兜底、
         private/ 下 .task_runtime/cache 缓存树、*.backup。

年龄真值双轨：tracked 面（CI）用 git 最后触碰时间——干净检出下 mtime 不可靠，
commit 日期才是 CI 可判定的机械信号；磁盘面（清理脚本）用文件 mtime。
消费方：scripts/check_dev_artifacts.py（CI 门禁）、scripts/clean_dev_artifacts.py（清理）。
"""

from __future__ import annotations

from pathlib import PurePosixPath

KEEP = "keep"
EXPIRE = "expire"
JUNK = "junk"

EXPIRE_DAYS_SCREENSHOT = 90  # docs/working 顶层散落产物统一保留线（天）
EXPIRE_DAYS_TMP = 7          # tmp/ 保鲜期（天）
EXPIRE_DAYS_LOGS = 14        # logs/ 保鲜期（天）


def is_junk_name(name: str) -> bool:
    """文件名级垃圾判定：.bak 变体 / 字面名兜底 / .backup。

    ``.bak`` 后缀与 ``.bak_xxx`` 变体同罚（.gitignore 93-95 行同口径）；
    ``{{...}}`` 双花括号字面名 = 模板变量未替换的兜底产物。
    """
    low = name.lower()
    if low.endswith(".bak") or ".bak_" in low:
        return True
    if low.endswith(".backup"):
        return True
    return "{{" in name and "}}" in name


def is_private_cache_dir(path: str) -> bool:
    """private/ 域内的任务运行时缓存树（playwright/pip 等重缓存，整树清）。"""
    normalized = path.rstrip("/").rstrip("\\")
    return normalized.endswith("/.task_runtime/cache") or normalized.endswith(
        "\\.task_runtime\\cache"
    )


def _in_private_cache_tree(rel: str) -> bool:
    """路径是否落在 private/ 域的 .task_runtime/cache 祖先链下。"""
    parts = PurePosixPath(rel.replace("\\", "/")).parts
    for i, seg in enumerate(parts[:-1]):
        if seg == ".task_runtime" and parts[i + 1] == "cache":
            if "private" in parts[:i]:
                return True
    return False


def classify_tracked(rel: str, age_days: float) -> str:
    """tracked 面分类（CI 消费）：执法域 = docs/working。

    判定顺序：junk 名（先于一切豁免）→ private/ / archive/ 豁免 → md 报告
    豁免 → 任务现场子目录豁免 → 顶层散落按 age 分档。
    非 docs/working 的 tracked 文件不归本门禁执法。
    """
    p = PurePosixPath(rel.replace("\\", "/"))
    name = p.name
    if is_junk_name(name):
        return JUNK
    joined = "/".join(p.parts)
    if not joined.startswith("docs/working/"):
        return KEEP
    if "private/" in joined or "archive/" in joined:
        return KEEP
    if name.lower().endswith(".md"):
        return KEEP
    # docs/working/<sub>/<file>：任务现场子目录（一层以上深度）豁免；
    # 顶层散落（parts 长度恰为 3）才按 age 执法。
    if len(p.parts) > 3:
        return KEEP
    return EXPIRE if age_days > EXPIRE_DAYS_SCREENSHOT else KEEP


def is_env_secret(name: str) -> bool:
    """密钥文件面：``.env`` / ``.env.*`` 恒 KEEP（仅磁盘面豁免）。

    磁盘清理永不删密钥（唯一副本不可再生）；tracked 面不豁免——密钥文件
    本就不该入库，CI 面 JUNK 红牌照发（同 gitleaks 口径）。
    """
    return name == ".env" or name.startswith(".env.")


def classify_disk(
    rel: str,
    age_days: float,
    *,
    tmp_days: int = EXPIRE_DAYS_TMP,
    logs_days: int = EXPIRE_DAYS_LOGS,
) -> str:
    """磁盘面分类（清理脚本消费）：tmp/logs/docs-working/根级四区。

    private/ 域 KEEP，但其 .task_runtime/cache 祖先链内 JUNK（整树清）；
    密钥文件面（.env*）恒 KEEP；git tracked 文件由调用方跳过（归 CI 面管），
    本函数不做 tracked 感知。
    """
    p = PurePosixPath(rel.replace("\\", "/"))
    name = p.name
    if is_env_secret(name):
        return KEEP
    if is_junk_name(name):
        return JUNK
    joined = "/".join(p.parts)
    if joined.startswith("docs/working/private/"):
        return JUNK if _in_private_cache_tree(joined) else KEEP
    if joined.startswith("tmp/"):
        return EXPIRE if age_days > tmp_days else KEEP
    if joined.startswith("logs/"):
        return EXPIRE if age_days > logs_days else KEEP
    if joined.startswith("docs/working/"):
        if name.lower().endswith(".md"):
            return KEEP
        if len(p.parts) > 3:
            return KEEP
        return EXPIRE if age_days > EXPIRE_DAYS_SCREENSHOT else KEEP
    # 根级与其余区：只清 junk 名（.bak/.backup/字面名兜底）
    return JUNK if is_junk_name(name) else KEEP
