"""Steam 游戏导入：
1) 解析桌面 .url/.lnk 快捷方式，提取 steam://rungameid/<id> 或 Steam AppID；
2) 调 Steam 官方 API（免费免 key）取中文名 + 封面，带重试退避 + 磁盘缓存。"""
import json
import re
import struct
import threading
import time
from pathlib import Path

from .config import DATA_DIR
from .audit import get_logger
from .security import BROWSER_UA
from .utils import atomic_write_text

# Steam 商店 API 端点（官方免费免 key；域名白名单在 security.STEAM_API_HOSTS）
_API_BASE = "https://store.steampowered.com"

_UA = BROWSER_UA          # 唯一来源见 security.BROWSER_UA（旧名保留为别名）
_STEAM_RUN_RE = re.compile(r"steam://rungameid/(\d+)")
_EPIC_RE = re.compile(r"com\.epicgames\.launcher://")
_STORE_CC = "cn"
_APPINFO_CACHE = DATA_DIR / "steam_appinfo_cache.json"
_CACHE_TTL = 7 * 86400  # 7 天
_log = get_logger()


_LNK_CLSID = bytes.fromhex("0114020000000000c000000000000046")


def _read_cstr(data: bytes, offset: int, encoding: str = "mbcs") -> str:
    end = data.find(b"\x00", offset)
    if end < 0:
        end = len(data)
    return data[offset:end].decode(encoding, errors="ignore")


def _read_wstr(data: bytes, offset: int) -> str:
    end = offset
    n = len(data)
    while end + 1 < n:
        if data[end] == 0 and data[end + 1] == 0:
            break
        end += 2
    return data[offset:end].decode("utf-16-le", errors="ignore")


def _parse_lnk_binary(lnk_path: Path) -> tuple[str, str] | None:
    """纯 Python 解析 MS-SHLLINK (.lnk) 二进制格式，返回 (target, args) 或 None。
    比拉起 powershell.exe 快约 10,000×（~0.05ms vs ~500ms）；
    遇到 MSI/PIDL-only 等非常规快捷方式时返回 None，由调用方回退 PowerShell。"""
    try:
        data = lnk_path.read_bytes()
    except OSError:
        return None
    if len(data) < 0x4C:
        return None
    hdr_size = struct.unpack_from("<I", data, 0)[0]
    if hdr_size != 0x4C or data[4:20] != _LNK_CLSID:
        return None
    flags = struct.unpack_from("<I", data, 0x14)[0]
    has_idlist = bool(flags & 0x01)
    has_link_info = bool(flags & 0x02)
    has_name = bool(flags & 0x04)
    has_rel_path = bool(flags & 0x08)
    has_work_dir = bool(flags & 0x10)
    has_args = bool(flags & 0x20)
    is_unicode = bool(flags & 0x80)

    pos = 0x4C
    n = len(data)
    if has_idlist:
        if pos + 2 > n:
            return None
        id_size = struct.unpack_from("<H", data, pos)[0]
        pos += 2 + id_size
        if pos > n:
            return None

    target = ""
    if has_link_info:
        if pos + 28 > n:
            return None
        li_start = pos
        li_size, li_hdr_size, li_flags = struct.unpack_from("<III", data, li_start)
        if li_size < 28 or li_start + li_size > n:
            return None
        if li_flags & 0x01:  # VolumeIDAndLocalBasePath
            lbp_off = struct.unpack_from("<I", data, li_start + 16)[0]
            cps_off = struct.unpack_from("<I", data, li_start + 24)[0]
            if li_hdr_size >= 0x24 and li_start + 36 <= n:
                lbp_u_off = struct.unpack_from("<I", data, li_start + 28)[0]
                cps_u_off = struct.unpack_from("<I", data, li_start + 32)[0]
                base = _read_wstr(data, li_start + lbp_u_off) if lbp_u_off else ""
                suffix = _read_wstr(data, li_start + cps_u_off) if cps_u_off else ""
                if base:
                    target = base + suffix
            if not target and lbp_off:
                base = _read_cstr(data, li_start + lbp_off)
                suffix = _read_cstr(data, li_start + cps_off) if cps_off else ""
                if base:
                    target = base + suffix
        pos = li_start + li_size

    args = ""
    for present, is_args in ((has_name, False), (has_rel_path, False),
                             (has_work_dir, False), (has_args, True)):
        if not present:
            continue
        if pos + 2 > n:
            break
        count = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        byte_len = count * 2 if is_unicode else count
        if pos + byte_len > n:
            break
        if is_args:
            args = data[pos:pos + byte_len].decode(
                "utf-16-le" if is_unicode else "mbcs", errors="ignore")
        pos += byte_len

    if target and (re.match(r"^[A-Za-z]:[\\/]", target) or target.startswith("\\\\")):
        return target, args
    return None


def parse_shortcut(path) -> dict | None:
    """解析 .url/.lnk 快捷方式，返回 {appid} 或 {launch} 或 None。"""
    p = Path(path)
    suf = p.suffix.lower()
    if suf not in (".url", ".lnk"):
        return None
    try:
        if suf == ".url":
            text = p.read_text(encoding="utf-8", errors="ignore")
        else:
            raw = p.read_bytes()
            text = raw.decode("utf-8", errors="ignore") if (
                b"steam://rungameid/" in raw or b"com.epicgames.launcher://" in raw
            ) else ""
    except OSError:
        return None

    if text:
        m = _STEAM_RUN_RE.search(text)
        if m:
            return {"appid": m.group(1)}
        # Epic 商店游戏：com.epicgames.launcher://apps/<id>，整段协议作为启动值
        if _EPIC_RE.search(text):
            m = re.search(r"URL\s*=\s*(com\.epicgames\.launcher://[^\s]+)", text, re.I)
            if m:
                return {"launch": {"type": "epic", "value": m.group(1)}}
    # 非 Steam 的 .lnk：优先纯 Python MS-SHLLINK 解析，失败再回退 PowerShell
    if suf == ".lnk":
        resolved = _parse_lnk_binary(p) or _resolve_lnk_target(p)
        if resolved:
            target, args = resolved
            launch = {"type": "file", "value": str(target)}
            if args:
                launch["args"] = args
            return {"launch": launch}
    return None


def _resolve_lnk_target(lnk_path):
    """用 powershell 解析 .lnk 快捷方式目标与参数（只读操作，慢但准确）。
    返回 (目标路径, 参数) 元组；失败返回 None。
    注意：PowerShell 单引号字符串不做转义，分隔符须用 [char]9（真正的制表符）。
    路径单引号用 '' 转义，防命令注入。CreateShortcut 只调一次——
    之前调两次（取 TargetPath/Arguments 各一次），慢一倍还弹两次 COM 开销。"""
    import subprocess
    q = str(lnk_path).replace("'", "''")
    try:
        ps = ("$sh=(New-Object -ComObject WScript.Shell).CreateShortcut('%s'); "
              "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
              "Write-Output ($sh.TargetPath + [char]9 + $sh.Arguments)" % (q,))
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                             capture_output=True, text=True, timeout=15,
                             encoding="utf-8", errors="replace",
                             creationflags=getattr(subprocess,
                                                   "CREATE_NO_WINDOW", 0))
        # 只去尾部换行：整体 strip() 会吞掉行首 tab——TargetPath 为空的
        # .lnk（URL 型）输出是 "\t参数"，会被误当成目标路径
        parts = out.stdout.rstrip("\r\n").split("\t", 1)
        if parts and parts[0]:
            return parts[0], (parts[1] if len(parts) > 1 else "")
    except Exception:
        pass
    return None


# ---------------- Steam AppInfo API（缓存 + 重试退避） ----------------
def search_steam_appid(query, timeout=12, cancel=None) -> list:
    """Steam 官方商店搜索：按游戏名查 AppID。
    返回 [{appid, name, cover_url}]；失败/无结果返回空列表。
    带失败退避与空结果回退（cc=cn 国区搜不到时回退 cc=us）。
    请求经 safe_get 逐跳校验域名与 IP 边界（防 SSRF）。
    cancel: threading.Event，置位时停止（对话框关闭等场景）。"""
    import urllib.parse
    from .security import STEAM_API_HOSTS, safe_get
    q = urllib.parse.quote(query.strip())
    for cc in ("cn", "us"):
        if cancel is not None and cancel.is_set():
            return []
        url = (f"{_API_BASE}/api/storesearch/"
               f"?term={q}&cc={cc}&l=schinese")
        body = safe_get(url, STEAM_API_HOSTS, timeout=timeout, max_hops=2,
                        max_bytes=2 * 1024 * 1024,
                        headers={"User-Agent": _UA})
        if not body:
            continue
        try:
            payload = json.loads(body)
            items = payload.get("items", []) if isinstance(payload, dict) else []
        except ValueError:
            continue
        if items:
            return [{"appid": str(i.get("id")),
                     "name": i.get("name", ""),
                     "cover_url": i.get("tiny_image") or ""}
                    for i in items]
    return []


_APPINFO_SHARED: "SteamAppInfo | None" = None
_APPINFO_SHARED_LOCK = threading.Lock()


def get_app_info() -> "SteamAppInfo":
    """模块级共享实例。主窗口与封面 worker 曾各自新建实例，并发写同一个
    缓存 tmp 文件可能落半截内容（2026-09-09 审查 P3-8）；共享后写入经
    实例内部锁与节流。"""
    global _APPINFO_SHARED
    with _APPINFO_SHARED_LOCK:
        if _APPINFO_SHARED is None:
            _APPINFO_SHARED = SteamAppInfo()
        return _APPINFO_SHARED


class SteamAppInfo:
    """按需拉取 appinfo，磁盘缓存 7 天，线程池内调用。
    写入节流：批量导入时最多每 _SAVE_THROTTLE 秒落盘一次，close() 时强制 flush。"""

    _SAVE_THROTTLE = 5.0

    def __init__(self):
        self._cache = {}
        self._lock = threading.RLock()
        self._dirty = False
        self._last_save = 0.0
        self._cache_ts = 0.0        # 缓存文件创建时间（不随保存刷新）
        self._load_cache()

    def _load_cache(self):
        try:
            if _APPINFO_CACHE.exists():
                raw = json.loads(_APPINFO_CACHE.read_text(encoding="utf-8"))
                ts = float(raw.get("ts", 0) or 0)
                if ts > time.time() - _CACHE_TTL:
                    self._cache_ts = ts
                    data = raw.get("data")
                    # 损坏的缓存文件可能让 data 变成非 dict，后续 .get 全崩
                    self._cache = data if isinstance(data, dict) else {}
                else:
                    # 过期时重置为 0：否则下次保存沿用旧 ts，缓存永久处于过期状态
                    self._cache_ts = 0.0
                    self._cache = {}
        except Exception:
            self._cache_ts = 0.0
            self._cache = {}

    def _save_cache(self, force=False):
        """节流写盘；force=True 时立即写（close/退出场景）。
        锁内快照、锁外原子落盘，避免写盘期间阻塞并发读缓存。"""
        with self._lock:
            if not self._dirty and not force:
                return
            now = time.time()
            if not force and now - self._last_save < self._SAVE_THROTTLE:
                return
            if not self._cache_ts:
                self._cache_ts = now
            self._dirty = False
            self._last_save = now
            payload = json.dumps(
                {"ts": self._cache_ts, "data": self._cache},
                ensure_ascii=False)
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            atomic_write_text(_APPINFO_CACHE, payload, fsync=False)
        except Exception:
            with self._lock:
                self._dirty = True     # 写失败：保留脏标记供下次重试

    def _fetch_appdetails(self, appid: str, lang: str, cache_key: str,
                          parser, label_prefix: str, cancel=None):
        """统一拉取 Steam appdetails（cc=cn → cc=us 回退 + 确定无结果负缓存）。"""
        from .security import STEAM_API_HOSTS, safe_get
        last_err = None
        confirmed_miss = False
        for cc in (_STORE_CC, "us"):
            if cancel is not None and cancel.is_set():
                return False, None
            url = (f"{_API_BASE}/api/appdetails/"
                   f"?appids={appid}&cc={cc}&l={lang}")
            try:
                raw = safe_get(url, STEAM_API_HOSTS, timeout=12, max_hops=2,
                               max_bytes=2 * 1024 * 1024,
                               label=f"{label_prefix} {appid}")
                if not raw:
                    last_err = f"请求失败 cc={cc}（非200/白名单/网络）"
                    continue
                payload = json.loads(raw)
                data = payload.get(appid, {}) if isinstance(payload, dict) else {}
                if data.get("success") and data.get("data"):
                    info = parser(data["data"])
                    with self._lock:
                        self._cache[cache_key] = info
                        self._dirty = True
                    self._save_cache()
                    return True, dict(info)
                confirmed_miss = True
                last_err = f"无数据 cc={cc}"
            except ValueError as e:
                last_err = f"cc={cc}: JSON {e}"
            if cancel is not None and cancel.is_set():
                return False, None
        if confirmed_miss:
            with self._lock:
                self._cache[cache_key] = None
                self._dirty = True
            self._save_cache()
            return True, None
        if last_err:
            _log.warning("%s 获取失败 appid=%s: %s", label_prefix, appid, last_err)
        return False, None

    def fetch(self, appid, cancel=None) -> dict | None:
        """返回 {name, cover_url} 或 None。"""
        appid = str(appid)
        with self._lock:
            if appid in self._cache:
                val = self._cache[appid]
                return dict(val) if isinstance(val, dict) else None
        _ok, info = self._fetch_appdetails(
            appid, "schinese", appid,
            lambda d: {"name": d.get("name"), "cover_url": d.get("header_image")},
            "steam appdetails", cancel=cancel)
        return info

    def fetch_english_name(self, appid, cancel=None) -> str | None:
        """游戏英文名（l=english）。用于中文名搜不到英文站时的自动重试。"""
        appid = str(appid)
        key = f"{appid}:en"
        with self._lock:
            if key in self._cache:
                info = self._cache[key]
                return (info or {}).get("name") or None
        _ok, info = self._fetch_appdetails(
            appid, "english", key,
            lambda d: {"name": (d.get("name") or "").strip()},
            "steam appdetails en", cancel=cancel)
        return (info or {}).get("name") or None

    def close(self):
        self._save_cache(force=True)   # flush 未落盘的缓存（批量导入节流场景）
