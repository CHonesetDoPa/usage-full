#!/usr/bin/env bash
# install.sh 的行为契约。**全部在 tmp 沙箱里跑，不碰 $HERMES_HOME/plugins**。
#
#   bash tests/test_install.sh          # 直接跑，非 0 即失败
#
# install.sh 现在是「体检 + 资产预拉」，不再有装法。每一条都对应一个实测踩过的坑：
#   1. 空库机器（有 state.db、零数据）被冒烟判成安装失败
#   2. $HERMES_HOME/../venvs 在容器里不存在，pillow venv 根本选不到
#   3. --offline 必须秒回且不落任何资产
#   4. 退役的 --link / --copy / --dest / --force 必须明确报错，而不是被当成未知参数
#      或者偷偷继续跑（否则「第二套装法」会以别的形式回来）
set -u

REPO=$(cd "$(dirname "$0")/.." && pwd)
INSTALL="$REPO/install.sh"
FAIL=0
SB=$(mktemp -d "${TMPDIR:-/tmp}/install-test.XXXXXX")
trap 'rm -rf "$SB"' EXIT

ok()   { printf '  ✓ %s\n' "$*"; }
bad()  { printf '  ✗ %s\n' "$*"; FAIL=$((FAIL + 1)); }

HH=${HERMES_HOME:-$HOME/.hermes}
[ -f "$HH/state.db" ] || { echo "跳过：$HH/state.db 不存在，无法跑体检"; exit 0; }

echo "== 1. 脚本不再自带装法：install.sh 正文里没有 ln -s / tar 拷贝 / --force 分支 =="
grep -qE '^\s*ln -s ' "$INSTALL" && bad "install.sh 里还有 ln -s（软链装法没清干净）" \
  || ok "没有 ln -s"
grep -q 'install_copy\|is_ours\|resolve_link' "$INSTALL" && bad "拷贝装法的函数还在" \
  || ok "没有拷贝装法函数"

echo "== 2. 退役参数明确拒绝（rc=2 + 提示指向官方命令）=="
for flag in --link --copy --force; do
  out=$(HERMES_HOME="$HH" "$INSTALL" "$flag" 2>&1); rc=$?
  [ "$rc" -eq 2 ] || bad "$flag 应 rc=2，实际 $rc"
  printf '%s' "$out" | grep -q '已退役' || bad "$flag 的报错没说明已退役"
done
out=$(HERMES_HOME="$HH" "$INSTALL" --dest "$SB/x" 2>&1); rc=$?
[ "$rc" -eq 2 ] || bad "--dest 应 rc=2，实际 $rc"
printf '%s' "$out" | grep -q 'hermes plugins install' \
  && ok "四个退役参数都指向官方命令" || bad "报错没指向官方安装命令"

echo "== 3. 体检模式不改任何文件（跑两次目录树不变）=="
before=$(cd "$REPO" && find . -path ./.git -prune -o -newer "$INSTALL" -print 2>/dev/null | wc -l)
HERMES_HOME="$HH" "$INSTALL" --check --json >/dev/null 2>&1
after=$(cd "$REPO" && find . -path ./.git -prune -o -newer "$INSTALL" -print 2>/dev/null | wc -l)
[ "$before" -eq "$after" ] && ok "体检没写文件" || bad "体检改动了 $((after - before)) 个文件"

echo "== 4. 空库机器冒烟不该判失败 =="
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
  out=$(HERMES_HOME="$EH" "$INSTALL" --json 2>&1); rc=$?
  [ "$rc" -eq 0 ] || bad "空库冒烟应 rc=0（空库是正常形态），实际 $rc"
  printf '%s' "$out" | grep -q '"smoke_ok":true' \
    && ok "空库 smoke_ok=true" || bad "空库 smoke_ok 不是 true"
fi

echo "== 5. 解释器候选里包含 \$HERMES_HOME/venvs/pillow =="
grep -q 'HERMES_HOME/venvs/pillow' "$INSTALL" \
  && ok "候选含 \$HERMES_HOME/venvs/pillow" || bad "候选缺 \$HERMES_HOME/venvs（容器里 ../venvs 不存在）"
grep -q 'USAGE_FULL_PYTHON' "$INSTALL" \
  && ok "支持 USAGE_FULL_PYTHON 覆盖" || bad "没有 USAGE_FULL_PYTHON 逃生口"

echo "== 6. 不再往宿主解释器里 pip install =="
grep -qE '"\$PY" -m pip install' "$INSTALL" \
  && bad "install.sh 里还有 \"\$PY\" -m pip install（会污染网关解释器）" \
  || ok "没有 \$PY -m pip install"
grep -q 'uf_assets.py' "$INSTALL" \
  && ok "--fetch-assets 走 uf_assets.py" || bad "--fetch-assets 没接到自愈模块"

echo "== 7. --check --json 带 assets/image_ok/fixes/next =="
out=$(HERMES_HOME="$HH" "$INSTALL" --check --json 2>&1)
printf '%s' "$out" | grep -q '"assets"' && ok "有 assets" || bad "缺 assets 字段"
printf '%s' "$out" | grep -q '"image_ok"' && ok "有 image_ok" || bad "缺 image_ok 字段"
printf '%s' "$out" | grep -q '"fixes"' && ok "有 fixes" || bad "缺 fixes 字段"
printf '%s' "$out" | grep -q '"next"' && ok "有 next" || bad "缺 next 字段"
printf '%s' "$out" | grep -q '"font":' && ok "assets 里有 font" || bad "assets 缺 font"
printf '%s' "$out" | grep -q '"pillow":' && ok "assets 里有 pillow" || bad "assets 缺 pillow"
printf '%s' "$out" | grep -q '"plugin_dir"' && ok "有 plugin_dir" || bad "缺 plugin_dir 字段"

echo "== 8. --offline 绝不联网（空 home 无字体时必须秒回且不落资产）=="
OH="$SB/offhome"; mkdir -p "$OH"; cp "$HH/state.db" "$OH/state.db" 2>/dev/null
t0=$(date +%s)
out=$(HERMES_HOME="$OH" "$INSTALL" --check --fetch-assets --offline --json 2>&1); rc=$?
t1=$(date +%s)
[ "$rc" -eq 0 ] || bad "--offline 体检应 rc=0（纯文本可用），实际 $rc"
[ $((t1 - t0)) -le 20 ] || bad "--offline 跑了 $((t1 - t0))s，太久"
[ ! -d "$OH/plugin-data/usage-full/fonts" ] && ok "离线没下字体（$((t1 - t0))s）" \
  || bad "离线却落了 fonts/"

echo "== 9. 陌生 \$HERMES_HOME 不崩（无 state.db 时 rc=1 而非崩溃）=="
XH="$SB/xhome"; mkdir -p "$XH"
out=$(HERMES_HOME="$XH" "$INSTALL" --check --json 2>&1); rc=$?
[ "$rc" -eq 1 ] && ok "缺 state.db → rc=1" || bad "缺 state.db 应 rc=1，实际 $rc"
printf '%s' "$out" | grep -q '"ok":false' && ok "ok=false" || bad "ok 不是 false"
printf '%s' "$out" | grep -q 'state.db' && ok "problems 里点名了 state.db" || bad "problems 没说明原因"

echo "== 10. --help 写明官方装法与退役参数 =="
h=$("$INSTALL" --help 2>&1)
printf '%s' "$h" | grep -q 'hermes plugins install' && ok "--help 给了官方命令" || bad "--help 没提官方装法"
printf '%s' "$h" | grep -q '已退役' && ok "--help 说明旧参数已退役" || bad "--help 没说明旧参数退役"

echo
if [ "$FAIL" -eq 0 ]; then
  echo "全部通过"
  exit 0
fi
echo "$FAIL 项失败"
exit 1
