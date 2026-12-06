#!/usr/bin/env bash
# usage-full 体检与资产预拉工具。
#
# **装法只有一种** —— 官方插件安装器：
#
#   hermes plugins install https://git.nekoc.cc/BittyHemmy/usage-full.git
#
# 它自己 clone 到 $HERMES_HOME/plugins/usage-full 并写 provenance。本脚本不再自带
# 装法（以前的 --link / --copy / --dest / --force 已退役）：软链和拷贝都会被
# `hermes plugins install/update/remove` 拒掉或覆盖，留着只会制造第二套装法。
#
# 本脚本做两件事，都在**已有插件目录**里跑：
#
#   ./install.sh                # 体检 + 冒烟（不改任何文件）
#   ./install.sh --check        # 只体检，不改任何文件（同上，显式写法）
#   ./install.sh --json         # 机器可读输出（agent 用这个）
#   ./install.sh --fetch-assets # 预拉 CJK 字体 + Pillow 到 plugin-data（不碰宿主环境）
#   ./install.sh --offline      # 禁止任何网络访问（配合 --fetch-assets 会被跳过）
#   ./install.sh --with-deps    # --fetch-assets 的旧名字，保留兼容
#
# 依赖（字体 / Pillow）**不装进宿主**：缺就落到 $HERMES_HOME/plugin-data/usage-full/，
# 装完才坏的情况由运行时自愈兜住。--check 会给出可直接复制的补救命令。
#
# 退出码：0 体检通过；1 环境不满足
set -u

REPO_DIR=$(cd "$(dirname "$0")" && pwd)
HERMES_HOME=${HERMES_HOME:-$HOME/.hermes}
CHECK_ONLY=0
JSON=0
WITH_DEPS=0
FETCH_ASSETS=0
OFFLINE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --check|--check-only) CHECK_ONLY=1 ;;
    --json) JSON=1 ;;
    --fetch-assets) FETCH_ASSETS=1 ;;
    --with-deps) WITH_DEPS=1; FETCH_ASSETS=1 ;;
    --offline) OFFLINE=1 ;;
    --link|--copy|--dest|--force)
      echo "$1 已退役：usage-full 现在只走官方安装器 'hermes plugins install <url>'。" >&2
      echo "本脚本只做体检与资产预拉，见 --help。" >&2
      exit 2 ;;
    -h|--help) sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "未知参数：$1（--help 看用法）" >&2; exit 2 ;;
  esac
  shift
done

say() { [ "$JSON" -eq 1 ] || printf '%s\n' "$*"; }
jesc() { printf '%s' "$1" | tr -d '\\' | sed 's/"/\\"/g'; }

PY=""
# 候选解释器：优先用 Hermes 自己的 venv，再退到 PATH，最后系统 python3。
# 注意 `$HERMES_HOME/../venvs` 在容器里是 `/opt/venvs`（不存在），pillow venv 实际在
# `$HERMES_HOME/venvs` 下 —— 两个都试，别写死一个。
for cand in "${USAGE_FULL_PYTHON:-}" python3 \
            "$HERMES_HOME/venvs/pillow/bin/python3" \
            "$HERMES_HOME/../venvs/pillow/bin/python3" /usr/bin/python3; do
  [ -n "$cand" ] || continue
  if command -v "$cand" >/dev/null 2>&1; then PY=$(command -v "$cand"); break; fi
done

problems=""
add_problem() { problems="${problems}${problems:+, }\"$(jesc "$1")\""; say "  ✗ $1"; }

say "== 体检 =="
ok_py=false
if [ -z "$PY" ]; then
  add_problem "没有可用的 python3"
else
  ver=$("$PY" -c 'import sys;print("%d.%d"%sys.version_info[:2])' 2>/dev/null || echo "?")
  if "$PY" -c 'import sys;raise SystemExit(0 if sys.version_info>=(3,10) else 1)' 2>/dev/null; then
    ok_py=true
    say "  ✓ python3 $ver ($PY)"
  else
    ok_py=false
    add_problem "python3 版本过低（需要 3.10+，当前 $ver）"
  fi
fi

if [ -f "$HERMES_HOME/state.db" ]; then
  say "  ✓ 找到 $HERMES_HOME/state.db"
else
  add_problem "没有 $HERMES_HOME/state.db（HERMES_HOME 指错了？当前 $HERMES_HOME）"
fi

# ---------------------------------------------------------------------------
# 出图资产（CJK 字体 + Pillow）：缺了不报错，但要说清怎么补。
# 判据是 `uf_assets.py --check --json` 的三个字段 —— 这里是「体检」，不做判定逻辑，
# 免得 bash 和 python 各有一套「什么叫有字体」。

ASSET_JSON=""
ASSET_RC=1
FONT_STATE="missing"
PIL_STATE="missing"
IMAGE_OK=false
ASSET_DIR=""
# 候选表只从渲染层读一份（`uf_png._FONT_CANDIDATES`），bash 里不另抄一份路径清单 ——
# 抄一份就会和代码里的慢慢漂开，最后「体检说有、出图说没有」。
FONT_CANDIDATES=""
if [ "$ok_py" = true ] && [ -f "$REPO_DIR/scripts/uf_png.py" ]; then
  FONT_CANDIDATES=$(cd "$REPO_DIR/scripts" && HERMES_HOME="$HERMES_HOME" "$PY" -c '
import os, uf_png
print(os.pathsep.join(c for c in uf_png._FONT_CANDIDATES if c))' 2>/dev/null)
fi
if [ "$ok_py" = true ] && [ -f "$REPO_DIR/scripts/uf_assets.py" ]; then
  ASSET_JSON=$(HERMES_HOME="$HERMES_HOME" "$PY" "$REPO_DIR/scripts/uf_assets.py" --check --json \
    --font-candidates "$FONT_CANDIDATES" 2>/dev/null)
  ASSET_RC=$?
  if [ -n "$ASSET_JSON" ]; then
    ASSET_DIR=$(printf '%s' "$ASSET_JSON" | "$PY" -c 'import json,sys;print(json.load(sys.stdin).get("assets_dir") or "")' 2>/dev/null)
    FONT_STATE=$(printf '%s' "$ASSET_JSON" | "$PY" -c '
import json,sys
d=json.load(sys.stdin)["font"]
print(d["path"] if d.get("ready") else "missing")' 2>/dev/null)
    PIL_STATE=$(printf '%s' "$ASSET_JSON" | "$PY" -c '
import json,sys
d=json.load(sys.stdin)["pillow"]
print(("bundled " if d.get("pylibs") else "host ")+d["version"] if d.get("ready") else "missing")' 2>/dev/null)
  fi
fi

if [ "$FONT_STATE" = "missing" ]; then
  say "  ✗ CJK 字体：缺（出图中文会变方块，纯文本不受影响）"
else
  say "  ✓ CJK 字体：$FONT_STATE"
fi
if [ "$PIL_STATE" = "missing" ]; then
  say "  ✗ Pillow：缺（只影响 PNG 出图，plain 纯文本可用）"
else
  say "  ✓ Pillow：$PIL_STATE"
fi
if [ "$FONT_STATE" != "missing" ] && [ "$PIL_STATE" != "missing" ]; then
  IMAGE_OK=true
fi

# 该跑的补救命令：一条条可直接复制，不是散文
FIX_LIST=()
if [ "$FONT_STATE" = "missing" ] || [ "$PIL_STATE" = "missing" ]; then
  FIX_LIST+=("$REPO_DIR/install.sh --fetch-assets")
fi
if [ "$FONT_STATE" = "missing" ]; then
  FIX_LIST+=("USAGE_DETAILS_FONT=/path/to/NotoSansSC.ttf  # 或指到任意含中文的 TTF/OTF")
fi

if [ "$FETCH_ASSETS" -eq 1 ]; then
  say ""
  if [ "$OFFLINE" -eq 1 ]; then
    say "== 跳过资产下载（--offline）=="
  elif [ "$ok_py" != true ]; then
    say "== 跳过资产下载（没有可用 python）=="
  else
    say "== 拉取出图资产（落 $HERMES_HOME/plugin-data/usage-full/，不碰宿主环境）=="
    _args=(--fetch all --json)
    [ "$OFFLINE" -eq 1 ] && _args+=(--offline)
    if _out=$(HERMES_HOME="$HERMES_HOME" "$PY" "$REPO_DIR/scripts/uf_assets.py" "${_args[@]}" 2>&1); then
      say "  ✓ 资产就绪"
    else
      say "  ! 资产没拉全（纯文本仍可用）：$(printf '%s' "$_out" | tail -2 | tr '\n' ' ')"
    fi
    # 拉完复检，别拿下载成功当「能用」
    if [ -f "$REPO_DIR/scripts/uf_assets.py" ]; then
      ASSET_JSON=$(HERMES_HOME="$HERMES_HOME" "$PY" "$REPO_DIR/scripts/uf_assets.py" --check --json 2>/dev/null)
      FONT_STATE=$(printf '%s' "$ASSET_JSON" | "$PY" -c '
import json,sys
d=json.load(sys.stdin)["font"]
print(d["path"] if d.get("ready") else "missing")' 2>/dev/null)
      PIL_STATE=$(printf '%s' "$ASSET_JSON" | "$PY" -c '
import json,sys
d=json.load(sys.stdin)["pillow"]
print(("bundled " if d.get("pylibs") else "host ")+d["version"] if d.get("ready") else "missing")' 2>/dev/null)
      [ "$FONT_STATE" != "missing" ] && [ "$PIL_STATE" != "missing" ] && IMAGE_OK=true && FIX_LIST=()
    fi
  fi
fi

# `ok` 的语义**不变**：纯文本可用就算装好了。出图能力单独报在 image_ok / fixes 里。

json_fixes() {
  local out="" f
  for f in "${FIX_LIST[@]+"${FIX_LIST[@]}"}"; do
    out="${out}${out:+, }\"$(jesc "$f")\""
  done
  printf '[%s]' "$out"
}

json_assets() {
  printf '{"font":%s,"pillow":%s,"assets_dir":"%s"}' \
    "$([ "$FONT_STATE" = missing ] && printf '"missing"' || printf '"%s"' "$(jesc "$FONT_STATE")")" \
    "$([ "$PIL_STATE" = missing ] && printf '"missing"' || printf '"%s"' "$(jesc "$PIL_STATE")")" \
    "$(jesc "$ASSET_DIR")"
}

json_next() {
  if [ "$IMAGE_OK" = true ]; then
    printf '私聊机器人发 /usagedetails 验证（群组会被拦下）'
  else
    printf '先跑 --fetch-assets 拉字体与 Pillow，再发 /usagedetails 验证'
  fi
}

if [ "$CHECK_ONLY" -eq 1 ]; then
  if [ -z "$problems" ]; then
    [ "$JSON" -eq 1 ] && printf '{"ok":true,"plugin_dir":"%s","hermes_home":"%s","python":"%s","assets":%s,"image_ok":%s,"fixes":%s,"next":"%s"}\n' \
      "$(jesc "$REPO_DIR")" "$(jesc "$HERMES_HOME")" "$(jesc "$PY")" "$(json_assets)" "$IMAGE_OK" "$(json_fixes)" "$(jesc "$(json_next)")"
    exit 0
  fi
  [ "$JSON" -eq 1 ] && printf '{"ok":false,"plugin_dir":"%s","problems":[%s],"assets":%s,"image_ok":%s,"fixes":%s,"next":"%s"}\n' \
    "$(jesc "$REPO_DIR")" "$problems" "$(json_assets)" "$IMAGE_OK" "$(json_fixes)" "$(jesc "$(json_next)")"
  exit 1
fi
say ""
say "== 冒烟测试 =="
SMOKE_OK=0
if [ -n "$PY" ] && [ -f "$HERMES_HOME/state.db" ]; then
  if out=$(HERMES_HOME="$HERMES_HOME" "$PY" "$REPO_DIR/scripts/usage_full.py" --days 1 --limit 3 2>&1); then
    # 两种正常形态：有数据出「总计」，空库出「记账表为空」。以前只认前者，
    # 于是刚装好、还没跑过几轮的机器会被判成安装失败（rc=1）—— 装对了却报错，
    # 比不报更糟。真正的失败是脚本非零退出，那个分支在下面。
    if printf '%s' "$out" | grep -q "总计\|记账表为空"; then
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
say "  1. 装/升级用官方命令：hermes plugins install <仓库地址>（已装过就 hermes plugins update usage-full）"
say "  2. 重启 Hermes 网关（或让她重新加载插件），插件才会被装载"
if [ "$IMAGE_OK" = true ]; then
  say "  3. 私聊机器人发 /usagedetails 验证（群组/频道会被拦下）"
else
  say "  3. 想出图先补齐资产：$REPO_DIR/install.sh --fetch-assets"
  say "     （也可以设 USAGE_DETAILS_FONT 指向含中文的字体；纯文本不需要这两样）"
  say "  4. 再私聊机器人发 /usagedetails 验证（群组/频道会被拦下）"
fi
say "  $([ "$IMAGE_OK" = true ] && echo "4" || echo "5"). 想改标题/配色/字体：cp -r local.example local && 编辑 local/config.json（不进 git）"

# 冒烟没过（多半是 HERMES_HOME 指错）就按失败返回，别让 agent 以为万事大吉
if [ "$SMOKE_OK" -eq 1 ]; then FINAL_OK=true; RC=0; else FINAL_OK=false; RC=1; fi

if [ "$JSON" -eq 1 ]; then
  printf '{"ok":%s,"plugin_dir":"%s","smoke_ok":%s,"problems":[%s],"assets":%s,"image_ok":%s,"fixes":%s,"next":"%s"}\n' \
    "$FINAL_OK" "$(jesc "$REPO_DIR")" "$FINAL_OK" "$problems" \
    "$(json_assets)" "$IMAGE_OK" "$(json_fixes)" "$(jesc "$(json_next)")"
fi
exit "$RC"
