"""FP-EXTAGENT 第一批接入清单期望面（单源）。

registration / extagent 两个测试文件共享此清单，防止期望漂移。
每家启动定义照抄 ACP registry 条目（command + args）[来源:
docs/req/M-AGENTS/FP-EXTAGENT/design.md §二 第一批清单 + §四.1 示例；
一手数据 docs/working/调研外部AI agent全集与接入形态（国产热门 + 非 CLI
形态）_research_report.md 发现1/2/6]。
"""

from __future__ import annotations

FIRST_BATCH_PROVIDERS: dict[str, dict[str, object]] = {
    "codebuddy": {
        "name": "CodeBuddy Code",
        "command": "npx",
        "args": ["-y", "@tencent-ai/codebuddy-code", "--acp"],
    },
    "qwen": {
        "name": "Qwen Code",
        "command": "npx",
        "args": ["-y", "@qwen-code/qwen-code", "--acp"],
    },
    "kimi": {
        "name": "Kimi Code",
        "command": "npx",
        "args": ["-y", "@moonshot-ai/kimi-code", "acp"],
    },
    "qoder": {
        "name": "Qoder CLI",
        "command": "npx",
        "args": ["-y", "@qoder-ai/qodercli", "--acp"],
    },
    "minimax": {
        "name": "MiniMax Code",
        "command": "npx",
        "args": ["-y", "@minimax-ai/code-acp", "acp"],
    },
    "gemini": {
        "name": "Gemini CLI",
        "command": "gemini",
        "args": ["--acp"],
    },
    "claude": {
        "name": "Claude Code",
        "command": "npx",
        "args": ["-y", "@agentclientprotocol/claude-agent-acp"],
    },
    "codex": {
        "name": "Codex",
        "command": "npx",
        "args": ["-y", "@agentclientprotocol/codex-acp"],
    },
    "cursor": {
        "name": "Cursor",
        "command": "cursor-agent",
        "args": ["acp"],
    },
}

FIRST_BATCH_IDS: tuple[str, ...] = tuple(FIRST_BATCH_PROVIDERS)
