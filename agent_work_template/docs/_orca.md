# Orca 平台规则

协调者（强模型）负责项目级规划与合并决策；编排者（便宜模型）为每个 Unit 单开一个会话；执行者（便宜模型）在任务分支工作；验证者验证任务时在任务候选工作区、验证 Unit 集成时在 Unit 工作区工作。各角色具体用哪个 harness、哪个模型是个人配置，随项目定；结构只要求：协调者与编排者/执行者不是同一个会话，验证者与执行者不同家族优先（见下「复验和交回」）。

用户在当前会话直接指定的小改（单文件、不改接口与状态、不涉及治理文件）可在当前会话直接做，跑完相关检查后在当前分支提交，不另建任务、不派验证；其余改动走 Unit/任务流程。是否小改由用户指定，agent 不得自行把工作分类为小改来绕过流程。

## 建工作区和派工

- 文件名（去 `.md`）、工作区名、分支名一致。协调者先建 Unit 工作区（`orca worktree create --name <Unit名> --branch <Unit名> --base-branch main --json`），在 Unit 工作区写定 `docs/units/<Unit名>.md` 并提交到 Unit 分支；建任务工作区、派执行者/验证者、读写终端和 §6 回填统一用 `tools/orca_dispatch.py` 的 `unit|task|rebase|verify|read|send|wait|collect|finalize|backfill|reconcile|cancel`，流程与分工见 `docs/roles/`。
- 编排者先把任务文档提交到 Unit 分支，再用 `orca_dispatch.py task` 建任务工作区（从 Unit 分支切出）并派执行者。任务 `进行中→待验证` 纯状态提交在派验证前由编排者提交到任务分支，属于候选；合并后 `待验证→已合并` 在 Unit 工作区提交到 Unit 分支。Unit 集成验证通过后，§5、§6 回填与 `待合并` 写入同一次编排者在 Unit 分支的纯文档提交。
- Unit 分支 rebase 写任务文件 `docs/tasks/<Unit名>-rebase.md`，提交到 Unit 分支后用 `orca_dispatch.py rebase` 派执行者；这是唯一不建任务工作区、不切任务分支的派工，执行者在 Unit 工作区工作。交回不写 `分支`/`基线` 行，§5 写新 HEAD 与冲突处理；不另派任务验证，rebase 后的 Unit 集成验证即此次改动的验证。
- 对象头部 `复杂机制` 字段决定单验或双验；`复杂机制`、§2 列表与治理字段（`治理授权路径` + `治理批准`）的格式见 `docs/_workflow-schema.md`，由 `tools/check_docs.py` 校验；覆盖规则见同文档，由合并闸门校验。

## 复验和交回

- 席位选择与补位由编排者决定。优先级与模型家族见 `tools/workflow_schema.py`，降级组合由 `orca_dispatch.py verify` 现算。单验取第一个可用席位，双验取前两个可用且家族不同的席位。两席独立出结论，任一不通过即不通过。验证模型与执行者同家族即降级组合，合并决策须向用户明示。
- 试行检查点。单验从席位启动起满 20 分钟仍无结论时检查进度。双验从第一席完成起满 10 分钟时检查仍在运行的另一席。检查时，有新的验收证据，或必要检查已启动且仍在正常运行，可继续等到该席硬上限。只有重复推理、重复检查或没有可核实进展时，终止该席并补位。检查进度时不向任一席转述另一席的证据或结论。
- 每席硬上限从本次启动起算，任务验证 30 分钟，Unit 集成验证 40 分钟。两席都未完成时也按各自上限处理，补位席从自身启动重新计时。额度错误、进程终止无结论或到达硬上限仍无结论时，结束该次尝试，作废迟到结论并按顺位补位。双验补位席须与已完成席家族不同。全部失败时上报用户。
- 编排者在 Unit 工作区的 `.orca-dispatch/verify-progress.md` 记录每次尝试，按对象、轮次、席位、尝试序号区分。派出时记启动时间，检查时记观察时间及最近一次有效进展的时间和依据，结束时记完成或终止时间，作废时写明原因。时间带时区。进度记录留在工作区，不提交。
- 编排者派任务验证与 Unit 集成验证统一用 `orca_dispatch.py verify`：候选为派验证时对象分支 HEAD（任务含 `待验证` 纯状态提交），任务基线为 `git merge-base <任务分支> <所属Unit分支>`，Unit 基线为 `git merge-base <Unit分支> main`；脚本记录当前轮快照与席位，收结论前校验对象工作区 HEAD 未变。
- 结构化输出席位按 `tools/_verifier-verdict.schema.json` 在回执的 `output` 中返回结论、逐条依据和阻塞项。默认给验收文档、基线和候选指针。需要时可提供与候选提交对应的长日志或昂贵检查输出，供验证者定位并独立取证。编排者读回结果后沿用现有回填流程。
- 结论收取走 `collect`/`finalize`：只消费本尝试终端的最终事件（交互席取最后一个已终结的 turn 事件，结构化输出席位取结构化输出，外壳只从 `output` 读 `verdict`/`evidence`/`blockers`），模型与来源以派工登记为准、事件自报只做交叉核对，缺最终事件或字段不符时暴露证据缺口并拒绝手填替代。`backfill` 只从已采信的终稿回填，拒绝手填结论与证据。
- 收到结论后，编排者用 `orca_dispatch.py backfill` 回填 §6（轮次、生效席位与完整 40 位 `已验证提交` 从 state 当前轮读取，拒绝手填；只写文件），再由编排者在对象分支提交。候选到合并时 HEAD 只允许验证后纯文档提交：任务只改 §6，Unit 只改 §5/§6 和头部 `状态：` 由 `进行中` 改为 `待合并`；超出则旧结论失效，需新开验证轮次。
- 终端 handle 由脚本落盘，读写终端用 `read`/`send`/`wait`。编排者在 Unit 文档写好回报后向用户报状态和路径，由用户转告协调者；协调者恢复时从 Unit 回报接手。

## 批准与签名

- 派工批准分两级。task map 级签名批准绑定仓库、Unit、Unit §1–§3 范围摘要、map 版本/摘要与用户身份，覆盖图内常规 `task_dispatch`、`verify_attempt`、`formal_handback`（轮次与派工次数不超过 `MAX_VERIFY_ROUNDS=2`、`MAX_EXECUTOR_DISPATCHES=3`）；补位、降级、图外任务、范围/验收变更、超限轮次与 `unit_request` 仍单独签名。批准在 Orca 调用与工作区创建前校验，缺失或不匹配即拒绝并登记待批请求；每次覆盖操作登记批准 ID 与累计次数。
- 签名用 `tools/sign_approval.py`：签名前打印任务、路径、席位摘要，只在交互式 TTY 手动确认后写入批准文件，非 TTY 直接拒绝。部署配置在 `~/.config/orca-dispatch/governance.json`（不进仓库）：`user`、`trust_anchor`（只保存在本机的签名密钥）、`channel.status`/`channel.mode`、可选 `approvals_dir`。渠道未验证时按 `warn` 只告警不拒绝（自举期不锁死合法派工），部署并置 `status=verified`、`mode=refuse` 后强制拒绝。细节见 `docs/_workflow-schema.md`。
- 这层批准是防误用（旧批准误复用、重复启动、误占席位、手填证据），不是硬边界：同 UID 下密钥与批准文件都读得到，原生 Orca、CLI、Pi 直连与手改 state/文档不宣称被拦截。

## 说明

- 本文件描述机制；`tools/` 脚本的参考实现见本仓库 `with-tools` 分支，main 只同步文档。脚本不在 main 上时，上面命令是约定形态，落地项目时从该分支取脚本或自行实现同等校验。
- 禁用 Orca 的 orchestration skill：它的 prompt 注入过强，本结构只用 Orca 的 worktree / agent launch / terminal 能力做跨 harness 派工，编排逻辑在角色文档与脚本里。
