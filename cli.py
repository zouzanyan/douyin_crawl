"""抖音下载器 —— 交互菜单。

功能只有两个：
  1. 解析分享链接（单视频 / 图集，无需登录）
  2. 用户主页（Playwright 驱动，需要登录一次）
"""

from __future__ import annotations

import datetime as _dt
import os
import sys
from typing import Optional

import browser
import config
from browser import BrowserError, WorkItem
from download import download_album, download_images, download_video
from parser import parse_douyin, sanitize_filename

_CFG = config.load()


# ----------------------------------------------------------------------
# IO 工具
# ----------------------------------------------------------------------

def _ensure_utf8() -> None:
    """Windows 控制台默认 GBK, 强制 UTF-8 以正确显示 emoji / 中文作者名。"""
    for stream in (sys.stdout, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass


def _fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    n = n / 1024.0
    for unit in ("KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


def _prompt(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


def _pause() -> None:
    _prompt("\n按回车继续...")


def _make_progress_cb(label: str):
    """返回 progress(bytes) 回调, 行内 \\r 刷新。"""
    last = [0]
    step = 256 * 1024 if sys.stdout.isatty() else 8 * 1024 * 1024

    def cb(downloaded: int) -> None:
        if downloaded < last[0] or downloaded - last[0] >= step:
            line = f"\r{label} {_fmt_bytes(downloaded)}".ljust(40)
            sys.stdout.write(line)
            sys.stdout.flush()
            last[0] = downloaded

    return cb


# ----------------------------------------------------------------------
# 结果展示
# ----------------------------------------------------------------------

def _print_result(result) -> None:
    print(f"  类型     : {'视频' if result.type == 'video' else '图集'}")
    print(f"  aweme_id : {result.aweme_id}")
    print(f"  标题     : {result.title}")
    print(f"  作者     : {result.author}")
    if result.type == "video":
        print(f"  播放地址 : {result.video_url}")
    else:
        print(f"  图片数   : {len(result.image_urls)}")


def _print_profile(p) -> None:
    print(f"  昵称     : {p.nickname or '(未知)'}")
    print(f"  作品数   : {p.aweme_count}")
    if p.signature:
        sig = p.signature.replace("\n", " ")
        print(f"  签名     : {sig[:60]}{'...' if len(sig) > 60 else ''}")


def _show_works(items: list[WorkItem]) -> None:
    print(f"\n--- 抓到的作品 ({len(items)} 条) ---")
    for idx, it in enumerate(items, 1):
        date = _dt.datetime.fromtimestamp(it.create_time).strftime("%m-%d") if it.create_time else "  -  "
        kind = "图集" if it.kind == "album" else "视频"
        if it.kind == "album":
            meta = f"{len(it.image_urls)}张"
        else:
            meta = f"{it.duration // 60:02d}:{it.duration % 60:02d}"
        desc = (it.desc[:30] + "…") if len(it.desc) > 30 else (it.desc or "(无描述)")
        print(f"  {idx:3d}. [{date}] {kind} {meta:>6}  {desc}")


# ----------------------------------------------------------------------
# 下载
# ----------------------------------------------------------------------

def _download_result(result) -> None:
    out_dir = _CFG["out_dir"]
    os.makedirs(out_dir, exist_ok=True)
    try:
        if result.type == "video":
            cb = _make_progress_cb("下载中")
            path = download_video(result.video_url, result.title or result.aweme_id,
                                   out_dir=out_dir, force=True, progress=cb)
            sys.stdout.write("\n")
            print(f"[完成] {path}  ({_fmt_bytes(os.path.getsize(path))})")
        else:
            def album_cb(i: int, total: int, b: int) -> None:
                sys.stdout.write(f"\r图 {i}/{total} 下载中 {_fmt_bytes(b)}".ljust(40))
                sys.stdout.flush()
            paths = download_album(result, out_dir=out_dir, force=True, progress=album_cb)
            sys.stdout.write("\n")
            d = os.path.dirname(paths[0]) if paths else out_dir
            print(f"[完成] 图集 {len(paths)} 张 -> {d}")
    except Exception as e:
        sys.stdout.write("\n")
        print(f"[失败] 下载失败: {e}")


def _resolve_video_url(it: WorkItem) -> str:
    """优先取分享页原画（ratio=default），失败回退到主页接口的最高档。"""
    if it.aweme_id:
        try:
            r = parse_douyin(f"https://www.douyin.com/video/{it.aweme_id}", retries=2)
            if r.type == "video" and r.video_url:
                return r.video_url
        except Exception:
            pass
    return it.video_url or ""


def _download_work(it: WorkItem, base_dir: str) -> None:
    os.makedirs(base_dir, exist_ok=True)
    name = it.desc or it.aweme_id
    try:
        if it.kind == "album" and it.image_urls:
            def album_cb(i: int, total: int, b: int) -> None:
                sys.stdout.write(f"\r  图 {i}/{total} {_fmt_bytes(b)}".ljust(40))
                sys.stdout.flush()
            paths = download_images(it.image_urls, name, out_dir=base_dir,
                                     force=False, progress=album_cb)
            sys.stdout.write("\n")
            print(f"  [完成] 图集 {len(paths)} 张")
        else:
            url = _resolve_video_url(it)
            if not url:
                print(f"  [跳过] {it.aweme_id} 无播放地址")
                return
            cb = _make_progress_cb(f"  下载中 {name[:16]}")
            path = download_video(url, name, out_dir=base_dir,
                                   force=False, progress=cb)
            sys.stdout.write("\n")
            print(f"  [完成] {os.path.basename(path)}  ({_fmt_bytes(os.path.getsize(path))})")
    except Exception as e:
        sys.stdout.write("\n")
        print(f"  [失败] {name[:30]}: {e}")


# ----------------------------------------------------------------------
# 流程 1: 解析分享链接
# ----------------------------------------------------------------------

def action_parse_link() -> None:
    print("\n--- 解析分享链接 ---")
    text = _prompt("粘贴分享文本或链接: ")
    if not text:
        return
    try:
        result = parse_douyin(text)
    except Exception as e:
        print(f"[失败] 解析失败: {e}")
        _pause()
        return
    _print_result(result)
    if _prompt("\n是否下载? (y/n, 默认 n): ").lower() in ("y", "yes"):
        _download_result(result)
    _pause()


# ----------------------------------------------------------------------
# 流程 2: 用户主页
# ----------------------------------------------------------------------

def _parse_indices(sel: str, n: int) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for part in sel.replace("，", ",").split(","):
        part = part.strip()
        if part.isdigit():
            i = int(part)
            if 1 <= i <= n and i not in seen:
                out.append(i)
                seen.add(i)
    return out


def action_user() -> None:
    print("\n--- 用户主页（浏览器） ---")
    text = _prompt("主页链接 / sec_uid: ")
    if not text:
        return
    try:
        sec_uid = browser.resolve_sec_uid(text)
    except ValueError as e:
        print(f"[失败] {e}")
        _pause()
        return

    try:
        browser.ensure_login(status=lambda m: print(f"  {m}"))
    except BrowserError as e:
        print(f"[失败] {e}")
        _pause()
        return

    incremental = False
    if browser.has_cache(sec_uid):
        incremental = _prompt("\n只抓新作品? (y/n, 默认 y): ").lower() not in ("n", "no")

    try:
        profile, items, has_more = browser.crawl_user(
            sec_uid,
            max_items=_CFG["max_items"],
            headless=_CFG["headless"],
            incremental=incremental,
            status=lambda m: print(f"  {m}"),
        )
    except BrowserError as e:
        print(f"[失败] {e}")
        _pause()
        return

    _print_profile(profile)
    if not items:
        print("\n  (没有可下载的作品)")
        _pause()
        return
    if has_more:
        print(f"  (还有更多作品未抓取，当前上限 {_CFG['max_items']} 条)")

    base_dir = os.path.join(_CFG["out_dir"], sanitize_filename(profile.nickname or sec_uid) or "douyin")
    while True:
        _show_works(items)
        sel = _prompt("\n输入序号下载(逗号多选) / all 全部 / b 返回: ").lower()
        if not sel or sel in ("b", "back", "q", "quit"):
            return
        if sel == "all":
            indices = list(range(1, len(items) + 1))
        else:
            indices = _parse_indices(sel, len(items))
        if not indices:
            print("  无有效选择")
            continue
        for i in indices:
            _download_work(items[i - 1], base_dir)
        _pause()


# ----------------------------------------------------------------------
# 流程 3: 设置
# ----------------------------------------------------------------------

def action_settings() -> None:
    print("\n--- 设置 ---")
    print(f"  输出目录   : {_CFG['out_dir']}")
    print(f"  单次条数   : {_CFG['max_items']}")
    print(f"  无头模式   : {'是' if _CFG['headless'] else '否'}")
    try:
        print(f"  登录状态   : {'已登录' if browser.check_login() else '未登录'}")
    except Exception as e:
        print(f"  登录状态   : 无法检测 ({e})")

    d = _prompt("\n新输出目录 (回车保持): ")
    if d:
        _CFG["out_dir"] = d

    n = _prompt("单次最多抓取条数 (回车保持): ")
    if n.isdigit() and int(n) > 0:
        _CFG["max_items"] = int(n)

    h = _prompt("使用无头模式? (y/n, 回车保持): ").lower()
    if h in ("y", "yes"):
        _CFG["headless"] = True
    elif h in ("n", "no"):
        _CFG["headless"] = False

    if _prompt("重新扫码登录? (y/n, 默认 n；会覆盖当前会话): ").lower() in ("y", "yes"):
        try:
            browser.ensure_login(force=True, status=lambda m: print(f"  {m}"))
        except BrowserError as e:
            print(f"[失败] {e}")

    config.save(_CFG)
    print("\n设置已保存")
    _pause()


# ----------------------------------------------------------------------
# 主循环
# ----------------------------------------------------------------------

def _interactive() -> None:
    while True:
        try:
            print()
            print("=" * 46)
            print("  抖音下载器")
            print(f"  输出目录: {_CFG['out_dir']}")
            print(f"  主页登录态: {'已保存' if browser.check_login() else '未保存（首次会打开扫码）'}")
            print("=" * 46)
            print("  1. 解析分享链接（视频/图集，无需登录）")
            print("  2. 用户主页（浏览器，需登录）")
            print("  3. 设置")
            print("  0. 退出")
            choice = _prompt("> ")
            if choice in ("0", "q", "quit", "exit"):
                print("再见")
                break
            elif choice == "1":
                action_parse_link()
            elif choice == "2":
                action_user()
            elif choice == "3":
                action_settings()
            else:
                print("无效选择")
        except KeyboardInterrupt:
            print("\n再见")
            break


def _run_single(text: str) -> None:
    """单次模式: 解析 + 自动下载。"""
    try:
        result = parse_douyin(text)
    except Exception as e:
        print(f"[失败] 解析失败: {e}")
        return
    _print_result(result)
    _download_result(result)


def main(argv: Optional[list[str]] = None) -> None:
    _ensure_utf8()
    argv = sys.argv[1:] if argv is None else argv
    if argv:
        _run_single(" ".join(argv))
    else:
        _interactive()


if __name__ == "__main__":
    main()
