"""小幸修改器官网适配器（xiaoxingjie.com，小幸软件工作室）。

实测结构（2026-09）：
- 首页列表：https://www.xiaoxingjie.com/ ，条目链接为 /archives/<id>.html，
  标题形如「赛博朋克2077 多功能修改器 V2.6.2」（站点仅十余个条目，无分页）
- 详情页：下载地址区块含 MediaFire 分享链接（href 直接可见，免登录）：
    https://www.mediafire.com/file/<key>/<文件名>.zip/file
  （百度网盘渠道无法程序化下载，忽略；部分条目的腾讯微云/OneDrive
  标注是站长填错、与百度/MediaFire 重复，以链接域名为准）
- MediaFire 分享页 HTML 内含 download*.mediafire.com 直链，标准解析即可

best-effort：个人站与 MediaFire 页面改版都可能失效；MediaFire 国内直连
可能不稳，失败时 UI 降级为复制链接手动下载。
"""
from concurrent.futures import ThreadPoolExecutor
import os
import re
import subprocess
import time
import urllib.parse
from pathlib import Path

from bs4 import BeautifulSoup, SoupStrainer
from packaging.version import Version

from .base import BROWSER_HEADERS, TrainerDownloader

_STRAINER_A = SoupStrainer("a")
_ARCHIVES_RE = re.compile(r"/archives/\d+\.html$")
_MF_FILE_RE = re.compile(r"mediafire\.com/file/", re.I)
_MF_DIRECT_RE = re.compile(r"^https://download[^\"']+\.mediafire\.com/", re.I)
_VER_RE = re.compile(r"[Vv]\s*(\d+(?:\.\d+){0,3})")
_LANZOU_HOST_RE = re.compile(r"(?:^|\.)lanzou[a-z]?\.com$")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_CURL_EXE = (Path(os.environ.get("SystemRoot") or r"C:\Windows")
             / "System32" / "curl.exe")
_CURL_AVAILABLE = _CURL_EXE.is_file()


class XiaoXingDownloader(TrainerDownloader):
    SOURCE = "小幸"
    BASE_URL = "https://www.xiaoxingjie.com"
    # 下载域白名单（子类自带）：详情页 + MediaFire 分享页/直链域
    ALLOWED_HOSTS = ("xiaoxingjie.com", "mediafire.com")

    # ---------- 搜索 ----------
    # 英文名 → 官网标题用词：官网标题只有中文（"God of War" 这类 Steam
    # 英文名直接子串匹配不到）；仅覆盖官网现有条目，未收录的英文名
    # 返回空（属已知边界），
    # 因此别名表不全也不影响可用性（2026-09-13 用户实测反馈）
    _ALIASES = {
        "god of war": "战神",
        "black myth": "黑神话", "black myth wukong": "黑神话",
        "wukong": "黑神话",
        "cyberpunk 2077": "赛博朋克", "cyberpunk": "赛博朋克",
        "palworld": "幻兽帕鲁",
        "baldur's gate 3": "博德之门", "baldurs gate 3": "博德之门",
        "baldurs gate": "博德之门",
        "starfield": "星空",
        "afterimage": "心渊梦境",
        "wo long": "卧龙",
        "hogwarts legacy": "霍格沃茨", "hogwarts": "霍格沃茨",
        "xuan-yuan sword": "轩辕剑", "xuan yuan sword": "轩辕剑",
        "fate seeker": "天命奇御",
    }

    def search(self, query: str) -> list:
        """WordPress 站内搜索（/?s=）：服务器端匹配，能搜到首页未列出的
        条目（实测「战神4」不在首页列表但站内搜索命中——2026-09-13 用户
        实测反馈后从"本地匹配首页"改为站内搜索）。
        站内搜索只认中文：英文名先经别名表转中文再搜一次；别名表仅覆盖
        官网现有条目，未收录的英文名返回空（站点无英文名数据，属已知边界）。
        返回 [{title, page_url}]。"""
        q = (query or "").strip()
        if not q:
            return self._all_entries()[:40]
        results = self._site_search(q)
        if not results:
            key = q.casefold()
            alias = self._ALIASES.get(key) or self._ALIASES.get(key.replace(" ", ""))
            if alias:
                results = self._site_search(alias)
        return results[:20]

    _ALL_ENTRIES_TTL = 60.0
    _MANUAL_CACHE_MAX = 64

    def __init__(self, downloader):
        super().__init__(downloader)
        self._manual_cache = {}            # page_url -> list[{name, url}]
        self._all_cache = (0.0, None, [])  # (ts, fetch_page_id, entries)

    @staticmethod
    def _parse_entry_links(soup) -> list:
        """主列表条目（h2.entry-title > a）：侧边栏小部件链接被选择器天然排除。"""
        out, seen = [], set()
        for a in soup.select("h2.entry-title a"):
            href = urllib.parse.urljoin(
                XiaoXingDownloader.BASE_URL + "/", a.get("href", ""))
            if not _ARCHIVES_RE.search(href) or href in seen:
                continue
            title = a.get_text(" ", strip=True)
            if not title or "修改器" not in title:
                continue
            seen.add(href)
            out.append({"title": title, "page_url": href})
        return out

    def _site_search(self, q: str) -> list:
        """站内搜索结果页（首页即第 1 页）。"""
        url = (f"{self.BASE_URL}/?s={urllib.parse.quote(q)}"
               if q else self.BASE_URL + "/")
        html = self.fetch_page(url)
        return self._parse_entry_links(BeautifulSoup(html, "lxml"))

    def _all_entries(self) -> list:
        """全量条目：站内搜索「修改器」按页枚举（带 60s TTL 缓存，绑定 fetch_page）。"""
        now = time.monotonic()
        fp_id = id(self.fetch_page)
        ts, cached_fp, cached = self._all_cache
        if cached and cached_fp == fp_id and now - ts < self._ALL_ENTRIES_TTL:
            return list(cached)
        out, seen = [], set()
        for page in range(1, 7):
            url = (f"{self.BASE_URL}/?s={urllib.parse.quote('修改器')}"
                   + (f"&paged={page}" if page > 1 else ""))
            try:
                html = self.fetch_page(url)
            except Exception:
                break
            new = [e for e in self._parse_entry_links(BeautifulSoup(html, "lxml"))
                   if e["page_url"] not in seen]
            if not new:
                break
            for e in new:
                seen.add(e["page_url"])
                out.append(e)
        if out:
            self._all_cache = (now, fp_id, out)
        return list(out)

    # ---------- 下载解析 ----------
    def _cache_manual(self, page_url: str, links: list) -> None:
        if len(self._manual_cache) >= self._MANUAL_CACHE_MAX:
            self._manual_cache.pop(next(iter(self._manual_cache)), None)
        self._manual_cache[page_url] = links

    def _parse_manual_links(self, soup) -> list:
        out, seen = [], set()
        for a in soup.find_all("a", href=True):
            href = (a.get("href") or "").strip()
            if not href.startswith("http") or self.BASE_URL in href:
                continue
            host = (urllib.parse.urlparse(href).netloc or "").lower()
            if not (_LANZOU_HOST_RE.search(host) or any(
                    host == h or host.endswith("." + h)
                    for h in self._MANUAL_HOSTS)):
                continue
            if href in seen:
                continue
            seen.add(href)
            label = a.get_text(" ", strip=True) or href
            out.append({"name": f"{label}（手动下载）", "url": href})
        return out[:8]

    def resolve_downloads(self, page_url: str, cancel=None) -> list:
        """详情页 → MediaFire 分享链接 → 直链。
        同一次详情页解析同步缓存手动渠道链接，避免兜底时二次请求；
        多个 MediaFire 链接使用最多 2 线程并发解析并支持 cancel。"""
        host = (urllib.parse.urlparse(page_url).netloc or "").lower()
        if host == "mediafire.com" or host.endswith(".mediafire.com"):
            if cancel is not None and cancel.is_set():
                return []
            direct = self._mediafire_direct(page_url)
            if not direct:
                return []
            fname = urllib.parse.unquote(
                page_url.rstrip("/").split("/")[-2] or "download")
            return [{"url": direct, "version": self._extract_version(fname),
                     "name": fname}]
        html = self.fetch_page(page_url)
        soup = BeautifulSoup(html, "lxml", parse_only=_STRAINER_A)
        self._cache_manual(page_url, self._parse_manual_links(soup))
        tasks = []
        seen_share = set()
        for a in soup.find_all("a", href=_MF_FILE_RE):
            share = (a.get("href") or "").strip()
            if not share or share in seen_share:
                continue
            seen_share.add(share)
            fname = urllib.parse.unquote(share.rstrip("/").split("/")[-2])
            version = (self._extract_version(a.get_text(" ", strip=True))
                       or self._extract_version(fname))
            tasks.append((share, version, fname))
        if not tasks:
            return []

        def _fetch_one(item):
            share, _ver, _fn = item
            if cancel is not None and cancel.is_set():
                return None
            return self._mediafire_direct(share)

        if len(tasks) == 1:
            directs = [_fetch_one(tasks[0])]
        else:
            with ThreadPoolExecutor(max_workers=2) as pool:
                directs = list(pool.map(_fetch_one, tasks))

        out = []
        for (share, version, fname), direct in zip(tasks, directs):
            if not direct:
                continue
            out.append({"url": direct, "version": version, "name": fname})
        seen_vn, uniq = set(), []
        for e in out:
            key = (e["version"], e["name"])
            if key in seen_vn:
                continue
            seen_vn.add(key)
            uniq.append(e)
        uniq.sort(key=lambda e: self._version_key(e["version"]), reverse=True)
        return uniq

    # 手动渠道只保留网盘域（lanzou* 系列域名由 _LANZOU_HOST_RE 单独匹配）
    _MANUAL_HOSTS = ("pan.baidu.com", "mediafire.com", "pan.quark.cn",
                     "alipan.com", "aliyundrive.com", "pan.xunlei.com",
                     "share.weiyun.com", "123pan.com",
                     "cloud.189.cn", "caiyun.139.com")

    def manual_links(self, page_url: str) -> list:
        """详情页里的手动下载渠道：优先复用 resolve_downloads() 同次请求缓存。"""
        if page_url in self._manual_cache:
            return list(self._manual_cache[page_url])
        try:
            html = self.fetch_page(page_url)
        except Exception:
            return []
        soup = BeautifulSoup(html, "lxml", parse_only=_STRAINER_A)
        links = self._parse_manual_links(soup)
        self._cache_manual(page_url, links)
        return list(links)

    def _mediafire_direct(self, share_url: str) -> str | None:
        """MediaFire 分享页 → download*.mediafire.com 直链。"""
        html = self._fetch_via_curl(share_url)
        if not html:
            return None
        soup = BeautifulSoup(html, "lxml", parse_only=_STRAINER_A)
        a = soup.find("a", href=_MF_DIRECT_RE)
        if a is None:
            if "MediaFire.com - Error" in html:
                from .. import audit
                audit.info(f"MediaFire 文件可能已被删除: {share_url}")
            return None
        return (a.get("href") or "").strip() or None

    def _fetch_via_curl(self, url: str) -> str:
        """用系统 curl.exe 取页面（绕 Cloudflare 对 requests 的 403）。"""
        if not _CURL_AVAILABLE or not self.url_allowed(url):
            return ""
        argv = [str(_CURL_EXE), "-s", "--compressed", "-w", "\n%{http_code}",
                "--noproxy", "*", "--max-time", "25"]
        for k, v in BROWSER_HEADERS.items():
            argv += ["-H", f"{k}: {v}"]
        argv += ["-H", f"Referer: {self.BASE_URL}/", url]
        try:
            proc = subprocess.run(
                argv, capture_output=True, timeout=45,
                creationflags=_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        if proc.returncode != 0:
            return ""
        out = (proc.stdout or b"").decode("utf-8", "replace")
        body, _, code = out.rpartition("\n")
        code = code.strip()
        if code in ("403", "429"):
            from .. import audit
            audit.info(f"MediaFire 页面被 Cloudflare 拦截（HTTP {code}）")
            return ""
        return body

    # ---------- 版本提取（与 fling 同思路，适配小幸标题格式）----------
    @staticmethod
    def _extract_version(text: str) -> str:
        """标题/文件名里的版本：V2.6.2 → "2.6.2"。"""
        m = _VER_RE.search(text or "")
        return m.group(1) if m else ""

    @staticmethod
    def _version_key(version: str):
        try:
            return Version(version or "0")
        except Exception:
            return Version("0")
