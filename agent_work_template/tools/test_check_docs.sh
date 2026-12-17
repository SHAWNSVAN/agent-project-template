#!/usr/bin/env bash
# check_docs.py 的正反例自检：正例须 0，负例须 1 且命中对应规则码。
set -u
cd "$(dirname "$0")/.."
fail=0
expect() { # fixture want_rc pattern
  out=$(python3 tools/check_docs.py "tools/fixtures/$1" 2>&1); rc=$?
  if [ "$rc" -ne "$2" ] || ! grep -q "$3" <<<"$out"; then
    echo "FAIL $1 rc=$rc want=$2 pattern=$3"; echo "$out"; fail=1
  else
    echo "ok $1 ($3)"
  fi
}
expect good                    0 'errors=0'
expect good_quoted             0 'errors=0'
expect good_code               0 'errors=0'
expect good_scope              0 'errors=0'
expect good_guide              0 'errors=0'
expect bad_header              1 'H1'
expect bad_anchor              1 'A1'
expect bad_heading             1 'A3'
expect bad_ref                 1 'R1'
expect bad_ref_underscore      1 'R1'
expect bad_ref_code            1 'R1'
expect bad_missing             1 'R1'
expect bad_prefix              1 'R2'
expect bad_seeabove            1 'R2'
expect bad_bare                1 'R3'
expect bad_scope               1 'R3'
expect bad_keyword_bare        1 'R3'
expect bad_all_bare            1 'R3'
# schema 进行中文档通道
expect good_in_progress              0 'errors=0'
expect good_complete                 0 'errors=0'
expect good_history_excluded         0 'errors=0'
expect good_terminal_excluded        0 'errors=0'
expect bad_in_progress_status_missing 1 'S1 missing status'
expect bad_in_progress_status_value   1 'S1 invalid status'
expect bad_in_progress_status_duplicate 1 'S1 multiple status'
expect bad_in_progress_header        1 'S2 invalid 复杂机制'
expect bad_in_progress_list          1 'S3 可以改 invalid glob'
expect bad_in_progress_governance    1 'S4 治理授权路径 and 治理批准'
expect bad_in_progress_s6_required   1 'S5 验证记录 required'
expect bad_in_progress_s6_decision   1 'S5 决定 required'
expect bad_in_progress_s6_format     1 'S5 验证者 invalid'
expect bad_in_progress_s6_count      1 'S5 验证记录 has 1 block'
expect bad_in_progress_s6_stray_field 1 'S5 验证者 field only allowed inside verification record block'
expect bad_in_progress_s6_stray_field 1 'S5 已验证提交 field only allowed inside verification record block'
expect bad_in_progress_s6_stray_field 1 'S5 结论 field only allowed inside verification record block'
expect good_task_map                 0 'errors=0'
expect bad_task_map_scope            1 'S6 task map can_change'
# 模板通道
expect good_templates                0 'errors=0'
expect bad_template_enum             1 'T3 forbidden'
expect bad_template_missing_field    1 'T1 template missing'
expect bad_template_extra_field      1 'T1 template field'
expect bad_template_verifier         1 'T2 验证者'
expect bad_template_entity           1 'T2 状态'
expect bad_template_list             1 'T2 可以改 field line'
expect bad_template_whitelist        1 'T4 text not allowed'
# 真实仓库模式缺失模板：非夹具路径必须报错
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/docs/tasks" "$tmp/tools"
touch "$tmp/tools/check_docs.py"
cp tools/fixtures/good_templates/docs/tasks/_template.md "$tmp/docs/tasks/_template.md"
out=$(python3 tools/check_docs.py "$tmp" 2>&1); rc=$?
if [ "$rc" -ne 1 ] || ! grep -q "T0 missing template 'docs/units/_template.md'" <<<"$out"; then
  echo "FAIL bad_template_missing rc=$rc want=1 pattern=T0 missing template"; echo "$out"; fail=1
else
  echo "ok bad_template_missing (T0 missing template)"
fi
exit $fail
