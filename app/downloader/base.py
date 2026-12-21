"""下载器基类：流式下载（进度/超时/断点续传）+ 安全校验链。"""
import hashlib
import os
import shutil
import tempfile
import threading
import zipfile
import zlib
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

from ..audit import get_logger
from ..security import (ALLOWED_HOSTS, BROWSER_UA, safe_extract_rar,
                        safe_extract_zip, sanitize_component, sha256_file,
                        url_allowed)

_log = get_logger()


def _looks_like_exe(path) -> bool:
    """按 PE 文件头（前两字节 'MZ'）判断，不依赖扩展名（下载临时文件多为 .bin）。"""
    try:
        with open(path, "rb") as f:
            return f.read(2) == b"MZ"
    except OSError:
        return False


def _looks_like_rar(path) -> bool:
    """按 RAR 魔数判断：RAR4 = 'Rar!\\x1a\\x07\\x00'，RAR5 = 'Rar!\\x1a\\x07\\x01\\x00'。
    下载临时文件无扩展名，只能按内容识别（小幸源部分条目为 .rar）。"""
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except OSError:
        return False
    return head.startswith(b"Rar!\x1a\x07")
# Cloudflare 友好：完整浏览器头（实测缺 sec-ch-ua 会被 403）
BROWSER_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    # 注意：不在这里放 Referer——session 级共享会把它带给所有域名的请求，
    # 请求 MediaFire 小幸分享页时因 Referer 是风灵域名被 403（2026-09-13 实测）。
    # Referer 由 _referer_for() 按目标域名逐请求设置（同域引用）。
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Upgrade-Insecure-Requests": "1",
}
_CHUNK = 1024 * 256
_MAX_SIZE_MB = 500


def _referer_for(url: str) -> str:
    """按目标域名生成同域 Referer（源站反爬常校验 Referer 来源域）。"""
    try:
        netloc = urlparse(url).netloc
    except Exception:
        netloc = ""
    return f"https://{netloc}/" if netloc else ""


class DownloadError(Exception):
    pass


class Downloader:
    """共享 Session 的流式下载器，支持断点续传（服务器支持时）。"""

    def __init__(self):
        self._session = None
        self._lock = threading.Lock()

    def _get_session(self):
        with self._lock:
            if self._session is None:
                self._session = requests.Session()
                # 忽略系统代理环境变量：代理会让 url_allowed 的私网 IP 校验
                # 被整个绕过（连接由代理发起，目标不受本进程解析约束）
                self._session.trust_env = False
                self._session.headers.update(BROWSER_HEADERS)
            return self._session

    def close(self):
        with self._lock:
            if self._session is not None:
                try:
                    self._session.close()
                except Exception:
                    pass
                self._session = None

    def download(self, url, dest: Path, progress_cb=None, cancel=None,
                 max_size_mb=_MAX_SIZE_MB, _redo=0, allowed_hosts=None,
                 hasher=None, _skip_url_check=False) -> Path:
        """流式下载到 dest（临时文件 + 原子替换）。返回最终路径。
        hasher: 可选 hashlib hash 对象（从字节 0 下载时边写边算，避免下载后二次读盘）。
        _skip_url_check: 调用方已校验初始 URL 时跳过重复 DNS 校验（重定向仍逐跳校验）。"""
        if not _skip_url_check and not url_allowed(url, allowed_hosts):
            raise DownloadError(f"下载地址不在白名单内，已拒绝: {url}")
        dest = Path(dest)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise DownloadError(f"无法创建下载目录: {e}") from e
        tmp = dest.with_suffix(dest.suffix + ".part")

        session = self._get_session()
        try:
            try:
                downloaded = tmp.stat().st_size if tmp.exists() else 0
            except OSError:
                # .part 被杀软锁定/竞态删除：当作从零开始
                downloaded = 0
            current = url
            for _hop in range(6):          # 最多跟随 5 跳，防重定向环
                if cancel is not None and cancel.is_set():
                    raise DownloadError("已取消")
                headers = {"Range": f"bytes={downloaded}-"} if downloaded else {}
                headers["Referer"] = _referer_for(current)   # 同域引用（见 _referer_for）
                need_redo = False
                with session.get(current, stream=True, timeout=(12, 60),
                                 headers=headers, verify=True,
                                 allow_redirects=False) as r:
                    # 重定向：手动跟随并逐跳校验域名
                    if r.status_code in (301, 302, 303, 307, 308):
                        loc = r.headers.get("Location")
                        if not loc:
                            raise DownloadError("重定向响应缺少 Location 头")
                        nxt = urljoin(current, loc)
                        if not url_allowed(nxt, allowed_hosts):
                            raise DownloadError(
                                f"重定向到非白名单域名，已拒绝: {nxt}")
                        current = nxt
                        continue
                    if r.status_code == 416:   # 已完整（或服务端异常）
                        if _redo >= 2:
                            raise DownloadError(
                                "续传状态异常（多次 416），已终止")
                        tmp.unlink(missing_ok=True)
                        need_redo = True
                    elif r.status_code == 200:
                        tmp.unlink(missing_ok=True)
                        downloaded = 0
                    elif r.status_code == 206:
                        cr = r.headers.get("Content-Range") or ""
                        try:
                            start = int(str(cr).split(" ")[-1].split("/")[0]
                                        .split("-")[0])
                        except (ValueError, IndexError):
                            start = -1
                        if start != downloaded:
                            if _redo >= 2:
                                raise DownloadError(
                                    "续传状态异常（服务端多次返回错误起点），已终止")
                            _log.warning("续传起点不匹配 server=%s local=%s，"
                                         "删除 .part 从头下载（第 %s 次）",
                                         start, downloaded, _redo + 1)
                            tmp.unlink(missing_ok=True)
                            need_redo = True
                    else:
                        raise DownloadError(f"HTTP {r.status_code}")
                    if not need_redo:
                        # 仅从字节 0 开始时才内联哈希，续传时由调用方回退 sha256_file
                        if hasher is not None and downloaded == 0:
                            active_hasher = hasher
                        else:
                            active_hasher = None
                            if isinstance(hasher, dict):
                                hasher["valid"] = False
                        if isinstance(active_hasher, dict):
                            h_obj = active_hasher.get("hash")
                        else:
                            h_obj = active_hasher
                        size_limit = max_size_mb * 1024 * 1024
                        try:
                            total = downloaded + int(r.headers.get("Content-Length") or 0)
                        except (TypeError, ValueError):
                            total = 0
                        if total > size_limit:
                            raise DownloadError(f"文件过大（>{max_size_mb}MB），已终止")
                        try:
                            with open(tmp, "ab") as f:
                                for block in r.iter_content(_CHUNK):
                                    if cancel is not None and cancel.is_set():
                                        raise DownloadError("已取消")
                                    downloaded += len(block)
                                    if downloaded > size_limit:
                                        raise DownloadError(
                                            f"文件过大（>{max_size_mb}MB），已终止")
                                    f.write(block)
                                    if h_obj is not None:
                                        h_obj.update(block)
                                    if progress_cb:
                                        progress_cb(downloaded, total)
                        except OSError as e:
                            raise DownloadError(
                                f"本地写入失败（文件可能被占用）: {e}") from e
                        if isinstance(active_hasher, dict):
                            active_hasher["valid"] = True
                        try:
                            tmp.replace(dest)
                        except OSError as e:
                            raise DownloadError(
                                f"本地写入失败（文件可能被占用）: {e}") from e
                        return dest
                # 已退出 with 释放旧 socket 连接后再递归重试
                if need_redo:
                    return self.download(url, dest, progress_cb, cancel,
                                         max_size_mb, _redo=_redo + 1,
                                         allowed_hosts=allowed_hosts,
                                         hasher=hasher, _skip_url_check=True)
            raise DownloadError("重定向次数过多")
        except requests.RequestException as e:
            raise DownloadError(f"网络错误: {e}") from e

    def fetch_page(self, url, timeout=20, allowed_hosts=None) -> str:
        """拉取页面文本：白名单校验，手动跟随重定向并逐跳校验域名
        （与 download() 一致，防止中间跳转被带到非白名单域名）。
        allowed_hosts：本源页面域白名单（None = security.ALLOWED_HOSTS）。"""
        if not url_allowed(url, allowed_hosts):
            raise DownloadError(f"地址不在白名单内: {url}")
        session = self._get_session()
        current = url
        try:
            for _hop in range(6):          # 最多跟随 5 跳，防重定向环
                with session.get(current, timeout=timeout, verify=True,
                                 allow_redirects=False,
                                 headers={"Referer": _referer_for(current)}) as r:
                    if r.status_code in (301, 302, 303, 307, 308):
                        loc = r.headers.get("Location")
                        if not loc:
                            raise DownloadError("重定向响应缺少 Location 头")
                        nxt = urljoin(current, loc)
                        if not url_allowed(nxt, allowed_hosts):
                            raise DownloadError(
                                f"重定向到非白名单域名，已拒绝: {nxt}")
                        current = nxt
                        continue
                    r.raise_for_status()
                    # 无 charset 声明时 requests 默认 ISO-8859-1：优先 C 路径 UTF-8 解码，
                    # 仅失败时再退回昂贵的 apparent_encoding 探测
                    if not r.encoding or r.encoding.lower() == "iso-8859-1":
                        raw = r.content
                        try:
                            return raw.decode("utf-8")
                        except UnicodeDecodeError:
                            r.encoding = r.apparent_encoding or "utf-8"
                            return raw.decode(r.encoding, errors="replace")
                    return r.text
            raise DownloadError("重定向次数过多")
        except requests.RequestException as e:
            raise DownloadError(f"网络错误: {e}") from e


class TrainerDownloader:
    """官网适配器基类。

    子类通过类属性 ALLOWED_HOSTS 自带下载域白名单（新增源 = 新子类自带
    域名，无需改全局配置）；未覆盖时回退 security.ALLOWED_HOSTS。
    白名单的实际执行在 Downloader.download/fetch_page（参数传入）。"""

    SOURCE = "本地"     # 基类兜底（子类应覆盖为自己的来源名）
    ALLOWED_HOSTS = None    # None → security.ALLOWED_HOSTS
    # 站点标题为英文时置 True（如风灵源）：调用方据此对中文名游戏做
    # 「查 Steam 英文名 → 重试搜索」的补偿。基类固化语义，避免隐式契约
    NEEDS_ENGLISH_NAME = False

    def __init__(self, downloader: Downloader):
        self._dl = downloader

    def url_allowed(self, url) -> bool:
        return url_allowed(url, self.ALLOWED_HOSTS or ALLOWED_HOSTS)

    def fetch_page(self, url, timeout=20) -> str:
        """按本源白名单拉取页面文本（子类统一入口）。"""
        return self._dl.fetch_page(url, timeout=timeout,
                                   allowed_hosts=self.ALLOWED_HOSTS)

    def search(self, query: str) -> list:
        raise NotImplementedError

    def resolve_downloads(self, page_url: str) -> list:
        """解析下载页，返回按版本号降序的 [{url, version, name}]。"""
        raise NotImplementedError

    def manual_links(self, page_url: str) -> list:
        """自动直链解析失败时的**手动下载渠道**（网盘链接等，仅可复制）。
        默认无；有网盘渠道的源（如小幸）覆盖。返回 [{name, url}]。"""
        return []

    def install(self, game_name: str, page_url: str, dest_root: Path,
                progress_cb=None, cancel=None, entry=None) -> dict:
        """完整流程：解析直链 → 下载 → 校验 → 入库（exe 直用 / zip 解压）。
        entry: 用户选定的版本条目 {url, version, name}（None=自动取最新）。
        返回 {"exe_path", "dir_path", "sha256", "version", "url"}。"""
        if entry is not None:
            entry = dict(entry)         # 跳过解析，直接用用户选定的版本
        else:
            entries = self.resolve_downloads(page_url)
            if not entries:
                raise DownloadError(
                    "未能从页面解析出下载链接（网盘文件可能已被删除，"
                    "或网盘临时限流——可稍后重试，或复制页面链接到浏览器确认）")
            entry = entries[0]          # 最新版本
        url = entry["url"]
        version = entry.get("version", "")
        if not self.url_allowed(url):
            raise DownloadError(f"下载地址不在白名单内，已拒绝: {url}")

        dest_root = Path(dest_root)
        dest_root.mkdir(parents=True, exist_ok=True)

        # 优先在 dest_root 同卷建临时目录，使后续 move/replace 为 O(1) 原子重命名
        try:
            td_ctx = tempfile.TemporaryDirectory(prefix=".th_dl_", dir=dest_root)
        except OSError:
            td_ctx = tempfile.TemporaryDirectory(prefix="th_dl_")
        with td_ctx as td:
            dl_path = Path(td) / "download.bin"
            hasher_state = {"hash": hashlib.sha256(), "valid": False}
            self._dl.download(url, dl_path, progress_cb, cancel,
                              allowed_hosts=self.ALLOWED_HOSTS,
                              hasher=hasher_state, _skip_url_check=True)
            if not dl_path.exists():
                raise DownloadError("下载文件丢失")
            sha = (hasher_state["hash"].hexdigest()
                   if hasher_state["valid"] else sha256_file(dl_path))

            if _looks_like_exe(dl_path):
                fname = sanitize_dest_name(entry.get("name") or dl_path.name)
                target = dest_root / fname
                staging = target.with_name(target.name + ".downloading")
                shutil.move(str(dl_path), str(staging))
                try:
                    os.replace(str(staging), str(target))
                except OSError as e:
                    try:
                        staging.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise DownloadError(
                        f"目标文件被占用，无法覆盖：{target}") from e
                return {"exe_path": str(target), "dir_path": str(dest_root),
                        "sha256": sha, "version": version, "url": url}

            extractor = None
            err_prefix = ""
            if zipfile.is_zipfile(dl_path):
                extractor = safe_extract_zip
                err_prefix = "压缩包解压失败："
            elif _looks_like_rar(dl_path):
                extractor = safe_extract_rar
                err_prefix = "RAR 解压失败："
            if extractor is not None:
                files = []
                try:
                    files = extractor(dl_path, dest_root)
                    return self._pick_extracted_exe(files, dest_root, sha,
                                                    version, url)
                except DownloadError:
                    self._cleanup_extracted(files)
                    raise
                except ValueError as e:
                    self._cleanup_extracted(files)
                    raise DownloadError(
                        str(e) if extractor is safe_extract_rar else f"{err_prefix}{e}") from e
                except (OSError, zipfile.BadZipFile, zlib.error) as e:
                    self._cleanup_extracted(files)
                    raise DownloadError(f"{err_prefix}{e}") from e

            raise DownloadError(
                "下载的文件既不是 EXE 也不是 ZIP/RAR（可能被重定向到第三方网盘）。"
                "请尝试手动下载后添加。")

    @staticmethod
    def _cleanup_extracted(files) -> None:
        """删除本次解压已迁入的产物（失败路径的垃圾清理）。files 里的
        路径都是唯一化改名后的新文件，不会误删 dest_root 里的旧文件。"""
        for f in files or []:
            try:
                Path(f).unlink()
            except OSError:
                pass

    @staticmethod
    def _pick_extracted_exe(files, dest_root, sha, version, url) -> dict:
        """从解压结果挑主程序：取体积最大的 exe（多 exe 包常见 helper 干扰）。
        无 exe 抛 DownloadError。"""
        exes = [f for f in files if Path(f).suffix.lower() == ".exe"]
        if not exes:
            raise DownloadError("压缩包内未找到可执行文件")
        exe = max(exes, key=lambda f: Path(f).stat().st_size)
        return {"exe_path": str(exe), "dir_path": str(dest_root),
                "sha256": sha, "version": version, "url": url}


def sanitize_dest_name(name: str) -> str:
    """净化下载目标文件名，防路径注入。"""
    name = sanitize_component(name)
    if not name.lower().endswith(".exe"):
        name += ".exe"
    return name
