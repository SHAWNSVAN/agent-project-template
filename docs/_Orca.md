# Orca 平台规则

- 三层分工：Codex 协调；Pi（DeepSeek High）当编排者，一个 Unit 一个；Pi（DeepSeek High）负责调研、逆向与执行；常规功能、自动化测试与文档数据一致性验收优先 Pi（Qwen Low）独立验证，复杂公式、机制与系统、跨模块时由 Qwen + CodeBuddy 交叉验证。协调者只启动编排者，编排者启动执行者与验证者；不跨层调用，执行者与验证者互不调用。

- 命名铁律：**Unit 名 = `docs/units/<Unit 名>.md` = 编排者所在工作区名；任务文件名 = 执行者所在工作区名 = 分支名**，缺一则验证者找不到分支。

- 建 Unit 工作区：`orca worktree create --name <Unit 名> --branch <Unit 名>`

- 派编排者：`orca agent launch --agent pi --worktree name:<Unit 名> --surface terminal --prompt "按 docs/units/<Unit 名>.md 工作"`。记下启动回执的 terminal handle。

- 建任务工作区并派执行者（由编排者做）：`orca worktree create --name <任务名> --branch <任务名>`，再 `orca agent launch --agent pi --worktree name:<任务名> --surface terminal --prompt "按 docs/tasks/<任务名>.md 工作"`。记下启动回执的 terminal handle。

- 派 Pi 验证者：`orca terminal create --worktree name:<任务名> --title "Pi Verifier" --command "pi-verifier '按 docs/roles/verifier.md 复核 docs/tasks/<任务名>.md，验证提交 <SHA>。'" --keep-open --json`。`pi-verifier` 是本机 WSL 的只读启动器，保护检查见 `roles/verifier.md`。一次运行交回一个结论，本地复验自动串行。

- 派 CodeBuddy 验证者：`orca terminal create --worktree name:<任务名> --title CodeBuddy --command "codebuddy --permission-mode auto --model hy4flash-free '按 docs/roles/verifier.md 复核 docs/tasks/<任务名>.md，验证提交 <SHA>。'" --json`。权限模式仅应用于当前进程。同一任务再次复验可用 `codebuddy --resume=<会话 ID> --permission-mode auto` 恢复。

- 每次复验记下回执的 terminal handle，提供任务文件和最新提交，结论写明本轮检查的提交。双验证时两方独立检查同一提交。

- 收结论（terminal agent）：`orca terminal read --terminal <handle> --limit 4000 --json`。完成事件只推桌面通知，不会给上一层的 agent 发消息；启动时的 prompt 没有 request id，`agent wait` / `agent read` 不适用。执行者和验证者由编排者收，编排者由协调者收。

- 收结论（chat agent）：先用 `orca agent send` 发消息并记下回执的 request id，再 `orca agent wait <request-id> --timeout 600` → `orca agent read <session>`。一轮即止，不轮询；`--timeout` 上限 600 秒。

- 发消息：chat agent 用 `orca agent send <session> <text>`；terminal agent 用 `orca terminal send --text <text> --enter`。

- 收尾：编排者 `orca agent list --worktree name:<Unit 名>`；协调者 `orca worktree ps`。

- 禁用 `orca orchestration *`：本机已关，命令不生效。
