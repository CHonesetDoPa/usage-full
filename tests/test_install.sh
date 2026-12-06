#!/usr/bin/env bash
# install.sh 的行为契约。**全部在 tmp 沙箱里跑，不碰 $HERMES_HOME/plugins**。
#
#   bash tests/test_install.sh          # 直接跑，非 0 即失败
#
# 每一条都对应一个实测踩过的坑（2026-12-07 审安装器时发现）：
#   1. --copy 打在指向仓库的软链上会 `find ... -exec rm -rf` 清空仓库本身
#   2. 空库机器（有 state.db、零数据）被冒烟判成安装失败
#   3. $HERMES_HOME/../venvs 在容器里不存在，pillow venv 根本选不到
#   4. readlink -f 是 GNU 扩展，macOS 上没有
set -u

REPO=$(cd "$(dirname "$0")/.." && pwd)
INSTALL="$REPO/install.sh"
FAIL=0
SB=$(mktemp -d "${TMPDIR:-/tmp}/install-test.XXXXXX")
trap 'rm -rf "$SB"' EXIT

ok()   { printf '  ✓ %s\n' "$*"; }
bad()  { printf '  ✗ %s\n' "$*"; FAIL=$((FAIL + 1)); }

# 每个用例一个干净沙箱；HERMES_HOME 指到真库（只为过体检），DEST 一律在沙箱里
new_dest() { local d="$SB/$1/plugins/usage-full"; mkdir -p "$(dirname "$d")"; printf '%s' "$d"; }

run() { HERMES_HOME="$HH" "$INSTALL" "$@" 2>&1; }

HH=${HERMES_HOME:-$HOME/.hermes}
[ -f "$HH/state.db" ] || { echo "跳过：$HH/state.db 不存在，无法跑体检"; exit 0; }

echo "== 1. 软链装到本仓之后再 --copy，必须拒绝且不碰仓库 =="
D=$(new_dest a)
run --dest "$D" --json >/dev/null 2>&1 || { bad "首次 link 安装失败"; }
[ -L "$D" ] || bad "首次安装没建成软链"
before=$(cd "$REPO" && ls -1 | wc -l)
out=$(run --copy --dest "$D" --json); rc=$?
after=$(cd "$REPO" && ls -1 | wc -l)
[ "$rc" -eq 3 ] || bad "--copy 打在软链上应 rc=3，实际 $rc"
[ "$before" -eq "$after" ] || bad "仓库条目数变了（$before → $after）—— 被删了"
[ -f "$REPO/__init__.py" ] || bad "仓库的 __init__.py 没了"
[ "$FAIL" -eq 0 ] && ok "--copy 拒绝软链，仓库完好（rc=$rc）"

echo "== 2. --force 可以覆盖软链 =="
run --copy --force --dest "$D" --json >/dev/null 2>&1; rc=$?
[ "$rc" -eq 0 ] || bad "--force 覆盖软链应成功，实际 rc=$rc"
[ -L "$D" ] && bad "--force 之后仍是软链，没换成实体目录"
[ -d "$D" ] && [ ! -L "$D" ] && ok "--force 换成了实体目录"

echo "== 3. 幂等：同一目标连装两次都成功 =="
D2=$(new_dest b)
run --dest "$D2" --json >/dev/null 2>&1; r1=$?
run --dest "$D2" --json >/dev/null 2>&1; r2=$?
[ "$r1" -eq 0 ] && [ "$r2" -eq 0 ] && ok "两次都 rc=0" || bad "幂等失败（$r1 / $r2）"

echo "== 4. copy 模式保留 local/ =="
D3=$(new_dest c)
run --copy --dest "$D3" --json >/dev/null 2>&1
mkdir -p "$D3/local"; printf '{"title":"keepme"}' > "$D3/local/config.json"
run --copy --dest "$D3" --json >/dev/null 2>&1
grep -q keepme "$D3/local/config.json" 2>/dev/null \
  && ok "local/config.json 保留" || bad "更新把 local/ 删了"

echo "== 5. 陌生目录 → rc=3；--force 后 rc=0 =="
D4=$(new_dest d); mkdir -p "$D4"; printf 'x' > "$D4/别人的东西"
run --dest "$D4" --json >/dev/null 2>&1; rc=$?
[ "$rc" -eq 3 ] || bad "陌生目录应 rc=3，实际 $rc"
run --dest "$D4" --force --json >/dev/null 2>&1; rc=$?
[ "$rc" -eq 0 ] && ok "rc=3 → --force → rc=0" || bad "--force 后仍失败（rc=$rc）"

echo "== 6. 空库机器冒烟不该判失败 =="
EH="$SB/emptyhome"; mkdir -p "$EH"
if command -v python3 >/dev/null 2>&1; then
  python3 - "$EH/state.db" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("""CREATE TABLE session_model_usage(
 first_seen REAL, last_seen REAL, api_call_count INT, input_tokens INT,
 cache_read_tokens INT, output_tokens INT, cache_write_tokens INT,
 reasoning_tokens INT, task TEXT, session_id TEXT, model TEXT, profile TEXT)""")
c.commit(); c.close()
PY
  D5=$(new_dest e)
  out=$(HERMES_HOME="$EH" "$INSTALL" --dest "$D5" --json 2>&1); rc=$?
  [ "$rc" -eq 0 ] || bad "空库冒烟应 rc=0（空库是正常形态），实际 rc=$rc"
  printf '%s' "$out" | grep -q '"smoke_ok":true' \
    && ok "空库 smoke_ok=true" || bad "空库 smoke_ok 不是 true"
fi

echo "== 7. 解释器候选里包含 \$HERMES_HOME/venvs/pillow =="
grep -q 'HERMES_HOME/venvs/pillow' "$INSTALL" \
  && ok "候选含 \$HERMES_HOME/venvs/pillow" || bad "候选缺 \$HERMES_HOME/venvs（容器里 ../venvs 不存在）"
grep -q 'USAGE_FULL_PYTHON' "$INSTALL" \
  && ok "支持 USAGE_FULL_PYTHON 覆盖" || bad "没有 USAGE_FULL_PYTHON 逃生口"

echo "== 8. readlink -f 有兜底（macOS 没有 -f）=="
grep -q 'resolve_link\|pwd -P' "$INSTALL" \
  && ok "readlink 有 BSD 兜底" || bad "裸 readlink -f，macOS 上会失效"

echo
if [ "$FAIL" -eq 0 ]; then
  echo "全部通过"
  exit 0
fi
echo "$FAIL 项失败"
exit 1
