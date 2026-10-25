"""用户主页采集 —— Playwright 驱动真实浏览器，复用持久化登录态。

不解析页面 DOM、不生成签名：打开主页后监听页面自己发出的
``/aweme/v1/web/aweme/post/`` JSON 响应，滚动翻页并收集结果。
"""

from __future__ import annotations

import json
import os
import platform
import random
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import requests
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

import config

HOME_URL = "https://www.douyin.com/"
STATE_PATH = config.APP_DIR / "state.json"
SEC_UID_RE = re.compile(r"(MS4wLjABAAAA[A-Za-z0-9_-]+)")
USER_PATH_RE = re.compile(r"/user/(MS4w[A-Za-z0-9_-]+)")
URL_RE = re.compile(r"https?://[^\s，。]+")

CHROME_PATHS = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chrome",
]

Status = Optional[Callable[[str], None]]


class BrowserError(RuntimeError):
    """浏览器采集失败（未登录、风控、页面变化等）。"""


@dataclass
class UserProfile:
    sec_uid: str
    nickname: str = ""
    aweme_count: int = 0
    signature: str = ""


@dataclass
class WorkItem:
    aweme_id: str
    desc: str = ""
    create_time: int = 0
    duration: int = 0
    kind: str = "video"  # video | album
    video_url: Optional[str] = None
    image_urls: list[str] = field(default_factory=list)
    author: str = ""


# ----------------------------------------------------------------------
# 输入解析
# ----------------------------------------------------------------------

def _first_url(urls) -> Optional[str]:
    for u in urls or []:
        if isinstance(u, str) and u:
            return u
    return None


def _best_video_url(video: dict) -> Optional[str]:
    """选无水印的最高画质档。

    只看 play_addr 系列（download_addr 带水印）。bit_rate 里按
    (分辨率, 码率) 取最高；play_addr 本身也作为候选，避免它比档位表更清晰时被漏掉。
    """
    candidates: list[tuple[int, int, str]] = []
    for br in video.get("bit_rate") or []:
        pa = br.get("play_addr") or {}
        u = _first_url(pa.get("url_list"))
        if u:
            candidates.append((int(pa.get("height") or 0), int(br.get("bit_rate") or 0), u))

    pa = video.get("play_addr") or {}
    u = _first_url(pa.get("url_list"))
    if u:
        top = max((c[1] for c in candidates), default=0)
        candidates.append((int(video.get("height") or pa.get("height") or 0), top, u))

    if not candidates:
        return None
    return max(candidates, key=lambda c: (c[0], c[1]))[2]


def _work_from_aweme(a: dict) -> WorkItem:
    video = a.get("video") or {}
    video_url = _best_video_url(video)

    image_urls: list[str] = []
    for img in a.get("images") or []:
        if not isinstance(img, dict):
            continue
        u = _first_url(img.get("download_url_list")) or _first_url(img.get("url_list"))
        if u:
            image_urls.append(u)

    kind = "album" if image_urls else "video"
    author = ((a.get("author") or {}).get("nickname") or "")
    return WorkItem(
        aweme_id=str(a.get("aweme_id") or ""),
        desc=str(a.get("desc") or ""),
        create_time=int(a.get("create_time") or 0),
        duration=round(int(video.get("duration") or 0) / 1000),
        kind=kind,
        video_url=None if kind == "album" else video_url,
        image_urls=image_urls,
        author=author,
    )


def resolve_sec_uid(input_text: str) -> str:
    """支持主页长链 / 裸 sec_uid / v.douyin.com 短链。"""
    text = (input_text or "").strip()
    if not text:
        raise ValueError("输入为空")

    m = SEC_UID_RE.search(text) or USER_PATH_RE.search(text)
    if m:
        return m.group(1)

    m = URL_RE.search(text)
    if not m:
        raise ValueError("请输入主页链接或 sec_uid（按抖音号反查已移除）")
    try:
        resp = requests.get(m.group(0), headers={"User-Agent": _chrome_ua() or "Mozilla/5.0"},
                            allow_redirects=True, timeout=10)
    except requests.RequestException as e:
        raise ValueError(f"链接打开失败: {e}") from e
    m2 = SEC_UID_RE.search(resp.url) or USER_PATH_RE.search(resp.url)
    if m2:
        return m2.group(1)
    raise ValueError("无法从链接解析 sec_uid，请确认是用户主页链接")


# ----------------------------------------------------------------------
# 浏览器启动 / 登录
# ----------------------------------------------------------------------

def _chrome_ua() -> Optional[str]:
    version = None
    for path in CHROME_PATHS:
        try:
            out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        m = re.search(r"(\d+\.\d+\.\d+\.\d+)", out)
        if m:
            version = m.group(1)
            break
    if not version:
        return None
    system = platform.system()
    if system == "Darwin":
        prefix = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"
    elif system == "Windows":
        prefix = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    else:
        prefix = "Mozilla/5.0 (X11; Linux x86_64)"
    return f"{prefix} AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version} Safari/537.36"


def _launch_browser(pw, headless: bool):
    args = ["--disable-blink-features=AutomationControlled"]
    try:
        return pw.chromium.launch(channel="chrome", headless=headless, args=args)
    except PlaywrightError as first:
        try:
            return pw.chromium.launch(headless=headless, args=args)
        except PlaywrightError as second:
            raise BrowserError(
                "未找到可用浏览器。请安装 Google Chrome，"
                "或运行 `playwright install chromium`。"
            ) from second


def _new_context(pw, headless: bool, cookie: Optional[str] = None, load_state: bool = True):
    """每次抓取用全新上下文（避免 Service Worker 缓存导致不发接口请求）。"""
    browser = _launch_browser(pw, headless)
    kwargs = dict(
        locale="zh-CN",
        viewport={"width": 1280, "height": 900},
        service_workers="block",
    )
    if load_state and STATE_PATH.exists():
        kwargs["storage_state"] = str(STATE_PATH)
    ua = _chrome_ua()
    if ua:
        kwargs["user_agent"] = ua
    try:
        ctx = browser.new_context(**kwargs)
    except PlaywrightError:
        browser.close()
        raise
    ctx.add_init_script(
        "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
    )
    if cookie:
        ctx.add_cookies(_parse_cookie_string(cookie))
    return browser, ctx


def _page(ctx):
    return ctx.pages[0] if ctx.pages else ctx.new_page()


def _has_session(ctx) -> bool:
    try:
        cookies = ctx.cookies("https://www.douyin.com")
    except PlaywrightError:
        return False
    return any(c.get("name") in ("sessionid", "sessionid_ss") and c.get("value")
               for c in cookies)


def check_login() -> bool:
    """只读本地会话文件，不启动浏览器。"""
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return any(c.get("name") in ("sessionid", "sessionid_ss") and c.get("value")
               for c in data.get("cookies") or [])


def ensure_login(timeout: int = 300, status: Status = None, force: bool = False) -> None:
    """已登录直接返回；否则打开有头浏览器等待扫码，成功后保存会话。

    force=True 时即使本地已有会话也重新打开登录窗口（用于会话失效后重登）。
    """
    if not force and check_login():
        return
    _notify(status, "未登录，正在打开浏览器窗口，请扫码登录…")
    with sync_playwright() as pw:
        try:
            browser, ctx = _new_context(pw, headless=False, load_state=not force)
        except PlaywrightError as e:
            raise BrowserError(f"无法打开浏览器窗口（需要图形界面）: {e}") from e
        page = _page(ctx)
        try:
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=45000)
            deadline = time.time() + timeout
            while time.time() < deadline:
                if _has_session(ctx):
                    config.APP_DIR.mkdir(parents=True, exist_ok=True)
                    ctx.storage_state(path=str(STATE_PATH))
                    try:
                        os.chmod(STATE_PATH, 0o600)
                    except OSError:
                        pass
                    _notify(status, f"登录成功，会话已保存（{STATE_PATH}）")
                    time.sleep(1.5)
                    return
                time.sleep(2)
        finally:
            ctx.close()
            browser.close()
    raise BrowserError("登录超时，请重试")


def _parse_cookie_string(cookie: str) -> list[dict]:
    out = []
    for part in (cookie or "").split("; "):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if name:
            out.append({"name": name, "value": value, "domain": ".douyin.com", "path": "/"})
    return out


# ----------------------------------------------------------------------
# 缓存（增量抓取用）
# ----------------------------------------------------------------------

def cache_path(sec_uid: str) -> Path:
    return config.CACHE_DIR / f"{sec_uid}.json"


def has_cache(sec_uid: str) -> bool:
    return cache_path(sec_uid).exists()


def _load_seen(sec_uid: str) -> set[str]:
    try:
        data = json.loads(cache_path(sec_uid).read_text(encoding="utf-8"))
        return set(data if isinstance(data, list) else [])
    except (OSError, ValueError):
        return set()


def _save_seen(sec_uid: str, seen: set[str]) -> None:
    config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path(sec_uid).write_text(
        json.dumps(sorted(seen), ensure_ascii=False), encoding="utf-8"
    )


# ----------------------------------------------------------------------
# 抓取
# ----------------------------------------------------------------------

class _State:
    def __init__(self) -> None:
        self.profile: Optional[UserProfile] = None
        self.items: list[WorkItem] = []
        self.seen: set[str] = set()
        self.page_new: list[int] = []
        self.has_more = True
        self.cursor = 0


def _scroll_bottom(page) -> None:
    page.evaluate(
        """() => {
            const els = [...document.querySelectorAll('*')].filter(
                e => e.scrollHeight > e.clientHeight + 20 && e.clientHeight > 100);
            els.sort((a, b) => b.scrollHeight - a.scrollHeight);
            if (els[0]) els[0].scrollTop = els[0].scrollHeight;
            window.scrollTo(0, document.body.scrollHeight);
        }"""
    )


def _body_text(page) -> str:
    try:
        return page.inner_text("body", timeout=3000)[:4000]
    except PlaywrightError:
        return ""


def crawl_user(
    sec_uid: str,
    max_items: int = 100,
    headless: bool = True,
    incremental: bool = False,
    cookie: Optional[str] = None,
    status: Status = None,
) -> tuple[UserProfile, list[WorkItem], bool]:
    """抓取主页资料与作品列表，返回 (profile, items, has_more)。"""
    known = _load_seen(sec_uid) if incremental else set()
    state = _State()

    if not cookie and not check_login():
        raise BrowserError("未登录：请先在「设置」里打开登录窗口扫码")

    with sync_playwright() as pw:
        browser, ctx = _new_context(pw, headless=headless, cookie=cookie)
        if not _has_session(ctx):
            ctx.close()
            browser.close()
            raise BrowserError("未登录：请先运行登录（菜单「设置」→ 打开登录窗口）")

        page = _page(ctx)

        def on_response(resp):
            url = resp.url
            if "/aweme/v1/web/aweme/post/" in url:
                try:
                    data = resp.json()
                except Exception:
                    return
                state.has_more = bool(data.get("has_more"))
                state.cursor = data.get("max_cursor") or 0
                new_count = 0
                for a in data.get("aweme_list") or []:
                    wid = str(a.get("aweme_id") or "")
                    if not wid or wid in state.seen:
                        continue
                    state.seen.add(wid)
                    state.items.append(_work_from_aweme(a))
                    if wid not in known:
                        new_count += 1
                state.page_new.append(new_count)
            elif "/aweme/v1/web/user/profile/other/" in url:
                try:
                    data = resp.json()
                except Exception:
                    return
                user = (data.get("user") or {})
                if user:
                    state.profile = UserProfile(
                        sec_uid=sec_uid,
                        nickname=user.get("nickname") or "",
                        aweme_count=int(user.get("aweme_count") or 0),
                        signature=user.get("signature") or "",
                    )

        page.on("response", on_response)

        try:
            _notify(status, "打开主页…")
            try:
                page.goto(f"https://www.douyin.com/user/{sec_uid}",
                          wait_until="domcontentloaded", timeout=45000)
            except PlaywrightError as e:
                raise BrowserError(f"打开主页失败: {e}") from e

            def wait_items(seconds: float) -> None:
                deadline = time.time() + seconds
                while time.time() < deadline and not state.items:
                    page.wait_for_timeout(500)

            wait_items(20)
            if not state.items:
                # 有时首屏接口被限流，滚动或刷新一次通常能恢复
                _scroll_bottom(page)
                wait_items(8)
            if not state.items:
                page.reload(wait_until="domcontentloaded", timeout=45000)
                wait_items(15)

            if not state.items:
                text = _body_text(page)
                if "服务异常" in text:
                    raise BrowserError(
                        "作品列表加载失败：登录可能已失效，或当前出口被风控。"
                        "可尝试在「设置」里重新登录，或用有头模式重试。"
                    )
                if "验证" in text or "captcha" in page.url.lower():
                    raise BrowserError("触发验证码，请用有头模式重试并手动完成验证")
                raise BrowserError("未获取到作品列表（页面结构或风控策略可能已变化）")

            # 资料接口偶尔没触发，用页面标题和正文兜底
            if state.profile is None or not state.profile.nickname:
                text = _body_text(page)
                title = page.title() or ""
                nickname = title.split("的抖音")[0] if "的抖音" in title else ""
                m = re.search(r"作品\s*(\d+)", text)
                state.profile = UserProfile(
                    sec_uid=sec_uid,
                    nickname=nickname,
                    aweme_count=int(m.group(1)) if m else (state.profile.aweme_count if state.profile else 0),
                    signature=state.profile.signature if state.profile else "",
                )

            # 滚动翻页
            idle = 0
            for _ in range(60):
                if len(state.items) >= max_items or not state.has_more:
                    break
                before = len(state.items)
                _scroll_bottom(page)
                page.wait_for_timeout(int(random.uniform(2500, 4000)))
                if len(state.items) == before:
                    idle += 1
                else:
                    idle = 0
                if incremental and known and state.page_new and state.page_new[-1] == 0:
                    break
                if idle >= 3:
                    break
        except PlaywrightError as e:
            raise BrowserError(f"浏览器操作失败: {e}") from e
        finally:
            page.remove_listener("response", on_response)
            ctx.close()
            browser.close()

    state.items = state.items[:max_items]
    if state.profile is None:
        state.profile = UserProfile(sec_uid=sec_uid)
    _save_seen(sec_uid, state.seen)
    _notify(status, f"抓取完成：{len(state.items)} 条")
    return state.profile, state.items, state.has_more


def _notify(status: Status, msg: str) -> None:
    if status:
        status(msg)
