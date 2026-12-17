#!/usr/bin/env python3
"""签发 orca 任务/操作批准；签名前打印摘要并强制交互式 TTY 手动确认。"""
import argparse
import json
import re
import sys
from pathlib import Path

import orca_dispatch
import workflow_schema as schema

ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")


def _approval_dir(channel):
    if not channel.get("configured"):
        orca_dispatch.fail(
            f"未配置部署批准渠道：{channel['path']}"
        )
    if not isinstance(channel.get("user"), str) or not channel["user"]:
        orca_dispatch.fail("部署批准渠道缺少 user")
    if not isinstance(channel.get("trust_anchor"), str) or not channel["trust_anchor"]:
        orca_dispatch.fail("部署批准渠道缺少 trust_anchor")
    return Path(channel["approvals_dir"])


def _resolve_unit_root(start, unit):
    root = orca_dispatch.git_root(start)
    if (root / "docs" / "units" / f"{unit}.md").is_file():
        return root
    try:
        unit_root = orca_dispatch.find_worktree(root, unit)
    except orca_dispatch.DispatchError:
        unit_root = None
    if unit_root and (unit_root / "docs" / "units" / f"{unit}.md").is_file():
        return unit_root
    orca_dispatch.fail(f"找不到 Unit 工作区或 Unit 文档：{unit}")


def _print_map_summary(document, task_map):
    payload = document["payload"]
    print("待签名图批准摘要：")
    print(f"- 批准 ID：{document['id']}")
    print(f"- 操作：{document['operation']}")
    print(f"- 用户：{document['user']}")
    print(f"- 仓库：{payload['repo']}")
    print(f"- Unit：{payload['unit']}")
    print(f"- map 版本：{payload['task_map_version']}")
    print(f"- map 摘要：{payload['task_map_digest']}")
    print(f"- Unit 范围摘要：{payload['unit_scope_digest']}")
    print(
        f"- 覆盖上限：派工 {payload['limits']['max_dispatches']} 次，"
        f"验证轮次 {payload['limits']['max_verify_rounds']} 轮"
    )
    print("- 任务条目：")
    for task_id, entry in sorted(task_map["data"]["tasks"].items()):
        scope = entry["scope"]
        print(
            f"  - {task_id}：依赖 {entry['depends_on']}；席位 {entry['seats']}；"
            f"可以改 {scope['can_change']}；不能动 {scope['must_not_change']}"
        )
    print("- Unit 集成条目：")
    for key, entry in sorted(task_map["data"]["unit_integration"].items()):
        scope = entry["scope"]
        round_text = f"；轮次 {entry['round']}" if "round" in entry else ""
        print(
            f"  - {key}：席位 {entry['seats']}{round_text}；"
            f"可以改 {scope['can_change']}；不能动 {scope['must_not_change']}"
        )


def _print_operation_summary(document):
    payload = document["payload"]
    print("待签名操作批准摘要：")
    print(f"- 批准 ID：{document['id']}")
    print(f"- 操作：{document['operation']}")
    print(f"- 用户：{document['user']}")
    for key in ("repo", "unit", "task", "object_kind", "object",
                "round", "seats", "target_seat", "reason", "baseline",
                "candidate", "unit_scope_digest", "task_map_digest"):
        if key in payload:
            print(f"- {key}：{payload[key]}")
    if "scope" in payload and isinstance(payload["scope"], dict):
        print(f"- 可以改：{payload['scope'].get('can_change')}")
        print(f"- 不能动：{payload['scope'].get('must_not_change')}")
    print("- payload：")
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2))


def _confirm_and_write(channel, document, approvals_dir):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("拒绝签名：需要交互式 TTY 手动确认，未生成批准文件。", file=sys.stderr)
        return 1
    print("")
    print("输入 yes 确认签名（其它输入取消）：", end="", flush=True)
    answer = sys.stdin.readline()
    if answer.strip() != "yes":
        print("已取消，未生成批准文件。", file=sys.stderr)
        return 1
    document["signature"] = orca_dispatch.approval_signature(
        channel["trust_anchor"], document
    )
    approvals_dir.mkdir(parents=True, exist_ok=True)
    path = approvals_dir / f"{document['id']}.json"
    if path.exists():
        print(f"拒绝：批准文件已存在，不复用批准 ID：{path}", file=sys.stderr)
        return 1
    orca_dispatch.atomic_write_text(
        path, json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )
    print(f"已写入批准文件：{path}")
    return 0


def _build_map_document(args, channel):
    unit_root = _resolve_unit_root(args.root or ".", args.unit)
    task_map = orca_dispatch.load_task_map(unit_root, args.unit)
    payload = orca_dispatch.map_approval_payload(unit_root, args.unit, task_map)
    approval_id = args.id or f"map-{args.unit}-{task_map['digest'][:12]}"
    document = {
        "id": approval_id,
        "operation": schema.MAP_APPROVAL_OPERATION,
        "user": channel["user"],
        "payload": payload,
    }
    return document, task_map


def _build_operation_document(args, channel):
    operation = args.operation
    known = set(schema.ROLE_OPERATIONS) | {schema.MAP_APPROVAL_OPERATION}
    if operation not in known:
        orca_dispatch.fail(f"未知批准操作：{operation}")
    if operation == schema.MAP_APPROVAL_OPERATION:
        orca_dispatch.fail("图批准请使用 map 子命令生成")
    if args.payload_file:
        raw = Path(args.payload_file).read_text(encoding="utf-8")
    else:
        raw = args.payload
    if not raw:
        orca_dispatch.fail("operation 子命令需要 --payload 或 --payload-file")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        orca_dispatch.fail(f"payload 不是合法 JSON：{exc}")
    if not isinstance(payload, dict):
        orca_dispatch.fail("payload 顶层必须是 JSON object")
    approval_id = args.id
    if not approval_id:
        orca_dispatch.fail("operation 子命令必须提供 --id")
    return {
        "id": approval_id,
        "operation": operation,
        "user": channel["user"],
        "payload": payload,
    }


def build_parser():
    parser = argparse.ArgumentParser(
        prog="sign_approval.py",
        description=(
            "打印待签名摘要并要求 TTY 手动确认；非 TTY 直接拒绝。"
            "密钥只读部署配置 ~/.config/orca-dispatch/governance.json。"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p_map = sub.add_parser("map", help="签发 task map 图批准")
    p_map.add_argument("--unit", required=True, metavar="Unit名")
    p_map.add_argument("--root", default=None, help="Unit 工作区路径（默认当前目录）")
    p_map.add_argument("--id", default=None, help="批准 ID（默认按 map 摘要派生）")

    p_op = sub.add_parser("operation", help="签发单次操作批准")
    p_op.add_argument("--operation", required=True)
    p_op.add_argument("--id", required=True)
    p_op.add_argument("--payload", default=None, help="payload JSON 字符串")
    p_op.add_argument("--payload-file", default=None, metavar="PATH")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        channel = orca_dispatch.load_approval_channel()
        approvals_dir = _approval_dir(channel)
        if args.command == "map":
            document, task_map = _build_map_document(args, channel)
            if not ID_PATTERN.fullmatch(document["id"]):
                orca_dispatch.fail(f"非法批准 ID：{document['id']!r}")
            _print_map_summary(document, task_map)
        else:
            if bool(args.payload) == bool(args.payload_file):
                orca_dispatch.fail("--payload 与 --payload-file 必须且只能提供一个")
            document = _build_operation_document(args, channel)
            if not ID_PATTERN.fullmatch(document["id"]):
                orca_dispatch.fail(f"非法批准 ID：{document['id']!r}")
            _print_operation_summary(document)
        return _confirm_and_write(channel, document, approvals_dir)
    except orca_dispatch.DispatchError as exc:
        print(f"sign_approval: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"sign_approval: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
