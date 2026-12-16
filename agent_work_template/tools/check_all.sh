#!/usr/bin/env bash
# 统一常规检查入口：治理 + 文档检查 + 夹具 + dispatch/merge/静默失败测试。
# 项目自己的测试入口在本文件末尾按同样方式追加 run_step。
# 任一子项失败即返回非零；不修改评分、不改产品文档。
set -u
cd "$(dirname "$0")/.."
root=$PWD
fail=0
logdir="$root/.tmp/check_all"
rm -rf "$logdir"
mkdir -p "$logdir"

run_step() { # label cmd...
  local label=$1; shift
  echo "== $label =="
  "$@"
  local rc=$?
  echo "-- $label rc=$rc"
  [ "$rc" -eq 0 ] || fail=1
}

python3 tools/check_governance.py || exit 1
run_step doc-check python3 tools/check_docs.py .
run_step doc-fixtures bash tools/test_check_docs.sh
run_step dispatch-tests python3 tools/test_orca_dispatch.py
run_step merge-tests python3 tools/test_orca_merge.py
run_step silent-failure-tests python3 tools/test_check_silent_failure.py
run_step silent-failure python3 tools/check_silent_failure.py tools

if [ "$fail" -ne 0 ]; then
  echo "CHECK ALL: FAIL"
else
  echo "CHECK ALL: PASS"
fi
exit "$fail"
