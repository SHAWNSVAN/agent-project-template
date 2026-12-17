# agent-project-template

个人 agent 工作体系的执行汇总：三层分工的项目模板、配套的 lean 插件、跨插件约定维护。不是通用框架，按作者自己的机器、套餐和插件调校；照搬前先看「已知取舍」。

## Why

用 coding agent 做长期项目，贵的是强模型额度，浪费的是每层 context 里塞不属于这层的东西。这套结构只做三件事：

- **强模型只花决策。** 协调者只放目标和 Unit 粒度的结论，编排者只放一个 Unit 怎么拆、怎么推进，执行和验证交给便宜模型。
- **规则代码化。** 能落成脚本校验、白名单、守卫的，不靠 prompt 说教。
- **验证独立异构。** 验证者不读执行者对话，逐条对照验收标准亲手运行或复现。

仓库三部分：`agent_work_template/` 是复制当项目根的模板层；插件表是编排/执行层实际跑的 Pi lean fork；`conventions/` 是维护者跑的跨插件约定工具，模板使用者不用碰。

## Getting started

1. 复制 `agent_work_template/` 为项目根。文件里尖括号括起来的说明（如 `<一句话说明这个项目做什么。>`）是写给你的，替换或删掉；路径里的 `<名字>` 是占位，保留。
2. 改 `AGENTS.md`：开头写这个项目做什么，「开发」一节换成你自己项目的规则。
3. 编排者/执行者跑 Pi，装下面插件表里的 lean fork（守卫类插件靠工单路径识别被派活的会话，和模板约定耦合）。
4. 需要脚本闸门时，从本仓库 `with-tools` 分支取 `agent_work_template/tools/`；main 只同步文档。
5. 一个会话能做完的任务直接做，用户直接指定的小改不走流程。任务长到一个会话做不完时，开一个会话当协调者，第一句话：

   > 你是协调者，按 docs/roles/coordinator.md 工作。

   之后：和协调者对齐路线图与 Unit 地图；启动 Unit 时它建工作区、和你写定 Unit 文件、提交到 Unit 分支，只给路径派给编排者，然后停下等回报。编排者先拆任务出 task map 给用户审，批准后才写任务文件、派执行者（各用一个 worktree）；执行者交回 `ready` 后派验证者，结论回填任务文件 §6，通过才 fast-forward 合并进 Unit 分支。任务全部合并后编排者派 Unit 集成验证，通过后报 Unit ready，你转告协调者，协调者与你讨论后合并进 main。

## 三层结构

```
用户
 └─ 协调者（强模型）        路线图、Unit 地图、与用户写定 Unit、合并决策
     └─ 编排者（便宜模型）   一个 Unit 一个会话：拆任务、派工、收结论、合并任务
         ├─ 执行者（便宜模型） 一个任务一个 worktree/分支，只做这一件
         └─ 验证者（异构模型） 独立复核，只出结论，不改代码
```

- **文件交接，不靠对话传话。** Unit 文件（`docs/units/`）和任务文件（`docs/tasks/`）就是工单：目标、范围、验收标准、背景写定后，派工 prompt 只给文件路径。文件名 = 工作区名 = 分支名。
- **main 是审批边界。** Unit 文档提交到 Unit 分支，未审批的工单和回报不先进 main；合并只走 fast-forward，且要用户同意，编排者不合 main。
- **验证独立且异构。** 常规单验，复杂机制双模型独立复验；验证者与执行者同家族算降级组合，合并时必须向用户明示。
- **机制代码化。** 派工与合并各收敛到一个脚本入口（`tools/orca_dispatch.py`、`tools/orca_merge.py`）：拒绝在 main/脏工作区派工、基线现算、验证记录拒绝手填、合并前校验范围与治理授权、失败 fail closed。字段与校验规则见 `agent_work_template/docs/_workflow-schema.md`。
- **派工批准。** 编排者拆完先出 task map 给用户审，批准前不建工作区、不写任务文件、不派工。一份 task map 级签名批准覆盖图内常规派工/验证/交回（派工 ≤3 次、验证 ≤2 轮），补位、降级、图外与超限操作单独签；签名在 TTY 里看摘要手动确认，批准渠道部署在 `~/.config/orca-dispatch/governance.json`，未验证时只告警、置 `verified + refuse` 后强制拒绝。结论收取只认本尝试终端的最终事件，缺证据暴露缺口、拒绝手填。

这套结构跑在 [Orca](https://github.com/stablyai/orca) 上，用它的 worktree 管理、agent launch 和 terminal 能力把不同 harness 的会话组织起来：各层可以是不同工具、不同模型，靠工单文件和 git 分支对齐，不靠某个 harness 自己的 subagent 机制。只用 Orca 的基础设施能力，不用它的 orchestration skill（prompt 注入过强）——编排逻辑在 `docs/roles/` 和脚本里，换掉 Orca 时要重写的是派工命令层，不是结构本身。

## 模板层目录

```
agent_work_template/
  AGENTS.md                 项目知识和共用规则，每个会话都会读
  docs/HANDOFF.md           当前状态，接手的入口
  docs/roles/               协调者、编排者、执行者、验证者各自的规则
  docs/units/_template.md   Unit 文件：目标、范围、验收标准、交回、Unit 验证
  docs/tasks/_template.md   任务文件：目标、范围、验收标准、交回、验证
  docs/_orca.md             Orca 上的派工、复验与交回规则
  docs/_workflow-schema.md  工单字段、状态、席位与校验规则（模板新增蒸馏版，见文件头注明）
  experiments/_template/    实验登记：results.md 首屏是结论，runs.md 记每次运行
  notes/                    读代码、读资料时的发现
  .claude/agents/           Claude Code 的 agent 定义，正文指向 docs/roles/
  .codex/agents/            Codex 的 agent 定义，正文指向 docs/roles/
  tools/                    派工/合并/检查脚本（with-tools 分支）
conventions/                跨插件约定清单 + sync/contract（维护者工具，见下）
```

角色规则只写在 `docs/roles/` 一处。`AGENTS.md` 每个会话和 subagent 都会读到，所以里面不放某个角色专属的规则；`.claude/agents/` 和 `.codex/agents/` 只负责让工具按名字启动各层并设置工具与 worktree。治理文件（`AGENTS.md`、`docs/roles/`、`docs/_orca.md`、模板、机制脚本）未经用户直接指定不得改动，任务要改必须走 §3 治理授权（见 `docs/_workflow-schema.md`）。

## 插件

编排者/执行者跑在 Pi 上，配一套自维护的 lean fork 插件。它们是这套结构的一部分，不是可选装饰。

| 插件 | 作用 | 上游 |
|---|---|---|
| [billion-context-pi-lean](https://github.com/SHAWNSVAN/billion-context-pi-lean) | 上下文压缩：1M 窗口调校的折叠策略，用户原话与已验证读取受保护，常驻 prompt 压到最低 | [kunkun9527/billion-context-pi-lean](https://github.com/kunkun9527/billion-context-pi-lean)；压缩 kernel 为 [ranxianglei/acp-kernel](https://github.com/ranxianglei/acp-kernel)（vendor 自原版 monorepo），设计参考 [JiewiW/dsh-proactive-compaction](https://github.com/JiewiW/dsh-proactive-compaction) |
| [pi-subagents-lean](https://github.com/SHAWNSVAN/pi-subagents-lean) | 子代理白名单只留 executor/verifier 两种，并发上限写死，防子代理乱派 | [kunkun9527/pi-subagents-lean](https://github.com/kunkun9527/pi-subagents-lean) |
| [rpiv-ask-user-question-lean](https://github.com/SHAWNSVAN/rpiv-ask-user-question-lean) | 强提问触发：意图没对齐先问用户，多轮提问链式调用；附 ask-guard，用户明说「先问」时武装只读墙，被派活会话永不武装 | [kunkun9527/rpiv-ask-user-question-lean](https://github.com/kunkun9527/rpiv-ask-user-question-lean) |
| [rpiv-todo-lean](https://github.com/SHAWNSVAN/rpiv-todo-lean) | todo 计划面；附 plan-guard，被派活的 Unit 会话必须先列 todo 才许派工 | [kunkun9527/rpiv-todo-lean](https://github.com/kunkun9527/rpiv-todo-lean) |
| [pi-docs-slim](https://github.com/SHAWNSVAN/pi-docs-slim)（lean-tools） | 工具面瘦身：低频工具 defer 按需加载、宽输出截断、批量调用引导，降常驻与回灌成本 | [kunkun9527/pi-docs-slim](https://github.com/kunkun9527/pi-docs-slim) |
| [pi-codegraph-lean](https://github.com/SHAWNSVAN/pi-codegraph-lean) | 代码图索引查询（调用关系、影响面），少读文件；未类型化调用解析不到，调用方是下界，需 grep 复核 | [izhimu/pi-codegraph](https://github.com/izhimu/pi-codegraph)，索引引擎 [sunerpy/codegraph-rust](https://github.com/sunerpy/codegraph-rust) |
| [pi-loop-guard](https://github.com/SHAWNSVAN/pi-loop-guard)（探针） | 只报告不干预的打转检测：思考/输出字面重复、工具签名风暴，数据够了再决定是否上拦截 | 作者自写，检测思路吸收自 [esengine/DeepSeek-Reasonix](https://github.com/esengine/DeepSeek-Reasonix) |

插件之间表面正交、不合并、不共享包；跨插件约定只有一个源头，见下节。

## Conventions 维护

上表六个 lean Pi 插件（pi-loop-guard 除外）默认按本模板的约定工作。约定只有一个源头：`conventions/lean-conventions.json`，包括路径即身份（`docs/units/`、`docs/tasks/` 是工单路径，会话 prompt 指向工单文件 = 被派活的会话，插件据此决定守卫行为）、工具名分组（只读白名单、defer 集、keeper 集、派活工具集）、阈值顺序（输出上限 3800 < 4000 < 4096，每层截完低于下一层触发线）、外部形态（rtk 改写、Orca 派活命令的正则）。

这是维护者流程，模板使用者不用跑。改约定：改 `lean-conventions.json` → `python3 conventions/sync-conventions.py <插件仓库父目录>` 生成各仓库的 `conventions.ts`（生成文件不许手改）→ 六仓库分别 commit → `python3 conventions/contract.py <插件仓库父目录>` 全绿才算完。不用本模板的人：改清单后同步，或不用这套插件的守卫功能。

## 已知取舍

以下都是个人使用下明知存在、暂不强行解决的，原因一并写明：

- **路径约定硬编码在三个插件里。** `pi-subagents-lean` 的 `HANDOFF_PATH`、`rpiv-ask-user-question-lean` 的 `GUARD_DISPATCHED`、`rpiv-todo-lean` 的 `PLAN_GUARD_UNIT` 都写死 `docs/units/`、`docs/tasks/` 当身份信号（派活校验、ask 豁免、plan-guard 靠它区分被派活会话）。通用插件不该默认全世界用这个模板，但作者是唯一用户，写死换零配置与强 enforcement；缓解措施是约定收敛到 `lean-conventions.json` 单一源头 + 生成 + contract 校验，改名只改清单、漏同步会被校验拦下，而不是做运行时配置层。
- **席位与组名是本机配置。** 验证席位队列、模型家族映射、路由组名写在 `tools/workflow_schema.py` 与 dispatch 脚本里，换机器/换套餐要手改两处。不做配置系统，因为席位变更频率低、改错的后果（降级判定失真）靠合并时明示兜底。
- **协调者靠用户转告唤醒。** 编排者报 Unit ready 后由用户转告协调者，没有自动通知链。自动唤醒要么轮询烧额度，要么引入常驻服务，个人使用下人肉转告更便宜可靠。
- **编排者层是否真省协调者额度未验证。** 结构上它隔离了执行细节，但多一层会话本身有成本；目前靠体感保留，没有做 A/B 计量。
- **状态机方向已放弃。** 试过把编排做成状态机脚本，变量太多、bug 倍增。现行做法是机制只收敛到 dispatch/merge 两个入口做机械校验，判断留给模型和人；不要往回走。
- **批准是防误用，不是硬边界。** task map 签名批准与治理授权字段防的是旧批准误复用、重复启动、误占席位、手填证据；签名密钥就在本机 home 目录，同 UID 的 agent 读得到，原生 Orca、CLI、Pi 直连与手改 state/文档不宣称被拦截。强管控（隔离执行域 + 独立批准通道 + 受保护合并写权限）评估过，个人使用下成本不值，明确未通过、留待后续；同理派工预算与确认绑定/旧 Unit 升级也未实施。
- **合并闸门未强制原始回执。** `tools/orca_merge.py` 查范围、治理授权覆盖与 §6/state 一致性，但不强制校验验证原始回执；手工写文档与直接 Git 合并仍是入口，靠流程与合并决策把关。
- **执行者内部子代理管理有缺口。** 编排者经 Orca 派工时，Pi 子代理插件的白名单/并发管理不自动覆盖被派会话，靠派工脚本的并发上限与角色入口兜底，缺口保留。
- **验证者只读是约定不是沙箱。** 靠角色规则 + 候选快照校验（HEAD 变了结论作废）兜底，没有文件系统级隔离。

## 上游与致谢

这套结构不是从零发明的，各部分的来源：

- **三层分工与文件交接**：骨架来自 [Kaibooo/agent-project-template](https://github.com/Kaibooo/agent-project-template)（协调者/执行者/验证者、工单文件、独立验证）；中间加编排者一层，来自 Cursor 的 [Towards self-driving codebases](https://cursor.com/blog/self-driving-codebases)（root planner → sub-planners → workers）。与上游的差别：任务级合并决策下放给编排者，只有 Unit 合并进 main 要用户拍板；机制进一步代码化为 dispatch/merge 闸门。
- **跨 harness 派工**：[Orca](https://github.com/stablyai/orca) 的 worktree / agent launch / terminal 能力；不用它的 orchestration skill。
- **执行层 harness 与插件**：[Pi](https://github.com/earendil-works/pi) 加上表中的 lean fork 家族，上游以 kunkun9527 的 lean 系列为主，作者 fork 后按本结构调校（守卫、并发上限、约定耦合）。
- **静默失败检查**（with-tools 分支 `check_silent_failure.py`）：思路吸收自 [Khalilzhang0825/boring-is-all-you-need](https://github.com/Khalilzhang0825/boring-is-all-you-need)，只取吞错扫描一件，不整装。
- **背景阅读**：OpenAI [Harness engineering](https://openai.com/index/harness-engineering/)、Anthropic [Building effective agents](https://www.anthropic.com/research/building-effective-agents) 与 [Harness design for long-running apps](https://www.anthropic.com/research/harness-design-long-running-apps)、Cognition [Multi-Agents: What's Actually Working](https://cognition.com/blog/multi-agents-working)。这些是背景，不是直接来源。

## License

MIT，见 [LICENSE](LICENSE)。
