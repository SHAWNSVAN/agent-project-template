"""orca 工作流 schema 常量（唯一来源）。

SEATS / MODEL_FAMILY 是占位示例：席位按优先级排，最后两席与执行者
同家族（降级席位）。落地时按本机 harness、模型与套餐改这里，并同步
orca_dispatch.py 的 SEAT_COMMANDS 与 EXECUTOR_FAMILY。
"""

UNIT_STATUS = ("未开始", "进行中", "待合并", "已合并", "已放弃")
TASK_STATUS = ("未开始", "进行中", "待验证", "已合并", "已放弃")
COMPLEXITY = ("是", "否")
VERDICT = ("通过", "不通过")

SEATS = (
    "Verifier-A (model-a)",
    "Verifier-B (model-b)",
    "Verifier-C (model-c)",
    "Verifier-D (executor-model)",
    "Executor (executor-model)",
)

MODEL_FAMILY = {
    "Verifier-A (model-a)": "family-a",
    "Verifier-B (model-b)": "family-b",
    "Verifier-C (model-c)": "family-c",
    "Verifier-D (executor-model)": "executor-family",
    "Executor (executor-model)": "executor-family",
}

GOVERNANCE = (
    "AGENTS.md",
    "docs/roles/",
    "docs/_orca.md",
    "docs/_workflow-schema.md",
    "conventions/",
    ".claude/agents/",
    ".codex/agents/",
    ".agents/skills/",
    "docs/units/_template.md",
    "docs/tasks/_template.md",
    "tools/check_governance.py",
    "tools/check_all.sh",
    "tools/check_docs.py",
    "tools/check_silent_failure.py",
    "tools/test_check_silent_failure.py",
    "tools/schema.py",
    "tools/orca_dispatch.py",
    "tools/orca_merge.py",
)

STATE_FILE = ".orca-dispatch/state.json"

# schema 引入前的旧格式工单排除名单：迁移时一次性生成，只减不增。
HISTORICAL_DOCS = (
    "docs/tasks/example-legacy-task.md",  # 示例：旧格式工单排除名单，只减不增
)
