#!/usr/bin/env bash
# usage-full 安装器 —— 给人和 agent 共用，全程非交互、可重复执行。
#
#   ./install.sh                 # 软链到 $HERMES_HOME/plugins/usage-full 并自检
#   ./install.sh --copy          # 拷一份（不跟随 git 更新）
#   ./install.sh --dest DIR      # 指定安装位置
#   ./install.sh --check         # 只体检，不改任何文件
#   ./install.sh --json          # 机器可读输出（agent 用这个）
#   ./install.sh --force         # 目标目录已存在且不是本仓时，覆盖它
#
# 退出码：0 成功/体检通过；1 环境不满足；2 安装失败；3 需要 --force
set -u

REPO_DIR=$(cd "$(dirname "$0")" && pwd)
HERMES_HOME=${HERMES_HOME:-$HOME/.hermes}
MODE=link
DEST=""
CHECK_ONLY=0
JSON=0
FORCE=0
WITH_DEPS=0

while [ $# -gt 0 ]; do
  case "$1" in
    --link) MODE=link ;;
    --copy) MODE=copy ;;
    --dest) shift; DEST=${1:-} ;;
    --check|--check-only) CHECK_ONLY=1 ;;
    --json) JSON=1 ;;
    --force) FORCE=1 ;;
    --with-deps) WITH_DEPS=1 ;;
    -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "未知参数：$1（--help 看用法）" >&2; exit 2 ;;
  esac
  shift
done

[ -n "$DEST" ] || DEST="$HERMES_HOME/plugins/usage-full"

say() { [ "$JSON" -eq 1 ] || printf '%s\n' "$*"; }
jesc() { printf '%s' "$1" | tr -d '\\' | sed 's/"/\\"/g'; }

PY=""
for cand in python3 "$HERMES_HOME/../venvs/pillow/bin/python3" /usr/bin/python3; do
  if command -v "$cand" >/dev/null 2>&1; then PY=$(command -v "$cand"); break; fi
done

problems=""
add_problem() { problems="${problems}${problems:+, }\"$(jesc "$1")\""; say "  ✗ $1"; }

say "== 体检 =="
if [ -z "$PY" ]; then
  add_problem "没有可用的 python3"
else
  ver=$("$PY" -c 'import sys;print("%d.%d"%sys.version_info[:2])' 2>/dev/null || echo "?")
  if "$PY" -c 'import sys;raise SystemExit(0 if sys.version_info>=(3,10) else 1)' 2>/dev/null; then
    say "  ✓ python3 $ver ($PY)"
  else
    add_problem "python3 版本过低（需要 3.10+，当前 $ver）"
  fi
  if "$PY" -c 'import PIL' 2>/dev/null; then
    say "  ✓ Pillow 已装（出图需要）"
  else
    add_problem "缺 Pillow（只影响 PNG 出图，plain 纯文本可用）：$PY -m pip install pillow"
  fi
fi

if [ -f "$HERMES_HOME/state.db" ]; then
  say "  ✓ 找到 $HERMES_HOME/state.db"
else
  add_problem "没有 $HERMES_HOME/state.db（HERMES_HOME 指错了？当前 $HERMES_HOME）"
fi

FONT_FOUND=""
for f in "${USAGE_DETAILS_FONT:-}" "$HERMES_HOME/fonts/NotoSansSC.ttf" \
         /usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc \
         /usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc \
         /usr/share/fonts/truetype/wqy/wqy-microhei.ttc \
         /System/Library/Fonts/PingFang.ttc; do
  [ -n "$f" ] && [ -f "$f" ] && { FONT_FOUND=$f; break; }
done
if [ -n "$FONT_FOUND" ]; then
  say "  ✓ CJK 字体：$FONT_FOUND"
else
  add_problem "没找到 CJK 字体，出图中文会变方块（apt install fonts-noto-cjk，或设 USAGE_DETAILS_FONT）"
fi

if [ "$WITH_DEPS" -eq 1 ] && [ -n "$PY" ]; then
  say "== 装依赖（Pillow）=="
  "$PY" -m pip install --quiet pillow 2>/dev/null || say "  ! Pillow 安装失败，纯文本模式仍可用"
fi

if [ "$CHECK_ONLY" -eq 1 ]; then
  if [ -z "$problems" ]; then
    [ "$JSON" -eq 1 ] && printf '{"ok":true,"hermes_home":"%s","python":"%s","font":"%s"}\n' \
      "$(jesc "$HERMES_HOME")" "$(jesc "$PY")" "$(jesc "$FONT_FOUND")"
    exit 0
  fi
  [ "$JSON" -eq 1 ] && printf '{"ok":false,"problems":[%s]}\n' "$problems"
  exit 1
fi

say ""
say "== 安装到 $DEST =="
mkdir -p "$(dirname "$DEST")" || { echo "无法创建 $(dirname "$DEST")" >&2; exit 2; }

# 认识自己装过的目标：有 plugin.yaml 且带后端脚本就算「我们装的」，
# 允许原地更新（但保留 local/ 里的个人配置），不用每次都 --force。
is_ours() { [ -f "$1/plugin.yaml" ] && [ -f "$1/scripts/usage_full.py" ]; }

install_copy() {
  mkdir -p "$DEST"
  # 更新时保留 local/（个人配置），其余按仓库覆盖
  find "$DEST" -mindepth 1 -maxdepth 1 ! -name local ! -name .git -exec rm -rf {} + 2>/dev/null
  ( cd "$REPO_DIR" && tar --exclude=.git --exclude=local --exclude=__pycache__ -cf - . ) \
    | ( cd "$DEST" && tar -xf - )
}

UPDATED=0
if [ -e "$DEST" ] || [ -L "$DEST" ]; then
  if [ "$MODE" = link ] && [ -L "$DEST" ] && [ "$(readlink -f "$DEST")" = "$REPO_DIR" ]; then
    say "  = 已经是指向本仓的软链，跳过"; UPDATED=1
  elif [ "$DEST" -ef "$REPO_DIR" ]; then
    say "  = 目标就是本仓，跳过"; UPDATED=1
  elif [ "$MODE" = copy ] && is_ours "$DEST"; then
    install_copy && { say "  ↻ 已更新 $DEST（local/ 保留）"; UPDATED=1; }
  elif [ "$FORCE" -eq 1 ]; then
    rm -rf "$DEST"; say "  - 已按 --force 移除旧的 $DEST"
  else
    say "  ! $DEST 已存在（不是本仓，也没有 plugin.yaml）。加 --force 覆盖，或换 --dest"
    [ "$JSON" -eq 1 ] && printf '{"ok":false,"needs_force":true,"dest":"%s"}\n' "$(jesc "$DEST")"
    exit 3
  fi
fi

if [ "$UPDATED" -eq 0 ]; then
  if [ "$MODE" = link ]; then
    ln -s "$REPO_DIR" "$DEST" && say "  ✓ 软链 $DEST → $REPO_DIR"
  else
    install_copy && say "  ✓ 已拷贝到 $DEST"
  fi
fi

say ""
say "== 冒烟测试 =="
SMOKE_OK=0
if [ -n "$PY" ] && [ -f "$HERMES_HOME/state.db" ]; then
  if out=$(HERMES_HOME="$HERMES_HOME" "$PY" "$DEST/scripts/usage_full.py" --days 1 --limit 3 2>&1); then
    if printf '%s' "$out" | grep -q "总计"; then
      SMOKE_OK=1; say "  ✓ 报表脚本可执行（$(printf '%s' "$out" | head -1)）"
    else
      say "  ? 脚本跑通了但输出不像报表：$(printf '%s' "$out" | head -2)"
    fi
  else
    say "  ✗ 报表脚本执行失败：$(printf '%s' "$out" | tail -3)"
  fi
fi

say ""
say "== 下一步 =="
say "  1. 重启 Hermes 网关（或让它重新加载插件），插件才会被装载"
say "  2. 私聊机器人发 /usagedetails 验证（群组/频道会被拦下）"
say "  3. 想改标题/配色/字体：cp -r local.example local && 编辑 local/config.json（不进 git）"

# 装了但冒烟没过（多半是 HERMES_HOME 指错）就按失败返回，别让 agent 以为万事大吉
if [ "$SMOKE_OK" -eq 1 ]; then FINAL_OK=true; RC=0; else FINAL_OK=false; RC=1; fi

if [ "$JSON" -eq 1 ]; then
  printf '{"ok":%s,"dest":"%s","mode":"%s","repo":"%s","smoke_ok":%s,"problems":[%s]}\n' \
    "$FINAL_OK" "$(jesc "$DEST")" "$MODE" "$(jesc "$REPO_DIR")" "$FINAL_OK" "$problems"
fi
exit "$RC"
