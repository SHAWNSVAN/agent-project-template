"""orca 工作流 schema 常量（唯一来源）。

SEATS / MODEL_FAMILY / SEAT_MODEL / ROLE_POLICIES 是占位示例：席位按
优先级排，最后两席与执行者同家族（降级席位）。落地时按本机 harness、
模型与套餐改这里，并同步 orca_dispatch.py 的 SEAT_COMMANDS 与
EXECUTOR_FAMILY。批准配置部署在 ~/.config/orca-dispatch/governance.json，
不进仓库。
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

SEAT_MODEL = {
    "Verifier-A (model-a)": "model-a",
    "Verifier-B (model-b)": "model-b",
    "Verifier-C (model-c)": "model-c",
    "Verifier-D (executor-model)": "executor-model",
    "Executor (executor-model)": "executor-model",
}

ROLE_POLICIES = {
    "coordinator": {"agent": None, "launchable": False},
    "orchestrator": {"agent": "pi", "model": "executor-model", "effort": "high"},
    "executor": {"agent": "pi", "model": "executor-model", "effort": "high"},
    "verifier": {"agent": None, "launchable": False},
}

ROLE_OPERATIONS = {
    "unit_request": "coordinator",
    "task_dispatch": "orchestrator",
    "verify_attempt": "orchestrator",
    "replacement": "orchestrator",
    "degradation": "orchestrator",
    "formal_handback": "orchestrator",
}

APPROVAL_CONFIG = ".config/orca-dispatch/governance.json"
TASK_MAP_FILE = "docs/units/{unit}.task-map.json"
MAP_APPROVAL_OPERATION = "task_map"
MAP_COVERED_OPERATIONS = ("task_dispatch", "verify_attempt", "formal_handback")
MAX_EXECUTOR_DISPATCHES = 3
MAX_VERIFY_ROUNDS = 2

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
    "tools/workflow_schema.py",
    "tools/_verifier-verdict.schema.json",
    "tools/orca_dispatch.py",
    "tools/orca_merge.py",
    "tools/sign_approval.py",
)

STATE_FILE = ".orca-dispatch/state.json"
MAX_VERIFIERS_PER_UNIT = 2
MAX_ONLINE_AGENTS_PER_UNIT = 3
SEAT_TIME_LIMIT_SECONDS = {"task": 30 * 60, "unit": 40 * 60}

# schema 引入前的旧格式工单排除名单：迁移时一次性生成，只减不增。
HISTORICAL_DOCS = (
    "docs/tasks/example-legacy-task.md",  # 示例：旧格式工单排除名单，只减不增
)
