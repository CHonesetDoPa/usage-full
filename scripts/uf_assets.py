"""CJK 字体与 Pillow 的按需自愈：只把东西落到自己的目录里。

设计约束（每条都对应一个实测坑，见 notes/tasks/usage-full-asset-selfheal.md）：

- **import 时零副作用**：不建目录、不碰网络、不 import PIL / plugin_storage。
  所有创建与下载都在 ``ensure_*()`` 里发生。
- **资产只落** ``<HERMES_HOME>/plugin-data/usage-full/``（官方 plugin_storage 约定，
  profile 作用域）。不写 ``$PY`` 的 site-packages、不写 ``/usr/share/fonts``、
  不写 ``$HERMES_HOME/fonts``、不开 venv。
- **字形校验是筛源闸，不是回落开关**：拉下来的字体没有 CJK 字形 != 没救了，
  只说明这个源不可用，换下一个源。所有源都失败才认失败（由调用方回落纯文本）。
- **失败后 24h 不再重试**：断网机器上每回合撞一遍超时比不修更难受。
- **断网 2s 内返回**：探测阶段有硬 deadline，不靠 socket 超时叠出来。

CJK 判据用 **cmap 查 gid**，不是渲染比像素（原计划）。两者结论一致（实测
DejaVuSans 对「用」「量」都是 gid=0，NotoSansSC 是 18732/26046），但 cmap 不需要
Pillow —— 而 Pillow 缺失正是这个模块要处理的情况之一，不能拿它当判据的前提。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import struct
import sys
import threading
import time
import urllib.request
import zipfile
import contextlib

PLUGIN_NAME = "usage-full"

# 探测阶段总预算：断网时整个自愈必须在这之内返回（判据 J4）。
PROBE_BUDGET = 2.0
# 探测到可通之后，真正的字节传输给足时间（8 MB 字体 / 6.5 MB wheel）。
TRANSFER_BUDGET = 120.0
# 失败哨兵有效期。
SENTINEL_HOURS = 24.0

# 字体源，按序试。两个都是 OFL 许可（可随包分发），实测均可 200 直下。
FONT_SOURCES = (
    ("https://cdn.jsdelivr.net/npm/@expo-google-fonts/noto-sans-sc@0.2.3/NotoSansSC_400Regular.ttf",
     "NotoSansSC.ttf"),
    ("https://cdn.jsdelivr.net/gh/googlefonts/noto-cjk@main/Sans/SubsetOTF/SC/NotoSansSC-Regular.otf",
     "NotoSansSC-Regular.otf"),
)
# 已落盘字体按这个顺序找（第一个有 CJK 字形的胜出）。
FONT_NAMES = ("NotoSansSC.ttf", "NotoSansSC-Regular.otf")

# 用来判 CJK 覆盖的两个字：笔画结构完全不同，缺字形时会落到同一个 .notdef。
CJK_PROBE = (0x7528, 0x91CF)  # 用 量

PYPI_INDEX = "https://pypi.org/simple/pillow/"

_UA = "usage-full/asset-selfheal"


class AssetUnavailable(Exception):
    """资产目录不可用（具名 profile 被删、HERMES_HOME 不可写等）。上游据此回落纯文本。"""


class AssetTimeout(Exception):
    """探测/下载超时。"""


# ---------------------------------------------------------------------------
# 目录解析
#
# 读路径用 get_hermes_home()（不建目录、跟着 profile 上下文走），写路径用
# plugin_data_dir()（内部走 mkdir_under_hermes_home，对已删除的具名 profile 会抛
# FileNotFoundError，不会悄悄重建别人的 home）。两条解析到同一个位置。
#
# **不能只靠 HERMES_HOME 环境变量**：具名 profile 跑起来时 get_hermes_home() 走的是
# hermes_scope 的 context override，env 值不会跟着变，按 env 拼会把 sub profile 的
# 资产错落到默认 home。

def _plugin_data_path() -> str | None:
    """解析目标路径，**不创建**；环境里没有 Hermes 时返回 None。"""
    try:
        from hermes_constants import get_hermes_home
    except Exception:
        return None
    try:
        return str(get_hermes_home() / "plugin-data" / PLUGIN_NAME)
    except Exception:
        return None


def _fallback_path() -> str:
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    return os.path.join(home, "plugin-data", PLUGIN_NAME)


def assets_dir(create: bool = False) -> str | None:
    """资产根目录。``create=False`` 时纯解析、零写入。

    ``create=True`` 且目标 profile 已被删除时抛 ``AssetUnavailable``。
    """
    path = _plugin_data_path()
    if path is None:
        path = _fallback_path()
    if not create:
        return path
    # 优先官方入口（带 profile 存活保护）；拿不到才手搓。
    try:
        from plugins.plugin_storage import plugin_data_dir
    except Exception:
        plugin_data_dir = None
    if plugin_data_dir is not None:
        try:
            return str(plugin_data_dir(PLUGIN_NAME))
        except FileNotFoundError as exc:
            raise AssetUnavailable("当前 profile 的 home 已不存在") from exc
        except Exception:
            pass
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        raise AssetUnavailable(f"无法创建资产目录 {path}: {exc}") from exc
    return path


def fonts_dir(create: bool = False) -> str | None:
    root = assets_dir(create=create)
    return None if root is None else os.path.join(root, "fonts")


def pylibs_dir(create: bool = False) -> str | None:
    root = assets_dir(create=create)
    return None if root is None else os.path.join(root, "pylibs")


# ---------------------------------------------------------------------------
# CJK 字形判定：直接读 sfnt 的 cmap 表
#
# 为什么不用「渲染两个字比像素」（原计划）：那条路要先有 Pillow，而 Pillow 缺失正是
# 本模块要处理的场景；而且 getbbox() 对 DejaVu 的「用量」返回非空，会漏判。
# cmap 查 gid 更直接：gid == 0 就是 .notdef（豆腐块）。

def _sfnt_offset(data: bytes, index: int) -> int | None:
    """ttcf 集合取第 index 个字体；单字体返回 0。"""
    if data[:4] == b"ttcf":
        count = struct.unpack(">I", data[8:12])[0]
        if index >= count:
            return None
        return struct.unpack(">I", data[12 + 4 * index:16 + 4 * index])[0]
    return 0


def _cmap_subtable(data: bytes, offset: int) -> tuple[int, int] | None:
    """在 offset 处找可用的 cmap 子表，返回 (format, 绝对偏移)。优先 format 12。"""
    num_tables = struct.unpack(">H", data[offset + 4:offset + 6])[0]
    cmap_off = None
    for i in range(num_tables):
        rec = offset + 12 + 16 * i
        if data[rec:rec + 4] == b"cmap":
            cmap_off = struct.unpack(">I", data[rec + 8:rec + 12])[0]
            break
    if cmap_off is None or cmap_off + 4 > len(data):
        return None
    count = struct.unpack(">H", data[cmap_off + 2:cmap_off + 4])[0]
    best4 = None
    for i in range(count):
        rec = cmap_off + 4 + 8 * i
        pid, eid = struct.unpack(">HH", data[rec:rec + 4])
        sub = cmap_off + struct.unpack(">I", data[rec + 4:rec + 8])[0]
        if sub + 2 > len(data):
            continue
        fmt = struct.unpack(">H", data[sub:sub + 2])[0]
        if fmt == 12 and (pid, eid) in ((3, 10), (0, 4), (0, 6)):
            return 12, sub
        if fmt == 4 and pid in (0, 3) and best4 is None:
            best4 = (4, sub)
    return best4


def _gid_in_format4(data: bytes, sub: int, cp: int) -> int:
    seg_x2 = struct.unpack(">H", data[sub + 6:sub + 8])[0]
    seg = seg_x2 // 2
    ends = struct.unpack(f">{seg}H", data[sub + 14:sub + 14 + seg_x2])
    starts = struct.unpack(f">{seg}H", data[sub + 16 + seg_x2:sub + 16 + 2 * seg_x2])
    deltas = struct.unpack(f">{seg}h", data[sub + 16 + 2 * seg_x2:sub + 16 + 3 * seg_x2])
    range_base = sub + 16 + 3 * seg_x2
    range_offs = struct.unpack(f">{seg}H", data[range_base:range_base + seg_x2])
    for i in range(seg):
        if starts[i] <= cp <= ends[i]:
            if range_offs[i] == 0:
                return (cp + deltas[i]) & 0xFFFF
            pos = range_base + 2 * i + range_offs[i] + 2 * (cp - starts[i])
            if pos + 2 > len(data):
                return 0
            gid = struct.unpack(">H", data[pos:pos + 2])[0]
            return (gid + deltas[i]) & 0xFFFF if gid else 0
    return 0


def _gid_in_format12(data: bytes, sub: int, cp: int) -> int:
    groups = struct.unpack(">I", data[sub + 12:sub + 16])[0]
    for g in range(groups):
        base = sub + 16 + 12 * g
        if base + 12 > len(data):
            return 0
        start, end, gid0 = struct.unpack(">III", data[base:base + 12])
        if start <= cp <= end:
            return gid0 + (cp - start)
    return 0


def cjk_gids(path: str, index: int = 0) -> dict | None:
    """返回 ``{码点: gid}``；文件不是可用 sfnt 或没有 cmap 时返回 None。"""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    if len(data) < 12:
        return None
    try:
        offset = _sfnt_offset(data, index)
        if offset is None or offset + 12 > len(data):
            return None
        picked = _cmap_subtable(data, offset)
        if picked is None:
            return None
        fmt, sub = picked
        out = {}
        for cp in CJK_PROBE:
            if fmt == 12:
                out[cp] = _gid_in_format12(data, sub, cp)
            else:
                out[cp] = _gid_in_format4(data, sub, cp)
        return out
    except (struct.error, IndexError, ValueError):
        return None


def has_cjk(path: str) -> bool:
    """这个字体文件**真有中文字形**吗（不是「文件存在」也不是「render 得出来」）。"""
    gids = cjk_gids(path)
    if not gids:
        return False
    return all(gids.get(cp, 0) > 0 for cp in CJK_PROBE)


# ---------------------------------------------------------------------------
# 网络：一切走绝不超过 deadline 的同步调用

def _http_get(url: str, budget: float, max_bytes: int | None = None,
              headers: dict | None = None) -> bytes:
    end = time.monotonic() + budget
    hdrs = {"User-Agent": _UA, "Accept-Encoding": "identity"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    chunks = []
    with urllib.request.urlopen(req, timeout=max(0.25, budget)) as resp:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if max_bytes is not None and sum(len(c) for c in chunks) >= max_bytes:
                break
            if time.monotonic() > end:
                raise AssetTimeout(f"读取超时：{url}")
    data = b"".join(chunks)
    return data[:max_bytes] if max_bytes is not None else data


def _with_deadline(fn, seconds: float):
    """在线程里跑 fn，硬性 seconds 后放弃。

    存在的理由：``urlopen(timeout=...)`` 管不到 DNS 解析（getaddrinfo 不受 socket
    超时约束），半死不活的解析器能把「2 秒内失败」拖成十几秒。线程 + join 是对
    任何 syscall 都成立的硬边界。
    """
    box: dict = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 —— 转交给调用线程抛出
            box["error"] = exc

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(seconds)
    if th.is_alive():
        raise AssetTimeout(f"deadline {seconds:.1f}s 用尽")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _probe(url: str, budget: float) -> bool:
    """拿前几 KB 就停，确认这个源真能连上、真开始吐字节。"""
    try:
        head = _with_deadline(lambda: _http_get(url, budget, max_bytes=4096), budget + 0.3)
    except Exception:
        return False
    return bool(head) and len(head) >= 256


# ---------------------------------------------------------------------------
# 状态（memo + 失败哨兵）

_MEMO: dict = {}
_LOCK = threading.Lock()


def _state_path() -> str | None:
    root = assets_dir(create=False)
    return None if root is None else os.path.join(root, "state.json")


def _load_state() -> dict:
    path = _state_path()
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    path = _state_path()
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError:
        pass


def _recent_failure(kind: str) -> bool:
    stamp = _load_state().get(kind, {}).get("failed_at")
    if not isinstance(stamp, (int, float)):
        return False
    return (time.time() - stamp) < SENTINEL_HOURS * 3600


def _mark_failure(kind: str, reason: str) -> None:
    state = _load_state()
    state[kind] = {"failed_at": time.time(), "reason": reason}
    _save_state(state)


def _clear_failure(kind: str) -> None:
    state = _load_state()
    if state.pop(kind, None) is not None:
        _save_state(state)


def _offline() -> bool:
    return (os.environ.get("USAGE_FULL_OFFLINE") or "").strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# 字体

def font_path() -> str:
    """资产目录里已有的可用 CJK 字体；没有返回空串。不联网、不创建目录。"""
    cached = _MEMO.get("font")
    if cached is not None:
        return cached
    found = ""
    root = fonts_dir(create=False)
    if root:
        for name in FONT_NAMES:
            cand = os.path.join(root, name)
            if os.path.isfile(cand) and has_cjk(cand):
                found = cand
                break
    _MEMO["font"] = found
    return found


def _write_font(data: bytes, name: str) -> str:
    root = fonts_dir(create=True)
    if root is None:
        raise AssetUnavailable("没有可写的资产目录")
    os.makedirs(root, exist_ok=True)
    final = os.path.join(root, name)
    tmp = final + ".part"
    with open(tmp, "wb") as fh:
        fh.write(data)
    if not has_cjk(tmp):
        os.unlink(tmp)
        raise AssetUnavailable(f"字形校验不过：{name}")
    os.replace(tmp, final)
    return final


def ensure_font(force: bool = False) -> str:
    """拿到一个**真有 CJK 字形**的字体路径；做不到返回空串（调用方回落纯文本）。

    失败不等于「这个字体没救」—— 只是换下一个源。所有源都不行才认失败。
    """
    with _LOCK:
        if not force:
            ready = font_path()
            if ready:
                return ready
            if _recent_failure("font"):
                return ""
        try:
            fonts_dir(create=True)
        except AssetUnavailable as exc:
            _MEMO["font"] = ""
            _MEMO["font_error"] = str(exc)
            return ""
        if _offline():
            _MEMO["font"] = ""
            _MEMO["font_error"] = "offline"
            return ""

        deadline = time.monotonic() + PROBE_BUDGET
        problems = []
        for url, name in FONT_SOURCES:
            left = deadline - time.monotonic()
            if left <= 0.05:
                problems.append("探测预算用尽")
                break
            if not _probe(url, min(left, 1.2)):
                problems.append(f"连不上：{name}")
                continue
            try:
                data = _http_get(url, TRANSFER_BUDGET)
            except Exception as exc:  # noqa: BLE001 —— 换下一个源
                problems.append(f"下载失败 {name}: {type(exc).__name__}")
                continue
            if len(data) < 200_000:
                problems.append(f"文件过小 {name}: {len(data)} B")
                continue
            try:
                path = _write_font(data, name)
            except Exception as exc:  # noqa: BLE001 —— 换下一个源
                problems.append(f"{name}: {exc}")
                continue
            _MEMO["font"] = path
            _clear_failure("font")
            return path

        reason = "; ".join(problems) or "无可用源"
        _MEMO["font"] = ""
        _MEMO["font_error"] = reason
        _mark_failure("font", reason)
        return ""


# ---------------------------------------------------------------------------
# Pillow：解 wheel（不依赖 pip / uv / ensurepip）

def pillow_ready() -> bool:
    """当前解释器能不能 import PIL（可能是网关自己装的）。"""
    cached = _MEMO.get("pil_ok")
    if cached is not None:
        return cached
    try:
        import PIL  # noqa: F401
        ok = True
    except Exception:
        ok = False
    _MEMO["pil_ok"] = ok
    return ok


def _host_libc() -> tuple[str, int, int]:
    if sys.platform.startswith("linux"):
        ver = ""
        try:
            ver = os.confstr("CS_GNU_LIBC_VERSION") or ""
        except (ValueError, OSError, AttributeError):
            ver = ""
        if not ver:
            lib, ver = platform.libc_ver()
            if lib != "glibc":
                return "musl", 1, 2
        m = re.search(r"(\d+)\.(\d+)", ver)
        if m:
            return "glibc", int(m.group(1)), int(m.group(2))
        return "glibc", 2, 17
    return "", 0, 0


def _platform_score(tag: str, machine: str, libc: tuple[str, int, int]) -> int:
    """给一个平台标签打分，越高越合适；0 = 不兼容。"""
    kind, major, minor = libc
    if kind == "glibc":
        m = re.fullmatch(r"manylinux_(\d+)_(\d+)_(?:.+)", tag)
        if m:
            if machine not in tag:
                return 0
            want = (int(m.group(1)), int(m.group(2)))
            if want <= (major, minor):
                return 1000 + want[0] * 10 + want[1]
            return 0
        legacy = {"manylinux2014": (2, 17), "manylinux2010": (2, 12), "manylinux1": (2, 5)}
        for prefix, want in legacy.items():
            if tag.startswith(prefix + "_") and machine in tag:
                return 1000 + want[0] * 10 + want[1] if want <= (major, minor) else 0
        if tag == f"linux_{machine}":
            return 400
    if kind == "musl":
        m = re.fullmatch(r"musllinux_(\d+)_(\d+)_(?:.+)", tag)
        if m and machine in tag:
            return 1000 + int(m.group(1)) * 10 + int(m.group(2))
        return 0
    if sys.platform == "darwin":
        m = re.fullmatch(r"macosx_(\d+)_(\d+)_(.+)", tag)
        if m and m.group(3).replace("universal2", machine) in (machine, "universal2"):
            return 1000 + int(m.group(1)) * 10 + int(m.group(2))
        return 0
    return 0


def _pick_wheel(files: list, machine: str, libc: tuple[str, int, int]) -> dict | None:
    """从 simple index 的 files 里挑一个匹配当前解释器 + 平台的 wheel（版本最高者）。"""
    import sysconfig

    gil = sysconfig.get_config_var("Py_GIL_DISABLED") or 0
    py_tag = f"cp{sys.version_info[0]}{sys.version_info[1]}{'t' if gil else ''}"
    best: tuple | None = None
    for entry in files:
        name = entry.get("filename") or ""
        if not name.endswith(".whl") or entry.get("yanked"):
            continue
        parts = name[:-4].split("-")
        if len(parts) != 5:
            continue
        proj, ver, _build, py, plat = parts
        del _build, proj
        if py_tag not in py.split("."):
            continue
        if not re.fullmatch(r"\d+\.\d+\.\d+", ver):
            continue  # 只取正式版，跳 rc / beta
        score = 0
        for tag in plat.split("."):
            score = max(score, _platform_score(tag, machine, libc))
        if not score:
            continue
        key = (tuple(int(x) for x in ver.split(".")), score)
        if best is None or key > best[0]:
            best = (key, entry)
    return None if best is None else best[1]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_extract(whl_path: str, dest: str) -> None:
    staging = dest.rstrip("/") + f".tmp-{os.getpid()}"
    if os.path.isdir(staging):
        import shutil

        shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging, exist_ok=True)
    with zipfile.ZipFile(whl_path) as zf:
        for info in zf.infolist():
            name = info.filename
            # 只解 PIL / *.libs / *.dist-info，跳过 scripts 与路径穿越
            if name.startswith("/") or ".." in name.split("/"):
                continue
            top = name.split("/")[0]
            if not (top.startswith("PIL") or top.endswith((".libs", ".dist-info"))):
                continue
            zf.extract(info, staging)
    dest = dest.rstrip("/")
    os.makedirs(dest, exist_ok=True)
    for name in os.listdir(staging):
        src, dst = os.path.join(staging, name), os.path.join(dest, name)
        if os.path.isdir(dst):
            import shutil

            shutil.rmtree(dst, ignore_errors=True)
        os.replace(src, dst)
    import shutil

    shutil.rmtree(staging, ignore_errors=True)


def _pylibs_importable(root: str) -> bool:
    """在**另一个进程**里试 import：真正确认 arch / RPATH / 解释器都匹配。"""
    if not root or not os.path.isdir(root):
        return False
    code = "import PIL.Image, PIL.ImageDraw, PIL.ImageFont; print('ok', PIL.__version__)"
    try:
        import subprocess

        env = dict(os.environ)
        env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60,
                             env=env, check=False)
    except Exception:
        return False
    return out.returncode == 0 and out.stdout.startswith(b"ok")


def ensure_pillow(force: bool = False) -> str:
    """保证 `from PIL import Image` 可用；返回要注入 sys.path 的目录（已可用则空串）。"""
    with _LOCK:
        if not force:
            if pillow_ready():
                return ""
            cached = _MEMO.get("pylibs")
            if cached is not None:
                if not cached:
                    return ""
                if _pylibs_importable(cached):
                    return cached
            if _recent_failure("pillow"):
                return ""
        try:
            root = pylibs_dir(create=True)
            if root is not None:
                os.makedirs(root, exist_ok=True)
        except (AssetUnavailable, OSError) as exc:
            _MEMO["pylibs"] = ""
            _MEMO["pillow_error"] = str(exc)
            return ""
        if root is None:
            _MEMO["pylibs"] = ""
            return ""
        if _pylibs_importable(root):
            _MEMO["pylibs"] = root
            _MEMO["pil_ok"] = True
            _clear_failure("pillow")
            return root
        if _offline():
            _MEMO["pylibs"] = ""
            _MEMO["pillow_error"] = "offline"
            return ""

        deadline = time.monotonic() + PROBE_BUDGET
        left = max(0.3, deadline - time.monotonic())
        accept = {"Accept": "application/vnd.pypi.simple.v1+json"}
        try:
            raw = _with_deadline(
                lambda: _http_get(PYPI_INDEX, left, max_bytes=8_000_000, headers=accept), left + 0.5)
        except Exception as exc:  # noqa: BLE001
            return _pillow_fail(f"取 PyPI 索引失败：{type(exc).__name__}")
        if not raw:
            return _pillow_fail("PyPI 索引返回空")
        try:
            index = json.loads(raw)
            files = index.get("files") or []
        except ValueError:
            return _pillow_fail("PyPI 索引不是合法 JSON")

        machine = platform.machine()
        entry = _pick_wheel(files, machine, _host_libc())
        if entry is None:
            return _pillow_fail(f"没有匹配 {sys.version_info[:2]}/{machine} 的 wheel，可试 uv pip install --target")

        want = (entry.get("hashes") or {}).get("sha256") or ""
        url = entry.get("url") or ""
        try:
            blob = _http_get(url, TRANSFER_BUDGET)
        except Exception as exc:  # noqa: BLE001
            return _pillow_fail(f"下载 wheel 失败：{type(exc).__name__}")
        if want and _sha256(blob) != want:
            return _pillow_fail("wheel sha256 不符")
        whl = os.path.join(root, f".{entry.get('filename') or 'pillow.whl'}")
        try:
            with open(whl, "wb") as fh:
                fh.write(blob)
        except OSError as exc:
            return _pillow_fail(f"写 wheel 失败：{exc}")
        try:
            _atomic_extract(whl, root)
        except Exception as exc:  # noqa: BLE001
            return _pillow_fail(f"解包失败：{type(exc).__name__}: {exc}")
        finally:
            with contextlib.suppress(OSError):
                os.unlink(whl)
        if not _pylibs_importable(root):
            return _pillow_fail("解出来的 PIL import 不起来（arch / RPATH 不匹配）")
        _MEMO["pylibs"] = root
        _clear_failure("pillow")
        return root


def _pillow_fail(reason: str) -> str:
    _MEMO["pylibs"] = ""
    _MEMO["pillow_error"] = reason
    _mark_failure("pillow", reason)
    return ""


# ---------------------------------------------------------------------------
# 体检

def system_font(extra_candidates=()) -> str:
    """候选表里第一个**真有 CJK 字形**的系统字体（不下载、不创建目录）。

    `check()` 必须看这个：一台机器可能没有自愈资产，但系统里本来就有 Noto CJK，
    那一刻出图是好的 —— 只报「assets 里没有」会把可用的机器误判成不可用。
    """
    seen = set()
    for cand in tuple(extra_candidates) + FONT_NAMES:
        if not cand:
            continue
        path = os.path.expanduser(cand)
        if path in seen or not os.path.isfile(path):
            continue
        seen.add(path)
        if has_cjk(path):
            return path
    return ""


def check(font_candidates=()) -> dict:
    """当前机器上的资产状态。**零写入**（不建目录、不落哨兵、不联网）。

    ``font_candidates`` 由渲染层（``uf_png._FONT_CANDIDATES``）传进来 —— 那里才知道
    「这台机器上还有哪些系统字体可用」。不传就只认自愈目录里那份。
    """
    root = assets_dir(create=False)
    fpath = font_path()
    import sysconfig

    libs = pylibs_dir(create=False) or ""
    bundled = bool(libs) and os.path.isdir(os.path.join(libs, "PIL"))
    pil_ver = ""
    try:
        import PIL

        pil_ver = getattr(PIL, "__version__", "")
    except Exception:
        pil_ver = ""
    if not pil_ver and bundled:
        # 自带那份在我们自己的目录里，读它 dist-info 的版本号（不真 import，
        # 免得在父进程里塞 sys.path 留副作用）。
        import glob

        for meta in glob.glob(os.path.join(libs, "pillow-*.dist-info", "METADATA")):
            try:
                with open(meta, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if line.startswith("Version:"):
                            pil_ver = line.split(":", 1)[1].strip()
                            break
            except OSError:
                pass
            break
    # 出图能不能行，看的是「渲染层实际能选到什么」，不只是「assets 里有什么」。
    sysfont = "" if fpath else system_font(tuple(font_candidates))
    usable = fpath or sysfont
    return {
        "ok": bool(usable) and bool(pil_ver),
        "assets_dir": root or "",
        "font": {
            "ready": bool(usable),
            "path": usable,
            "cjk": bool(usable),
            "source": ("assets" if fpath else "system") if usable else "none",
        },
        "pillow": {
            "ready": bool(pil_ver),
            "version": pil_ver,
            "available": "bundled" if bundled else ("host" if pil_ver else "none"),
            "pylibs": bundled,
            "interpreter": sys.executable,
            "tags": "{}/{}".format(sysconfig.get_config_var("SOABI") or "?", platform.machine()),
        },
        "pylibs_path": libs,
        "offline": _offline(),
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="uf_assets.py", description="usage-full 资产自愈（字体 / Pillow）")
    ap.add_argument("--check", action="store_true", help="只体检，不写文件、不联网")
    ap.add_argument("--fetch", choices=("font", "pillow", "all"), help="预拉资产（默认落 plugin-data）")
    ap.add_argument("--offline", action="store_true", help="禁止任何网络访问")
    ap.add_argument("--force", action="store_true", help="忽略失败哨兵，重试一次")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    ap.add_argument("--font-candidates", default="",
                    help="额外的字体候选（os.pathsep 分隔），供 --check 判定「这台机器能不能出图」")
    args = ap.parse_args(argv)

    if args.offline:
        os.environ["USAGE_FULL_OFFLINE"] = "1"

    rc = 0
    if args.fetch in ("font", "all"):
        got = ensure_font(force=args.force)
        if not got:
            rc = 1
    if args.fetch in ("pillow", "all"):
        got = ensure_pillow(force=args.force)
        if not got and not pillow_ready():
            rc = 1

    cands = tuple(c for c in (args.font_candidates or "").split(os.pathsep) if c)
    info = check(font_candidates=cands)
    if args.json:
        print(json.dumps(info, ensure_ascii=False))
    else:
        print(f"assets   : {info['assets_dir'] or '(不可用)'}")
        print(f"font     : {info['font']['path'] or '(缺)'}")
        print(f"pillow   : {info['pillow']['version'] or '(缺)'} "
              f"({'自带 pylibs' if info['pillow']['pylibs'] else info['pillow']['interpreter']})")
        for kind in ("font", "pillow"):
            err = _MEMO.get(f"{kind}_error")
            if err:
                print(f"  ! {kind}: {err}")
    if args.check or args.fetch:
        return rc if rc else (0 if info["ok"] else 1)
    return rc


if __name__ == "__main__":
    sys.exit(main())
