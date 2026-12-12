# 上游偏离台账（codex 命令执行栈）

本树是 openai/codex（rev `00964a36b0f37047225c0549f03db6dcbd3b7df4`）的裁剪副本。
每一处与上游的偏离都记在这里；逐文件形态与哈希见 `UPSTREAM.toml`，搬运清单见 `INVENTORY.md`。

## 形态

- `verbatim`：上游文件逐字拷贝，未改一行。
- `derived`：在上游文件基础上做了有记录的改动——只限两类：各 crate 根文件（删去被裁模块
  声明、接上垫片）与派生依赖清单（只留保留文件用到的依赖）；改动规则在
  `scripts/vendor_codex_stack.py`，可重放。
- `test`：随保留模块一起带过来的上游测试文件，逐字拷贝。
- `shim`：垫片——上游被整体裁掉、但保留文件仍有引用项的模块或 crate。垫片是适配层的
  地盘，不是上游代码；`shim-crates/` 下多出来的文件同样属于适配层，不参与上游哈希。

## 适配层（本仓自写，不在上游）

- 两个垫片 crate 的引用项：`codex-guardian-reviewer`（审批请求形态与 JSON 渲染）、
  `codex-login`（originator 身份）；`codex-otel`、`codex-rollout`、`codex-core-plugins`
  为整 crate 空实现/形态承接。
- 命令引擎与执行器的截断边垫片：`core/src/shim/`、`exec-server/src/shim/`。每个文件头
  写明它承接哪个被裁模块、垫片边界是什么（审批 fail-closed、shell 快照恒无、远端网络
  代理拉起报不支持等）。
- 两个插件的处理器与内核接线（B1/B2 落地）不在这棵树里。

## B1/B2 适配面改动（2026-12-10，本仓自写）

- `exec-server/src/lib.rs`（derived）增加两处公开导出：
  `pub use server::run_main;` 与 `pub use client_api::RemoteExecServerConnectArgs;`。
  裁后的执行器入口与客户端连接参数原本是 crate 私有，沙箱插件的薄入口
  （`plugins/shared/sandbox_service`）与命令插件的执行器客户端都在 crate 外，
  必须由根文件公开。行为面零改动，仅可见性。

## 已知缺口

- 裁后没有执行器监听入口二进制；沙箱插件的薄入口（`sandbox_service --exec-server`）
  已补上并实测可监听本地回环；命令插件经执行器协议执行的路径已接通（host 侧
  Windows 默认落 cmd，PowerShell stdout 捕获缺陷待 B2 排查）。
- `cargo check --workspace --all-targets`（测试面）尚缺测试支撑（dev 依赖与测试工厂），
  B1 测试迁移时补。
