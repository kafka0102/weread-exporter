#!/usr/bin/env python3
"""
微信读书导出 — 精确图文版 v3

逐页捕获：每翻一页，抓当前视口内的 canvas 文字 + 视口内图片，
按屏幕 y 坐标把文字行和图片交错排序，图片精确落在对应段落之间。
双页拆分(左页→右页)，按章节切分，自动续传，卡住重开。
"""
import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

from playwright.async_api import async_playwright

import env_config  # noqa: F401  # 导入即加载 .env
from book_json import (
    build_book_json_from_chapter_mds,
    chapter_sleep_seconds,
    filter_forbidden_books,
    filter_pending_books,
    find_existing_book_json_in_any,
    iter_batch_book_ids,
    load_chapters_from_export_dir,
    parse_shelf_line,
    write_book_json,
)
from env_config import (
    BOOKS_DIR,
    BOOKS_DIR_LITERATURE,
    READER_FORCE_SINGLE_PAGE,
    READER_VIEWPORT_HEIGHT,
    READER_VIEWPORT_WIDTH,
    resolve_reader_viewport,
    SLEEP_BOOK_INTERVAL,
    SLEEP_CHAPTER_MAX,
    SLEEP_CHAPTER_MIN,
    SLEEP_CHAPTER_PER_2K_CHARS,
    SLEEP_READER_AFTER_HOOK,
    SLEEP_READER_AFTER_LOAD,
    SLEEP_READER_CATALOG_CLICK,
    SLEEP_READER_CATALOG_CLOSE,
    SLEEP_READER_CATALOG_OPEN,
    SLEEP_READER_CATALOG_SCROLL,
    SLEEP_READER_PAGE_RENDER,
    SLEEP_READER_PAGE_TURN,
    SLEEP_READER_REOPEN,
    SLEEP_READER_STABLE_POLL,
)
from weread_session import (
    USER_DATA_DIR,
    ensure_logged_in,
    launch_weread_context,
    page_needs_login,
    resolve_headless,
    ensure_browser_window_size,
)

DEFAULT_BOOKS_DIR = BOOKS_DIR

# 电子书类型 → 成品 JSON 输出目录。诗歌沿用旧目录，文学使用独立目录。
BOOK_TYPE_POETRY = "poetry"
BOOK_TYPE_LITERATURE = "literature"
BOOK_TYPE_DIRS = {
    BOOK_TYPE_POETRY: Path(DEFAULT_BOOKS_DIR),
    BOOK_TYPE_LITERATURE: Path(BOOKS_DIR_LITERATURE),
}
BOOK_TYPE_LABELS = {
    BOOK_TYPE_POETRY: "诗歌",
    BOOK_TYPE_LITERATURE: "文学",
}
_BOOK_TYPE_ALIASES = {
    "poetry": BOOK_TYPE_POETRY,
    "poem": BOOK_TYPE_POETRY,
    "shige": BOOK_TYPE_POETRY,
    "诗歌": BOOK_TYPE_POETRY,
    "詩歌": BOOK_TYPE_POETRY,
    "诗": BOOK_TYPE_POETRY,
    "literature": BOOK_TYPE_LITERATURE,
    "literary": BOOK_TYPE_LITERATURE,
    "wenxue": BOOK_TYPE_LITERATURE,
    "文学": BOOK_TYPE_LITERATURE,
    "文學": BOOK_TYPE_LITERATURE,
}


def normalize_book_type(raw):
    """把 CLI 传入的类型（中文/英文）归一化为 poetry / literature。"""
    text = str(raw or "").strip().lower()
    book_type = _BOOK_TYPE_ALIASES.get(text)
    if book_type is None:
        accepted = "、".join(("诗歌", "文学", BOOK_TYPE_POETRY, BOOK_TYPE_LITERATURE))
        raise argparse.ArgumentTypeError(f"未知电子书类型：{raw}（可选：{accepted}）")
    return book_type


def book_type_dir(book_type):
    """返回某类型的默认输出目录。"""
    return BOOK_TYPE_DIRS[normalize_book_type(book_type)]


def book_type_search_dirs(book_type=None):
    """下载前排查“是否已下载”的目录：诗歌与文学两个目录都要看。"""
    dirs = [book_type_dir(BOOK_TYPE_POETRY), book_type_dir(BOOK_TYPE_LITERATURE)]
    if book_type is not None:
        preferred = book_type_dir(book_type)
        dirs.remove(preferred)
        dirs.insert(0, preferred)
    return dirs


def describe_output_dir(path):
    """把输出目录标成可读的类型名；自定义目录直接显示路径。"""
    root = Path(path)
    for book_type, default_dir in BOOK_TYPE_DIRS.items():
        if root == Path(default_dir):
            return BOOK_TYPE_LABELS[book_type]
    return str(root)


def format_elapsed(seconds):
    """把耗时格式化为秒或分钟（>=60 秒用分钟）。"""
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        if abs(seconds - round(seconds)) < 0.05:
            return f"{int(round(seconds))} 秒"
        return f"{seconds:.1f} 秒"
    minutes = seconds / 60.0
    if abs(minutes - round(minutes)) < 0.05:
        return f"{int(round(minutes))} 分钟"
    return f"{minutes:.1f} 分钟"

DEFAULT_NEW_BOOKS = Path("data") / "new_books.txt"
DEFAULT_SHELF_BOOKS = Path("data") / "shelf_books.txt"


def reader_viewport(width=None, height=None, *, prefer_largest=None):
    """导出用阅读器视口。宽/高 0 或未配置时自动匹配本机屏幕。"""
    return resolve_reader_viewport(width, height, prefer_largest=prefer_largest)


def viewport_focus_point(viewport=None):
    """点击聚焦阅读器内容区的坐标（视口中心略偏上）。"""
    vp = viewport or reader_viewport()
    return int(vp["width"] * 0.5), int(vp["height"] * 0.45)


async def page_viewport(page, fallback=None):
    """读取当前页面真实 viewport；失败时回退到配置值。"""
    fb = dict(fallback or reader_viewport())
    try:
        size = await page.evaluate(
            "() => ({width: window.innerWidth, height: window.innerHeight})"
        )
        w = int(size.get("width") or 0)
        h = int(size.get("height") or 0)
        if w > 0 and h > 0:
            return {"width": w, "height": h}
    except Exception:
        pass
    return fb


async def ensure_configured_viewport(page, viewport):
    """对齐阅读器视口与真实窗口。

    有头模式（no_viewport）下窗口常小于「本机屏幕配置值」。
    若仍 set_viewport_size 到更大 CSS 尺寸，会出现：
    - 正文 canvas 不渲染（canvas≈0）
    - 黑屏、目录侧栏关不掉、跳转校验永远失败

    规则：
    - 实际视口已接近配置：接受实际
    - 实际可用（宽≥800 且 高≥480）但小于配置：接受实际，绝不强行放大
    - 实际过小（异常）时才尝试 set_viewport_size 到配置
    """
    desired = {
        "width": int(viewport["width"]),
        "height": int(viewport["height"]),
    }
    actual = await page_viewport(page, desired)
    if actual == desired:
        return desired

    width_ok = actual["width"] >= desired["width"] - 8
    height_ok = actual["height"] >= max(480, int(desired["height"] * 0.7))
    if width_ok and height_ok:
        print(
            f"  🪟 页面视口: {actual['width']}x{actual['height']} "
            f"（配置 {desired['width']}x{desired['height']}），"
            f"接受实际窗口尺寸"
        )
        return actual

    # 窗口比配置小但已可用：有头模式常见，接受窗口，禁止放大 CSS 视口
    usable = actual["width"] >= 800 and actual["height"] >= 480
    smaller_than_desired = (
        actual["width"] < desired["width"] - 8
        or actual["height"] < desired["height"] - 8
    )
    if usable and smaller_than_desired:
        print(
            f"  🪟 页面视口: {actual['width']}x{actual['height']} "
            f"（配置 {desired['width']}x{desired['height']}），"
            f"接受实际窗口（不强行放大 CSS 视口）"
        )
        return actual

    print(
        f"  🪟 页面视口: {actual['width']}x{actual['height']} "
        f"（配置 {desired['width']}x{desired['height']}），"
        f"实际过小，尝试强制配置值"
    )
    try:
        await page.set_viewport_size(desired)
        await asyncio.sleep(SLEEP_READER_PAGE_RENDER)
        forced = await page_viewport(page, desired)
        if forced["width"] >= 800 and forced["height"] >= 480:
            print(
                f"  ✅ 已强制视口 {forced['width']}x{forced['height']}"
            )
            return forced
        print(
            f"  ⚠️  强制后视口仍为 {forced['width']}x{forced['height']}，"
            f"改用实际 {actual['width']}x{actual['height']}"
        )
        return actual
    except Exception as e:
        print(f"  ⚠️  强制视口失败: {e}，改用实际 {actual['width']}x{actual['height']}")
        return actual


async def focus_reader_for_keyboard(page):
    """把键盘焦点交给页面主体，不点击正文或图片。"""
    return await page.evaluate(
        """() => {
            const active = document.activeElement;
            if (active && active !== document.body && typeof active.blur === 'function') {
                active.blur();
            }
            if (!document.body) return '';
            const hadTabIndex = document.body.hasAttribute('tabindex');
            if (!hadTabIndex) document.body.setAttribute('tabindex', '-1');
            document.body.focus({preventScroll: true});
            if (!hadTabIndex) document.body.removeAttribute('tabindex');
            return document.activeElement?.tagName || '';
        }"""
    )


async def blur_reader_inputs(page) -> None:
    """失焦任何 input/textarea，避免按键打进搜索框。"""
    try:
        await page.evaluate(
            """() => {
                const blurOne = (el) => {
                    try { if (el && typeof el.blur === 'function') el.blur(); } catch (e) {}
                };
                blurOne(document.activeElement);
                document.querySelectorAll('input, textarea, [contenteditable="true"]').forEach(blurOne);
            }"""
        )
    except Exception:
        pass


async def dismiss_reader_search(page) -> bool:
    """关闭目录/顶栏搜索态，绝不去点搜索图标本身。

    仅当「可见搜索输入 + 顶栏取消」同时出现时，才认定进入搜索态并点取消。
    目录面板里常驻但尺寸为 0 的搜索 input、以及 pointer-events:none 的
    float search 包装层，都不当作搜索态，避免误按 Esc/误点搜索。
    返回是否实际处理过搜索 UI。
    """
    handled = False
    try:
        clicked_cancel = await page.evaluate(
            """() => {
                const visible = (el, minW=12, minH=12) => {
                    if (!el) return false;
                    const st = window.getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden') return false;
                    if (parseFloat(st.opacity || '1') < 0.05) return false;
                    if (st.pointerEvents === 'none') return false;
                    const r = el.getBoundingClientRect();
                    if (r.width < minW || r.height < minH) return false;
                    const vw = window.innerWidth, vh = window.innerHeight;
                    if (r.right <= 0 || r.left >= vw || r.bottom <= 0 || r.top >= vh) return false;
                    return true;
                };
                // 真·搜索态：可见、可点、有尺寸的搜索输入
                const hasSearch = Array.from(document.querySelectorAll(
                    'input[placeholder*="搜索"], input[type="search"]'
                )).some(el => visible(el, 40, 12));
                if (!hasSearch) return false;
                // 只点顶栏「取消」，绝不点 title/aria 含搜索的按钮
                for (const el of Array.from(document.querySelectorAll('button, a, span, div'))) {
                    const label = (
                        (el.getAttribute('title') || '') + ' ' +
                        (el.getAttribute('aria-label') || '') + ' ' +
                        (el.textContent || '')
                    ).trim();
                    if (/搜索|search|查找/i.test(label) && (el.textContent || '').trim() !== '取消') {
                        continue;
                    }
                    if ((el.textContent || '').trim() !== '取消') continue;
                    if (!visible(el, 12, 12)) continue;
                    const r = el.getBoundingClientRect();
                    if (r.top > 140) continue;
                    el.click();
                    return true;
                }
                return false;
            }"""
        )
        if clicked_cancel:
            handled = True
            await asyncio.sleep(0.12)
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.08)
        # 无论是否搜索态都 blur，防止方向键打进输入框
        await blur_reader_inputs(page)
    except Exception:
        try:
            await blur_reader_inputs(page)
        except Exception:
            pass
    return handled


async def turn_reader_page(page, *, method: str = "arrow"):
    """聚焦阅读器并翻到下一页。

    method:
      - arrow: ArrowRight（默认）
      - arrow2: 连按两次 ArrowRight
      - click_midright: 点阅读区中右（避开右侧工具条与搜索按钮）
      - pagedown/space: 仅显式指定时使用
    """
    await dismiss_reader_search(page)
    await focus_reader_for_keyboard(page)
    await blur_reader_inputs(page)
    m = (method or "arrow").strip().lower()
    if m == "arrow2":
        await page.keyboard.press("ArrowRight")
        await asyncio.sleep(0.05)
        await page.keyboard.press("ArrowRight")
        return "arrow2"
    if m in ("click_midright", "click_right"):
        # 右侧工具条约在 x≈1028（1200 宽）；点中右内容区翻下一页，避开工具条
        try:
            box = await page.evaluate(
                """() => {
                    const vw = window.innerWidth || 1200;
                    const vh = window.innerHeight || 900;
                    const x = Math.min(vw * 0.72, vw - 220);
                    const y = vh * 0.48;
                    return {x, y};
                }"""
            )
            await page.mouse.click(float(box["x"]), float(box["y"]))
        except Exception:
            await page.keyboard.press("ArrowRight")
        await blur_reader_inputs(page)
        return "click_midright"
    key = {
        "space": "Space",
        "pagedown": "PageDown",
        "arrow": "ArrowRight",
    }.get(m, "ArrowRight")
    await page.keyboard.press(key)
    return m

async def force_reader_repaint(page) -> None:
    """翻页后 canvas 未再次 fillText 时，触发重绘。

    有头模式常用 no_viewport，set_viewport_size 会失败；改为 resize 事件 +
    canvas 微样式扰动 + 鼠标微移，避免静默抓空页。
    """
    try:
        await page.evaluate(
            """() => {
                try { window.dispatchEvent(new Event('resize')); } catch (e) {}
                document.querySelectorAll('canvas').forEach(c => {
                    try {
                        const st = c.style;
                        const old = st.transform;
                        st.transform = 'translateZ(0) scale(1.001)';
                        void c.offsetWidth;
                        st.transform = old || '';
                    } catch (e) {}
                });
            }"""
        )
        # 微移鼠标：不 click，避免拉起顶栏/误触搜索
        try:
            await page.mouse.move(380, 420)
            await asyncio.sleep(0.03)
            await page.mouse.move(400, 430)
        except Exception:
            pass
        # 无头/固定 viewport 时再尝试 1px 尺寸抖动（失败忽略）
        try:
            vp = await page.evaluate(
                "() => ({width: window.innerWidth, height: window.innerHeight})"
            )
            w = int(vp.get("width") or 0)
            h = int(vp.get("height") or 0)
            if w > 20 and h > 20:
                await page.set_viewport_size({"width": w - 1, "height": h})
                await asyncio.sleep(0.04)
                await page.set_viewport_size({"width": w, "height": h})
        except Exception:
            pass
        await asyncio.sleep(0.05)
    except Exception:
        pass


async def recover_reader_text_after_nav(page, *, allow_nudge: bool = True) -> int:
    """目录跳转/重定位后尽量保住 canvas 文字，禁止先 reset 再空等。

    历史 bug：跳转等待期间 fillText 已写入 __wr_chars，随后 __wr_reset
    一把清掉，再靠微扰动很难重绘 → 页面明明有字、日志一直 stale。
    返回稳定后的字符计数（可能为 0）。

    allow_nudge=False 时只做短等+微重绘，供普通翻页空抓使用，避免每轮 10s+。
    """
    # 1) 先等已有绘制落稳（不 reset）——目录跳后通常已有字
    count = await wait_stable(page, 0, timeout=1.2 if allow_nudge else 0.6)
    if count and count > 0:
        return count
    # 2) 扰动重绘，仍不 reset
    await force_reader_repaint(page)
    count = await wait_stable(page, 0, timeout=1.0 if allow_nudge else 0.5)
    if count and count > 0:
        return count
    if not allow_nudge:
        return int(count or 0)
    # 3) 左右键轻推一页再回到当前，迫使重新 fillText（仅导航后）
    try:
        await dismiss_reader_search(page)
        await focus_reader_for_keyboard(page)
        await blur_reader_inputs(page)
        await page.keyboard.press("ArrowLeft")
        await asyncio.sleep(0.12)
        await page.evaluate("() => window.__wr_reset && window.__wr_reset()")
        await page.keyboard.press("ArrowRight")
        await asyncio.sleep(max(0.15, float(SLEEP_READER_PAGE_TURN) * 0.4))
        await force_reader_repaint(page)
        count = await wait_stable(page, 0, timeout=1.5)
        if count and count > 0:
            return count
    except Exception:
        pass
    return int(count or 0)


def classify_reader_paging_mode(geo: dict) -> str:
    """根据滚动高度与 canvas 几何判断翻页模式。

    - horizontal: 左右翻页/双页（文档几乎不纵向滚动，或 canvas 并排）
    - vertical_scroll: 上下滚动长文（scrollHeight 明显大于视口，或 canvas 纵向堆叠）
    - unknown: 信息不足
    """
    if not isinstance(geo, dict):
        return "unknown"
    try:
        scroll_h = float(geo.get("scrollHeight") or 0)
        inner_h = float(geo.get("innerHeight") or 0)
    except (TypeError, ValueError):
        scroll_h, inner_h = 0.0, 0.0
    cans = list(geo.get("canvases") or [])
    if inner_h > 0 and scroll_h > inner_h * 2.2:
        return "vertical_scroll"
    if len(cans) >= 2:
        try:
            lefts = sorted(float(c.get("l") or 0) for c in cans)
            tops = sorted(float(c.get("t") or 0) for c in cans)
        except (TypeError, ValueError):
            lefts, tops = [], []
        if lefts and tops:
            if lefts[-1] - lefts[0] > 120 and tops[-1] - tops[0] < 120:
                return "horizontal"
            if lefts[-1] - lefts[0] < 80 and tops[-1] - tops[0] > 200:
                return "vertical_scroll"
    if inner_h > 0 and scroll_h <= inner_h * 1.5:
        return "horizontal"
    return "unknown"


async def inspect_reader_geometry(page) -> dict:
    """读取滚动容器与正文 canvas 屏幕几何，供翻页模式判断。"""
    try:
        geo = await page.evaluate(
            """() => {
                const se = document.scrollingElement || document.documentElement;
                const cans = Array.from(document.querySelectorAll('canvas'))
                    .map(c => {
                        const r = c.getBoundingClientRect();
                        return {
                            t: Math.round(r.top),
                            l: Math.round(r.left),
                            w: Math.round(r.width),
                            h: Math.round(r.height),
                        };
                    })
                    .filter(c => c.h > 200 && c.w > 80);
                return {
                    scrollHeight: se ? se.scrollHeight : 0,
                    innerHeight: window.innerHeight || 0,
                    scrollY: Math.round(window.scrollY || 0),
                    canvases: cans,
                };
            }"""
        )
        return geo if isinstance(geo, dict) else {}
    except Exception:
        return {}


async def ensure_horizontal_paging_mode(page) -> str:
    """确保阅读器处于左右翻页（非上下长文滚动）。

    上下滚动模式下：
    - 目录跳转常滚到错误锚点，正文 canvas 落在视口外；
    - ArrowRight 会在两页之间空转；
    - fillText 不随 scroll 重绘，抓取大量空页。

    检测到滚动模式时，点击右侧「双栏/普通阅读」切换按钮
    （button.readerControls_item.isNormalReader）。已是左右模式时绝不点击，
    避免误切回滚动。
    返回最终模式：horizontal / vertical_scroll / unknown。
    """
    geo = await inspect_reader_geometry(page)
    mode = classify_reader_paging_mode(geo)
    n0 = len(geo.get("canvases") or [])
    if n0 == 0:
        # 视口错位或尚未绘制：短等 + 重绘后再测，避免 canvas≈0 时误判
        try:
            await force_reader_repaint(page)
            await asyncio.sleep(max(0.3, float(SLEEP_READER_PAGE_RENDER)))
            geo = await inspect_reader_geometry(page)
            mode = classify_reader_paging_mode(geo)
            n0 = len(geo.get("canvases") or [])
        except Exception:
            pass
        if n0 == 0:
            print(
                "  ⚠️  未检测到正文 canvas（可能视口/加载异常），"
                "稍后目录跳转可能失败"
            )
    if mode == "horizontal":
        n = len(geo.get("canvases") or [])
        print(f"  📖 翻页模式: 左右/双页（canvas≈{n}，非长文滚动）")
        return mode
    if mode != "vertical_scroll":
        return mode

    print(
        "  ⚠️  检测到上下滚动阅读"
        f"（scrollH={geo.get('scrollHeight')}/{geo.get('innerHeight')}），"
        "尝试切换到左右翻页…"
    )
    try:
        box = await page.evaluate(
            """() => {
                const btn = document.querySelector(
                    'button.readerControls_item.isNormalReader'
                );
                if (!btn) return null;
                const r = btn.getBoundingClientRect();
                if (r.width < 8 || r.height < 8) {
                    try { btn.click(); } catch (e) {}
                    return {js: true};
                }
                return {
                    x: r.x + r.width / 2,
                    y: r.y + r.height / 2,
                };
            }"""
        )
    except Exception:
        box = None
    if not box:
        print("  ⚠️  未找到阅读模式切换按钮，继续在滚动模式下抓取（易卡住）")
        return mode
    try:
        if not box.get("js"):
            await page.mouse.click(float(box["x"]), float(box["y"]))
    except Exception as e:
        print(f"  ⚠️  切换翻页模式点击失败: {e}")
        return mode
    await asyncio.sleep(max(1.0, float(SLEEP_READER_AFTER_LOAD) * 0.4))
    try:
        await force_reader_repaint(page)
    except Exception:
        pass
    geo2 = await inspect_reader_geometry(page)
    mode2 = classify_reader_paging_mode(geo2)
    if mode2 == "horizontal":
        print("  ✅ 已切换为左右翻页模式")
    else:
        print(
            f"  ⚠️  切换后仍为 {mode2}"
            f"（scrollH={geo2.get('scrollHeight')}/{geo2.get('innerHeight')}）"
        )
    return mode2


async def count_reader_canvases(page):
    """可见正文 canvas 数量（高度足够的才算阅读页）。"""
    return await page.evaluate(
        """() => Array.from(document.querySelectorAll('canvas'))
            .map(c => c.getBoundingClientRect())
            .filter(r => r.height > 300 && r.width > 100).length"""
    )


async def ensure_reader_layout(page, viewport, *, force_single_page=False):
    """记录阅读器布局；必要时逐步收窄视口，尽量落到单页。

    微信读书 web 在宽视口下会并排渲染左右两页（两个 canvas）。
    返回实际采用的 viewport。

    重要：强制单页若全部失败，必须恢复原始桌面视口。
    否则会停留在最后一次尝试的窄 CSS 视口（如 480），
    而浏览器窗口仍很宽，页面呈现「左侧一条内容、右侧大片空白」。
    """
    original = {
        "width": int(viewport["width"]),
        "height": int(viewport["height"]),
    }
    vp = dict(original)
    n = await count_reader_canvases(page)
    if n <= 1:
        if n == 1:
            print("  📄 阅读布局: 单页")
        return vp

    if not force_single_page:
        print(f"  📖 阅读布局: 双页（canvas={n}），保持桌面排版并按 canvas 拆页")
        return vp

    print(f"  ⚠️  检测到双页布局（canvas={n}），尝试收窄视口强制单页…")
    narrowed = False
    for w in (720, 640, 560, 480):
        if w >= original["width"]:
            continue
        vp = {"width": w, "height": original["height"]}
        narrowed = True
        try:
            await page.set_viewport_size(vp)
        except Exception as e:
            print(f"    set_viewport_size({w}) 失败: {e}")
            continue
        try:
            await page.reload(wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            print(f"    reload 异常: {e}")
        await asyncio.sleep(SLEEP_READER_AFTER_LOAD)
        n = await count_reader_canvases(page)
        print(f"    视口 {w}x{vp['height']} → canvas={n}")
        if n <= 1:
            print("  📄 阅读布局: 单页")
            return vp

    print(f"  ⚠️  仍为双页（canvas={n}），将依赖按 canvas 拆页兜底")
    if narrowed and vp != original:
        print(
            f"  🪟 恢复桌面视口 {original['width']}x{original['height']}，"
            f"避免窄 CSS 视口留在宽窗口中"
        )
        try:
            await page.set_viewport_size(original)
        except Exception as e:
            print(f"    恢复 set_viewport_size 失败: {e}")
        try:
            await page.reload(wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            print(f"    恢复 reload 异常: {e}")
        await asyncio.sleep(SLEEP_READER_AFTER_LOAD)
        return original
    return original


CANVAS_HOOK = r"""
(function() {
    window.__wr_chars = [];
    window.__wr_canvas_seq = window.__wr_canvas_seq || 0;
    function ensureCid(canvas) {
        if (!canvas) return 0;
        if (canvas.__wr_cid == null) {
            window.__wr_canvas_seq += 1;
            canvas.__wr_cid = window.__wr_canvas_seq;
        }
        return canvas.__wr_cid || 0;
    }
    function dropCid(cid) {
        if (!cid || !window.__wr_chars || !window.__wr_chars.length) return;
        window.__wr_chars = window.__wr_chars.filter(function(c) {
            return (c && c.cid) !== cid;
        });
    }
    var origFill = CanvasRenderingContext2D.prototype.fillText;
    CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
        if (text && String(text).trim()) {
            var cl = 0, ct = 0, s = null, cid = 0;
            try {
                var canvas = this.canvas;
                if (canvas) {
                    cid = ensureCid(canvas);
                    if (canvas.getBoundingClientRect) {
                        var r = canvas.getBoundingClientRect();
                        cl = Math.round(r.left);
                        ct = Math.round(r.top);
                    }
                }
            } catch (e) {}
            try {
                var m = /(\d+(?:\.\d+)?)px/.exec(this.font || '');
                if (m) s = parseFloat(m[1]);
            } catch (e) {}
            window.__wr_chars.push({
                t: String(text),
                x: Math.round(x * 10) / 10,
                y: Math.round(y * 10) / 10,
                cl: cl,
                ct: ct,
                cid: cid,
                s: s
            });
        }
        return origFill.apply(this, arguments);
    };
    // 整页重绘前常 clearRect 全画布；丢掉该 canvas 旧字，避免 force_repaint
    // 叠两次绘制把左右栏/新旧页字符交错拼成乱码。
    var origClear = CanvasRenderingContext2D.prototype.clearRect;
    CanvasRenderingContext2D.prototype.clearRect = function(x, y, w, h) {
        try {
            var canvas = this.canvas;
            if (canvas) {
                var cid = ensureCid(canvas);
                var cw = canvas.width || 0, ch = canvas.height || 0;
                var area = Math.abs(Number(w) * Number(h));
                var full = cw > 0 && ch > 0 && area >= cw * ch * 0.45;
                // 也覆盖 clearRect(0,0,huge,huge) 而未用 canvas.width 的情况
                if (full || (Number(x) <= 0 && Number(y) <= 0 && Number(w) >= cw * 0.9 && Number(h) >= ch * 0.9)) {
                    dropCid(cid);
                }
            }
        } catch (e) {}
        return origClear.apply(this, arguments);
    };
    window.__wr_reset = function() { window.__wr_chars = []; };
    window.__wr_count = function() { return window.__wr_chars.length; };
})();
"""

# 当前视口内可见的书籍插图，带屏幕坐标
VIEWPORT_IMGS_JS = """
() => {
    const H = window.innerHeight, W = window.innerWidth, out = [];
    document.querySelectorAll('img[class*="wr_readerImage"]').forEach(i => {
        const src = i.src || i.getAttribute('data-src') || '';
        if (!src.includes('res.weread.qq.com/wrepub')) return;
        const r = i.getBoundingClientRect();
        if (r.width > 40 && r.height > 40 && r.bottom > 0 && r.top < H &&
            r.right > 0 && r.left < W &&
            getComputedStyle(i).visibility !== 'hidden' &&
            getComputedStyle(i).display !== 'none') {
            out.push({src, top: Math.round(r.top), left: Math.round(r.left),
                      w: i.naturalWidth||i.width, h: i.naturalHeight||i.height});
        }
    });
    return out;
}
"""

# reader 的两个 canvas 的屏幕位置
CANVAS_RECTS_JS = """
() => Array.from(document.querySelectorAll('canvas')).map(c => {
    const r = c.getBoundingClientRect();
    return {top: r.top, left: r.left, w: Math.round(r.width), h: Math.round(r.height)};
}).filter(r => r.h > 300)
"""

MEASURE_RE = re.compile(r'^[a-zA-Z0-9`~!@#$%^&*()\-_=+\[\]{}|;:\',<.>/?\\"\s]+$')
SENTENCE_END = set("。！？；：」）】》…—")
# canvas 软折行合并阈值：短于此长度的行（词牌/作者名等）不与邻行粘连
SOFT_WRAP_MIN_LEN = 16
# 软阈值：触发更积极的正文越章/切章检查（长章正常翻页也会超过此值）
RUNAWAY_CHAPTER_LINES = 2500
RUNAWAY_CHAPTER_PAGES = 120
# 硬阈值：仅停滞时用于判定「脏缓冲不落盘」；有新内容时绝不因行数重开
HARD_RUNAWAY_CHAPTER_LINES = 12000
HARD_RUNAWAY_CHAPTER_PAGES = 400
# 顶栏跨过「下一章」仍持续灌入新正文时，连续确认后按正文切章（不点目录）
HEADER_MULTI_AHEAD_CONFIRM = 2
# 章名后允许粘连的最长尾巴：词牌/首句（「张志和渔父西塞山前白鹭飞…」）可以，
# 「柳宗元研究本年度论文数量最多…」这类正文提及不行（会被误当成章首而越章）
CHAPTER_START_PREFIX_MAX_TAIL = 24
# 年鉴类正文小节常与前段同行：章名后紧跟署名标记（「…成果量的发展变化□王兆鹏陈小青」）
_BYLINE_MARKERS = "□▢■○●◆◇"
# 印刷目录页：一页里出现这么多「目录章名」且占该页文本行比例达标，视为目录列举页。
# 目录页里的章名只是目录条目，不能当章首切章（否则会一路推进到目录末章，正文全灌末章）。
CATALOG_PAGE_TITLE_HITS = 3
CATALOG_PAGE_TITLE_SHARE = 0.4
# 目录页不会有成句正文；正文行占比高于此值说明是正文页（诗歌页尤其常见）
CATALOG_PAGE_PROSE_MAX_SHARE = 0.6
# 同一目录页反复出现 / 连续跳过过多目录页却毫无进度：判定书末目录页空转。
# 书末常带一册「印刷目录」（封面/书名页/…/后记 的列举页）；读完后翻页键既可能
# 停在原地反复回读同一页，也会在末两页之间来回横跳。此时若继续「整页丢弃」并
# 清零 stale，就会无限空转（历史事故：同一本书连跳 295 页仍不结束）。
CATALOG_PAGE_REPEAT_LIMIT = 3
CATALOG_PAGE_SKIP_LIMIT = 40
# 目录项里不会出现的句末标点：带这些标点的行按正文行算
_PROSE_LINE_MARKS = "。！？；"
# 书内印刷目录页常见标记行（「目录 / 目次 / 总目」独占一行）
_TOC_MARKER_RE = re.compile(r"^(目\s*录|目\s*次|总\s*目|总\s*目\s*录|contents)$", re.I)
# 出现「目录」标记行时，页内只需这么多个目录章名即可判定为目录页
CATALOG_PAGE_MARKER_TITLE_HITS = 2
# 逻辑章已在目录末项、顶栏却仍停在更早章节：连续这么多页即判定越位灌末章
LAST_CHAPTER_BEHIND_LIMIT = 3
# 正文越章允许跳向「书末性质章名」的最大目录距离：超过此值仍出现
# 附录/参考资料/后记这类标题，通常只是当前章内部同名小节的标题，
# 不是真正的书末章，禁止越章跳转（避免几十章正文灌进书末章）。
MAX_OVERRUN_BOOKEND_JUMP = 8
# 标题前缀后若接这些成分，视为正文提及而非新章起始
_NOT_CHAPTER_START_REST = re.compile(
    r"^(的|与|和|在|是|了|也|都|就|还|曾|并|便|则|却|又|已|将|会|能|要|"
    r"把|被|让|从|向|对|比|因|而|但|曾经|这首|早在|不过|与他|便是)"
)


def chapter_text_line_count(blocks) -> int:
    """当前章缓冲中的正文行数。"""
    return sum(1 for b in (blocks or []) if b.get("type") == "text")


def is_soft_runaway_chapter(n_lines: int, page_num: int) -> bool:
    """缓冲偏大：应更积极做正文越章切分，但仍视为可能的正常长章。"""
    return (
        int(n_lines or 0) >= RUNAWAY_CHAPTER_LINES
        or int(page_num or 0) >= RUNAWAY_CHAPTER_PAGES
    )


def is_hard_runaway_chapter(n_lines: int, page_num: int) -> bool:
    """缓冲极大：仅用于停滞时丢弃脏数据，避免污染续传锚点。"""
    return (
        int(n_lines or 0) >= HARD_RUNAWAY_CHAPTER_LINES
        or int(page_num or 0) >= HARD_RUNAWAY_CHAPTER_PAGES
    )


# 本章内长行去重阈值：短行（标点/诗题）允许重复，长行重复多半是翻页空转
CHAPTER_LINE_DEDUPE_MIN_LEN = 12
# 同一章内重复命中已抓页指纹的次数，达到后视为翻页空转
MAX_PAGE_CYCLE_HITS = 6
# 普通章翻页无新内容达到此次数 → 重开会话；末章更短，见 LAST_CHAPTER_STALE_LIMIT
STALE_PAGE_LIMIT = 8
# 目录最后一章：更早收尾，避免书末黑屏空翻页（用户感知「停不下来」）
LAST_CHAPTER_STALE_LIMIT = 3
# 连续抓到 0 字（黑屏/空白页/纯图页）次数：末章达此即结束
LAST_CHAPTER_EMPTY_STREAK = 2
# 近书末纯图页：canvas 无字且无新内容时，少次重试即收尾（避免双页图来回翻）
IMAGE_ONLY_NEAR_END_EMPTY_STREAK = 2
IMAGE_ONLY_NEAR_END_STALE_LIMIT = 3


def chapter_text_line_set(blocks) -> set[str]:
    """从章节缓冲重建已见正文行集合。"""
    out: set[str] = set()
    for b in blocks or []:
        if b.get("type") != "text":
            continue
        t = (b.get("text") or "").strip()
        if t:
            out.add(t)
    return out


def should_skip_chapter_line(text: str, chapter_seen_lines) -> bool:
    """是否因本章已出现过而跳过该行。

    短行可重复（诗词叠句、单字标点等）；达到阈值的长行再去重，
    用来打断「只与上一页去重」导致的跨页循环重灌。
    """
    t = (text or "").strip()
    if not t:
        return True
    if len(t) < CHAPTER_LINE_DEDUPE_MIN_LEN:
        return False
    return t in (chapter_seen_lines or set())


def is_title_like_line(line: str) -> bool:
    """短标题行（词牌、作者小标题、【赏析】等）不应参与软折行粘连。"""
    s = (line or "").strip()
    if not s:
        return False
    if s.startswith("【") and s.endswith("】"):
        return True
    if len(s) <= 10 and not any(ch in SENTENCE_END or ch in "，、,." for ch in s):
        return True
    return False


def should_merge_soft_wrap(prev: str, cur: str) -> bool:
    """是否把 cur 接到 prev 末尾（canvas 软折行）。"""
    if not prev or not cur:
        return False
    if is_title_like_line(prev) or is_title_like_line(cur):
        return False
    if prev[-1] in SENTENCE_END:
        return False
    # 仅当上一行足够长，才更像折行而非独立短行/标题
    return len(prev) >= SOFT_WRAP_MIN_LEN


def is_chapter_start_text(text: str, chapter_title: str) -> bool:
    """判断一行文字是否为下一章起始（目录标题行或标题+词牌粘连）。

    canvas 文本常去掉空格（「沈佺期三首」），目录却带空格（「沈佺期 三首」），
    必须按压缩键匹配，否则会漏切章、日志停在旧章而页面已前进。

    canvas/DOM 偶发插入零宽字符（U+200B 等），例如
    「士与商：\u200b“贱商之子”…」；比较前必须剔除，否则长标题永远无法切章。

    极短标题（≤2 字压缩键，如「云」「雪」「雁」）只允许整行精确/压缩全等，
    禁止前缀命中正文「云破月来花弄影」等，否则会窜到目录后部短章名。
    """
    t = strip_format_chars((text or "").strip())
    title = normalize_catalog_title(chapter_title)
    if not t or not title:
        return False
    if t == title:
        return True
    # 压缩空白后全等
    tk, titlek = compact_title_key(t), compact_title_key(title)
    if tk and titlek and tk == titlek:
        return True
    # canvas 标题可能省略/多带「第N章/第N课」前缀（「雅乐部」vs 目录「第2章 雅乐部」）。
    # 只做整行剥前缀后全等，且两侧编号一致或一侧无编号。
    q_pre, q_rest = split_chapter_ordinal_prefix(t)
    s_pre, s_rest = split_chapter_ordinal_prefix(title)
    q_rest_key = compact_title_key(q_rest)
    s_rest_key = compact_title_key(s_rest)
    if (
        q_rest_key
        and s_rest_key
        and q_rest_key == s_rest_key
        and (not q_pre or not s_pre or q_pre == s_pre)
        and q_pre != s_pre
    ):
        return True
    # 极短标题（云/雪/雁/序/春日 等 ≤2 字）禁止前缀粘连正文
    if not titlek or len(titlek) <= 2:
        return False
    # 前缀：原串或压缩串（标题+词牌/作者粘连）
    if t.startswith(title):
        rest = t[len(title):]
    elif tk.startswith(titlek):
        rest_k = tk[len(titlek):]
        if not rest_k:
            return True
        rest = rest_k
    else:
        return False
    if not rest:
        return True
    if rest[0] in "，、,;；。！？":
        return False
    if _NOT_CHAPTER_START_REST.match(rest):
        return False
    # 章名后只允许词牌/首句这类短粘连；「柳宗元研究本年度论文数量最多…」
    # 这种「章名 + 长正文」是正文提及，不是章首（否则会越章跳过真正的下一章）
    if len(rest) > CHAPTER_START_PREFIX_MAX_TAIL:
        return False
    return True


def is_exact_chapter_title(text: str, chapter_title: str) -> bool:
    """整行是否就是章名本身（忽略空白/零宽字符），不允许任何粘连尾巴。"""
    t = strip_format_chars((text or "").strip())
    title = normalize_catalog_title(chapter_title)
    if not t or not title:
        return False
    if t == title:
        return True
    tk, titlek = compact_title_key(t), compact_title_key(title)
    return bool(tk and titlek and tk == titlek)


# 目录标题的尾部括号：「词牌（首句）」/「作者（五首）」；阅读器正文页只印主名
_TITLE_TAIL_PAREN_RE = re.compile(r"[（(]([^（()）]{1,60})[)）]\s*$")
_TITLE_COUNT_SUFFIX_RE = re.compile(r"^[一二三四五六七八九十百千零两0-9]+首$")
# 首句佐证太短（「（上）」「（一）」这类）易被正文里的常用字误命中，只认 ≥2 字
_TITLE_SUFFIX_MIN_KEY = 2


def split_catalog_title_tail(title: str) -> tuple[str, list[str]]:
    """目录标题 → (主名, 尾部括号内容列表)；没有尾部括号时返回 (标题, [])。

    诗词选集的目录常写「忆王孙（齐云一炬起红烟）」「谢应芳（五首）」，
    还有「清平乐（二首）（山翁归去）」这种连着两个括号的写法；阅读器正文页
    只印主名「忆王孙」「谢应芳」「清平乐」，后面跟副题与正文。
    """
    normalized = normalize_catalog_title(title)
    if not normalized:
        return "", []
    tails: list[str] = []
    base = normalized
    while True:
        m = _TITLE_TAIL_PAREN_RE.search(base)
        if not m:
            break
        head = base[:m.start()].strip()
        if not head:
            break
        tails.insert(0, m.group(1).strip())
        base = head
    if not tails:
        return normalized, []
    return base, tails


def title_base_matches_line(text: str, title: str, following_lines) -> bool:
    """页面只印主名时，能否认成这个目录章首。

    历史事故（明词三百首）：目录全是「词牌（首句）」/「作者（五首）」，正文页只印
    「忆王孙」「谢应芳」。整行等于目录标题的要求永远不成立 → 逻辑章卡在
    「谢应芳（五首）」再不动，一路翻到书末，反复重抓都出不了成品。

    需下列之一成立，避免把同名小令（《念奴娇》有 12 处）切错：
    - 括号里是首数（「五首」）：正文里本就不会出现；
    - 括号里的首句能在紧随其后的几行里找到。
    """
    base, tails = split_catalog_title_tail(title)
    if not base or not tails:
        return False
    t = strip_format_chars((text or "").strip())
    if not t or compact_title_key(t) != compact_title_key(base):
        return False
    lines = [compact_title_key(line) for line in (following_lines or [])]
    confirmed = False
    for tail in tails:
        if _TITLE_COUNT_SUFFIX_RE.fullmatch(tail):
            # 「（五首）」「（二首）」是分组首数，正文里本就不会出现
            confirmed = True
            continue
        key = compact_title_key(tail)
        if len(key) < _TITLE_SUFFIX_MIN_KEY:
            return False
        if not any(key in line for line in lines):
            # 首句对不上：可能是同名小令（《念奴娇》本书有 12 处），不能切
            return False
        confirmed = True
    return confirmed


def split_blocks_at_chapter_start(blocks, chapter_title: str, *, exact: bool = False):
    """在 blocks 中按 chapter_title 章首切分为 (before, after)。

    after 为空表示未找到章首；before 可能为空（整页已属新章）。

    长标题在 canvas 上常被拆成多行，例如：
      「士与商：“贱商之子”」+「李白与唐代政经制度…」
    单行匹配会漏切；因此还会拼接后续若干文本块再判定章首。
    """
    title = normalize_catalog_title(chapter_title)
    if not title or not blocks:
        return list(blocks or []), []
    n = len(blocks)
    titlek = compact_title_key(title)
    max_join = 8 if titlek and len(titlek) >= 8 else 4
    for i in range(n):
        if blocks[i].get("type") != "text":
            continue
        # 主名之后的文本行：正文页只印主名时要靠首句佐证，见 title_base_matches_line
        following: list[str] = []
        for b in blocks[i + 1:]:
            if b.get("type") != "text":
                continue
            piece = strip_format_chars((b.get("text") or "").strip())
            if piece:
                following.append(piece)
            if len(following) >= 6:
                break
        joined = ""
        for j in range(i, min(n, i + max_join)):
            b = blocks[j]
            if b.get("type") != "text":
                if joined:
                    break
                continue
            piece = strip_format_chars((b.get("text") or "").strip())
            if not piece:
                continue
            joined = piece if not joined else (joined + piece)
            matched = (
                is_exact_chapter_title(joined, title)
                if exact
                else is_chapter_start_text(joined, title)
            )
            # 「主名 + 尾括号」两路都要认：正常切章（exact=False）和越章救援
            # （exact=True，阅读器跳页漏章时用）都会碰到「忆王孙」/「杨基」
            # 这类只印主名的正文行；不认就会一路翻到书末也切不开。
            if not matched:
                matched = title_base_matches_line(joined, title, following)
            if matched:
                return blocks[:i], blocks[i:]
            jk = compact_title_key(joined)
            # 已比标题长仍不是章首前缀，停止向后拼
            if jk and titlek and len(jk) > len(titlek) + 24:
                if not jk.startswith(titlek):
                    break
    if not exact:
        inline = split_block_at_inline_byline_title(blocks, title)
        if inline is not None:
            return inline
    return list(blocks), []


def split_block_at_inline_byline_title(blocks, chapter_title: str):
    """章名夹在段落中间、且其后紧跟署名标记时，从该处切开。

    年鉴/文集里的小节标题常与前一段落在同一 canvas 行（还可能夹着插图），例如
    「…所呈现的形象。20世纪下半叶台湾唐代文学研究成果量[图]的发展变化□王兆鹏陈小青…」。
    这类小节靠行首匹配永远切不开，只能按「章名 + 署名标记」就地下刀。
    """
    title = normalize_catalog_title(chapter_title)
    if not title:
        return None
    needles = [title]
    titlek = compact_title_key(title)
    if titlek and titlek != title:
        needles.append(titlek)
    items = list(blocks or [])
    for i, block in enumerate(items):
        if block.get("type") != "text":
            continue
        # 章名可能被插图切成两块，因此拼接时跳过非文本块（图片等）
        joined = ""
        spans: list[tuple[int, int, int]] = []
        for j in range(i, min(len(items), i + 8)):
            piece = (
                strip_format_chars((items[j].get("text") or "").strip())
                if items[j].get("type") == "text"
                else ""
            )
            if not piece:
                continue
            spans.append((j, len(joined), len(piece)))
            joined += piece
            if len(joined) > 200:
                break
        if not joined:
            continue
        for needle in needles:
            for marker in _BYLINE_MARKERS:
                pos = joined.find(needle + marker)
                if pos <= 0:
                    continue
                for block_index, start, length in spans:
                    if not (start <= pos < start + length):
                        continue
                    head = joined[start:pos].strip()
                    tail = joined[pos:start + length].strip()
                    if not tail:
                        break
                    before = list(items[:block_index])
                    if head:
                        before.append({**items[block_index], "text": head})
                    after = [
                        {**items[block_index], "text": tail},
                        *list(items[block_index + 1:]),
                    ]
                    return before, after
    return None


def _page_text_lines(blocks) -> list[str]:
    """当前页的文本行（去空白，保序）。"""
    out: list[str] = []
    for block in blocks or []:
        if block.get("type") != "text":
            continue
        line = strip_format_chars((block.get("text") or "").strip())
        if line:
            out.append(line)
    return out


def catalog_page_title_hits(blocks, catalog_titles) -> list[str]:
    """本页以「整行/整行拼接」形式出现的目录章名（保序去重）。

    只认「整行（或 canvas 折行拼接后）恰好等于目录项」的行：
    目录页的条目正是这个形态，而正文行首顺带带出章名（如「舟中晓望正文注释」
    或索引条目「《刘禹锡新论》刘青海著」）不会被算成目录条目。
    """
    keyed: dict[str, str] = {}
    for raw in catalog_titles or []:
        title = normalize_catalog_title(raw)
        key = compact_title_key(title)
        if not key or key in keyed:
            continue
        keyed[key] = title
    if not keyed:
        return []
    max_key_len = max(len(key) for key in keyed)
    lines = [compact_title_key(line) for line in _page_text_lines(blocks)]
    hits: list[str] = []
    seen: set[str] = set()
    for i in range(len(lines)):
        joined = ""
        for j in range(i, min(len(lines), i + 4)):
            joined += lines[j]
            if not joined:
                break
            if len(joined) > max_key_len:
                break
            if joined in keyed and joined not in seen:
                seen.add(joined)
                hits.append(keyed[joined])
                break
    return hits


def _line_is_catalog_title(line: str, catalog_titles) -> bool:
    """整行（压缩空白后）是否等于某个目录章名。"""
    key = compact_title_key(line)
    if not key:
        return False
    for raw in catalog_titles or []:
        if key == compact_title_key(raw):
            return True
    return False


def _page_catalog_stats(blocks, catalog_titles) -> tuple[int, int, int]:
    """(命中的目录章名数, 本页文本行数, 带句末标点的正文行数)。"""
    lines = _page_text_lines(blocks)
    hits = catalog_page_title_hits(blocks, catalog_titles)
    prose = sum(1 for line in lines if any(ch in _PROSE_LINE_MARKS for ch in line))
    return len(hits), len(lines), prose


def _split_blocks_by_canvas(blocks) -> list[list[dict]]:
    """按 canvas 把块分组（无 page 标记时整组回退）。"""
    groups: dict[int, list[dict]] = {}
    untagged: list[dict] = []
    for b in blocks or []:
        tag = b.get("page")
        try:
            tag_v = int(tag) if tag is not None else None
        except (TypeError, ValueError):
            tag_v = None
        if tag_v is None:
            untagged.append(b)
        else:
            groups.setdefault(tag_v, []).append(b)
    if not groups:
        return [list(blocks or [])] if blocks else []
    out = [groups[k] for k in sorted(groups)]
    if untagged:
        out.append(untagged)
    return out


def _looks_like_catalog_page_group(blocks, catalog_titles) -> bool:
    """单个 canvas 的文本是否基本都是目录章名。"""
    if not blocks or not catalog_titles:
        return False
    hits, lines, prose = _page_catalog_stats(blocks, catalog_titles)
    # 页面上出现「目录」标记行，且页内已有多个目录章名：印刷目录页
    # （这类页面常把每卷的品目拼成长行，章名占比不高，光看占比会漏判）
    if hits >= CATALOG_PAGE_MARKER_TITLE_HITS and any(
        _TOC_MARKER_RE.match(line) for line in _page_text_lines(blocks)
    ):
        return True
    if lines < CATALOG_PAGE_TITLE_HITS or hits < CATALOG_PAGE_TITLE_HITS:
        return False
    if hits / lines < CATALOG_PAGE_TITLE_SHARE:
        return False
    return not prose or prose / lines <= CATALOG_PAGE_PROSE_MAX_SHARE


def looks_like_catalog_page(blocks, catalog_titles) -> bool:
    """整页基本都是目录章名 → 判定为书内印刷目录页。

    双页布局下一屏含左右两页：只要**其中一页**是目录列举（如右页是本章目录，
    左页是上一章收尾正文），该页的章名就不能当章首切章。按整屏合并统计会
    被另一页的正文摊薄（3 个章名 / 16 行 = 19% < 40% 阈值）而漏判——
    历史事故：迦陵说词讲稿每个「章」开头的本章目录页没被识别，目录条目
    逐个被当成章首，前一讲全变成只有标题的空壳，整章正文灌进最后一讲。
    """
    if not blocks or not catalog_titles:
        return False
    for group in _split_blocks_by_canvas(blocks):
        if _looks_like_catalog_page_group(group, catalog_titles):
            return True
    return False


def catalog_page_content_blocks(blocks, catalog_titles) -> list[dict]:
    """去掉「目录列举」那一页的块，保留同屏其它页的正文块。

    双页布局里常见「左页上一章收尾 + 右页本章目录」，整页丢弃会把同屏的
    正文一起扔掉。单页/无 canvas 标记时返回空列表，调用方按整页丢弃处理。
    """
    if not blocks or not catalog_titles:
        return []
    groups = _split_blocks_by_canvas(blocks)
    if len(groups) <= 1:
        return []
    kept: list[dict] = []
    for group in groups:
        if _looks_like_catalog_page_group(group, catalog_titles):
            continue
        kept.extend(group)
    return kept


def chapter_start_lacks_body_evidence(
    blocks, chapter_title: str, catalog_titles
) -> bool:
    """命中章首后紧邻的下一行又是目录章名 → 目录列举，缺少正文佐证。

    真正的章首后面跟的是正文；目录页里章名是挨着排的。仅在整页章名占比
    达标时生效，避免正文页里「章名 + 下一章名」的正常起始被误判。
    """
    if not blocks or not catalog_titles:
        return False
    hits, lines, _prose = _page_catalog_stats(blocks, catalog_titles)
    if lines < CATALOG_PAGE_TITLE_HITS or hits < CATALOG_PAGE_TITLE_HITS:
        return False
    if hits / lines < CATALOG_PAGE_TITLE_SHARE:
        return False
    title_key = compact_title_key(chapter_title)
    if not title_key:
        return False
    text_lines = _page_text_lines(blocks)
    for i, line in enumerate(text_lines):
        key = compact_title_key(line)
        if not key:
            continue
        if key != title_key and not (
            len(title_key) > 2 and key.startswith(title_key)
        ):
            continue
        if not is_chapter_start_text(line, chapter_title):
            continue
        nxt = text_lines[i + 1].strip() if i + 1 < len(text_lines) else ""
        return bool(nxt) and _line_is_catalog_title(nxt, catalog_titles)
    return False


def blocks_are_catalog_page(blocks, catalog_titles) -> bool:
    """当前页是否为「目录列举页」：页内章名不能当作章首切章。"""
    return looks_like_catalog_page(blocks, catalog_titles)


def note_catalog_page_seen(seen_counts: dict, fingerprint: str) -> int:
    """记录一次「整页被判为目录页」，返回该页指纹累计出现次数。"""
    if not fingerprint:
        return 0
    seen_counts[fingerprint] = int(seen_counts.get(fingerprint, 0)) + 1
    return seen_counts[fingerprint]


def is_catalog_page_runaway(*, repeat_hits: int, skip_streak: int) -> bool:
    """目录页反复出现 / 连续跳过过多且毫无进度 → 书末印刷目录页空转。

    命中后必须停止「整页丢弃 + 清零 stale」，改按本页无新内容处理，
    交给停滞/文末收尾逻辑结束全书，否则会在书末无限空转。
    """
    return (
        int(repeat_hits or 0) >= CATALOG_PAGE_REPEAT_LIMIT
        or int(skip_streak or 0) >= CATALOG_PAGE_SKIP_LIMIT
    )


# 目录项 textContent 偶发粘上阅读进度，如「王国维当前读到 99%」
_CATALOG_PROGRESS_RE = re.compile(
    r"(当前读到|已读到|读到)\s*\d+\s*%?\s*$"
)
_CATALOG_PERCENT_RE = re.compile(r"\s*\d+\s*%\s*$")
# canvas/DOM 偶发插入的格式字符；不剔除会导致长章名切章/校验失败
_FORMAT_CHARS_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u2060]")


def strip_format_chars(text: str) -> str:
    """去掉零宽空格等格式字符。"""
    if not text:
        return ""
    return _FORMAT_CHARS_RE.sub("", text)


def normalize_catalog_title(text: str) -> str:
    """清洗目录/顶栏章名：去进度文案、零宽字符与首尾空白。"""
    s = strip_format_chars((text or "").strip())
    if not s:
        return ""
    s = _CATALOG_PROGRESS_RE.sub("", s).strip()
    s = _CATALOG_PERCENT_RE.sub("", s).strip()
    s = strip_format_chars(s).strip()
    # 仅剩 # 之类无意义标记时视为空
    if s in {"#", "·", "-", "—"}:
        return ""
    return s


def compact_title_key(text: str) -> str:
    """用于标题比对的压缩键：去空白/零宽字符，降低「沈佺期 三首」vs「沈佺期三首」漏切。"""
    s = normalize_catalog_title(text)
    if not s:
        return ""
    return re.sub(r"\s+", "", s)


# 章序前缀：目录「第2章 雅乐部 / 第一课 概 论」与 canvas/顶栏「雅乐部 / 第一课概论」
# 互相对不齐时，按前缀剥掉后再比，否则 current 定位失败会让整段断章逻辑失明。
# 「第2章」的「章」后常带空格，逐字无空格两种情况都要能剥。
_CHAPTER_ORDINAL_PREFIX_RE = re.compile(
    r"^第\s*[0-9０-９一二三四五六七八九十百千两]+\s*[章节课回篇部卷辑集]"
)


def split_chapter_ordinal_prefix(text: str) -> tuple[str, str]:
    """把「第N章/第N课…」前缀与剩余标题拆开；无前缀时剩余即原文。"""
    s = normalize_catalog_title(text or "")
    if not s:
        return "", ""
    m = _CHAPTER_ORDINAL_PREFIX_RE.match(s)
    if not m:
        return "", s
    return m.group(0), s[m.end():].strip()


def clean_catalog_titles(titles) -> list[str]:
    """清洗目录列表：去进度污染、去空、保序。

    **不按标题去重**：目录里同名章是常态而不是噪声——全宋词真实目录 17305 项
    里有 5007 项与前面某章同名（「浣溪沙」出现 178 次、「菩萨蛮」143 次），
    李纾诗全集两组乐章都有「迎神/迎俎/亚献终献/送神」。按标题去重会让续传、
    补漏把这些真章当成已抓过而静默跳过，成品悄悄少章。
    重复渲染由 `scrape_catalog_titles` 按条目位置去重解决（见
    `merge_catalog_harvest`）。
    """
    out: list[str] = []
    for raw in titles or []:
        title = normalize_catalog_title(str(raw or ""))
        if not title:
            continue
        out.append(title)
    return out


# 目录条目位置容差（像素）：同一项多次 harvest 的偏移抖动不超过这个范围
CATALOG_POSITION_JITTER = 2


def merge_catalog_harvest(rows, positions: dict) -> None:
    """把一次目录 harvest 并入「条目位置 → 章名」表（就地更新）。

    目录面板是**全量渲染**（全宋词 17305 项一次全在 DOM 里，行高固定 54px），
    每个条目在滚动内容里的偏移固定，所以位置就是条目的身份：

    - 滚动/重复 harvest 拿到的同一项 → 位置相同 → 合并掉，不产生重复项；
    - 真的重名章（全宋词 5007 项、李纾诗全集「迎神/迎俎」等）→ 位置不同 →
      两个都留下，不会被「按标题去重」吞掉。

    rows 为 `[{pos, title}]`（见 `CATALOG_HARVEST_JS`）；位置抖动按
    `CATALOG_POSITION_JITTER` 容差合并。
    """
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        try:
            pos = int(row.get("pos"))
        except (TypeError, ValueError):
            continue
        title = normalize_catalog_title(str(row.get("title") or ""))
        if not title:
            continue
        jitter = range(pos - CATALOG_POSITION_JITTER, pos + CATALOG_POSITION_JITTER + 1)
        if any(probe in positions for probe in jitter):
            continue
        positions[pos] = title


def dedupe_catalog_titles(titles) -> list[str]:
    """按标题保序去重（旧式视图）。

    目录里同名章是真实的，但会话里大量**按标题**的旧启发式（下一章、末章判定、
    正文越章切分）都假定章名唯一——喂进同名项会互相打转（实测：李纾诗全集
    重导时「正文越章：逻辑「迎神」→「迎神」」空转）。所以位置类判断用完整目录
    （`catalog_positions`），旧启发式继续用这份去重视图。
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in titles or []:
        title = normalize_catalog_title(str(raw or ""))
        if not title or title in seen:
            continue
        seen.add(title)
        out.append(title)
    return out


# 目录里「整段重复前文」的后段：双语/双栏选集常见——前半「译文」卷把 81 篇逐章排
# 一遍，后半「原文」卷用同一批篇名再排一遍（《苏东坡说：苏东坡诗文中的故事》
# 168 项 = 前 86 项 + 重排的 81 项）。后段至少这么多行才当整段重复处理，避免把
# 书末恰好同名的两三项（词牌重复的曲选、后记的小节）误当新卷。
REPEAT_SECTION_MIN_ROWS = 3
# 后段还得盖住前文大部分章名，才算「整卷重排」。只要求「后面剩下的行都见过」
# 会误伤每章都重复小节名的书：万寿寺走到「第八章」时，后面只剩「一/二/三」，
# 这三条前文都出现过，于是第八章被当成后卷起点裁掉，第七章变成目录末项，
# 顶栏再显示「一」就被「越位灌末章」防护判成失同步，连着重开 7 次后失败。
REPEAT_SECTION_MIN_COVERAGE = 0.6
# 父章下面反复出现的小节序号（「一/二/三」「1/2/3」「01/02」）。会话按标题去重
# 时会把它们并进父章；续传若仍跳到这些序号上，会退回前文的同名项。
_ENUMERATOR_TITLE_RE = re.compile(
    r"^(?:[0-9]{1,3}|[一二三四五六七八九十]+)$"
)
# 同一序号至少出现这么多次，才当「每章重复的小节」而不是独立成章的「一」「二」
MERGED_ENUMERATOR_MIN_OCCURRENCES = 3
# 父章之后、下一本新章之前，允许跳过的小节序号行数
MERGED_ENUMERATOR_LOOKAHEAD = 12


def repeat_section_start(catalog_titles, *, min_rows=REPEAT_SECTION_MIN_ROWS):
    """目录里「整段重复前文」的后段起点下标；没有这样的后段返回 None。

    下标 p 之后的全部项都能在 p 之前找到同名项、不少于 min_rows 项，并且这些
    项盖住前文大部分章名时，p 就是后段起点。p 本身通常是新的卷名（「原文」），
    其后是同名重排的篇名。只剩几条已经见过的小节名（万寿寺的「一/二/三」）
    不算整段重复。
    同名判定用 `chapter_title_match_key`（与续传对齐同一口径）。
    """
    titles = list(catalog_titles or [])
    if len(titles) < min_rows + 1:
        return None
    keys = [chapter_title_match_key(t) for t in titles]
    seen: set[str] = set()
    for p, key in enumerate(keys):
        rest = keys[p + 1 :]
        if (
            key
            and len(rest) >= min_rows
            and all(k in seen for k in rest)
            and repeat_suffix_covers_prefix(keys[:p], rest)
        ):
            return p
        if key:
            seen.add(key)
    return None


def repeat_suffix_covers_prefix(prefix_keys, rest_keys, *, min_coverage=None) -> bool:
    """后段是否在重排前文的大部分章名，而不只是几条反复出现的小节名。"""
    if min_coverage is None:
        min_coverage = REPEAT_SECTION_MIN_COVERAGE
    prefix = {k for k in (prefix_keys or []) if k}
    if not prefix:
        return False
    rest = {k for k in (rest_keys or []) if k}
    if not rest:
        return False
    return len(prefix & rest) / len(prefix) >= float(min_coverage)


def is_enumerator_subsection_title(title: str) -> bool:
    """是否为「一 / 3 / 01」这种纯序号小节名。"""
    t = normalize_catalog_title(title)
    return bool(t) and bool(_ENUMERATOR_TITLE_RE.match(t))


def _catalog_title_counts(catalog_titles) -> dict[str, int]:
    counts: dict[str, int] = {}
    for raw in catalog_titles or []:
        key = chapter_title_match_key(raw)
        if not key:
            continue
        counts[key] = counts.get(key, 0) + 1
    return counts


def is_repeated_enumerator_title(title: str, counts) -> bool:
    """目录里反复出现的序号小节（并进父章），不是只出现一两次的独立章。"""
    if not is_enumerator_subsection_title(title):
        return False
    key = chapter_title_match_key(title)
    if not key:
        return False
    return int((counts or {}).get(key, 0)) >= MERGED_ENUMERATOR_MIN_OCCURRENCES


def next_catalog_index_after_progress(catalog_titles, progress_idx):
    """进度之后该续传的目录下标；已经到末尾则返回 None。

    默认就是下一项。若下一项起是一串「每章都有的序号小节」，而短窗口内接着
    一个没出现过的新章名，则跳到那个新章：这些序号在会话里已经并进父章，
    再跳回去只会命中前文的同名项。窗口里看不到新章名（一长串同名词牌）时不跳。
    """
    titles = list(catalog_titles or [])
    try:
        pos = int(progress_idx)
    except (TypeError, ValueError):
        return None
    start = pos + 1
    if start < 0 or start >= len(titles):
        return None
    counts = _catalog_title_counts(titles)
    keys = [chapter_title_match_key(t) for t in titles]
    seen = {k for k in keys[:start] if k}
    limit = min(len(titles), start + MERGED_ENUMERATOR_LOOKAHEAD)
    new_at = None
    for i in range(start, limit):
        key = keys[i]
        if key and key not in seen:
            new_at = i
            break
    if new_at is None or new_at == start:
        return start
    for i in range(start, new_at):
        if keys[i] not in seen or not is_repeated_enumerator_title(titles[i], counts):
            return start
    return new_at


def rest_is_merged_enumerator_tail(catalog_titles, progress_idx) -> bool:
    """进度之后是否只剩已并进父章的重复序号小节。

    万寿寺目录在「第八章」后还有「一/二/三」。正文已经随第八章落盘，
    不能再把这三条当成未导出的正文章，否则全书永远收不了尾。
    """
    titles = list(catalog_titles or [])
    try:
        pos = int(progress_idx)
    except (TypeError, ValueError):
        return False
    if pos < 0 or pos + 1 >= len(titles):
        return False
    counts = _catalog_title_counts(titles)
    keys = [chapter_title_match_key(t) for t in titles]
    seen = {k for k in keys[: pos + 1] if k}
    for title, key in zip(titles[pos + 1 :], keys[pos + 1 :]):
        if not key or key not in seen:
            return False
        if not is_repeated_enumerator_title(title, counts):
            return False
    return True


def session_anchor_index(md_dir, catalog_positions):
    """本会话要续传的那一章在**完整目录**里的序号（从头导出时为 0）。

    给 `session_catalog_view` 选段用：磁盘进度之后的下一章落在后段里，视图就取后段。
    """
    if not catalog_positions:
        return 0
    pair = disk_next_catalog_target(md_dir, catalog_positions)
    if pair:
        return pair[0]
    progress = disk_catalog_progress(md_dir, catalog_positions)
    if progress:
        return progress[0] + 1
    return 0


def session_catalog_view(catalog_positions, anchor_idx=0):
    """会话里按标题的旧启发式用的目录视图（标题必须唯一，见 `dedupe_catalog_titles`）。

    目录分成「主段 + 整段重复前文的后段」时（`repeat_section_start`），按标题去重会
    把后段整段吞掉：《苏东坡说：苏东坡诗文中的故事》的「原文」于是被当成目录末项，
    「越位灌末章」防护与末章收尾把正常翻页判成「章节失同步」，重开 7 次后
    RuntimeError；正文里也找不到「后面的章名」，照旧启发式只会把后段整段灌进单章。
    这里按**锚点所在段落**取视图：

    - 锚点落在后段 → 视图 = 后段（段内标题唯一，旧启发式照常工作，末章判定落在段末）；
    - 锚点落在主段 → 视图 = 主段（后段卷名不再被当成「下一章」，主段末尾正常收尾）；
    - 没有后段、或后段标题不唯一（词牌大量重复的曲选）→ 保持原有去重视图。
    """
    positions = list(catalog_positions or [])
    if not positions:
        return []
    start = repeat_section_start(positions)
    if start:
        try:
            anchor = int(anchor_idx or 0)
        except (TypeError, ValueError):
            anchor = 0
        if anchor >= start:
            section = positions[start:]
            if len({chapter_title_match_key(t) for t in section}) == len(section):
                return section
        else:
            return dedupe_catalog_titles(positions[:start])
    return dedupe_catalog_titles(positions)


def catalog_title_occurrences(catalog_titles, title: str) -> int:
    """目录里同名项的个数。

    大于 1 时**不能**按标题跳转——按标题只会命中第一个同名项（两组乐章都有
    「迎神/送神」，全宋词「浣溪沙」出现 178 次），跳到别的章去了。
    """
    key = compact_title_key(normalize_catalog_title(title))
    if not key:
        return 0
    return sum(1 for t in (catalog_titles or []) if compact_title_key(t) == key)


def catalog_index(catalog_titles, title: str):
    """在目录中定位章名；支持清洗后的模糊相等。找不到返回 None。"""
    if not catalog_titles:
        return None
    raw = (title or "").strip()
    norm = normalize_catalog_title(raw)
    if not raw and not norm:
        return None
    # 精确
    try:
        return list(catalog_titles).index(raw)
    except ValueError:
        pass
    if norm:
        try:
            return list(catalog_titles).index(norm)
        except ValueError:
            pass
        nk = compact_title_key(norm)
        # 先只做压缩全等，避免短名「春日」误命中「春日京中有怀」
        for i, c in enumerate(catalog_titles):
            cn = normalize_catalog_title(c)
            if not cn:
                continue
            if cn == norm:
                return i
            if nk and compact_title_key(cn) == nk:
                return i
        # 「第2章 雅乐部」vs「雅乐部」（或反向）：剥掉章序前缀后整串相等。
        # 顺序编号必须一致或一侧没有编号，避免「第1节 x」误配「第2节 x」。
        q_pre, q_rest = split_chapter_ordinal_prefix(norm)
        if q_rest:
            q_rest_key = compact_title_key(q_rest)
            for i, c in enumerate(catalog_titles):
                c_norm = normalize_catalog_title(c)
                if not c_norm:
                    continue
                c_pre, c_rest = split_chapter_ordinal_prefix(c_norm)
                c_rest_key = compact_title_key(c_rest)
                if not c_rest_key or c_rest_key != q_rest_key:
                    continue
                if q_pre and c_pre and q_pre != c_pre:
                    continue
                if q_pre != c_pre or q_rest != c_norm:
                    return i
        # 顶栏偶发更短/更长：仅当较短方≥4 且是较长方前缀/包含时放宽
        if nk and len(nk) >= 4:
            for i, c in enumerate(catalog_titles):
                cn = normalize_catalog_title(c)
                if not cn:
                    continue
                ck = compact_title_key(cn)
                if not ck or len(ck) < 4:
                    continue
                shorter, longer = (nk, ck) if len(nk) <= len(ck) else (ck, nk)
                if longer.startswith(shorter) and abs(len(nk) - len(ck)) <= 8:
                    return i
                if shorter in longer and abs(len(nk) - len(ck)) <= 4 and len(shorter) >= 6:
                    return i
        # 顶栏常见「书名 + 空格 + 章名」整串：取最长命中的目录项
        if nk and len(nk) >= 4:
            best_i, best_len = None, 0
            for i, c in enumerate(catalog_titles):
                cn = normalize_catalog_title(c)
                if not cn:
                    continue
                ck = compact_title_key(cn)
                if not ck or len(ck) < 4:
                    continue
                if nk == ck or nk.endswith(ck) or (len(ck) >= 6 and ck in nk):
                    if len(ck) > best_len:
                        best_i, best_len = i, len(ck)
            if best_i is not None:
                return best_i
    return None


def next_catalog_title(catalog_titles, current_title: str):
    """返回目录中 current_title 的下一章标题；找不到则 None。"""
    if not catalog_titles:
        return None
    idx = catalog_index(catalog_titles, current_title)
    if idx is None:
        return None
    if idx + 1 >= len(catalog_titles):
        return None
    return catalog_titles[idx + 1]


def is_last_catalog_chapter(current_title: str, catalog_titles) -> bool:
    """当前章是否为目录最后一项。"""
    if not catalog_titles:
        return False
    idx = catalog_index(catalog_titles, current_title)
    return idx is not None and idx == len(catalog_titles) - 1


def last_chapter_overrun_evidence(
    blocks, catalog_titles, current_title: str, header_title: str
) -> bool:
    """逻辑章已到目录末项、读者却仍停在更早章节的越位证据。

    此时继续翻页会把整本书的正文灌进「末章」（历史事故：末章 37 万字装全书）。
    判定要求正文里确实还停着更早的章首，避免把「末章顶栏显示卷/节名」误判成越位。
    """
    if not blocks or not catalog_titles or not header_title:
        return False
    if not is_last_catalog_chapter(current_title, catalog_titles):
        return False
    delta = catalog_index_delta(catalog_titles, current_title, header_title)
    if delta is None or delta >= 0:
        return False
    cur_idx = catalog_index(catalog_titles, current_title)
    nxt = next_catalog_title(catalog_titles, header_title)
    if not nxt:
        return False
    nxt_idx = catalog_index(catalog_titles, nxt)
    if cur_idx is None or nxt_idx is None or nxt_idx >= cur_idx:
        return False
    _before, after = split_blocks_at_chapter_start(blocks, nxt)
    return bool(after)


# 文末性质标题：书末附录/后记等；卡住时按全书完成收尾，避免无限重开
_END_MATTER_TITLE_RE = re.compile(
    r"^(附录|后记|补记|跋|编后记|再版后记|译后记|修订后记|结语|尾声|"
    r"致谢|鸣谢|参考文献|参考书目|参考资料|索引|出版后记)"
)

# 目录里常见的无正文装饰项：通常不可点跳/无抓取价值，仅剩它们时视为全书完成
# 「文前/文后/文前1/文后2」等为微信读书常见书衣装饰项
_NON_CONTENT_CATALOG_TITLE_RE = re.compile(
    r"^(封底|封面|扉页|版权页|版权信息|书名页|出版信息|版本说明|"
    r"空白页|勒口|腰封|插图|彩插|图版|图录|广告页|"
    r"前折页|后折页|前环衬|后环衬|环衬|衬页|"
    r"文前\d*|文后\d*)"
    r"([：:\s].*)?$"
)


def is_end_matter_title(title: str) -> bool:
    """是否为文末性质章名（附录/后记/跋/致谢等）。"""
    t = normalize_catalog_title(title)
    if not t:
        return False
    if _END_MATTER_TITLE_RE.match(t):
        return True
    # 「附录一」「附录 A」「附录：xxx」等
    return t.startswith("附录")


def is_non_content_catalog_title(title: str) -> bool:
    """是否为封面/封底/版权页等无正文目录项。"""
    t = normalize_catalog_title(title)
    if not t:
        return False
    return bool(_NON_CONTENT_CATALOG_TITLE_RE.match(t))


def content_catalog_titles(catalog_titles) -> list[str]:
    """目录里的正文项（去掉封面/版权页等无正文项），顺序不变。"""
    return [t for t in (catalog_titles or []) if not is_non_content_catalog_title(t)]


def chapter_progress_label(idx, total_chapters) -> str:
    """日志用章进度标签 `17/99`；总章数未知（无目录）时退化为 `17`。"""
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return "?"
    try:
        total_chapters = int(total_chapters or 0)
    except (TypeError, ValueError):
        total_chapters = 0
    if total_chapters <= 0:
        return f"{idx}"
    return f"{idx}/{total_chapters}"


# 近书末：阅读进度很高且连续失败时按完成收尾，避免目录/空章死循环
NEAR_END_PROGRESS_PERCENT = 99
NEAR_END_FAIL_LIMIT = 3

_PROGRESS_PERCENT_RE = re.compile(
    r"(?:当前读到|已读到|读到)\s*(\d{1,3})\s*%"
)
_BARE_PERCENT_RE = re.compile(r"(?<!\d)(\d{1,3})\s*%")


def parse_reader_progress_percent(text: str):
    """从文本解析全书阅读进度百分比；无效返回 None。"""
    s = str(text or "")
    if not s:
        return None
    m = _PROGRESS_PERCENT_RE.search(s)
    if not m:
        m = _BARE_PERCENT_RE.search(s)
    if not m:
        return None
    try:
        pct = int(m.group(1))
    except (TypeError, ValueError):
        return None
    if 0 <= pct <= 100:
        return pct
    return None


def catalog_titles_after(catalog_titles, current_title) -> list[str]:
    """返回 current_title 之后的目录项；找不到当前章时返回 []。"""
    if not catalog_titles:
        return []
    idx = catalog_index(catalog_titles, current_title)
    if idx is None:
        return []
    return list(catalog_titles[idx + 1 :])


def is_export_complete_after(last_title: str, catalog_titles) -> bool:
    """已导出 last_title 后，是否没有更多需要抓取的目录章。

    目录末项算完成；其后仅剩封底/封面/版权页等无正文项也算完成。
    """
    if not last_title or not catalog_titles:
        return False
    if is_last_catalog_chapter(last_title, catalog_titles):
        return True
    rest = catalog_titles_after(catalog_titles, last_title)
    if not rest:
        return False
    return all(is_non_content_catalog_title(t) for t in rest)


# 续传保护：output/<id> 里的章产物可能来自出错的历史运行（正文被并进单一章）。
# 这类产物一旦被当成「已完成」，重跑会直接把它拼成 JSON——不打开阅读器、也不报错。
# 判定前先核对磁盘产物与目录是否对得上，对不上就中止，别静默写坏数据。
RESUME_MISSING_TITLE_MIN = 3
RESUME_MISSING_TITLE_RATIO = 0.3
RESUME_MERGED_TITLE_MIN = 2
# 最大章占全书字节达到此比例才拿它的正文当「章被合并」的证据
RESUME_DOMINANT_CHAPTER_SHARE = 0.3
# 目录/索引类章节逐行罗列篇名，它正文里的标题不能当合并证据
_INDEX_LIKE_CHAPTER_RE = re.compile(r"目录|总目|目次|索引|篇目|书目|参考文献")
# 结构性标题（卷/部/辑/编）：正文里常挂在相邻章首尾，本就不单独成章，不算缺章
_SECTION_LIKE_CATALOG_TITLE_RE = re.compile(
    r"^(?:第?\s*[一二三四五六七八九十百千零〇0-9]+\s*[卷部辑编]"
    r"|[上下中]\s*[卷编部]"
    r"|卷\s*[一二三四五六七八九十百千0-9]*)"
)
# 标题行都很短，超长的行不可能是章标题
_TITLE_LINE_MAX_LEN = 60


def _md_chapter_title(md_path: str, raw_dir: str) -> str:
    """读单个章文件标题：优先 raw meta，其次 md 首行。"""
    base = os.path.basename(md_path)
    raw_path = os.path.join(raw_dir, base[:-3] + ".json" if base.endswith(".md") else base)
    if os.path.isfile(raw_path):
        try:
            with open(raw_path, encoding="utf-8") as rf:
                title = normalize_catalog_title(str(json.load(rf).get("title") or ""))
        except Exception:
            title = ""
        if title:
            return title
    try:
        with open(md_path, encoding="utf-8") as f:
            line = f.readline().strip()
    except OSError:
        return ""
    return normalize_catalog_title(line.lstrip("#").strip())


def disk_chapter_titles(md_dir) -> list[str]:
    """按编号顺序读回已落盘章标题。"""
    if not md_dir or not os.path.isdir(md_dir):
        return []
    raw_dir = os.path.join(os.path.dirname(md_dir), "raw")
    titles: list[str] = []
    for fn in list_chapter_files(md_dir):
        title = _md_chapter_title(os.path.join(md_dir, fn), raw_dir)
        if title:
            titles.append(title)
    return titles


def chapter_file_number(name: str) -> int:
    """章文件名（`0007.md`）→ 章号；非纯数字名返回 -1（排在正常章之前）。"""
    base = name[:-3] if name.endswith(".md") else name
    try:
        return int(base)
    except ValueError:
        return -1


def list_chapter_files(md_dir) -> list[str]:
    """按章号数值升序列出 `.md` 章文件。

    章号只补零到 4 位，超过 9999 章的书会出现 5 位名（`10000.md`）。
    字典序会把 `10000.md` 排到 `1001.md` 前面，于是「最后一章」被认成
    `9999.md`：续传锚点回退到书中部、目录对齐整段错位（历史事故：全宋词
    12260 章被判成 9999 章，续传从目录 10039 项起把全书回放一遍）。
    """
    if not md_dir or not os.path.isdir(md_dir):
        return []
    return sorted(
        (f for f in os.listdir(md_dir) if f.endswith(".md")),
        key=chapter_file_number,
    )


# 回退重抓比对用的压缩：去空白/零宽字符/缺字占位符（□ 之类渲染差异不算改动）
_REPEAT_IGNORE_CHARS_RE = re.compile(
    r"[\s\u3000\u200b\u200c\u200d\ufeff\u2060□■◆◇＿_]+"
)
# 已导出章的长正文行被新章覆盖到此比例，即认定「同一章被重抓」
REPEAT_EXPORTED_COVER_RATIO = 0.8
# 参与重合比对的正文行最短长度（「刘克庄」这类短行是噪声，容易拉高重合度）
REPEAT_EXPORTED_MIN_LINE_LEN = 6
# 长行不足这么多行时不做重合比对（行太少时比例没有意义）
REPEAT_EXPORTED_MIN_LINE_COUNT = 2
# 太短的章名在正文里天然会重复出现，不能当重抓证据
REPEAT_EXPORTED_MIN_TITLE_KEY = 4


def repeat_compare_text(text: str) -> str:
    """回退重抓比对用的正文压缩文本：去空白、零宽字符与缺字占位符。"""
    return _REPEAT_IGNORE_CHARS_RE.sub("", text or "")


def exported_chapter_texts(md_dir) -> dict[str, dict]:
    """磁盘已导出章的正文摘要：章名压缩键 → {norm, lines, path, idx}。

    诗词选集这类书里，阅读器 DOM 会残留上几章的 canvas 文本，回退重抓时
    同一章会再落盘一次，成品出现重复章、章号与目录错位。落盘前用这份摘要
    判断「这一章其实已经导出过」，从而只跳过、不占新章号。

    norm 只含正文（去掉 md 标题行与图片行），便于与 canvas 抓到的正文比对。
    """
    out: dict[str, dict] = {}
    if not md_dir or not os.path.isdir(md_dir):
        return out
    raw_dir = os.path.join(os.path.dirname(md_dir), "raw")
    for fn in list_chapter_files(md_dir):
        path = os.path.join(md_dir, fn)
        key = compact_title_key(_md_chapter_title(path, raw_dir))
        if not key:
            continue
        lines: set[str] = set()
        ordered: list[str] = []
        try:
            with open(path, encoding="utf-8") as f:
                body = f.read()
        except OSError:
            continue
        for line in body.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("!["):
                continue
            lines.add(line)
            ordered.append(line)
        # norm 必须按正文顺序拼接（set 顺序随机，会让整章包含判定失效）
        norm = repeat_compare_text("".join(ordered))
        try:
            idx = int(fn[:-3])
        except ValueError:
            idx = 0
        prev = out.get(key)
        if prev:
            prev["lines"] |= lines
            prev["norm"] += norm
        else:
            out[key] = {"norm": norm, "lines": lines, "path": path, "idx": idx}
    return out


def disk_covered_lines(md_dir) -> set[str]:
    """磁盘所有章正文行的压缩集合（去标题行/图片行）。

    用于「这段正文是不是已经在别的章里」的判定——补漏按目录跳到某个同名项时，
    阅读器常常把邻章的正文再渲染一遍，落盘就会在成品里插进重复章。
    """
    covered: set[str] = set()
    if not md_dir or not os.path.isdir(md_dir):
        return covered
    for fn in list_chapter_files(md_dir):
        try:
            with open(os.path.join(md_dir, fn), encoding="utf-8") as f:
                body = f.read()
        except OSError:
            continue
        for line in body.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("!["):
                continue
            covered.add(repeat_compare_text(line))
    return covered


def blocks_already_covered(blocks, covered_lines) -> str:
    """正文是否已在别的章里出现过 → 返回原因（如「正文 100% 已抓过」）；否则空串。

    与 `repeat_exported_chapter_evidence`（同名章比对）互补：这里比的是**全书
    任意章**，用于识别「目录项被并进邻章」——那种目录项跳过去抓到的就是邻章
    正文，落盘只会多出一份重复章。
    """
    if not covered_lines:
        return ""
    lines = []
    for block in blocks or []:
        if block.get("type") != "text":
            continue
        for raw in (block.get("text") or "").splitlines():
            norm = repeat_compare_text(raw.strip())
            if len(norm) >= REPEAT_EXPORTED_MIN_LINE_LEN:
                lines.append(norm)
    if len(lines) < REPEAT_EXPORTED_MIN_LINE_COUNT:
        return ""
    hit = sum(1 for line in lines if line in covered_lines)
    ratio = hit / len(lines)
    if ratio >= REPEAT_EXPORTED_COVER_RATIO:
        return f"正文 {int(ratio * 100)}% 已在其他章里"
    return ""


def repeat_exported_chapter_evidence(title, blocks, exported_texts) -> str:
    """当前章是否是「已导出章的回退重抓」→ 返回原因；不是则返回空串。

    判定（三者任一成立即算重复，宁可漏判也不能写坏成品）：
    - 同名章已在磁盘导出，且本章没抓到正文（空占位章重复）；
    - 同名章的压缩全文已完整出现在本章正文里（含 □ 之类渲染差异）；
    - 同名章正文行有 ≥REPEAT_EXPORTED_COVER_RATIO 的比例在本章正文里重现。

    全文一致这条对短章名（「李杜」「楮树」）也适用——整章一字不差就是同一章；
    行重合那条才要求章名够长，避免短章名在正文里天然重复造成误判。
    """
    key = compact_title_key(title)
    if not key:
        return ""
    entry = (exported_texts or {}).get(key)
    if not entry:
        return ""
    disk_norm = str(entry.get("norm") or "")
    disk_lines = entry.get("lines") or set()
    new_text = "".join(
        (b.get("text") or "") for b in (blocks or []) if b.get("type") == "text"
    )
    new_norm = repeat_compare_text(new_text)
    if not new_norm:
        return "同名空章"
    if disk_norm and disk_norm in new_norm:
        return "正文与已导出章一致"
    disk_lines = {
        line for line in disk_lines
        if len(repeat_compare_text(line)) >= REPEAT_EXPORTED_MIN_LINE_LEN
    }
    if len(disk_lines) < REPEAT_EXPORTED_MIN_LINE_COUNT:
        return ""
    hit = sum(1 for line in disk_lines if repeat_compare_text(line) in new_norm)
    ratio = hit / len(disk_lines)
    if ratio >= REPEAT_EXPORTED_COVER_RATIO:
        return f"正文 {int(ratio * 100)}% 与已导出章重合"
    return ""


def count_repeated_chapter(state: dict, title: str) -> int:
    """累计「同一章重复落盘」次数；换章即清零。返回累计值。

    只有同一章连续重复才可能是死循环。回退重抓是逐章回放（标题在变），
    把不同章的重复累加起来会误报死循环。
    """
    key = compact_title_key(title)
    if key != state.get("key"):
        state["key"] = key
        state["hits"] = 0
    state["hits"] = int(state.get("hits", 0)) + 1
    return state["hits"]


# 连续跳过这么多「已导出章」就认定阅读器在整段回放：线性翻页只会把整本书空跑一遍
REPLAY_EXPORTED_SKIP_LIMIT = 12
# 单个会话里最多为「整段回放」点几次目录重新定位，避免反复点目录把位置点乱
MAX_REPLAY_RESYNCS = 1


def count_replay_skip_streak(state: dict, title: str) -> int:
    """累计「连续跳过已导出章」次数；落盘过新章才清零（见 reset_replay_skip_streak）。

    回退重抓只回放刚过去的几章，跑完就回到新内容；连续十几章全是已导出章，
    说明续传锚点落后于阅读器位置（或目录跳转没落地），此时应重新定位续传点，
    而不是把已导出的正文一章章空翻过去。
    """
    state["last_title"] = title or ""
    state["hits"] = int(state.get("hits", 0)) + 1
    return state["hits"]


def reset_replay_skip_streak(state: dict) -> None:
    """落盘新章后清零「连续跳过已导出章」计数。"""
    state["hits"] = 0
    state["last_title"] = ""


def split_rewind_blocks(blocks, back_title) -> tuple[list, list]:
    """回退重抓前的缓冲切分：返回 (要保留的前缀, 回退后继续用的尾巴)。

    判定回退时缓冲里出现了更早章的章首：该章首之前的内容属于当前章，
    应当按当前章落盘后再回退，否则会把当前章整首丢掉（诗词选集里残留的
    旧章标题常挂在当前章正文之后）。找不到切点时返回 ([], [])，照旧清缓冲。
    """
    if not blocks or not back_title:
        return [], []
    before, after = split_blocks_at_chapter_start(blocks, back_title)
    if not after:
        return [], []
    keep = [
        b for b in (before or [])
        if b.get("type") == "text" and (b.get("text") or "").strip()
    ]
    if not keep:
        return [], list(after)
    return list(before), list(after)


def split_blocks_at_any_catalog_title(
    blocks, catalog_titles, *, exclude_title: str = ""
) -> tuple[list, list]:
    """在缓冲里按「任意目录章名」的章首切分：返回 (before, after)。

    补漏时只认「目录里的下一章」不够：这本书紧接着的是别的目录章
    （诗词选集的重复区块），照旧会一直抓到 max_pages，把后面几章正文
    一起灌进本章。这里认任意其他目录章名（排除本章自己，含简写章名
    不得误判：念奴娇（木犀）与念奴娇是两首）。
    """
    if not blocks or not catalog_titles:
        return list(blocks or []), []
    exclude = chapter_title_match_key(exclude_title)
    keys: dict[str, str] = {}
    for title in catalog_titles:
        key = chapter_title_match_key(title)
        if not key or key == exclude or len(key) < REPEAT_EXPORTED_MIN_TITLE_KEY:
            continue
        keys.setdefault(key, title)
    if not keys:
        return list(blocks or []), []
    for i, b in enumerate(blocks):
        if b.get("type") != "text":
            continue
        line = (b.get("text") or "").strip()
        if not line or len(line) > _TITLE_LINE_MAX_LEN:
            continue
        key = chapter_title_match_key(line)
        if not key:
            continue
        hit = keys.get(key)
        if hit is None:
            for k in keys:
                if not key.startswith(k):
                    continue
                if len(key) - len(k) > CHAPTER_START_PREFIX_MAX_TAIL:
                    continue
                hit = keys[k]
                break
        if hit is None:
            continue
        return list(blocks[:i]), list(blocks[i:])
    return list(blocks or []), []


def split_off_next_chapter(
    blocks, catalog_titles, title: str, next_title: str = ""
) -> tuple[list, bool]:
    """补漏采集用：只留本章内容，切掉后面别的章。返回 (本章块, 是否已碰到下一章)。

    先定位本章章首（宽松匹配，含 canvas 简写与粘连尾巴），把章首之前的残留
    丢掉；再在章首**之后**找下一章章首——否则「念奴娇」会匹配到本章的
    「念奴娇（木犀）」，把整章当下一章切没。
    """
    blocks = list(blocks or [])
    if not blocks:
        return [], False
    start = None
    _pre, from_title = split_blocks_at_chapter_start(blocks, title)
    if from_title:
        start = len(blocks) - len(from_title)
    # 只保留本章章首那一块作头，章首之前的残留直接丢
    head = blocks[start: start + 1] if start is not None else []
    scan = blocks[start + 1:] if start is not None else blocks
    if not scan:
        return head, False
    before_next, after_next = [], []
    if next_title:
        before_next, after_next = split_blocks_at_chapter_start(scan, next_title)
    if not after_next:
        before_next, after_next = split_blocks_at_any_catalog_title(
            scan, catalog_titles, exclude_title=title)
    if after_next:
        return head + list(before_next), True
    return head + scan, False


def missing_catalog_chapters_on_disk(md_dir, catalog_titles) -> list[str]:
    """目录里有、但已落盘章标题里找不到的正文项（忽略封面/版权页等无正文项）。"""
    disk_titles = disk_chapter_titles(md_dir)
    if not disk_titles or not catalog_titles:
        return []
    missing: list[str] = []
    for title in catalog_titles:
        if is_non_content_catalog_title(title):
            continue
        if _SECTION_LIKE_CATALOG_TITLE_RE.match(normalize_catalog_title(title)):
            continue
        if catalog_index(disk_titles, title) is None:
            missing.append(title)
    return missing


def chapter_title_match_key(text: str) -> str:
    """章名比对键：压缩空白 + 去掉「第N章/第N课」前缀。

    目录与 canvas 常一个带章序前缀一个不带，比对时要对齐；但**不做**前缀
    包含匹配——「念奴娇」与「念奴娇（木犀）」是两首不同的词。
    """
    key = compact_title_key(text)
    if not key:
        return ""
    _prefix, rest = split_chapter_ordinal_prefix(key)
    return rest or key


def match_disk_chapters_to_catalog(md_dir, catalog_titles) -> list[tuple[int, int | None]]:
    """按文件顺序把已落盘章对到目录序号：[(章号, 目录序号或 None)]。

    贪心 + 保序：每个章文件只认「当前位置之后」的第一条同名目录项，
    这样目录里的同名章（组诗）也能一一对上；对不上的返回 None（如书名页）。
    """
    if not md_dir or not os.path.isdir(md_dir) or not catalog_titles:
        return []
    raw_dir = os.path.join(os.path.dirname(md_dir), "raw")
    cat_keys = [chapter_title_match_key(t) for t in catalog_titles]
    out: list[tuple[int, int | None]] = []
    cursor = 0
    for fn in list_chapter_files(md_dir):
        idx = chapter_file_number(fn)
        if idx < 0:
            continue
        key = chapter_title_match_key(_md_chapter_title(os.path.join(md_dir, fn), raw_dir))
        hit = None
        if key:
            for j in range(cursor, len(cat_keys)):
                if cat_keys[j] == key:
                    hit = j
                    break
        if hit is None:
            out.append((idx, None))
        else:
            out.append((idx, hit))
            cursor = hit + 1
    return out


def missing_catalog_positions(md_dir, catalog_titles) -> list[tuple[int, str]]:
    """目录里有、章文件里没有的正文项 → [(目录序号, 章名)]，按目录顺序。"""
    if not catalog_titles:
        return []
    matched = {
        cat_idx
        for _file_idx, cat_idx in match_disk_chapters_to_catalog(md_dir, catalog_titles)
        if cat_idx is not None
    }
    out: list[tuple[int, str]] = []
    for i, title in enumerate(catalog_titles):
        if i in matched:
            continue
        if is_non_content_catalog_title(title):
            continue
        if _SECTION_LIKE_CATALOG_TITLE_RE.match(normalize_catalog_title(title)):
            continue
        out.append((i, title))
    return out


def disk_catalog_progress(md_dir, catalog_titles):
    """已落盘章在目录里推进到的位置 → (目录序号, 目录章名)；无法对齐时 None。

    按**保序贪心对齐**定位（`match_disk_chapters_to_catalog`），而不是
    `catalog_index` 的「同名第一项」：目录里同名章（组诗，如两组乐章都有
    「迎神/送神」）时，第一项会把进度读回开头，续传锚点便退到已导出章上，
    会话只能整段空翻、反复重开。章文件多过目录（目录抓漏）时，进度停在
    最后一条对齐项上。
    """
    if not catalog_titles:
        return None
    last = None
    for _file_idx, cat_idx in match_disk_chapters_to_catalog(md_dir, catalog_titles):
        if cat_idx is not None:
            last = cat_idx
    if last is None:
        return None
    return last, catalog_titles[last]


def disk_next_catalog_target(md_dir, catalog_titles):
    """磁盘进度之后的下一章 → (目录序号, 章名)；已到目录末尾返回 None。

    父章后若只隔着反复出现的序号小节（「一/二/三」），跳到下一本新章，
    避免续传退回前文的同名项。
    """
    progress = disk_catalog_progress(md_dir, catalog_titles)
    if not progress:
        return None
    if rest_is_merged_enumerator_tail(catalog_titles, progress[0]):
        return None
    nxt = next_catalog_index_after_progress(catalog_titles, progress[0])
    if nxt is None or nxt >= len(catalog_titles):
        return None
    return nxt, catalog_titles[nxt]


def is_disk_export_complete(md_dir, catalog_titles) -> bool:
    """已落盘产物是否已推进到目录末尾（其后仅剩无正文项或已并进父章的序号小节也算完成）。

    与 `is_export_complete_after` 同义，区别是按目录对齐定位进度：末章名
    与前面某章同名时，不会被「同名第一项」判成「还没抓到」，也就不会把
    已完成的书拖进反复重开。
    """
    progress = disk_catalog_progress(md_dir, catalog_titles)
    if not progress:
        return False
    rest = catalog_titles[progress[0] + 1 :]
    if not rest:
        return True
    if all(is_non_content_catalog_title(t) for t in rest):
        return True
    return rest_is_merged_enumerator_tail(catalog_titles, progress[0])


def disk_resume_target(md_dir, catalog_titles, fallback_title: str = ""):
    """续传目标章 → (目录序号, 章名)；没有下一章时返回 (None, None)。

    优先按目录对齐取「磁盘进度之后」的下一章；对齐不出进度（还没有章文件、
    或目录与产物完全不同名）时退回同名查找（`next_catalog_title`）。
    """
    if not catalog_titles:
        return None, None
    pair = disk_next_catalog_target(md_dir, catalog_titles)
    if pair:
        return pair
    if disk_catalog_progress(md_dir, catalog_titles):
        # 对齐得到进度且已到目录末尾：确实没有下一章
        return None, None
    title = normalize_catalog_title(fallback_title or "")
    nxt = next_catalog_title(catalog_titles, title) if title else None
    if not nxt:
        return None, None
    return catalog_index(catalog_titles, nxt), nxt


def split_fill_candidates(md_dir, missing) -> tuple[list, list]:
    """把补漏候选分成 (真缺口, 疑似并章项)。

    - **真缺口**：磁盘上根本没有同名章 → 值得目录跳过去补抓；
    - **疑似并章项**：同名章已在磁盘、只是没有独立章文件 → 多半是短篇被阅读器
      并进邻章（李纾诗全集「迎神/迎俎」并进「让皇帝庙乐章/奠币」，全宋词
      「词牌·副题」并进「词牌」章）。跳过去抓只会把邻章正文重复落盘，因此
      只报告、不自动补抓（要判并章请跑 detect_merged_chapters.py）。
    """
    disk_keys: set[str] = set()
    for disk_title in disk_chapter_titles(md_dir):
        key = chapter_title_match_key(disk_title)
        if key:
            disk_keys.add(key)
    real: list = []
    merged: list = []
    for item in missing or []:
        cat_idx, title = item
        key = chapter_title_match_key(title)
        if key and key in disk_keys:
            merged.append((cat_idx, title))
        else:
            real.append((cat_idx, title))
    return real, merged


def insertion_file_index(md_dir, catalog_titles, target_catalog_idx: int) -> int:
    """补漏章该插到哪个章号之前（1-based）；返回章号，没有更早章时返回 1。"""
    k = 1
    for file_idx, cat_idx in match_disk_chapters_to_catalog(md_dir, catalog_titles):
        if cat_idx is None:
            continue
        if cat_idx < target_catalog_idx:
            k = file_idx + 1
        else:
            break
    return k


def shift_chapter_files(md_dir, raw_dir, from_idx: int) -> int:
    """把章号 ≥ from_idx 的 md/raw 整体 +1（从大到小改名），返回移动数量。"""
    if not md_dir or not os.path.isdir(md_dir):
        return 0
    numbered = sorted(
        int(f[:-3]) for f in os.listdir(md_dir)
        if f.endswith(".md") and f[:-3].isdigit()
    )
    moved = 0
    for idx in sorted((i for i in numbered if i >= int(from_idx)), reverse=True):
        for src_dir, suffix in ((md_dir, ".md"), (raw_dir, ".json")):
            src = os.path.join(src_dir, f"{idx:04d}{suffix}")
            if not os.path.exists(src):
                continue
            dst = os.path.join(src_dir, f"{idx + 1:04d}{suffix}")
            if not os.path.exists(dst):
                os.replace(src, dst)
        moved += 1
    return moved


def renumber_chapter_files(md_dir, raw_dir) -> int:
    """把章文件按现有顺序重排成连续章号（补漏插章后可能留下空号）。"""
    if not md_dir or not os.path.isdir(md_dir):
        return 0
    numbered = sorted(
        int(f[:-3]) for f in os.listdir(md_dir)
        if f.endswith(".md") and f[:-3].isdigit()
    )
    tmp_prefix = "__renumber__"
    staged: list[tuple[int, str, str]] = []
    for order, idx in enumerate(numbered, 1):
        for src_dir, suffix in ((md_dir, ".md"), (raw_dir, ".json")):
            src = os.path.join(src_dir, f"{idx:04d}{suffix}")
            if not os.path.exists(src):
                continue
            tmp = os.path.join(src_dir, f"{tmp_prefix}{order:04d}{suffix}")
            os.replace(src, tmp)
            staged.append((order, tmp, os.path.join(src_dir, f"{order:04d}{suffix}")))
    for _order, tmp, dst in staged:
        os.replace(tmp, dst)
    return len(numbered)


def merged_titles_in_dominant_chapter(md_dir, catalog_titles) -> list[str]:
    """最大章正文里独立成行的其他目录标题（正文被并进单章的强证据）。

    只扫最大那个章文件，且它在全书占比够大时才认——正常书的单章不会吞掉全书。
    """
    if not md_dir or not os.path.isdir(md_dir) or not catalog_titles:
        return []
    paths = [
        os.path.join(md_dir, f)
        for f in list_chapter_files(md_dir)
    ]
    sizes = {}
    for path in paths:
        try:
            sizes[path] = os.path.getsize(path)
        except OSError:
            continue
    if not sizes:
        return []
    total = sum(sizes.values())
    biggest, biggest_size = max(sizes.items(), key=lambda kv: kv[1])
    if total <= 0 or biggest_size < RESUME_DOMINANT_CHAPTER_SHARE * total:
        return []

    raw_dir = os.path.join(os.path.dirname(md_dir), "raw")
    own_key = compact_title_key(_md_chapter_title(biggest, raw_dir))
    if own_key and _INDEX_LIKE_CHAPTER_RE.search(own_key):
        return []

    keys: dict[str, str] = {}
    for title in catalog_titles:
        norm = normalize_catalog_title(title)
        if not norm or is_non_content_catalog_title(norm):
            continue
        if _SECTION_LIKE_CATALOG_TITLE_RE.match(norm):
            continue
        key = compact_title_key(norm)
        # 太短的标题在正文里天然会重复出现，不能当证据
        if len(key) < 4:
            continue
        keys.setdefault(key, norm)
    if not keys:
        return []

    hits: list[str] = []
    seen: set[str] = set()
    try:
        with open(biggest, encoding="utf-8") as f:
            for line in f:
                line = line.strip().lstrip("#").strip()
                if not line or len(line) > _TITLE_LINE_MAX_LEN:
                    continue
                key = re.sub(r"\s+", "", line)
                if key == own_key or key not in keys or key in seen:
                    continue
                seen.add(key)
                hits.append(keys[key])
    except OSError:
        return []
    return hits


def stale_chapter_artifacts_evidence(md_dir, catalog_titles) -> str | None:
    """磁盘章产物是否已损坏（不宜当作「已完成」续传）→ 返回原因；正常时 None。"""
    if not md_dir or not catalog_titles or not os.path.isdir(md_dir):
        return None
    content_titles = content_catalog_titles(catalog_titles)
    reasons: list[str] = []
    missing = missing_catalog_chapters_on_disk(md_dir, catalog_titles)
    if missing and len(missing) >= RESUME_MISSING_TITLE_MIN and len(missing) > (
        RESUME_MISSING_TITLE_RATIO * max(len(content_titles), 1)
    ):
        reasons.append(
            f"目录 {len(content_titles)} 个正文项里有 {len(missing)} 个没有对应章文件"
            f"（如「{missing[0][:24]}」）"
        )
    merged = merged_titles_in_dominant_chapter(md_dir, catalog_titles)
    if len(merged) >= RESUME_MERGED_TITLE_MIN:
        reasons.append(
            f"最大章正文里独立成行地出现了 {len(merged)} 个其他目录标题"
            f"（如「{merged[0][:24]}」）"
        )
    return "；".join(reasons) or None


def assert_resume_artifacts_trustworthy(book_id, md_dir, catalog_titles) -> None:
    """续传前确认磁盘产物没被污染；可疑就中止，避免把坏数据静默拼成 JSON。"""
    evidence = stale_chapter_artifacts_evidence(md_dir, catalog_titles)
    if not evidence:
        return
    raise RuntimeError(
        f"续传中止：output/{book_id}/ 的章产物与目录不符（{evidence}），"
        f"正文疑似已被合并进单一章。请删除 output/{book_id}/ 后重抓；"
        "不要让这份中间产物继续参与续传。"
    )


def is_export_terminal_chapter(current_title: str, catalog_titles) -> bool:
    """卡住时应按书末收尾的章：目录末项，或仅剩文末附录/后记链/无正文装饰项。

    例：目录 … → 附录… → 后记；在附录上翻页停滞时，不应反复重开丢弃已抓正文。
    例：正文末章后仅剩「封底」；续传/停滞时不要再强跳封底。
    """
    if is_last_catalog_chapter(current_title, catalog_titles):
        return True
    if not catalog_titles:
        return False
    idx = catalog_index(catalog_titles, current_title)
    if idx is None:
        return False
    rest = catalog_titles[idx + 1 :]
    # 仅剩封底/封面等：当前正文末章按书末收尾
    if rest and all(is_non_content_catalog_title(t) for t in rest):
        return True
    if not is_end_matter_title(current_title):
        return False
    return all(is_end_matter_title(t) or is_non_content_catalog_title(t) for t in rest)


def resolve_stale_advance_target(current_title: str, catalog_titles):
    """翻页停滞时若应前进到下一章，返回目录中的下一章标题。

    文末章返回 None（调用方按全书结束处理）。找不到当前章或没有下一章时也返回 None。
    """
    if not catalog_titles or not normalize_catalog_title(current_title or ""):
        return None
    if is_export_terminal_chapter(current_title, catalog_titles):
        return None
    return next_catalog_title(catalog_titles, current_title)


def resolve_chapter_title(raw_title: str, catalog_titles) -> str:
    """把顶栏/目录原始文本规范到目录章名；无法对齐则返回清洗后的原文。"""
    cleaned = normalize_catalog_title(raw_title)
    if not cleaned:
        return ""
    if not catalog_titles:
        return cleaned
    idx = catalog_index(catalog_titles, cleaned)
    if idx is not None:
        return catalog_titles[idx]
    return cleaned


def should_follow_header_title(catalog_titles, current_title, header_title) -> bool:
    """是否应根据顶栏章名切换 current_chapter。

    内容切章可能已超前于顶栏：诗词选集里顶栏常停在「王维 二十七首」这类
    作者/卷小节名，而正文已按目录切到「渭川田家」等子篇。若此时盲从顶栏，
    会把目录进度回退并反复落盘同一批章节。

    反过来，顶栏也可能一次跳过多章（翻页空抓时阅读器其实已连翻多页）。
    若盲从跨章顶栏，会把中间章整段丢掉（临洞庭湖 → 直接王维）。

    规则：
    - 顶栏空/与当前相同：不切换
    - 无目录：允许切换（退化行为）
    - 顶栏无法对齐目录：不切换
    - 当前无法对齐目录：允许切换
    - 有目录时：仅当顶栏是「目录中的下一章」才切换（只前进一格）
    """
    header = resolve_chapter_title(header_title, catalog_titles)
    current = resolve_chapter_title(current_title, catalog_titles)
    if not header or header == current:
        return False
    if not catalog_titles:
        return True
    h_idx = catalog_index(catalog_titles, header)
    if h_idx is None:
        return False
    c_idx = catalog_index(catalog_titles, current)
    if c_idx is None:
        return True
    # 只跟随紧邻下一章，避免顶栏跨章把中间目录项整段跳过
    return h_idx == c_idx + 1


def reader_needs_chapter_sync(catalog_titles, target_title, reader_title) -> bool:
    """内容切章后，阅读器是否仍未落到目标章。"""
    target = resolve_chapter_title(target_title, catalog_titles)
    if not target:
        return False
    reader = resolve_chapter_title(reader_title, catalog_titles)
    return compact_title_key(reader) != compact_title_key(target)


def chapter_blocks_fingerprint(title: str, blocks) -> str:
    """章节正文指纹：用于检测死循环重复落盘。"""
    body, _imgs = render_chapter_md(title, blocks or [], 0)
    payload = (normalize_catalog_title(title) + "\n" + body).encode("utf-8")
    return hashlib.md5(payload).hexdigest()


def page_blocks_fingerprint(blocks) -> str:
    """单页正文指纹（忽略图片 URL），用于判断翻页是否真的产生新内容。"""
    parts = []
    for b in blocks or []:
        if b.get("type") == "text":
            t = (b.get("text") or "").strip()
            if t:
                parts.append(t)
        elif b.get("type") == "img":
            parts.append("[img]")
    return hashlib.md5("\n".join(parts).encode("utf-8")).hexdigest() if parts else ""


def display_chapter_title(title: str, ch_idx: int) -> str:
    """落盘用章名；空标题回退为编号，避免 md 首行变成「# 」。"""
    t = normalize_catalog_title(title)
    if t:
        return t
    return f"{int(ch_idx):04d}"


def catalog_index_delta(catalog_titles, current_title, other_title):
    """other 相对 current 的目录序号差（other_idx - current_idx）。

    任一无法在目录定位时返回 None。
    """
    if not catalog_titles:
        return None
    c_idx = catalog_index(catalog_titles, current_title)
    o_idx = catalog_index(catalog_titles, other_title)
    if c_idx is None or o_idx is None:
        return None
    return o_idx - c_idx


def find_future_catalog_hit(
    blocks,
    catalog_titles,
    current_title: str,
    *,
    min_ahead: int = 1,
    max_ahead: int = 40,
    header_title: str | None = None,
):
    """在正文中查找 current 之后第 min_ahead..max_ahead 个目录章首。

    返回 (title, before, after)；找不到则 None。
    多个命中时取正文中最早出现者；同位置取目录更靠前的。

    header_title：阅读器顶栏章名。遥距出现的「书末性质章名」（附录/参考资料/
    后记等）需要顶栏确认阅读器已到达该位置，才允许当作正文越章；否则只是当前章
    内部同名小节标题（如「第三课附录」被画布拆成两行），越章会把中间几十章正文
    全灌进书末章。
    """
    if not blocks or not catalog_titles:
        return None
    # 书内印刷目录/索引列举页：页内章名只是目录条目，不能据此切章
    if blocks_are_catalog_page(blocks, catalog_titles):
        return None
    c_idx = catalog_index(catalog_titles, current_title)
    if c_idx is None:
        return None
    start = c_idx + max(1, int(min_ahead))
    end = min(len(catalog_titles), c_idx + 1 + max(0, int(max_ahead)))
    if start >= end:
        return None
    best = None
    best_pos = None
    header_idx = (
        catalog_index(catalog_titles, header_title) if header_title else None
    )
    for i in range(start, end):
        title = catalog_titles[i]
        # 书末性质标题（附录/参考资料/后记等）离当前逻辑章很远就出现时，
        # 多半是当前章内部同名的小节标题（如「第三课附录」被画布拆成
        # 「第三课|附录」两行），不能当成正文越章跳过去，否则会让中间几十章
        # 的正文全灌进书末章。相邻距离内的同名书末章仍放行（正常线性到达）。
        if (
            i != c_idx + 1
            and (i - c_idx) > MAX_OVERRUN_BOOKEND_JUMP
            and is_end_matter_title(title)
        ):
            # 顶栏未提供时不拦截（兼容无头/证据类调用）；提供且未到目标章才拦截
            if header_idx is not None and header_idx < i:
                continue
        # 命中章名后紧邻又是章名 → 目录列举，不是真正的章首
        if chapter_start_lacks_body_evidence(blocks, title, catalog_titles):
            continue
        # 越章只认「整行就是章名」的章首：正文里「柳宗元研究本年度论文数量最多…」
        # 这类粘连行会把逻辑章提前推到后面的章，跳掉真正的下一章
        before, after = split_blocks_at_chapter_start(blocks, title, exact=True)
        if not after:
            continue
        pos = len(blocks) - len(after)
        if best is None or pos < best_pos:
            best = (title, before, after)
            best_pos = pos
    return best


def trim_blocks_before_future_catalog(
    blocks,
    catalog_titles,
    current_title: str,
    *,
    min_ahead: int = 1,
    max_ahead: int = 40,
):
    """强制跳转前，丢掉已窜入的后续章正文；返回 (trimmed, hit_title)。"""
    hit = find_future_catalog_hit(
        blocks,
        catalog_titles,
        current_title,
        min_ahead=min_ahead,
        max_ahead=max_ahead,
    )
    if not hit:
        return list(blocks or []), ""
    title, before, _after = hit
    return list(before), title


# 指针超前防护：逻辑章被「正文越章」推到前面、阅读器却仍在更早章节时，
# 后面整段正文会一段段灌进当前章（历史事故：15 万字全并进「诗心与史胆的融合」）。
# 凭「缓冲里出现更早的目录章首」+「顶栏确实落后」判定，连续确认后回退重抓。
LAG_BACK_SYNC_CONFIRM = 2
MAX_LAG_BACK_SYNC = 3
# 回退只找当前章往前这么多位之内的章首（更靠前的多半是引文/目录残留）
LAG_BACK_SCAN_DEPTH = 30
# 回退目标还必须贴近顶栏此刻的位置：缓冲里的章首离顶栏太远时，
# 多半是 canvas 残留的旧章标题，不是「阅读器还在更早章」的证据。
LAG_BACK_HEADER_MAX_GAP = 3


def earlier_catalog_chapter_in_blocks(
    blocks,
    catalog_titles,
    current_title: str,
    header_title: str | None = None,
) -> str:
    """缓冲里是否出现「比当前逻辑章更靠前」的目录章首 → 返回该章名。

    只在前两项都成立时才认（宁可漏判，也不要无故回退重抓）：
    - 当前章能在目录定位，且阅读器顶栏确实落后于它（顶栏无法定位时不信）；
    - 缓冲里出现比当前章早 ≥2 位、且离顶栏位置不超过 LAG_BACK_HEADER_MAX_GAP
      的目录章首行（整行章名，或章名 + 短尾巴）——说明正在抓的正文属于
      顶栏所在的更早章，当前章是「指针超前」。离顶栏太远的章首多半是
      canvas 残留的旧章标题，用它回退会把指针拽回几十章之前。
    返回最靠后的那个更早章（最接近当前章）。
    """
    if not blocks or not catalog_titles:
        return ""
    cur = catalog_index(catalog_titles, current_title)
    if cur is None:
        return ""
    header_idx = catalog_index(catalog_titles, header_title) if header_title else None
    if header_idx is None or header_idx >= cur:
        return ""
    start = max(0, cur - LAG_BACK_SCAN_DEPTH, header_idx - LAG_BACK_HEADER_MAX_GAP)
    candidates: dict[str, tuple[int, str]] = {}
    for idx in range(start, cur - 1):
        key = compact_title_key(catalog_titles[idx])
        # 太短的章名在正文里天然会重复出现，不能当证据
        if len(key) < 4:
            continue
        candidates.setdefault(key, (idx, catalog_titles[idx]))
    if not candidates:
        return ""
    best_idx = None
    best_title = ""
    for line in _page_text_lines(blocks):
        line = (line or "").strip()
        if not line or len(line) > _TITLE_LINE_MAX_LEN:
            continue
        line_key = compact_title_key(line)
        if not line_key:
            continue
        hit = candidates.get(line_key)
        if hit is None:
            for key, value in candidates.items():
                if not line_key.startswith(key):
                    continue
                if len(line_key) - len(key) > CHAPTER_START_PREFIX_MAX_TAIL:
                    continue
                hit = value
                break
        if hit is None:
            continue
        if best_idx is None or hit[0] > best_idx:
            best_idx, best_title = hit
    return best_title


def skipped_next_chapter_evidence(
    blocks, catalog_titles, current_title: str, *, max_ahead: int = 40
) -> str:
    """紧邻下一章章首未出现，但更后面的目录章首已出现在正文中时，返回后者。

    典型场景：短诗「春晓」被 canvas 粘连/翻页越过，正文已到「王维 二十七首」
    而逻辑仍停在「舟中晓望」。内容切章只认下一章会永远漏切。
    """
    if not blocks or not catalog_titles:
        return ""
    nxt = next_catalog_title(catalog_titles, current_title)
    if not nxt:
        return ""
    _before, after_next = split_blocks_at_chapter_start(blocks, nxt)
    if after_next:
        return ""
    hit = find_future_catalog_hit(
        blocks,
        catalog_titles,
        current_title,
        min_ahead=2,
        max_ahead=max_ahead,
    )
    if not hit:
        return ""
    return hit[0] or ""


def content_overrun_split(
    blocks,
    catalog_titles,
    current_title: str,
    *,
    max_ahead: int = 40,
    header_title: str | None = None,
):
    """线性翻页策略下的正文越章恢复。

    当紧邻下一章标题未出现，但更后面的目录章首已出现在正文中时，
    在最早出现的后续章首处切开。返回 (hit_title, before, after)；否则 None。

    header_title：可选的阅读器顶栏章名，用于确认遥距书末章名的越章（防同名
    小节误跳，详见 find_future_catalog_hit）。

    注意：这会跳过中间未出现在正文中的目录项（通常是极短诗被 canvas 粘连/翻页越过）。
    中途绝不为此去点目录；漏章靠重开续传或接受短缺失，避免目录乱跳污染整卷。
    """
    if not blocks or not catalog_titles:
        return None
    nxt = next_catalog_title(catalog_titles, current_title)
    if nxt:
        _b, after_next = split_blocks_at_chapter_start(blocks, nxt)
        if after_next:
            # 下一章已在正文：走常规 find_chapter_split
            return None
    return find_future_catalog_hit(
        blocks,
        catalog_titles,
        current_title,
        min_ahead=2 if nxt else 1,
        max_ahead=max_ahead,
        header_title=header_title,
    )


def find_chapter_split(blocks, catalog_titles, current_title: str):
    """在正文块中查找应切到的下一章。

    返回 (next_title, before, after)；找不到则 None。

    - 当前章能在目录定位时：只匹配「下一章」标题（避免跳章吞掉中间目录项）。
      章名比对已忽略空格差异（canvas「沈佺期三首」vs 目录「沈佺期 三首」）。
    - 当前章无法在目录定位时（顶栏为空，或顶栏显示的是书名/卷名这类目录外
      文本）：按目录顺序找第一个作为章首出现的标题。

    「能否定位」必须用 catalog_index 判断，不能只看清洗后是否为空：阅读器顶栏
    常整本停在书名（如「词林正韵」），清洗后非空却在目录里找不到任何对应项；
    旧逻辑把它当成「当前章已知」，next_catalog_title 返回 None 后直接 return，
    于是正文一路堆进同一章（历史事故：19 章 8307 字全并成一章，成品只剩 13 章）。
    """
    if not blocks or not catalog_titles:
        return None
    # 印刷目录页：页内章名是目录列举，不能当章首切章
    if blocks_are_catalog_page(blocks, catalog_titles):
        return None
    cur_idx = catalog_index(catalog_titles, current_title)
    if cur_idx is not None:
        if cur_idx + 1 >= len(catalog_titles):
            return None
        nxt = catalog_titles[cur_idx + 1]
        if chapter_start_lacks_body_evidence(blocks, nxt, catalog_titles):
            return None
        before, after = split_blocks_at_chapter_start(blocks, nxt)
        if not after:
            return None
        return nxt, before, after

    # 顶栏空或顶栏不在目录：按目录顺序找第一个章首
    for title in catalog_titles:
        before, after = split_blocks_at_chapter_start(blocks, title)
        if after:
            return title, before, after
    return None


def infer_title_for_blocks_before(next_title: str, catalog_titles, current_title: str) -> str:
    """内容切章时，before 段应归属的章名。"""
    cur = resolve_chapter_title(current_title, catalog_titles)
    if cur:
        return cur
    idx = catalog_index(catalog_titles, next_title)
    if idx is not None and idx > 0:
        return catalog_titles[idx - 1]
    if catalog_titles:
        return catalog_titles[0]
    return ""


def dedupe_chars_by_position(chars):
    """同一 canvas 坐标只保留最后一次 fillText。

    force_repaint / 双缓冲重绘时，新旧两帧会叠进 __wr_chars；
    若 clearRect 钩子未触发，按 (page_key,x,y) 去重可去掉交错叠字。

    page_key 优先用 canvas 稳定 id(cid)；无 cid 时回退屏幕 left(cl)。
    双页左右 canvas 的局部 x/y 常重叠，若只用 (0,x,y) 会把左页字误删。
    """
    if not chars:
        return []
    last = {}
    order = []
    for i, c in enumerate(chars):
        try:
            cid = int(c.get("cid") or 0)
        except (TypeError, ValueError):
            cid = 0
        try:
            cl = round(float(c.get("cl") or 0))
        except (TypeError, ValueError):
            cl = 0
        try:
            x = round(float(c.get("x") or 0), 1)
            y = round(float(c.get("y") or 0), 1)
        except (TypeError, ValueError):
            x, y = 0.0, 0.0
        # cid>0 已能区分页；否则用 cl 区分双页，避免左右同局部坐标互删
        page_key = ("cid", cid) if cid > 0 else ("cl", cl)
        t = c.get("t") or ""
        # 多字测量串与单字分开键，避免误伤
        if len(t) == 1:
            key = (page_key, x, y, 1, "")
        else:
            key = (page_key, x, y, 0, t)
        if key not in last:
            order.append(key)
        last[key] = c
    return [last[k] for k in order]


def group_chars_by_canvas(chars):
    """按 canvas 把字符分到各页，从左到右返回。

    fillText 的 x/y 是 canvas 局部坐标；双页时左右页 y 区间重叠，
    若不按 canvas 拆开再分行，会把左右页同一 y 的字交错拼成乱码。

    优先用 hook 写入的 canvas 稳定 id(cid)；否则回退屏幕 left(cl)。
    cid 能避免两页 cl 都读成 0/相近时被合成一桶。
    """
    if not chars:
        return []

    # --- 优先 cid ---
    by_cid: dict[int, list] = {}
    no_cid = []
    for c in chars:
        cid = c.get("cid")
        try:
            cid_v = int(cid) if cid is not None else 0
        except (TypeError, ValueError):
            cid_v = 0
        if cid_v > 0:
            by_cid.setdefault(cid_v, []).append(c)
        else:
            no_cid.append(c)

    if len(by_cid) >= 2:
        def cid_left(cid_chars):
            vals = []
            for ch in cid_chars:
                try:
                    vals.append(float(ch.get("cl") or 0))
                except (TypeError, ValueError):
                    pass
            return min(vals) if vals else 0.0

        ordered = sorted(by_cid.items(), key=lambda kv: (cid_left(kv[1]), kv[0]))
        pages = [lst for _, lst in ordered]
        if no_cid:
            pages[0].extend(no_cid)
        return pages

    # --- 回退 cl 聚类 ---
    buckets: dict[int | None, list] = {}
    for c in chars:
        cl = c.get("cl")
        if cl is None:
            buckets.setdefault(None, []).append(c)
            continue
        try:
            cl_v = float(cl)
        except (TypeError, ValueError):
            buckets.setdefault(None, []).append(c)
            continue
        key = None
        for k in buckets:
            if k is not None and abs(k - cl_v) <= 40:
                key = k
                break
        if key is None:
            key = int(round(cl_v))
        buckets.setdefault(key, []).append(c)

    ordered_keys = sorted(k for k in buckets if k is not None)
    pages = [buckets[k] for k in ordered_keys]
    if None in buckets:
        if pages:
            pages[0].extend(buckets[None])
        else:
            pages = [buckets[None]]
    return pages


def split_spread(chars):
    """双页拆分：优先按 canvas 屏幕位置；否则回退 y 回跳启发式。

    返回 [左页chars, 右页chars, ...] 或 [单页chars]
    """
    if not chars:
        return [chars]

    pages = group_chars_by_canvas(chars)
    if len(pages) >= 2:
        return pages

    # 兼容未带 cl 的旧捕获：按绘制顺序的 y 回跳切分
    if len(chars) < 20:
        return [chars]
    singles = [(i, c) for i, c in enumerate(chars) if len(c["t"]) == 1]
    if len(singles) < 10:
        return [chars]
    for j in range(1, len(singles)):
        if singles[j - 1][1]["y"] > 400 and singles[j][1]["y"] < 200:
            return [chars[:singles[j][0]], chars[singles[j][0]:]]
    return [chars]


def chars_to_lines(chars):
    """把单页字符按 y 分行，返回 [{y, text}]（未合并段落）"""
    real = [c for c in chars if len(c["t"]) == 1 or not MEASURE_RE.match(c["t"])]
    if not real:
        return []
    rows = {}
    for c in real:
        y_key = round(c["y"] / 3) * 3
        rows.setdefault(y_key, []).append(c)
    lines = []
    for yk in sorted(rows):
        line = "".join(c["t"] for c in sorted(rows[yk], key=lambda c: c["x"]))
        if line.strip():
            lines.append({"y": yk, "text": line.strip()})
    return lines


def build_page_blocks(chars, images, canvas_rects, seen_imgs):
    """把一次渲染(可能双页)拆成有序块列表: [{type:'text'/'img', ...}]
       文字行和图片按屏幕 y 交错；左页整页在前，右页在后。

       每个块带 page 标记（canvas 稳定 id，缺省用页序号）：双页布局下
       「目录列举页」只占一侧，按 canvas 分组才能判准、也才能只丢那一侧。"""
    blocks = []
    pages = split_spread(dedupe_chars_by_position(chars))

    def canvas_tag(page_chars, index):
        """本页的 canvas id；没有 id 时用负数页序号兜底。"""
        for c in page_chars or []:
            try:
                cid = int(c.get("cid"))
            except (TypeError, ValueError):
                continue
            if cid > 0:
                return cid
        return -1 - index

    # 判定左右 canvas
    rects = sorted(canvas_rects, key=lambda r: r["left"])
    left_rect = rects[0] if rects else {"top": 0, "left": 0}
    right_rect = rects[1] if len(rects) > 1 else left_rect
    mid_x = (left_rect["left"] + right_rect["left"]) / 2 + 180 if len(rects) > 1 else 99999

    # 图片按左右分组
    left_imgs = [im for im in images if im["left"] < mid_x]
    right_imgs = [im for im in images if im["left"] >= mid_x]

    def emit_page(page_chars, page_rect, page_imgs, page_tag):
        lines = chars_to_lines(page_chars)
        items = []
        for ln in lines:
            items.append(("text", page_rect["top"] + ln["y"], ln["text"]))
        for im in page_imgs:
            if im["src"] in seen_imgs:
                continue
            items.append(("img", im["top"], im))
        items.sort(key=lambda t: t[1])
        for typ, _y, payload in items:
            if typ == "text":
                blocks.append({"type": "text", "text": payload, "page": page_tag})
            else:
                seen_imgs.add(payload["src"])
                blocks.append({"type": "img", "src": payload["src"],
                                "w": payload["w"], "h": payload["h"],
                                "page": page_tag})

    if len(pages) >= 2:
        # 多 canvas：左→右逐页输出；首屏图归左，其余可见图归右/末页
        page_rects = list(rects) if len(rects) >= len(pages) else [left_rect, right_rect]
        while len(page_rects) < len(pages):
            page_rects.append(page_rects[-1])
        for i, page_chars in enumerate(pages):
            if i == 0:
                pimgs = left_imgs
            elif i == len(pages) - 1:
                pimgs = right_imgs
            else:
                pimgs = []
            emit_page(page_chars, page_rects[i], pimgs, canvas_tag(page_chars, i))
    else:
        # 单页：图片全归这页，仍按 y 排
        single = pages[0] if pages else []
        emit_page(single, left_rect, left_imgs + right_imgs, canvas_tag(single, 0))
    return blocks


def img_filename(url, ch_idx, seq):
    ext = "jpg"
    m = re.search(r'\.(jpg|jpeg|png|gif|webp)', url.lower())
    if m:
        ext = m.group(1).replace("jpeg", "jpg")
    return f"ch{ch_idx:04d}_img{seq:02d}.{ext}"


def render_chapter_md(ch_title, blocks, ch_idx):
    """把有序块渲染成 Markdown：文字行合并成段落，图片就地插入"""
    out = [f"# {display_chapter_title(ch_title, ch_idx)}\n"]
    para = []
    img_records = []
    img_seq = 0

    def flush_para():
        nonlocal para
        if not para:
            return
        # 合并 canvas 软折行；词牌/短标题/【赏析】等保持独立段落。
        # 注意：不得因 line==ch_title 丢弃正文行——词下作者署名常与章名相同（如「李白」）。
        merged = []
        for line in para:
            if merged and should_merge_soft_wrap(merged[-1], line):
                merged[-1] += line
            else:
                merged.append(line)
        for m in merged:
            if m.strip():
                out.append(m.strip())
        para = []

    for b in blocks:
        if b["type"] == "text":
            para.append(b["text"])
        else:
            flush_para()
            img_seq += 1
            fname = img_filename(b["src"], ch_idx, img_seq)
            out.append(f"![图](images/{fname})")
            img_records.append({"url": b["src"], "file": fname})
    flush_para()

    body = "\n\n".join(out) + "\n"
    return body, img_records


async def wait_stable(page, prev_count=0, timeout=8):
    """等页面渲染稳定，返回稳定后的字符数。

    注意：__wr_reset 后计数从 0 开始。若把「连续两次 0」也当成稳定，
    会在 canvas 尚未 fillText 时过早返回，导致抓到空页、翻页看起来像没动。
    因此仅在 count>0 且连续两次相同后才视为稳定。
    """
    last = -1
    poll = SLEEP_READER_STABLE_POLL
    steps = max(1, int(timeout / poll)) if poll > 0 else 1
    for _ in range(steps):
        c = await page.evaluate("() => window.__wr_count()")
        if c > 0 and c == last:
            return c
        last = c
        await asyncio.sleep(poll)
    return last if last is not None and last >= 0 else 0


def get_last_chapter_title(md_dir):
    if not os.path.exists(md_dir):
        return None, 0
    files = list_chapter_files(md_dir)
    if not files:
        return None, 0
    idx = max(chapter_file_number(files[-1]), 0)
    # 优先 raw json 的 title（避免空标题 md 首行变成「#」）
    title = _md_chapter_title(
        os.path.join(md_dir, files[-1]), os.path.join(os.path.dirname(md_dir), "raw")
    )
    return title or None, idx


def load_catalog_titles(catalog_path):
    """读取目录标题列表；失败返回 []。读取时清洗进度污染。"""
    try:
        with open(catalog_path, encoding="utf-8") as f:
            titles = json.load(f)
        return clean_catalog_titles(titles if isinstance(titles, list) else [])
    except Exception:
        return []


def load_last_catalog_title(catalog_path):
    titles = load_catalog_titles(catalog_path)
    return titles[-1] if titles else ""


async def _title(page):
    """读取阅读器当前章名。

    优先顶栏/页信息；最近有头模式改用真实窗口后，单一 class 偶发读空，
    因此多选择器兜底。仍可能为空——调用方需再用目录项兜底。

    注意：关闭态 DOM 里常残留「选中」目录项 class。若盲信该节点，
    目录点击后会把目标章名当成当前章，造成「跳转成功、正文仍在旧章」。
    仅当选中项自身可见且可点时才作为兜底。

    还须防「陈旧节点」：阅读器重绘后 DOM 里会留下早先章节的顶栏节点，
    盲取第一个带文字的节点会读到几十章之前的章名（随后回退重抓整段正文）。
    因此先在所有候选里挑「可见」的，只有全不可见时才退回带文字的节点。
    """
    return await page.evaluate(
        """() => {
            const vw = window.innerWidth || 0;
            const vh = window.innerHeight || 0;
            const intersectArea = (r) => {
                const w = Math.min(r.right, vw) - Math.max(r.left, 0);
                const h = Math.min(r.bottom, vh) - Math.max(r.top, 0);
                return w > 0 && h > 0 ? w * h : 0;
            };
            const shown = (el) => {
                const st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden') return false;
                if (parseFloat(st.opacity || '1') < 0.05) return false;
                return st.pointerEvents !== 'none';
            };
            const sels = [
                '.renderTargetPageInfo_header_chapterTitle',
                '.readerTopBar_title_chapter',
                '.readerTopBar_title',
                '[class*="header_chapterTitle"]',
                '[class*="chapterTitle"]',
            ];
            const cands = [];
            for (let si = 0; si < sels.length; si++) {
                const s = sels[si];
                for (const el of document.querySelectorAll(s)) {
                    const t = (el.textContent || '').trim();
                    if (!t) continue;
                    const r = el.getBoundingClientRect();
                    const area = shown(el) ? intersectArea(r) : 0;
                    cands.push({ t, visible: area >= 16, area, si });
                }
            }
            // 仅当目录选中项真正可见时才采用（避免关闭态残留 selected）
            const active = document.querySelector(
                '.readerCatalog_list_item_selected, .readerCatalog_list_item.selected, .readerCatalog_list_item.isActive, [class*="readerCatalog_list_item"][class*="selected"], [class*="readerCatalog_list_item"][class*="active"]'
            );
            if (active) {
                const at = (active.textContent || '').trim();
                const r = active.getBoundingClientRect();
                const area = shown(active) ? intersectArea(r) : 0;
                // 目录选中项只是兜底：优先级低于所有顶栏选择器
                if (at && area >= 480) {
                    cands.push({ t: at, visible: true, area, si: sels.length });
                }
            }
            const visible = cands.filter((c) => c.visible);
            const pool = visible.length ? visible : cands;
            if (pool.length) {
                // 先按选择器优先级（保持原有取节点顺序），同级再取面积最大的
                // （双页两个可见顶栏时，面积大的更可能是当前页）
                pool.sort((a, b) => (a.si - b.si) || (b.area - a.area));
                return pool[0].t;
            }
            return '';
        }"""
    )


async def read_chapter_title(page, catalog_titles=None, *, fallback: str = "") -> str:
    """读取并规范当前章名；顶栏为空时用 fallback / 目录推断。"""
    raw = await _title(page)
    resolved = resolve_chapter_title(raw, catalog_titles or [])
    if resolved:
        return resolved
    fb = resolve_chapter_title(fallback, catalog_titles or [])
    if fb:
        return fb
    return ""


async def read_reader_progress_percent(page):
    """读取阅读器当前全书进度百分比；读不到返回 None。"""
    try:
        raw = await page.evaluate(
            r"""() => {
                const texts = [];
                const push = (s) => {
                    const t = String(s || '').replace(/\s+/g, ' ').trim();
                    if (t) texts.push(t);
                };
                document.querySelectorAll(
                    '.readerCatalog_list_item_selected, .readerCatalog_list_item.selected, '
                    + '.readerCatalog_list_item.isActive, [class*="readerCatalog_list_item"][class*="selected"], '
                    + '[class*="readerCatalog_list_item"][class*="active"]'
                ).forEach(el => push(el.textContent));
                document.querySelectorAll(
                    '[class*="progress"], [class*="Progress"], '
                    + '[class*="readerFooter"], [class*="readerBottom"], '
                    + '[class*="readerControl"], [class*="percent"]'
                ).forEach(el => push(el.textContent));
                for (const t of texts) {
                    const m = t.match(/(?:当前读到|已读到|读到)\s*(\d{1,3})\s*%/);
                    if (m) return parseInt(m[1], 10);
                }
                for (const t of texts) {
                    const m = t.match(/(?<!\d)(\d{1,3})\s*%/);
                    if (m) {
                        const n = parseInt(m[1], 10);
                        if (n >= 0 && n <= 100) return n;
                    }
                }
                const body = (document.body && document.body.innerText) || '';
                const bm = body.match(/(?:当前读到|已读到|读到)\s*(\d{1,3})\s*%/);
                if (bm) return parseInt(bm[1], 10);
                return null;
            }"""
        )
    except Exception:
        return None
    if raw is None:
        return None
    try:
        pct = int(raw)
    except (TypeError, ValueError):
        return None
    if 0 <= pct <= 100:
        return pct
    return None


def reader_chapter_matches(header_title: str, target_title: str, catalog_titles=None) -> bool:
    """顶栏章名是否已落到目标章（允许双页顶栏偶发显示紧邻下一章）。"""
    if not target_title:
        return False
    target = resolve_chapter_title(target_title, catalog_titles or []) or normalize_catalog_title(target_title)
    header = resolve_chapter_title(header_title, catalog_titles or []) or normalize_catalog_title(header_title)
    if not target:
        return False
    if not header:
        return False
    if compact_title_key(header) == compact_title_key(target):
        return True
    # 双页时顶栏可能已是下一章
    delta = catalog_index_delta(catalog_titles or [], target, header)
    return delta is not None and delta == 1


async def verify_reader_on_chapter(page, target_title: str, catalog_titles=None, *, retries: int = 4) -> bool:
    """目录点击后确认阅读器是否落到目标章附近。

    成功条件（满足其一）：
    - 正文出现目标章首/包含目标章名压缩键；
    - 顶栏对齐目标章（或双页下一章）且已抓到非空正文；
    - 目标为封底/文后等无正文装饰项且顶栏已对齐（允许正文为空）。

    禁止「仅顶栏对齐、正文为 0」即成功：滚动模式下目录点击会改顶栏/选中项，
    但 canvas 仍停在旧章或视口外，随后 ArrowRight 会在旧区空转。
    """
    target = resolve_chapter_title(target_title, catalog_titles or []) or normalize_catalog_title(target_title)
    if not target:
        return False
    tkey = compact_title_key(target)
    for i in range(max(1, int(retries))):
        await asyncio.sleep(max(0.2, float(SLEEP_READER_PAGE_RENDER)))
        try:
            chars = await page.evaluate("() => (window.__wr_chars || []).slice(0, 800)")
        except Exception:
            chars = []
        content_hit = False
        has_body = bool(chars)
        if chars:
            sample = "".join(str(c.get("t") or "") for c in chars[:500])
            if tkey and tkey in compact_title_key(sample):
                content_hit = True
            if not content_hit:
                try:
                    rects = await page.evaluate(CANVAS_RECTS_JS)
                except Exception:
                    rects = []
                blocks = build_page_blocks(chars, [], rects, set())
                for b in blocks[:20]:
                    if b.get("type") == "text" and is_chapter_start_text(
                            b.get("text") or "", target):
                        content_hit = True
                        break
        if content_hit:
            return True
        header = await read_chapter_title(page, catalog_titles)
        if reader_chapter_matches(header, target, catalog_titles):
            # 无正文装饰项：顶栏对齐即可（文后/封底常无 canvas 字）
            if is_non_content_catalog_title(target):
                return True
            if has_body:
                return True
        if i + 1 < retries:
            try:
                await force_reader_repaint(page)
                await wait_stable(page, 0, timeout=1.5)
            except Exception:
                pass
    return False


async def fetch_book_title(page):
    info = await page.evaluate("""() => {
        const title = document.querySelector('.readerCatalog_bookInfo_title_txt, .bookInfo_right_header_title')
            ?.textContent?.trim() || document.title.replace(/-.*$/, '').trim();
        const author = document.querySelector('.readerCatalog_bookInfo_author, .bookInfo_author a')
            ?.textContent?.trim() || '';
        return {title, author};
    }""")
    return info.get("title", "未知"), info.get("author", "")


async def dismiss_reader_overlays(page) -> bool:
    """关掉阅读器遮罩/蒙层，避免 wr_mask 拦截目录按钮点击。"""
    removed = await page.evaluate(
        """() => {
            let n = 0;
            document.querySelectorAll(
                '.wr_mask, .wr_mask_Show, [class*="wr_mask"]'
            ).forEach(el => {
                try {
                    el.style.pointerEvents = 'none';
                    el.style.display = 'none';
                    el.remove();
                    n += 1;
                } catch (e) {}
            });
            return n;
        }"""
    )
    return bool(removed)


async def has_visible_catalog_items(page) -> bool:
    """目录面板里是否已有可见目录项。

    宽屏布局下微信读书把目录做成常驻侧栏，`is_reader_catalog_open()` 会判为
    「未遮挡正文」；但目录项其实已经可见，无需再点目录按钮（点了反而收起）。
    """
    try:
        return bool(
            await page.evaluate(
                """() => Array.from(document.querySelectorAll('.readerCatalog_list_item'))
                    .some(el => {
                        const st = window.getComputedStyle(el);
                        if (st.display === 'none' || st.visibility === 'hidden') return false;
                        if (parseFloat(st.opacity || '1') < 0.05) return false;
                        const r = el.getBoundingClientRect();
                        return r.width >= 40 && r.height >= 16
                            && r.bottom > 0 && r.top < window.innerHeight;
                    })"""
            )
        )
    except Exception:
        return False


async def is_reader_catalog_open(page) -> bool:
    """目录/目录搜索层是否真正展开并遮挡阅读区。

    关闭态下微信读书仍会在 DOM 里保留：
    - placeholder=搜索 的 input（宽高常为 0）
    - `.readerCatalog_list_item`（宽高常为 0）
    - `reader_float_search_panel_wrapper`（全屏但 pointer-events:none）
    因此**必须**以「可见且可交互的目录项 / 真搜索态」为准，不能仅凭节点存在判断。
    """
    try:
        return bool(
            await page.evaluate(
                """() => {
                    const visibleBox = (el, minW=20, minH=20) => {
                        if (!el) return false;
                        const st = window.getComputedStyle(el);
                        if (st.display === 'none' || st.visibility === 'hidden') return false;
                        if (parseFloat(st.opacity || '1') < 0.05) return false;
                        if (st.pointerEvents === 'none') return false;
                        const r = el.getBoundingClientRect();
                        if (r.width < minW || r.height < minH) return false;
                        const vw = window.innerWidth, vh = window.innerHeight;
                        if (r.right <= 8 || r.left >= vw - 8) return false;
                        if (r.bottom <= 8 || r.top >= vh - 8) return false;
                        return true;
                    };

                    const visibleCatalogItems = () => Array.from(
                        document.querySelectorAll('.readerCatalog_list_item')
                    ).filter(el => visibleBox(el, 40, 16));

                    // 宽屏下微信读书把目录做成右侧常驻侧栏：它不遮挡正文画布，
                    // 翻页键仍然有效。只有目录面板盖住正文时才算「阻塞翻页」。
                    const blocksReader = () => {
                        const canvases = Array.from(document.querySelectorAll('canvas'))
                            .map(c => c.getBoundingClientRect())
                            .filter(r => r.width > 100 && r.height > 200
                                && r.bottom > 0 && r.top < window.innerHeight);
                        if (!canvases.length) return true;
                        const isCatalog = (el) => !!(el && el.closest
                            && el.closest('[class*="readerCatalog"],[class*="Catalog"]'));
                        let total = 0, covered = 0;
                        for (const r of canvases) {
                            for (let i = 1; i <= 5; i++) {
                                for (let j = 1; j <= 5; j++) {
                                    const x = r.left + r.width * i / 6;
                                    const y = r.top + r.height * j / 6;
                                    if (x < 0 || y < 0 || x > window.innerWidth || y > window.innerHeight) continue;
                                    total += 1;
                                    if (isCatalog(document.elementFromPoint(x, y))) covered += 1;
                                }
                            }
                        }
                        if (!total) return true;
                        // 侧栏只压住半个跨页（宽屏常驻目录）时不算阻塞
                        return covered / total >= 0.6;
                    };

                    // A) 真搜索态：可见「取消」+ 可见可点的搜索输入
                    const cancelBtns = Array.from(document.querySelectorAll('button, a, span, div'))
                        .filter(el => {
                            const t = (el.textContent || '').trim();
                            return t === '取消' && visibleBox(el, 20, 12);
                        });
                    const searchInputs = Array.from(document.querySelectorAll(
                        'input[placeholder*="搜索"], input[type="search"]'
                    )).filter(el => visibleBox(el, 40, 12));
                    if (cancelBtns.length && searchInputs.length) {
                        return blocksReader();
                    }

                    // B) 有可见目录项 = 目录真正展开（最可靠）
                    if (visibleCatalogItems().length > 0) {
                        return blocksReader();
                    }

                    // C) 蒙层 + 可见目录列表（不要用「DOM 里有搜索 input」当证据）
                    const mask = document.querySelector(
                        '.wr_mask_Show, .wr_mask.wr_mask_Show, .wr_mask[class*="Show"]'
                    );
                    if (mask) {
                        const st = window.getComputedStyle(mask);
                        const r = mask.getBoundingClientRect();
                        if (st.display !== 'none' && parseFloat(st.opacity || '1') > 0.05
                            && st.pointerEvents !== 'none'
                            && r.width > 50 && r.height > 50
                            && r.left > -100) {
                            if (document.querySelector('.readerCatalog_list, .readerCatalog_list_scroll_area')
                                && visibleCatalogItems().length > 0) {
                                return blocksReader();
                            }
                        }
                    }

                    // D) 右侧大面板且内部有可见目录项
                    const panels = document.querySelectorAll(
                        '.readerCatalog, .readerCatalog_list_scroll_area'
                    );
                    for (const el of panels) {
                        if (el.closest && el.closest('button')) continue;
                        if (!visibleBox(el, 160, 160)) continue;
                        const r = el.getBoundingClientRect();
                        const hasVisItem = el.querySelector && Array.from(
                            el.querySelectorAll('.readerCatalog_list_item')
                        ).some(it => visibleBox(it, 40, 16));
                        if (!hasVisItem) continue;
                        if (r.width >= 200 && r.height >= 200) {
                            return blocksReader();
                        }
                    }
                    return false;
                }"""
            )
        )
    except Exception:
        return False


async def restore_reader_catalog_styles(page) -> None:
    """清除可能被错误写入的目录样式，避免目录按钮永久失灵。"""
    try:
        await page.evaluate(
            """() => {
                document.querySelectorAll(
                    '.readerCatalog, [class*="readerCatalog"]'
                ).forEach(el => {
                    if (!el.style) return;
                    el.style.removeProperty('display');
                    el.style.removeProperty('visibility');
                    el.style.removeProperty('pointer-events');
                });
            }"""
        )
    except Exception:
        pass


async def close_reader_catalog(page):
    """关闭目录侧栏与遮罩。

    目录开着时 ArrowRight 会在目录列表里移动，不会翻阅读页。

    策略：退搜索态 → Esc → 再点目录按钮收起 → 点遮罩/点左侧正文区 → 再 Esc。
    **绝不** display:none 永久隐藏目录组件，也**绝不**点击搜索按钮。
    """
    closed = False
    try:
        if await dismiss_reader_search(page):
            closed = True
        if not await is_reader_catalog_open(page):
            await dismiss_reader_overlays(page)
            await blur_reader_inputs(page)
            return closed

        closed = True

        # 0) 再清一次搜索态
        await dismiss_reader_search(page)
        await asyncio.sleep(0.1)

        # 1) Esc 退出搜索/收起一层
        for _ in range(3):
            if not await is_reader_catalog_open(page):
                break
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.12)

        # 2) 仅点明确的关闭/取消，绝不点 title=搜索 的按钮
        if await is_reader_catalog_open(page):
            await dismiss_reader_search(page)
            await page.evaluate(
                """() => {
                    for (const el of Array.from(document.querySelectorAll('button, a, span, div'))) {
                        if ((el.textContent || '').trim() === '取消') {
                            const r = el.getBoundingClientRect();
                            if (r.width >= 12 && r.height >= 12 && r.top <= 120) {
                                el.click();
                                break;
                            }
                        }
                    }
                    const closeBtns = Array.from(document.querySelectorAll(
                        '.readerCatalog button, [class*="readerCatalog"] button'
                    ));
                    for (const b of closeBtns) {
                        const t = (b.getAttribute('title') || b.getAttribute('aria-label') || b.textContent || '').trim();
                        if (!t) continue;
                        if (/搜索|search|查找/i.test(t)) continue;
                        if (t === '关闭' || t === '取消' || t === '×' || t === 'x' || t === 'X') {
                            b.click();
                            return;
                        }
                    }
                }"""
            )
            await asyncio.sleep(0.15)

        # 3) 多次 toggle 目录按钮（真实鼠标），避免点了章名后面板仍开着
        for _ in range(3):
            if not await is_reader_catalog_open(page):
                break
            clicked = await page.evaluate(
                """() => {
                    const btn = document.querySelector(
                        'button.readerControls_item.catalog, button[title="目录"]'
                    );
                    if (!btn) return null;
                    const t = (btn.getAttribute('title') || btn.getAttribute('aria-label') || '').trim();
                    if (/搜索|search|查找/i.test(t)) return null;
                    const r = btn.getBoundingClientRect();
                    if (r.width < 8 || r.height < 8) {
                        btn.click();
                        return {js: true};
                    }
                    return {x: r.x + r.width / 2, y: r.y + r.height / 2};
                }"""
            )
            if clicked and not clicked.get("js"):
                try:
                    await page.mouse.click(float(clicked["x"]), float(clicked["y"]))
                except Exception:
                    await page.evaluate(
                        """() => {
                            const btn = document.querySelector(
                                'button.readerControls_item.catalog, button[title="目录"]'
                            );
                            if (btn) btn.click();
                        }"""
                    )
            elif not clicked:
                await page.evaluate(
                    """() => {
                        const btn = document.querySelector(
                            'button.readerControls_item.catalog, button[title="目录"]'
                        );
                        if (btn) btn.click();
                    }"""
                )
            await asyncio.sleep(0.22)

        # 4) 点遮罩 / 点阅读区空白收起（多点位，避开右侧工具条）
        if await is_reader_catalog_open(page):
            await page.evaluate(
                """() => {
                    const masks = Array.from(document.querySelectorAll(
                        '.wr_mask, .wr_mask_Show, [class*="wr_mask"]'
                    ));
                    for (const mask of masks) {
                        const st = window.getComputedStyle(mask);
                        const r = mask.getBoundingClientRect();
                        if (st.display === 'none' || parseFloat(st.opacity || '1') < 0.05) continue;
                        if (st.pointerEvents === 'none') continue;
                        if (r.width < 50 || r.height < 50 || r.left < -100) continue;
                        mask.click();
                        return;
                    }
                }"""
            )
            await asyncio.sleep(0.08)
            for x, y in ((160, 320), (220, 480), (360, 240), (500, 400)):
                if not await is_reader_catalog_open(page):
                    break
                try:
                    await page.mouse.click(float(x), float(y))
                except Exception:
                    pass
                await asyncio.sleep(0.1)

        await dismiss_reader_overlays(page)
        await blur_reader_inputs(page)

        # 5) 最后再 Esc 两下
        for _ in range(2):
            if not await is_reader_catalog_open(page):
                break
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.12)
            await dismiss_reader_overlays(page)
            await blur_reader_inputs(page)

        if await is_reader_catalog_open(page):
            print("  ⚠️  目录侧栏仍未关闭（后续翻页可能失效）")
    except Exception:
        try:
            await dismiss_reader_overlays(page)
        except Exception:
            pass
    return closed



async def open_reader_catalog(page) -> bool:
    """打开目录；若已打开则直接成功。处理 wr_mask 拦截。

    成功标准：出现可见的 `.readerCatalog_list_item`（关闭态 DOM 里虽有节点但宽高为 0）。
    宽屏下微信读书把目录做成常驻侧栏：此时目录项已可见，无需（也不能）再点目录按钮。
    """
    await restore_reader_catalog_styles(page)
    if await is_reader_catalog_open(page) or await has_visible_catalog_items(page):
        await blur_reader_inputs(page)
        return True
    await dismiss_reader_overlays(page)
    await dismiss_reader_search(page)

    async def _click_catalog_btn() -> bool:
        box = await page.evaluate(
            """() => {
                const btn = document.querySelector(
                    'button.readerControls_item.catalog, button[title="目录"]'
                );
                if (!btn) return null;
                // 排除 class 里夹带 search 的误匹配
                const t = (btn.getAttribute('title') || btn.getAttribute('aria-label') || '').trim();
                if (/搜索|search|查找/i.test(t)) return null;
                if (!/catalog/i.test(btn.className || '') && t !== '目录') return null;
                const r = btn.getBoundingClientRect();
                if (r.width < 8 || r.height < 8) {
                    // 仍尝试 JS click（有时布局测量为 0 但仍可点）
                    btn.click();
                    return {js: true};
                }
                return {x: r.x + r.width / 2, y: r.y + r.height / 2};
            }"""
        )
        if not box:
            return False
        if box.get("js"):
            return True
        try:
            await page.mouse.click(float(box["x"]), float(box["y"]))
            return True
        except Exception:
            try:
                await page.click(
                    'button.readerControls_item.catalog, button[title="目录"]',
                    timeout=5000,
                    force=True,
                )
                return True
            except Exception:
                return False

    if not await _click_catalog_btn():
        try:
            await page.click(
                'button.readerControls_item.catalog, button[title="目录"]',
                timeout=5000,
                force=True,
            )
        except Exception:
            await dismiss_reader_overlays(page)
            try:
                await page.click(
                    'button.readerControls_item.catalog, button[title="目录"]',
                    timeout=5000,
                    force=True,
                )
            except Exception:
                return False
    await asyncio.sleep(SLEEP_READER_CATALOG_OPEN)
    if await is_reader_catalog_open(page):
        await blur_reader_inputs(page)
        return True

    # 再试一次 Esc 清场后点击
    await page.keyboard.press("Escape")
    await dismiss_reader_overlays(page)
    await restore_reader_catalog_styles(page)
    await asyncio.sleep(0.2)
    if not await _click_catalog_btn():
        try:
            await page.click(
                'button.readerControls_item.catalog, button[title="目录"]',
                timeout=5000,
                force=True,
            )
        except Exception:
            return False
    await asyncio.sleep(SLEEP_READER_CATALOG_OPEN)
    opened = await is_reader_catalog_open(page)
    if opened:
        # 打开目录后微信读书常把焦点放进搜索框——立刻失焦
        await blur_reader_inputs(page)
    return opened



CATALOG_HARVEST_JS = r"""() => {
    const sc = document.querySelector(
        '.readerCatalog_list_scroll_area, [class*="readerCatalog_list_scroll"]'
    );
    const scRect = sc ? sc.getBoundingClientRect() : null;
    return Array.from(document.querySelectorAll('.readerCatalog_list_item')).map((el) => {
        const titleEl = el.querySelector(
            '[class*="title"], .readerCatalog_list_item_title, .chapterItem_title'
        );
        const r = el.getBoundingClientRect();
        return {
            title: ((titleEl && titleEl.textContent) || el.textContent || '').trim(),
            pos: Math.round(scRect ? (r.top - scRect.top + sc.scrollTop) : r.top),
        };
    });
}"""


async def scrape_catalog_titles(page) -> list[str]:
    """打开目录后尽量滚完整表，按条目位置抓取全部章名（保留重名章）。

    位置是条目的身份（见 `merge_catalog_harvest`），所以同名章一个都不会丢；
    返回顺序即目录顺序。
    """
    positions: dict[int, str] = {}

    async def harvest():
        merge_catalog_harvest(await page.evaluate(CATALOG_HARVEST_JS), positions)

    await harvest()
    # 虚拟列表：向下滚几次尽量收全
    for _ in range(40):
        moved = await page.evaluate(
            """() => {
                const sc = document.querySelector(
                    '.readerCatalog_list_scroll_area, [class*="readerCatalog_list_scroll"]'
                );
                if (!sc) return false;
                const before = sc.scrollTop;
                const max = Math.max(0, sc.scrollHeight - sc.clientHeight);
                if (before >= max - 1) return false;
                sc.scrollTop = Math.min(max, before + Math.max(sc.clientHeight * 0.9, 120));
                return sc.scrollTop > before;
            }"""
        )
        if not moved:
            break
        await asyncio.sleep(max(0.05, float(SLEEP_READER_CATALOG_SCROLL) * 0.15))
        await harvest()

    # 滚回顶部，便于点首项
    await page.evaluate(
        """() => {
            const sc = document.querySelector(
                '.readerCatalog_list_scroll_area, [class*="readerCatalog_list_scroll"]'
            );
            if (sc) sc.scrollTop = 0;
        }"""
    )
    await asyncio.sleep(SLEEP_READER_CATALOG_SCROLL)
    return clean_catalog_titles([positions[k] for k in sorted(positions)])


async def goto_first_chapter(page, catalog_path=None):
    """打开目录、保存章名列表、点击第一项；返回清洗后的首章标题。"""
    first_title = ""
    try:
        if not await open_reader_catalog(page):
            raise RuntimeError("无法打开目录")
        titles = await scrape_catalog_titles(page)
        if titles and catalog_path:
            with open(catalog_path, "w", encoding="utf-8") as f:
                json.dump(titles, f, ensure_ascii=False)
        # 目录滚回顶部后，用真实鼠标点首项（Vue 对 element.click() 常不跳转）
        await page.evaluate(
            """() => {
                const sc = document.querySelector(
                    '.readerCatalog_list_scroll_area, [class*="readerCatalog_list_scroll"]'
                );
                if (sc) sc.scrollTop = 0;
            }"""
        )
        await asyncio.sleep(max(0.1, float(SLEEP_READER_CATALOG_SCROLL) * 0.3))
        want = titles[0] if titles else ""
        clicked = await click_catalog_list_item(page, want)
        first_title = normalize_catalog_title(clicked) or want
        await asyncio.sleep(SLEEP_READER_CATALOG_CLICK)
        await dismiss_reader_search(page)
        await close_reader_catalog(page)
        await asyncio.sleep(SLEEP_READER_CATALOG_CLOSE)
        if await is_reader_catalog_open(page):
            await close_reader_catalog(page)
    except Exception as e:
        print(f"  ⚠️  目录跳转异常: {e}")
    # 阅读器可能停在「上次读到」的位置：点首项后画布抓取缓冲里还留着旧页文本，
    # 直接抓会把上一页正文并进首页（历史现象：首页混进「版权信息」重复块，或
    # 中段某章的正文，成品里凭空多出一章重复内容）。先清缓冲再重绘一次。
    try:
        await page.evaluate("() => window.__wr_reset && window.__wr_reset()")
        await force_reader_repaint(page)
        await wait_stable(page, 0, timeout=2.0)
    except Exception:
        pass
    # 顶栏可能滞后/读空：多读几次，仍空则用目录首项
    header = ""
    for _ in range(5):
        header = await read_chapter_title(page, load_catalog_titles(catalog_path) if catalog_path else None,
                                          fallback=first_title)
        if header:
            break
        await asyncio.sleep(0.3)
    if not header:
        header = first_title
    print(f"  ✅ 已跳到全书开头，当前:「{header}」(点击首项「{first_title}」)")
    return header


def save_chapter(ch_title, blocks, ch_idx, md_dir, raw_dir, *, allow_empty=False):
    title = display_chapter_title(ch_title, ch_idx)
    body, img_records = render_chapter_md(title, blocks, ch_idx)
    text_len = sum(len(b["text"]) for b in blocks if b["type"] == "text")
    if text_len == 0 and not img_records:
        if not allow_empty:
            return 0, []
        # 故意空章（短诗被顶栏越过等）：写仅标题占位，保证续传编号前进
        body = f"# {title}\n"
    with open(os.path.join(md_dir, f"{ch_idx:04d}.md"), "w", encoding="utf-8") as f:
        f.write(body)
    with open(os.path.join(raw_dir, f"{ch_idx:04d}.json"), "w", encoding="utf-8") as f:
        json.dump({"title": title, "images": img_records, "text_len": text_len},
                  f, ensure_ascii=False)
    return text_len, img_records


def chapter_saved(text_len, images):
    """章节只有实际写入文字或图片时才算本次新增。"""
    return bool(text_len or images)


def blocks_have_content(blocks) -> bool:
    """块里是否有实际内容（文字行或图片）。

    只有图片的章节是真实存在的：部分书的「作者简介」「插图」整页是扫描图片，
    没有可提取的文字。补漏若只认文字，这类章会被判成「未抓到正文」永远补不上。
    """
    for b in blocks or []:
        if b.get("type") == "img":
            return True
        if b.get("type") == "text" and (b.get("text") or "").strip():
            return True
    return False


def chapters_to_fill(missing, max_chapters: int = 12) -> list[tuple[int, str]]:
    """补漏本次要处理的章节：按目录顺序取前 N 个。

    缺口比上限还多时（多半是先前的整本并章这类硬故障），取**最前面** N 章：
    顺序可预期，剩下的缺口由调用方在日志里明确报出并提示整本重抓。
    """
    items = list(missing or [])
    if max_chapters is None or max_chapters <= 0:
        return items
    return items[:max_chapters]


# 目录项标题匹配（脚本内复用）：去零宽字符/进度文案，短标题只认全等
CATALOG_TITLE_MATCH_JS = r"""
    const strip = (s) => String(s || '')
        .replace(/[\u200b\u200c\u200d\ufeff\u2060]/g, '')
        .replace(/(当前读到|已读到|读到)\s*\d+\s*%?\s*$/g, '')
        .replace(/\s*\d+\s*%\s*$/g, '')
        .trim();
    const compact = (s) => String(s || '')
        .replace(/[\u200b\u200c\u200d\ufeff\u2060]/g, '')
        .replace(/\s+/g, '');
    const matchTitle = (t, tgt) => {
        if (!t) return false;
        if (!tgt) return true;
        if (t === tgt) return true;
        const tc = compact(t), gc = compact(tgt);
        if (tc && gc && tc === gc) return true;
        // 短标题只允许精确/压缩全等，避免「春日」点到「春日京中有怀」
        if (gc.length <= 4 || tc.length <= 4) return false;
        if (tc.startsWith(gc) || gc.startsWith(tc)) {
            const b = Math.abs(tc.length - gc.length);
            return Math.min(tc.length, gc.length) >= 4 && b <= 8;
        }
        return false;
    };
    const itemTitle = (el) => {
        const titleEl = el.querySelector(
            '[class*="title"], .readerCatalog_list_item_title, .chapterItem_title'
        );
        return strip((titleEl && titleEl.textContent) || el.textContent || '');
    };
    const catalogItems = () => Array.from(
        document.querySelectorAll('.readerCatalog_list_item')
    ).filter((el) => !(el.closest && el.closest('form, [class*="searchInput"], [class*="SearchInput"]')));
"""


async def scroll_catalog_to_title(page, target_title: str) -> str:
    """把目录列表精确滚到目标章（按 DOM 偏移，不靠索引比例估算）。

    目录项长短不一，按「目录序号/总数」估算滚动位置会偏出屏幕，目标项既没进
    视口、单向滚动又找不回来（汉宫春（呈张别驾）/健忘一首 就是这么漏跳的）。
    找到就返回匹配到的原文，找不到返回空串。
    """
    target = normalize_catalog_title(target_title)
    if not target:
        return ""
    return await page.evaluate(
        f""" (target) => {{
            {CATALOG_TITLE_MATCH_JS}
            const sc = document.querySelector(
                '.readerCatalog_list_scroll_area, [class*="readerCatalog_list_scroll"]'
            );
            for (const el of catalogItems()) {{
                const t = itemTitle(el);
                if (!matchTitle(t, target)) continue;
                const r = el.getBoundingClientRect();
                if (sc) {{
                    const cr = sc.getBoundingClientRect();
                    sc.scrollTop = sc.scrollTop + (r.top - cr.top)
                        - Math.max(0, (sc.clientHeight - r.height) / 2);
                }} else {{
                    el.scrollIntoView({{block: 'center'}});
                }}
                return t;
            }}
            return '';
        }}""",
        target,
    ) or ""



async def click_catalog_list_item(page, target_title: str = "") -> str:
    """用真实鼠标点击目录项（Vue 对纯 JS click 常无响应）。

    - target_title 为空：点第一个可见项（用于跳到全书开头）
    - target_title 非空：只点匹配项；当前屏找不到则返回 ""（调用方滚目录再试）
      **绝不**在指定目标时退回点击首项，否则会误跳到「版权信息」。
    """
    target = normalize_catalog_title(target_title)
    info = await page.evaluate(
        r"""(target) => {
            const strip = (s) => String(s || '')
                .replace(/[\u200b\u200c\u200d\ufeff\u2060]/g, '')
                .replace(/(当前读到|已读到|读到)\s*\d+\s*%?\s*$/g, '')
                .replace(/\s*\d+\s*%\s*$/g, '')
                .trim();
            const visible = (el) => {
                if (!el) return false;
                const st = window.getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden') return false;
                if (parseFloat(st.opacity || '1') < 0.05) return false;
                const r = el.getBoundingClientRect();
                return r.width >= 40 && r.height >= 12
                    && r.right > 0 && r.left < window.innerWidth
                    && r.bottom > 0 && r.top < window.innerHeight;
            };
            const matchTitle = (t, tgt) => {
                if (!t) return false;
                if (!tgt) return true;
                if (t === tgt) return true;
                const compact = (s) => String(s || '').replace(/[\u200b\u200c\u200d\ufeff\u2060]/g, '').replace(/\s+/g, '');
                const tc = compact(t), gc = compact(tgt);
                if (tc && gc && tc === gc) return true;
                // 短标题只允许精确/压缩全等，避免「春日」点到「春日京中有怀」
                if (gc.length <= 4 || tc.length <= 4) return false;
                if (tc.startsWith(gc) || gc.startsWith(tc)) {
                    const b = Math.abs(tc.length - gc.length);
                    return Math.min(tc.length, gc.length) >= 4 && b <= 8;
                }
                return false;
            };
            const items = Array.from(document.querySelectorAll('.readerCatalog_list_item'));
            const scored = [];
            for (const el of items) {
                if (el.closest && el.closest('form, [class*="searchInput"], [class*="SearchInput"]')) {
                    continue;
                }
                if (!visible(el)) continue;
                const titleEl = el.querySelector(
                    '[class*="title"], .readerCatalog_list_item_title, .chapterItem_title'
                );
                const t = strip((titleEl && titleEl.textContent) || el.textContent || '');
                if (!t) continue;
                if (!matchTitle(t, target)) continue;
                let score = 0;
                if (t === target) score = 100;
                else if (t.startsWith(target) || target.startsWith(t)) score = 80;
                else score = 50;
                scored.push({el, t, score});
            }
            scored.sort((a, b) => b.score - a.score);
            let pick = scored.length ? scored[0].el : null;
            let raw = scored.length ? scored[0].t : '';
            if (!pick && !target) {
                pick = items.find(el => visible(el)) || null;
                if (pick) {
                    const titleEl = pick.querySelector(
                        '[class*="title"], .readerCatalog_list_item_title, .chapterItem_title'
                    );
                    raw = strip((titleEl && titleEl.textContent) || pick.textContent || '');
                }
            }
            if (!pick) return null;
            pick.scrollIntoView({block: 'center'});
            const r = pick.getBoundingClientRect();
            if (r.width < 20 || r.height < 10) return null;
            return {
                raw,
                x: r.x + Math.min(Math.max(r.width / 2, 20), 120),
                y: r.y + r.height / 2,
                w: r.width,
                h: r.height,
            };
        }""",
        target,
    )
    if not info:
        return ""
    raw = normalize_catalog_title(str(info.get("raw") or ""))
    if target:
        if not raw:
            return ""
        rk, tk = compact_title_key(raw), compact_title_key(target)
        exact = raw == target or (rk and tk and rk == tk)
        if not exact:
            # 非精确时允许较长标题的前缀包含，但短标题必须精确
            if not rk or not tk or min(len(rk), len(tk)) <= 4:
                return ""
            if not (rk.startswith(tk) or tk.startswith(rk)):
                return ""
            if abs(len(rk) - len(tk)) > 8:
                return ""
    try:
        x, y = float(info["x"]), float(info["y"])
        w, h = float(info.get("w") or 0), float(info.get("h") or 0)
        if w >= 20 and h >= 10:
            await page.mouse.click(x, y)
        else:
            return ""
    except Exception:
        return ""
    return raw


async def scroll_catalog_to_index(page, index) -> bool:
    """按目录序号把目标项滚进视口（列表全量渲染，序号即目录序号）。

    滚动断言两遍：面板刚打开时会自己平滑滚到「当前章」，一次滚动可能被它的
    动画覆盖，随后按坐标点击就会点到当前章那一行（看起来像「点了没反应」）。
    """
    try:
        index = int(index)
    except (TypeError, ValueError):
        return False
    try:
        for _ in range(2):
            moved = await page.evaluate(
                """(index) => {
                    const sc = document.querySelector(
                        '.readerCatalog_list_scroll_area, [class*="readerCatalog_list_scroll"]'
                    );
                    const el = Array.from(
                        document.querySelectorAll('.readerCatalog_list_item')
                    )[index];
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (sc) {
                        const cr = sc.getBoundingClientRect();
                        sc.scrollTop = sc.scrollTop + (r.top - cr.top)
                            - Math.max(0, (sc.clientHeight - r.height) / 2);
                    } else {
                        el.scrollIntoView({block: 'center'});
                    }
                    return true;
                }""",
                index,
            )
            if not moved:
                return False
            await asyncio.sleep(max(0.15, float(SLEEP_READER_CATALOG_SCROLL) * 0.3))
        return True
    except Exception:
        return False


# 目录序号 ↔ 阅读进度百分比的容差（兜底落地判定用）
CATALOG_INDEX_PROGRESS_TOLERANCE = 15.0


def catalog_index_progress_window(cat_idx, total) -> tuple[float, float]:
    """目录序号大致对应的阅读进度区间。

    并章页（李纾诗全集「让皇帝庙乐章」页里含「迎神/奠币/迎俎」）与同名章页
    的顶栏常显示卷/组名、正文首屏也不含目标章名，标题式落地校验会误判；
    进度百分比与目录序号近似线性，可作粗判兜底。
    """
    try:
        cat_idx = int(cat_idx)
        total = int(total)
    except (TypeError, ValueError):
        return 0.0, 100.0
    if total <= 1:
        return 0.0, 100.0
    expected = 100.0 * max(0, min(cat_idx, total - 1)) / (total - 1)
    return (
        max(0.0, expected - CATALOG_INDEX_PROGRESS_TOLERANCE),
        min(100.0, expected + CATALOG_INDEX_PROGRESS_TOLERANCE),
    )


async def reader_progress_in_catalog_window(
    page, catalog_titles, cat_idx, *, exclude_pct=None
) -> bool:
    """阅读进度是否落在该目录序号对应的区间（且位置确实动过）。"""
    if cat_idx is None:
        return False
    pct = await read_reader_progress_percent(page)
    if pct is None:
        return False
    if exclude_pct is not None and pct == exclude_pct:
        return False
    low, high = catalog_index_progress_window(cat_idx, len(catalog_titles or []))
    return low <= pct <= high


async def click_catalog_item_at_index(page, index, expect_title: str = "") -> str:
    """真实鼠标点目录里第 index 项（0-based）；标题对不上返回空串。

    同名章必须按序号点：两组乐章都有「迎神/送神」、全宋词「浣溪沙」出现 178 次，
    按标题只会命中**第一个**同名项——续传就落到已导出章上，随后整段空翻。
    目录序号与 DOM 顺序一一对应（目录全量渲染，抓取时按位置排序，见
    `merge_catalog_harvest`）；序号对不上（目录文件来自旧版按标题去重的抓取）
    时返回空串——调用方只在标题**唯一**时才允许退回按标题找。
    """
    target = normalize_catalog_title(expect_title)
    try:
        index = int(index)
    except Exception:
        return ""
    last_info = None
    for _ in range(5):
        try:
            info = await page.evaluate(
                r"""(args) => {
                    const strip = (s) => String(s || '')
                        .replace(/[\u200b\u200c\u200d\ufeff\u2060]/g, '')
                        .replace(/(当前读到|已读到|读到)\s*\d+\s*%?\s*$/g, '')
                        .replace(/\s*\d+\s*%\s*$/g, '')
                        .trim();
                    const sc = document.querySelector(
                        '.readerCatalog_list_scroll_area, [class*="readerCatalog_list_scroll"]'
                    );
                    const el = Array.from(
                        document.querySelectorAll('.readerCatalog_list_item')
                    )[args.index];
                    if (!el) return null;
                    const titleEl = el.querySelector(
                        '[class*="title"], .readerCatalog_list_item_title, .chapterItem_title'
                    );
                    const raw = strip(
                        (titleEl && titleEl.textContent) || el.textContent || ''
                    );
                    const r = el.getBoundingClientRect();
                    const cr = sc ? sc.getBoundingClientRect() : null;
                    const visible = cr
                        ? (r.top >= cr.top - 2 && r.bottom <= cr.bottom + 2)
                        : true;
                    if (r.width < 20 || r.height < 10) return null;
                    return {
                        raw,
                        visible,
                        x: r.x + Math.min(Math.max(r.width / 2, 20), 120),
                        y: r.y + r.height / 2,
                    };
                }""",
                {"index": index},
            )
        except Exception:
            return ""
        if not info:
            return ""
        raw = normalize_catalog_title(str(info.get("raw") or ""))
        if target and compact_title_key(raw) != compact_title_key(target):
            return ""
        if not info.get("visible"):
            # 先按容器偏移滚进来再点：scrollIntoView 是平滑滚动，
            # 紧接着读 rect 会拿到旧坐标，点到别的章上去。
            await scroll_catalog_to_index(page, index)
            await asyncio.sleep(max(0.15, float(SLEEP_READER_CATALOG_SCROLL) * 0.3))
            last_info = None
            continue
        # 目录面板打开时会自己滚到当前章（平滑动画）：坐标连着两次一致才点，
        # 动画途中的坐标会把点击落到隔壁章上。
        if last_info and abs(last_info["y"] - info["y"]) <= 1 and abs(
                last_info["x"] - info["x"]) <= 1:
            try:
                await page.mouse.click(float(info["x"]), float(info["y"]))
            except Exception:
                return ""
            return raw
        last_info = info
        await asyncio.sleep(max(0.1, float(SLEEP_READER_CATALOG_SCROLL) * 0.25))
    if last_info:
        try:
            await page.mouse.click(float(last_info["x"]), float(last_info["y"]))
        except Exception:
            return ""
        return normalize_catalog_title(str(last_info.get("raw") or ""))
    return ""


async def goto_catalog_chapter(page, target_title: str, catalog_titles=None,
                               cat_idx=None) -> str:
    """打开目录并点击目标章名；成功返回实际点到的清洗标题，失败返回空串。

    cat_idx 给出目标在目录里的序号时优先**按序号点**：同名章按标题只会命中
    第一个同名项。序号对不上或没给序号时才按标题找。
    点击后必须校验顶栏/正文已落到目标章，避免“点了但还在上一章”。
    失败时务必关闭目录，避免侧栏常开挡住翻页。
    """
    target = normalize_catalog_title(target_title)
    if not target:
        return ""
    try:
        if not await open_reader_catalog(page):
            print(f"  ⚠️  无法打开目录以跳转「{target}」")
            await close_reader_catalog(page)
            return ""

        land_fails = 0

        def title_ok(hit: str) -> bool:
            return bool(
                hit == target
                or (
                    hit and target
                    and (hit in target or target in hit)
                    and min(len(hit), len(target)) >= 2
                    and abs(len(hit) - len(target)) <= 12
                )
            )

        async def verify_landed(hit: str) -> str:
            """点击后的落地校验；返回 'ok' / 'retry' / 'giveup'。"""
            nonlocal land_fails
            await asyncio.sleep(SLEEP_READER_CATALOG_CLICK)
            await dismiss_reader_search(page)
            await close_reader_catalog(page)
            await asyncio.sleep(SLEEP_READER_CATALOG_CLOSE)
            for _ in range(4):
                if not await is_reader_catalog_open(page):
                    break
                await close_reader_catalog(page)
                await asyncio.sleep(0.12)
            # 点击成功 ≠ 真正跳转成功：必须校验顶栏/正文
            try:
                await page.evaluate("() => window.__wr_reset && window.__wr_reset()")
            except Exception:
                pass
            await force_reader_repaint(page)
            await recover_reader_text_after_nav(page, allow_nudge=False)
            if await verify_reader_on_chapter(page, target, catalog_titles, retries=3):
                return "ok"
            header = await read_chapter_title(page, catalog_titles)
            land_fails += 1
            print(
                f"    … 目录点击后未落到「{target[:20]}」"
                f"（顶栏「{(header or '空')[:20]}」），"
                f"关闭目录后重试（{land_fails}/3）"
            )
            await close_reader_catalog(page)
            await asyncio.sleep(0.2)
            if land_fails >= 3:
                print(f"  ⚠️  目录跳转「{target[:20]}」连续未落地，放弃并关闭目录")
                return "giveup"
            await open_reader_catalog(page)
            return "retry"

        # 同名章优先按序号点（按标题只会点到第一个同名项）
        if cat_idx is not None:
            before_pct = await read_reader_progress_percent(page)
            for attempt in range(2):
                if await scroll_catalog_to_index(page, cat_idx):
                    await asyncio.sleep(
                        max(0.05, float(SLEEP_READER_CATALOG_SCROLL) * 0.3))
                hit = await click_catalog_item_at_index(page, cat_idx, target)
                if not hit or not title_ok(hit):
                    break
                print(
                    f"    … 目录按序号点第 {int(cat_idx) + 1} 项"
                    f"「{hit[:24]}」{'（重试）' if attempt else ''}"
                )
                outcome = await verify_landed(hit)
                if outcome == "ok":
                    return hit or target
                if await reader_progress_in_catalog_window(
                        page, catalog_titles, cat_idx, exclude_pct=before_pct):
                    print(
                        f"    … 目录按序号 {int(cat_idx) + 1} 已落地："
                        f"顶栏未对齐但阅读进度已进该区间（并章/同名页常见）"
                    )
                    return hit or target
                if outcome == "giveup":
                    break
                if not await is_reader_catalog_open(page):
                    await open_reader_catalog(page)
            if catalog_title_occurrences(catalog_titles, target) > 1:
                # 同名章退回按标题找必然跳到第一个同名项，等于跳错章
                print(
                    f"  ⚠️  目录「{target[:24]}」有多个同名项，按序号跳转未成功，"
                    f"放弃按标题兜底（否则会跳到第一个同名项）"
                )
                return ""

        if not await is_reader_catalog_open(page):
            if not await open_reader_catalog(page):
                print(f"  ⚠️  无法打开目录以跳转「{target}」")
                return ""
        # 先按 DOM 偏移把目标项精确滚进视口（按索引比例估算会滚过头，目标就再也找不回来）
        scrolled_to = await scroll_catalog_to_title(page, target)
        if scrolled_to:
            await asyncio.sleep(max(0.05, float(SLEEP_READER_CATALOG_SCROLL) * 0.3))
        # 长目录（数百章）按索引先粗定位，再细滚找，避免末章滚不到
        cat_n = len(catalog_titles or [])
        cat_i = catalog_index(catalog_titles, target) if catalog_titles else None
        if not scrolled_to and cat_i is not None and cat_n > 1:
            ratio = max(0.0, min(1.0, float(cat_i) / float(cat_n - 1)))
            try:
                await page.evaluate(
                    """(ratio) => {
                        const sc = document.querySelector(
                            '.readerCatalog_list_scroll_area, [class*="readerCatalog_list_scroll"]'
                        );
                        if (!sc) return;
                        const max = Math.max(0, sc.scrollHeight - sc.clientHeight);
                        sc.scrollTop = Math.round(max * ratio);
                    }""",
                    ratio,
                )
                await asyncio.sleep(max(0.05, float(SLEEP_READER_CATALOG_SCROLL) * 0.2))
            except Exception:
                pass
        for _ in range(160):
            # 目录内若误入搜索态，先退回列表
            await dismiss_reader_search(page)
            await blur_reader_inputs(page)
            clicked = await click_catalog_list_item(page, target)
            if clicked:
                hit = normalize_catalog_title(clicked)
                if not title_ok(hit):
                    print(
                        f"    … 目录点到「{(hit or '')[:24]}」≠目标「{target[:24]}」，继续滚找"
                    )
                else:
                    outcome = await verify_landed(hit)
                    if outcome == "ok":
                        return hit or target
                    if outcome == "giveup":
                        break
                    continue

            moved = await page.evaluate(
                """() => {
                    const sc = document.querySelector(
                        '.readerCatalog_list_scroll_area, [class*="readerCatalog_list_scroll"]'
                    );
                    if (!sc) return false;
                    const before = sc.scrollTop;
                    const max = Math.max(0, sc.scrollHeight - sc.clientHeight);
                    if (before >= max - 1) return false;
                    sc.scrollTop = Math.min(
                        max, before + Math.max(sc.clientHeight * 0.85, 100)
                    );
                    return sc.scrollTop > before;
                }"""
            )
            if not moved:
                break
            await asyncio.sleep(max(0.05, float(SLEEP_READER_CATALOG_SCROLL) * 0.15))

        print(f"  ⚠️  目录中未找到「{target}」")
    except Exception as e:
        print(f"  ⚠️  目录跳转「{target}」异常: {e}")
    finally:
        try:
            await close_reader_catalog(page)
        except Exception:
            pass
    return ""


async def run_session(book_id, md_dir, raw_dir, start_idx, seen_imgs,
                      goto_first=False, catalog_path=None, headless=False,
                      reader_width=None, reader_height=None,
                      force_single_page=None, prefer_largest=None):
    reached_end = False
    # catalog_positions：完整目录（含同名章），位置类判断（进度/下一章/按序号跳转）用；
    # catalog_titles：会话里的旧启发式用的视图（标题唯一），按本次续传锚点所在段落取
    # ——目录若整段重复（译文卷 + 原文卷），后段会被按标题去重整段吞掉（见
    # session_catalog_view）。
    catalog_positions = load_catalog_titles(catalog_path) if catalog_path else []
    session_anchor_idx = session_anchor_index(md_dir, catalog_positions)
    catalog_titles = session_catalog_view(catalog_positions, session_anchor_idx)
    last_cat_title = catalog_titles[-1] if catalog_titles else ""
    async with async_playwright() as p:
        viewport = reader_viewport(
            reader_width, reader_height, prefer_largest=prefer_largest)
        ctx = await launch_weread_context(
            p, headless=headless, viewport=viewport)
        if not await ensure_logged_in(
                ctx, allow_interactive_login=not headless):
            await ctx.close()
            if headless:
                raise RuntimeError(
                    "无头模式下检测到未登录/登录页，已终止。"
                    "请去掉 --headless 扫码登录，或确认 cache/browser_profile 登录态有效后重试。"
                )
            return "", "", 0, 0, start_idx, False, False

        page = await ctx.new_page()
        await page.add_init_script(CANVAS_HOOK)
        print("\n  打开阅读器...")
        # 先按目标尺寸拉窗口，避免 profile 恢复成矮窗导致每页只有几行
        try:
            sized = await ensure_browser_window_size(
                page, viewport, prefer_largest=prefer_largest)
            if sized.get("width") and sized.get("height"):
                print(
                    f"  🪟 浏览器窗口: {sized['width']}x{sized['height']}"
                    f"（目标 {viewport['width']}x{viewport['height']}）"
                )
        except Exception as e:
            print(f"  ⚠️  调整浏览器窗口失败: {e}")
        # 用 domcontentloaded + 固定等待，避免阅读器页长连接/轮询导致 networkidle 永不触发而超时。
        await page.goto(
            f"https://weread.qq.com/web/reader/{book_id}",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        await asyncio.sleep(SLEEP_READER_AFTER_LOAD)
        # 导航后 profile 可能再次改尺寸，再拉一次
        try:
            await ensure_browser_window_size(
                page, viewport, prefer_largest=prefer_largest)
        except Exception:
            pass
        viewport = await ensure_configured_viewport(page, viewport)
        if headless and await page_needs_login(page):
            await ctx.close()
            raise RuntimeError(
                "无头模式下打开阅读器后出现登录页，已终止。"
                "请去掉 --headless 扫码登录后再试。"
            )

        if force_single_page is None:
            force_single_page = READER_FORCE_SINGLE_PAGE
        viewport = await ensure_reader_layout(
            page, viewport, force_single_page=force_single_page)
        # 上下滚动会长文空转；优先切到左右翻页再抓取/续传
        await ensure_horizontal_paging_mode(page)

        book_title, book_author = await fetch_book_title(page)
        bootstrap_title = ""
        if goto_first:
            bootstrap_title = await goto_first_chapter(page, catalog_path) or ""
            if catalog_path:
                catalog_positions = load_catalog_titles(catalog_path)
            catalog_titles = session_catalog_view(
                catalog_positions, session_anchor_idx)
            last_cat_title = catalog_titles[-1] if catalog_titles else ""
        elif catalog_path and not catalog_titles:
            catalog_positions = load_catalog_titles(catalog_path)
            catalog_titles = session_catalog_view(
                catalog_positions, session_anchor_idx)
            last_cat_title = catalog_titles[-1] if catalog_titles else ""

        await focus_reader_for_keyboard(page)
        await asyncio.sleep(SLEEP_READER_AFTER_HOOK)

        current_chapter = await read_chapter_title(
            page, catalog_titles, fallback=bootstrap_title)
        # 顶栏仍空且是全书开头：用目录首项，保证后续能按目录顺序切章
        if not current_chapter and catalog_titles and (goto_first or start_idx <= 1):
            current_chapter = catalog_titles[0]
        # 续传：阅读器常停在错误位置，目录跳到「已导出最后一章」的下一章
        if (not goto_first) and start_idx > 1 and catalog_titles:
            from_md_title, _ = get_last_chapter_title(md_dir)
            anchor = normalize_catalog_title(from_md_title or "")
            # 续传进度按目录对齐定位：同名章（两组乐章都有「迎神/送神」）不能用
            # 「同名第一项」，否则锚点退到已导出章上，只能整段空翻后重开失败。
            progress = disk_catalog_progress(md_dir, catalog_positions)
            if progress:
                anchor = progress[1]
            # 已导出正文末章后仅剩封底等无正文项：直接视为全书完成
            complete = (
                is_disk_export_complete(md_dir, catalog_positions)
                if progress
                else bool(anchor) and is_export_complete_after(anchor, catalog_titles)
            )
            if complete:
                rest = (
                    list(catalog_positions[progress[0] + 1 :])
                    if progress
                    else catalog_titles_after(catalog_titles, anchor)
                )
                rest_hint = "、".join((t[:12] for t in rest[:3])) if rest else "目录末"
                print(
                    f"  … 上次「{anchor[:24]}」后仅剩非正文目录项"
                    f"（{rest_hint}），视为全书抓取完成"
                )
                await page.close(); await ctx.close()
                return book_title, book_author, 0, 0, start_idx, True, False
            _nxt_idx, nxt = disk_resume_target(md_dir, catalog_positions, anchor)
            if nxt and is_non_content_catalog_title(nxt):
                print(
                    f"  … 下一章「{nxt[:24]}」为无正文目录项，视为全书抓取完成"
                )
                await page.close(); await ctx.close()
                return book_title, book_author, 0, 0, start_idx, True, False
            if nxt:
                cur_resolved = resolve_chapter_title(
                    current_chapter or "", catalog_titles)
                need_jump = compact_title_key(cur_resolved) != compact_title_key(nxt)
                if need_jump:
                    print(
                        f"  … 续传定位：目录跳到「{nxt[:32]}」"
                        f"（接在「{(anchor or '')[:24]}」后；"
                        f"顶栏曾是「{(current_chapter or '')[:20]}」）"
                    )
                    jumped = await goto_catalog_chapter(
                        page, nxt, catalog_positions, cat_idx=_nxt_idx)
                    for _ in range(3):
                        await close_reader_catalog(page)
                        if not await is_reader_catalog_open(page):
                            break
                    await blur_reader_inputs(page)
                    await focus_reader_for_keyboard(page)
                    await recover_reader_text_after_nav(page)
                    if jumped:
                        # 以目标章为准；顶栏双页常显示下一章名，不能盲信
                        current_chapter = resolve_chapter_title(
                            jumped, catalog_titles) or nxt
                    else:
                        # 目标为封底等无正文项，或已导出章后仅剩无正文项：未落地也算完成
                        if is_non_content_catalog_title(nxt) or (
                            anchor and is_export_complete_after(anchor, catalog_titles)
                        ):
                            print(
                                f"  ⚠️  续传跳转「{nxt[:24]}」未落地，"
                                f"该目标为无正文/书末项，视为全书抓取完成"
                            )
                            for _ in range(5):
                                await close_reader_catalog(page)
                                if not await is_reader_catalog_open(page):
                                    break
                                await page.keyboard.press("Escape")
                                await asyncio.sleep(0.15)
                            await page.close(); await ctx.close()
                            return book_title, book_author, 0, 0, start_idx, True, False
                        # 未落地：不要假装已在目标章（会把附录正文灌进末章）。
                        # 保留阅读器当前章，后续靠正文切章/翻页前进；末章则重开或收尾。
                        print(
                            f"  ⚠️  续传目录未确认落到「{nxt[:24]}」，"
                            f"保持当前位置「{(current_chapter or '空')[:20]}」并关闭目录"
                        )
                        for _ in range(5):
                            await close_reader_catalog(page)
                            if not await is_reader_catalog_open(page):
                                break
                            await page.keyboard.press("Escape")
                            await asyncio.sleep(0.15)
                        # 近书末：续传跳转失败且进度≥99%，直接收尾
                        pct = await read_reader_progress_percent(page)
                        if pct is not None and pct >= NEAR_END_PROGRESS_PERCENT:
                            print(
                                f"  … 阅读进度 {pct}% 且续传跳转失败，"
                                f"视为全书抓取完成"
                            )
                            await page.close(); await ctx.close()
                            return book_title, book_author, 0, 0, start_idx, True, False
                        # 若当前已在目标前一章，逻辑仍对准 nxt，靠线性翻页进入
                        cur_now = resolve_chapter_title(
                            await read_chapter_title(page, catalog_titles) or current_chapter,
                            catalog_titles,
                        )
                        if cur_now and compact_title_key(cur_now) == compact_title_key(nxt):
                            current_chapter = nxt
                        elif cur_now:
                            current_chapter = cur_now
                        else:
                            current_chapter = nxt
                else:
                    current_chapter = nxt
        ch_idx = start_idx
        # 章进度：目录正文项总数（去掉封面/版权页等无正文项），日志里输出「17/99」
        total_chapters = len(content_catalog_titles(catalog_titles))

        def chapter_progress(idx) -> str:
            return chapter_progress_label(idx, total_chapters)

        print(f"  📖 {book_title} — {book_author}")
        if total_chapters > 0:
            print(f"  会话开始:「{current_chapter}」(第 {chapter_progress(ch_idx)} 章)")
        else:
            print(f"  会话开始:「{current_chapter}」")
        ch_blocks = []
        total_chars = total_imgs = 0
        chapters_this_session = 0
        stale = 0
        empty_page_streak = 0
        near_end_fail_streak = 0
        page_num = 0
        # 会话内已落盘章节指纹；重复则说明切章回退/停滞
        saved_chapter_fps: set[str] = set()
        MAX_DUP_CHAPTER_HITS = 5
        # 重复章计数状态：只有「同一章反复出现」才算死循环，
        # 回退重抓时逐章回放（标题在变）不能累加成死循环
        dup_chapter_state: dict = {}
        # 连续跳过「已导出章」的计数（落盘新章清零）：整段回放的识别依据
        replay_skip_state: dict = {}
        replay_resync_needed = False
        replay_resync_used = 0
        # 已导出章正文摘要（磁盘 + 本会话）：识别回退重抓，见 commit_chapter
        exported_texts = exported_chapter_texts(md_dir)
        # 目录里有同名章时，续传可能跳进「被并进邻章」的目录项，把邻章正文
        # 再抓一遍：备好全书正文行集合，落盘前挡住这种重复章（见 commit_chapter）。
        # 目录没有同名章就不会出现这种并章项，不必付这份全量读取的开销。
        covered_lines = (
            disk_covered_lines(md_dir)
            if len(catalog_positions) != len(set(catalog_positions))
            else set()
        )
        # 最近一次实际落盘的章号：章间等待日志里显示「刚完成第 N/总 章」
        last_saved_idx = ch_idx

        def remember_exported_text(title, blocks, idx=None):
            """把刚落盘的章正文登记进摘要，供后续回退重抓判定。"""
            key = compact_title_key(title)
            if not key:
                return
            entry = exported_texts.setdefault(
                key, {"norm": "", "lines": set(), "path": "", "idx": idx or ch_idx})
            body, _imgs = render_chapter_md(title, blocks or [], 0)
            body_lines = [
                line.strip()
                for line in body.splitlines()
                if line.strip()
                and not line.startswith("#")
                and not line.startswith("![")
            ]
            entry["norm"] = str(entry.get("norm") or "") + repeat_compare_text(
                "".join(body_lines)
            )
            entry["lines"] = set(entry.get("lines") or set()) | chapter_text_line_set(
                blocks
            )
        # 跨会话也识别「同一章同一正文」：续传重开后避免附录重复落盘
        try:
            for name in list_chapter_files(md_dir)[-12:]:
                md_path = os.path.join(md_dir, name)
                with open(md_path, encoding="utf-8") as mf:
                    body = mf.read()
                title_line = ""
                for line in body.splitlines():
                    if line.startswith("#"):
                        title_line = normalize_catalog_title(line.lstrip("#").strip())
                        break
                payload = ((title_line or "") + "\n" + body).encode("utf-8")
                saved_chapter_fps.add(hashlib.md5(payload).hexdigest())
        except Exception:
            pass
        # 去重策略：
        # - 上一页行集合：挡住双页半页重叠
        # - 本章已抓页指纹：挡住翻页空转把同一 spread 反复灌入
        # - 本章长行集合：挡住折行抖动导致指纹变了但仍是旧正文
        # 注意：章内集合在切章后必须按新缓冲重建，不能做成会话级永久集合。
        last_page_fp = ""
        last_page_lines: set[str] = set()
        seen_page_fps: set[str] = set()
        chapter_seen_lines: set[str] = set()
        page_cycle_hits = 0
        # 优先方向键；停滞时再点阅读区中右（避开右侧工具条/搜索）
        turn_methods = ("arrow", "arrow2", "click_midright")
        turn_method_idx = 0
        catalog_jump_count = 0
        catalog_jump_failures = 0
        MAX_CATALOG_JUMPS = 8
        MAX_CATALOG_JUMP_FAILURES = 3
        # 顶栏已前进但当前章仍无正文时，优先目录回跳重抓，避免空跟章丢篇
        empty_header_resync = 0
        MAX_EMPTY_HEADER_RESYNC = 1
        # 顶栏跨过多章却仍持续抓到「新正文」时的确认计数（防止双页顶栏闪烁误跳）
        header_multi_ahead_hits = 0
        # 逻辑章已在目录末项、顶栏却仍在更早章节的确认计数（越位灌末章防护）
        last_chapter_behind_hits = 0
        # 逻辑章被正文越章推到前面（指针超前）时的回退重抓计数
        lag_back_sync_hits = 0
        lag_back_sync_used = 0
        # 上一页是否为被丢弃的印刷目录页（属正常翻页前进，不能算空转 stale）
        catalog_page_skipped = False
        catalog_pages_skipped = 0
        # 目录页空转检测：同一目录页指纹累计次数、连续跳过目录页数
        catalog_page_fps: dict[str, int] = {}
        catalog_page_repeat_hits = 0
        catalog_page_skip_streak = 0
        # 顶栏长期停在上一章时，允许一次目录重定位到逻辑章
        header_lag_resync_used = 0
        # 中途默认不点目录；仅翻页空转/顶栏错位时有限次目录跳转
        request_reopen = False
        # 首页已抓过：首轮主循环不要立刻翻走正确页
        skip_first_turn = True

        def reset_page_dedupe(*, keep_chapter_progress: bool = False):
            """换章或目录跳转后清空页级去重状态。

            keep_chapter_progress=True：保留本章已抓行/页指纹（仅清「上一页」重叠态）。
            """
            nonlocal last_page_fp, last_page_lines, seen_page_fps, chapter_seen_lines, page_cycle_hits
            nonlocal catalog_page_fps, catalog_page_repeat_hits
            nonlocal catalog_page_skip_streak
            last_page_fp = ""
            last_page_lines = set()
            page_cycle_hits = 0
            catalog_page_fps = {}
            catalog_page_repeat_hits = 0
            catalog_page_skip_streak = 0
            if keep_chapter_progress:
                return
            seen_page_fps = set()
            chapter_seen_lines = set()

        def adopt_chapter_blocks(blocks):
            """切章后采用新缓冲，并重建本章去重集合。"""
            nonlocal ch_blocks, chapter_seen_lines, seen_page_fps, page_cycle_hits
            ch_blocks = list(blocks or [])
            chapter_seen_lines = chapter_text_line_set(ch_blocks)
            seen_page_fps = set()
            page_cycle_hits = 0
            reset_page_dedupe(keep_chapter_progress=True)

        async def capture_current_page():
            """抓当前页的有序块，累加到 ch_blocks；返回是否有新内容。

            去重：
            - 整页指纹与上一页相同 → 丢弃
            - 整页指纹在本章已出现过 → 翻页空转，丢弃并记 cycle
            - 文本行若出现在「上一页」→ 跳过（双页重叠半页）
            - 本章已出现的长行 → 跳过（折行抖动下的循环重灌）
            - 书内印刷目录页 → 整页丢弃（页内章名是目录列举，不能当章首切章）
            """
            nonlocal ch_blocks, last_page_fp, last_page_lines
            nonlocal seen_page_fps, chapter_seen_lines, page_cycle_hits
            nonlocal catalog_page_skipped
            nonlocal catalog_page_fps, catalog_page_repeat_hits
            await asyncio.sleep(SLEEP_READER_PAGE_RENDER)
            chars = await page.evaluate("() => window.__wr_chars")
            rects = await page.evaluate(CANVAS_RECTS_JS)
            imgs = await page.evaluate(VIEWPORT_IMGS_JS)
            new_blocks = build_page_blocks(chars, imgs, rects, seen_imgs)
            if not new_blocks:
                return False
            if blocks_are_catalog_page(new_blocks, catalog_titles):
                catalog_page_skipped = True
                last_page_fp = page_blocks_fingerprint(new_blocks)
                # 记指纹出现次数：同一目录页反复出现 = 翻页没前进（书末横跳）
                catalog_page_repeat_hits = max(
                    catalog_page_repeat_hits,
                    note_catalog_page_seen(catalog_page_fps, last_page_fp),
                )
                # 双页时目录常常只占一侧（另一侧是上一章收尾正文）：
                # 只丢目录那一侧，别把同屏的正文一起扔掉。
                kept = catalog_page_content_blocks(new_blocks, catalog_titles)
                if not kept:
                    last_page_lines = set()
                    return False
                new_blocks = kept
            page_fp = page_blocks_fingerprint(new_blocks)
            if page_fp and page_fp == last_page_fp:
                return False
            if page_fp and page_fp in seen_page_fps:
                page_cycle_hits += 1
                last_page_fp = page_fp
                return False

            page_line_set: set[str] = set()
            added = 0
            for b in new_blocks:
                if b.get("type") == "text":
                    t = (b.get("text") or "").strip()
                    if not t:
                        continue
                    page_line_set.add(t)
                    if t in last_page_lines:
                        continue
                    if should_skip_chapter_line(t, chapter_seen_lines):
                        continue
                    if (
                        ch_blocks
                        and ch_blocks[-1].get("type") == "text"
                        and (ch_blocks[-1].get("text") or "").strip() == t
                    ):
                        continue
                    ch_blocks.append({"type": "text", "text": t})
                    chapter_seen_lines.add(t)
                    added += 1
                else:
                    ch_blocks.append(b)
                    added += 1

            if page_fp:
                last_page_fp = page_fp
                last_page_lines = page_line_set
                if added > 0:
                    seen_page_fps.add(page_fp)
                    # 有真实新正文时清零空转计数
                    page_cycle_hits = 0
                    return True
                # 本页有字但全被去重挡下：
                # - 仅当「同一页指纹再次出现」才算空转
                # - 新指纹但无新长行：常见于双页半页重叠/折行，不算 cycle
                if page_line_set and page_fp in seen_page_fps:
                    page_cycle_hits += 1
                elif page_line_set:
                    seen_page_fps.add(page_fp)
                return False
            return added > 0


        async def jump_catalog_and_reanchor(
            target_title: str, *, reason: str, clear_buffer: bool = True,
            cat_idx=None,
        ) -> str:
            """有限次目录跳转并重建抓取锚点；成功返回规范章名。

            cat_idx 为目录序号时按序号点（同名章必须按序号，按标题只命中第一个）。
            """
            nonlocal catalog_jump_count, catalog_jump_failures, page_num, stale
            nonlocal turn_method_idx, skip_first_turn
            target = resolve_chapter_title(target_title, catalog_titles) or normalize_catalog_title(target_title)
            if not target:
                return ""
            if catalog_jump_count >= MAX_CATALOG_JUMPS:
                print(f"    … 目录跳转次数已满，放弃「{target[:20]}」（{reason}）")
                return ""
            catalog_jump_count += 1
            print(
                f"    … 目录重定位「{target[:24]}」"
                f"（{reason}；{catalog_jump_count}/{MAX_CATALOG_JUMPS}）"
            )
            jumped = await goto_catalog_chapter(
                page, target, catalog_positions, cat_idx=cat_idx)
            for _ in range(3):
                await close_reader_catalog(page)
                if not await is_reader_catalog_open(page):
                    break
            await blur_reader_inputs(page)
            await focus_reader_for_keyboard(page)
            await recover_reader_text_after_nav(page)
            if not jumped:
                catalog_jump_failures += 1
                return ""
            # goto 已校验落地；再关一次目录，防止侧栏残留
            if await is_reader_catalog_open(page):
                await close_reader_catalog(page)
            page_num = 0
            stale = 0
            turn_method_idx = 0
            skip_first_turn = True
            if clear_buffer:
                adopt_chapter_blocks([])
            else:
                reset_page_dedupe(keep_chapter_progress=True)
            return resolve_chapter_title(jumped, catalog_titles) or target

        async def break_page_cycle_or_lag() -> bool:
            """翻页空转/顶栏严重错位时的有限纠偏。

            原则：
            - 双页顶栏滞后很常见，不能仅凭顶栏落后就重定位/重开
            - 同一页指纹反复出现才算空转；半页重叠去重不算
            - 文末章空转：保留缓冲并收尾，避免「抓到了又丢掉」
            - 中间章空转：不要丢弃缓冲后重开。无新内容时再重开只会卡在同一章
              （续传锚点未前进 → 连续重开失败）。应交外层「停滞前进」
              落盘并跳下一章。
            - 仅当当前章无法在目录定位时，才丢弃缓冲并重开会话

            返回 True 表示已处理并应 continue/break 主循环。
            """
            nonlocal current_chapter, ch_idx, page_num, stale, reached_end
            nonlocal page_cycle_hits, header_lag_resync_used, request_reopen
            nonlocal ch_blocks, turn_method_idx, header_multi_ahead_hits

            header_now = await read_chapter_title(page, catalog_titles)
            delta = catalog_index_delta(catalog_titles, current_chapter, header_now)
            # 需要连续多次「整页指纹重复」才认定空转
            cyc = page_cycle_hits >= MAX_PAGE_CYCLE_HITS and page_num >= 4
            # 顶栏落后 ≥2 章且已有若干页仍无前进时才重定位（双页滞后 1 章很常见）
            lag = (
                delta is not None and delta <= -2
                and page_num >= 6
                and page_cycle_hits >= 2
                and header_lag_resync_used < 1
            )

            if lag and current_chapter:
                header_lag_resync_used += 1
                print(
                    f"    … 顶栏「{(header_now or '')[:16]}」落后逻辑"
                    f"「{(current_chapter or '')[:16]}」Δ={delta}，尝试目录重定位"
                )
                landed = await jump_catalog_and_reanchor(
                    current_chapter,
                    reason="顶栏严重落后重定位",
                    clear_buffer=True,
                )
                if landed:
                    current_chapter = landed
                    page_cycle_hits = 0
                    await capture_current_page()
                    while await split_if_next_chapter_started():
                        if reached_end:
                            break
                    return True
                print("    … 重定位失败，丢弃未完成缓冲并重开（不落盘半章）")
                adopt_chapter_blocks([])
                request_reopen = True
                return True

            if not cyc:
                return False

            n_lines_now = chapter_text_line_count(ch_blocks)
            # 文末附录/末章：空转时保留缓冲并收尾，避免「抓到了又丢掉」反复重开
            if is_export_terminal_chapter(current_chapter, catalog_titles):
                print(
                    f"    … 文末章翻页空转 cycle={page_cycle_hits} "
                    f"p={page_num} lines={n_lines_now} "
                    f"「{(current_chapter or '')[:20]}」"
                    f"/顶栏「{(header_now or '')[:16]}」"
                    f"→ 按全书末尾收尾（不重开）"
                )
                reached_end = True
                return True

            # 顶栏已跨过多章：空转前再试一次扩大窗口的正文越章，尽量切开脏缓冲
            if (
                catalog_titles
                and current_chapter
                and delta is not None
                and delta > 1
                and ch_blocks
            ):
                max_ahead = max(40, min(int(delta) + 5, 200))
                recovered = False
                while True:
                    hit = content_overrun_split(
                        ch_blocks,
                        catalog_titles,
                        current_chapter,
                        max_ahead=max_ahead,
                        header_title=header_now,
                    )
                    if not hit:
                        break
                    hit_title, before, after = hit
                    print(
                        f"    … 空转正文越章：逻辑「{(current_chapter or '')[:16]}」"
                        f"→「{hit_title[:16]}」（max_ahead={max_ahead}）"
                    )
                    if before:
                        n, _imgs, saved = await commit_chapter(
                            current_chapter,
                            before,
                            note_suffix=" [空转正文越章]",
                        )
                        if saved:
                            ch_idx += 1
                            await sleep_between_chapters(n)
                    adopt_chapter_blocks(after)
                    current_chapter = resolve_chapter_title(
                        hit_title, catalog_titles
                    ) or hit_title
                    page_num = 0
                    stale = 0
                    page_cycle_hits = 0
                    header_multi_ahead_hits = 0
                    recovered = True
                    if is_export_terminal_chapter(
                            current_chapter, catalog_titles):
                        reached_end = True
                        return True
                    if is_last_catalog_chapter(
                            current_chapter, catalog_titles):
                        break
                while await split_if_next_chapter_started():
                    recovered = True
                    if reached_end:
                        return True
                if recovered:
                    return True

            # 中间章空转且目录可定位：交给外层停滞前进（落盘并跳下一章）。
            # 旧逻辑「丢弃缓冲 + 重开」会让续传锚点停在上一完整章，反复卡死同一章。
            if (
                catalog_titles
                and catalog_index(catalog_titles, current_chapter) is not None
            ):
                print(
                    f"    … 检测到翻页空转 cycle={page_cycle_hits} "
                    f"p={page_num} lines={n_lines_now} "
                    f"「{(current_chapter or '')[:20]}」"
                    f"/顶栏「{(header_now or '')[:16]}」"
                    f"→ 交由停滞前进落盘并跳下一章（不丢弃重开）"
                )
                # 抬高 stale，确保外层立刻走「停滞前进」而不是继续空翻页
                stale = max(stale, STALE_PAGE_LIMIT)
                return False

            print(
                f"    … 检测到翻页空转 cycle={page_cycle_hits} "
                f"p={page_num} lines={n_lines_now} "
                f"「{(current_chapter or '')[:20]}」"
                f"/顶栏「{(header_now or '')[:16]}」"
                f"→ 丢弃未完成缓冲并重开（目录无法定位）"
            )
            adopt_chapter_blocks([])
            request_reopen = True
            return True

        async def commit_chapter(title, blocks, *, note_suffix="", allow_empty=False):
            """落盘一章并累计统计；返回 (text_len, imgs, saved)。

            若同一章同一正文指纹反复出现，视为切章死循环并中止。
            allow_empty=True 时写入仅标题占位章，保证续传能越过空章。
            """
            nonlocal total_chars, total_imgs, chapters_this_session, reached_end
            nonlocal last_saved_idx
            nonlocal replay_resync_needed
            # 回退重抓防护：同名章已在磁盘导出且正文高度重合（或本章没抓到正文）
            # → 阅读器退回了已导出章节，不能占新章号，否则成品出现重复章、
            # 章号与目录错位，最后还会被去重计数误判成死循环。
            repeat_why = repeat_exported_chapter_evidence(title, blocks, exported_texts)
            if repeat_why:
                print(
                    f"  ↩  已导出章重复出现「{(title or '')[:32]}」"
                    f"（{repeat_why}），跳过落盘、不占章号"
                )
                streak = count_replay_skip_streak(replay_skip_state, title)
                if streak >= REPLAY_EXPORTED_SKIP_LIMIT and not replay_resync_needed:
                    replay_resync_needed = True
                    print(
                        f"  ↩  连续 {streak} 章都是已导出内容（整段回放），"
                        f"停止线性翻页，准备重新定位续传点"
                    )
                return 0, [], False
            # 同名占位空章（「顶栏超前且无正文」时先写的）补到真正文：直接覆盖原文件，
            # 不新增章号，免得同一章在成品里出现「空章 + 正文章」两份。
            has_text = any(
                b.get("type") == "text" and (b.get("text") or "").strip()
                for b in (blocks or [])
            )
            placeholder = (exported_texts or {}).get(compact_title_key(title))
            if placeholder and has_text and not placeholder.get("lines"):
                n, imgs = save_chapter(
                    title, blocks, placeholder.get("idx") or ch_idx,
                    md_dir, raw_dir)
                if chapter_saved(n, imgs):
                    total_chars += n
                    total_imgs += len(imgs)
                    chapters_this_session += 1
                    last_saved_idx = placeholder.get("idx") or ch_idx
                    remember_exported_text(
                        title, blocks, placeholder.get("idx") or ch_idx)
                    print(
                        f"  ✍️  同名空占位章补上正文「{(title or '')[:32]}」"
                        f"（编号 {placeholder.get('idx')}），不新增章号"
                    )
                    return n, imgs, False
            # 同名目录项被阅读器并进邻章时，跳过去只会把邻章正文再抓一遍，
            # 落盘就在成品里多出一份重复章（目录序号与章号随即错位）。
            if covered_lines and catalog_title_occurrences(
                    catalog_positions, title) > 1:
                covered = blocks_already_covered(blocks, covered_lines)
                if covered:
                    print(
                        f"  ⏭  「{(title or '')[:24]}」{covered}"
                        f"（同名目录项已并进邻章），跳过落盘、不占章号"
                    )
                    return 0, [], False
            fp = chapter_blocks_fingerprint(title, blocks)
            # 停滞前进也用 allow_empty=True 落盘；若仍放行重复指纹，会把同一附录
            # 写成 0039/0040/... 无限编号。有正文时无论是否 allow_empty 都去重。
            if fp in saved_chapter_fps and (has_text or not allow_empty):
                hits = count_repeated_chapter(dup_chapter_state, title)
                print(
                    f"  ⚠️  重复章节内容「{(title or '')[:32]}」"
                    f"（{hits}/{MAX_DUP_CHAPTER_HITS}），跳过落盘"
                )
                if hits >= MAX_DUP_CHAPTER_HITS:
                    raise RuntimeError(
                        "章节进度疑似死循环：相同标题与正文反复出现。"
                        "常见原因是顶栏停在卷/作者名而内容切章已前进，"
                        "随后又被顶栏回退；或长标题含零宽字符导致无法切到下一章。"
                        "请更新导出逻辑后清理对应 output 目录重试。"
                    )
                return 0, [], False
            n, imgs = save_chapter(
                title, blocks, ch_idx, md_dir, raw_dir, allow_empty=allow_empty)
            saved = bool(chapter_saved(n, imgs) or allow_empty)
            if allow_empty and not chapter_saved(n, imgs):
                # 占位章：save_chapter 应已写 md；若没写则失败
                if not os.path.exists(os.path.join(md_dir, f"{ch_idx:04d}.md")):
                    return n, imgs, False
            elif not saved:
                return n, imgs, False
            saved_chapter_fps.add(fp)
            # 本章正文登记进摘要，后续回退重抓到同一章时按重抓跳过
            remember_exported_text(title, blocks)
            # 有新章落盘说明已经走出回放，连续跳过计数清零
            reset_replay_skip_streak(replay_skip_state)
            total_chars += n
            total_imgs += len(imgs)
            last_saved_idx = ch_idx
            note = f" +{len(imgs)}图" if imgs else ""
            note += note_suffix
            print(
                f"  [{chapter_progress(ch_idx):>7}] "
                f"{title[:32]:32s} {n:6d}字 ({page_num}页){note}"
            )
            chapters_this_session += 1
            return n, imgs, True

        async def sleep_between_chapters(n_chars):
            # 0 字（空切章/重复跳过）不等待，避免刷屏空等
            if not n_chars or int(n_chars) <= 0:
                return
            wait_s = chapter_sleep_seconds(
                n_chars,
                per_2k=SLEEP_CHAPTER_PER_2K_CHARS,
                min_seconds=SLEEP_CHAPTER_MIN,
                max_seconds=SLEEP_CHAPTER_MAX,
            )
            print(
                f"    … 章间等待 {wait_s:.1f}s"
                f"（按 {n_chars} 字，已过第 {chapter_progress(last_saved_idx)} 章）"
            )
            await asyncio.sleep(wait_s)

        async def sync_reader_after_content_split(target_title: str) -> bool:
            """内容已切章时，线性策略不再点目录追赶阅读器。

            继续 ArrowRight/点中右翻页即可；若顶栏长期落后，由正文越章切分
            或会话重开续传处理，避免中途频繁点菜单把位置点乱。
            """
            reader_title = await read_chapter_title(page, catalog_titles)
            if reader_needs_chapter_sync(
                    catalog_titles, target_title, reader_title):
                print(
                    f"    … 内容已切到「{target_title[:20]}」，"
                    f"阅读器仍在「{(reader_title or '未知')[:20]}」，"
                    f"不点目录，继续线性翻页"
                )
            return True

        async def split_if_next_chapter_started():
            """目录下一章标题已出现在正文块中时，提前切章（修复标题栏滞后/读空导致的窜章）。

            返回 True 表示发生了切章。
            """
            nonlocal ch_blocks, current_chapter, ch_idx, page_num, stale, reached_end
            found = find_chapter_split(ch_blocks, catalog_titles, current_chapter)
            if not found:
                return False
            nxt, before, after = found
            title_to_save = infer_title_for_blocks_before(
                nxt, catalog_titles, current_chapter)
            is_last = is_last_catalog_chapter(title_to_save, catalog_titles)
            if before:
                n, _imgs, saved = await commit_chapter(
                    title_to_save, before, note_suffix=" [内容切章]")
                # 仅实际落盘成功才推进编号，避免 0 字空切制造空洞
                if saved:
                    ch_idx += 1
                    if is_last:
                        adopt_chapter_blocks(after)
                        current_chapter = nxt
                        page_num = 0
                        stale = 0
                        reached_end = True
                        return True
                    await sleep_between_chapters(n)
                elif is_last:
                    adopt_chapter_blocks(after)
                    current_chapter = nxt
                    page_num = 0
                    stale = 0
                    reached_end = True
                    return True
            # before 为空：上一章已落盘或本页已属新章，仅把块归属切到下一章
            adopt_chapter_blocks(after)
            current_chapter = nxt
            page_num = 0
            stale = 0
            await sync_reader_after_content_split(current_chapter)
            return True

        # 首页：目录/续传跳转后 fillText 往往已在 __wr_chars，
        # 绝不能先 __wr_reset，否则「页面有字、抓取为空」→ 空跟章死循环重开。
        bootstrap_got = await capture_current_page()
        if not bootstrap_got:
            n = await recover_reader_text_after_nav(page, allow_nudge=True)
            if n and n > 0:
                bootstrap_got = await capture_current_page()
            if not bootstrap_got:
                await force_reader_repaint(page)
                await wait_stable(page, 0, timeout=2.0)
                bootstrap_got = await capture_current_page()
        if bootstrap_got:
            print(
                f"    … 首页已抓到正文「{(current_chapter or '')[:24]}」"
                f"（{sum(1 for b in ch_blocks if b.get('type')=='text')} 行）"
            )
        else:
            print(
                f"    … 首页暂无正文「{(current_chapter or '')[:24]}」，"
                f"先不翻页再试一次"
            )
            await force_reader_repaint(page)
            await recover_reader_text_after_nav(page, allow_nudge=True)
            bootstrap_got = await capture_current_page()
            # 续传时阅读器常停在上次中断的位置：书末电子书自带印刷目录页，
            # 顶栏已是待抓章，正文却还在更前面。此时目录重定位回本章章首再抓，
            # 否则整章会被空写（历史事故：「后记」0 字落盘后直接收尾）。
            if (
                not bootstrap_got
                and catalog_page_skipped
                and current_chapter
                and catalog_titles
                and catalog_index(catalog_titles, current_chapter) is not None
            ):
                print(
                    f"    … 首页是印刷目录页（当前「"
                    f"{(current_chapter or '')[:20]}」）："
                    f"目录重定位到本章章首后重抓"
                )
                landed = await jump_catalog_and_reanchor(
                    current_chapter,
                    reason="首页落在印刷目录页",
                    clear_buffer=False,
                )
                if landed:
                    current_chapter = landed
                bootstrap_got = await capture_current_page()
                if bootstrap_got:
                    print(
                        f"    … 重定位后抓到正文「"
                        f"{(current_chapter or '')[:24]}」"
                        f"（{chapter_text_line_count(ch_blocks)} 行）"
                    )
        while await split_if_next_chapter_started():
            if reached_end:
                break

        # 若首页缓冲仍空但顶栏已是紧邻下一章：短章被跳过/双页顶栏超前，
        # 允许空章前进，避免重开死循环。
        if not any(
            b.get("type") == "text" and (b.get("text") or "").strip()
            for b in (ch_blocks or [])
        ):
            header0 = await read_chapter_title(page, catalog_titles)
            if header0 and should_follow_header_title(
                    catalog_titles, current_chapter, header0):
                print(
                    f"    … 首页空且顶栏已是下一章「{header0[:20]}」，"
                    f"空章前进（不重开）"
                )
                n, _imgs, saved = await commit_chapter(
                    current_chapter, ch_blocks,
                    note_suffix=" [空章跳过]", allow_empty=True)
                if saved:
                    ch_idx += 1
                adopt_chapter_blocks([])
                current_chapter = resolve_chapter_title(
                    header0, catalog_titles) or header0
                page_num = 0
                await capture_current_page()
                while await split_if_next_chapter_started():
                    if reached_end:
                        break

        while not reached_end:
            # 整段回放已导出内容（续传锚点落后/目录跳转没落地）：
            # 继续线性翻页只会把整本书空翻一遍，改为重新定位到续传点。
            if replay_resync_needed:
                replay_resync_needed = False
                streak = int(replay_skip_state.get("hits", 0))
                reset_replay_skip_streak(replay_skip_state)
                anchor_title, _anchor_idx = get_last_chapter_title(md_dir)
                # 续传点同样按目录对齐定位：同名章用「第一项」会把目标指回已导出章
                _target_idx, target = disk_resume_target(
                    md_dir, catalog_positions, anchor_title or "")
                if target and replay_resync_used < MAX_REPLAY_RESYNCS:
                    replay_resync_used += 1
                    print(
                        f"    … 回放纠偏：连续 {streak} 章已导出内容，"
                        f"目录重新定位到续传点「{target[:24]}」"
                    )
                    landed = await jump_catalog_and_reanchor(
                        target,
                        reason="回放已导出章，重定位续传点",
                        clear_buffer=True,
                        cat_idx=_target_idx,
                    )
                    if landed and compact_title_key(landed) != compact_title_key(
                            current_chapter):
                        current_chapter = landed
                        page_num = 0
                        stale = 0
                        turn_method_idx = 0
                        empty_page_streak = 0
                        empty_header_resync = 0
                        header_multi_ahead_hits = 0
                        await capture_current_page()
                        while await split_if_next_chapter_started():
                            if reached_end:
                                break
                        continue
                # 续传点已是最新（或重定位没推进）：线性翻页没有可抓的新内容，
                # 结束本会话，交给外层按已有产物收尾（缺口由补漏阶段处理）。
                print(
                    f"    … 回放结束：续传点「{(target or anchor_title or '')[:24]}」"
                    f"已是已导出内容，结束本会话（按已有产物收尾）"
                )
                break
            # 搜索框/目录开着时方向键不会翻页，且会把字打进搜索
            await dismiss_reader_search(page)
            catalog_blocking = False
            if await is_reader_catalog_open(page):
                await close_reader_catalog(page)
                await dismiss_reader_search(page)
                if await is_reader_catalog_open(page):
                    # 再硬关一次：目录开着时按方向键只会在目录列表移动，导致「看似翻页」
                    await close_reader_catalog(page)
                    await blur_reader_inputs(page)
                if await is_reader_catalog_open(page):
                    catalog_blocking = True
                    stale += 1
                    near_end_fail_streak += 1
                    if stale in (3, 5, 8):
                        print(
                            f"    … 目录未关闭，跳过翻页键 stale={stale}/8 "
                            f"当前「{(current_chapter or '')[:24]}」"
                        )
                    await dismiss_reader_overlays(page)
                    await page.keyboard.press("Escape")
                    await blur_reader_inputs(page)
                    await asyncio.sleep(0.15)
                    # 近书末连续失败：进度≥99% 则视为结束，避免目录关不掉死循环
                    if near_end_fail_streak >= NEAR_END_FAIL_LIMIT:
                        pct = await read_reader_progress_percent(page)
                        if pct is not None and pct >= NEAR_END_PROGRESS_PERCENT:
                            print(
                                f"    … 阅读进度 {pct}% 且连续失败"
                                f"{near_end_fail_streak} 次（目录未关），"
                                f"视为全书结束"
                            )
                            await commit_chapter(
                                current_chapter, ch_blocks,
                                note_suffix=" [近书末连续失败收尾]",
                                allow_empty=True,
                            )
                            adopt_chapter_blocks([])
                            reached_end = True
                            break
                    # 绝不在目录仍开时 ArrowRight
                    if stale >= 8 and catalog_titles:
                        # 落到后面的目录跳转逻辑（复用）
                        pass
                    else:
                        continue
            if skip_first_turn:
                # 首页已定位到目标章：先处理当前屏，勿立刻 ArrowRight 翻走
                skip_first_turn = False
                turn_method = "hold"
            else:
                await page.evaluate("() => window.__wr_reset()")
                turn_method = turn_methods[turn_method_idx % len(turn_methods)]
                # 目录刚关不稳时优先点阅读区中右翻页，减少方向键被目录吞掉
                if catalog_blocking:
                    turn_method = "click_midright"
                await turn_reader_page(page, method=turn_method)
                await asyncio.sleep(SLEEP_READER_PAGE_TURN)
            # 默认短等：诗词页常不二次 fillText，长 timeout 会让日志长时间空白
            stable_count = await wait_stable(page, 0, timeout=2.5)
            if not stable_count or stable_count <= 0:
                # 只重绘，禁止再 reset（reset 会抹掉迟到的 fillText）
                await force_reader_repaint(page)
                await asyncio.sleep(max(0.08, float(SLEEP_READER_PAGE_RENDER)))
                stable_count = await wait_stable(page, 0, timeout=2.0)

            new_chapter = await read_chapter_title(page, catalog_titles)
            # 顶栏与逻辑章不一致时打点，方便对照「页面 vs 日志」
            if (
                new_chapter
                and current_chapter
                and compact_title_key(new_chapter) != compact_title_key(current_chapter)
            ):
                # 节流：仅 stale 奇数或刚切章后
                if stale in (0, 1, 3, 5, 8):
                    print(
                        f"    … 顶栏「{new_chapter[:20]}」/逻辑「{(current_chapter or '')[:20]}」"
                    )
            # 指针超前防护：逻辑章被「正文越章」推到前面、阅读器却仍在更早章节时，
            # 继续抓只会把中间整段灌进当前章（历史事故：整本书并进单章）。
            # 凭「缓冲里出现更早的目录章首」+「顶栏确实落后」判定，回退重抓。
            back_title = ""
            if lag_back_sync_used < MAX_LAG_BACK_SYNC:
                back_title = earlier_catalog_chapter_in_blocks(
                    ch_blocks, catalog_titles, current_chapter, new_chapter
                )
            if back_title:
                lag_back_sync_hits += 1
            else:
                lag_back_sync_hits = 0
            if back_title and lag_back_sync_hits >= LAG_BACK_SYNC_CONFIRM:
                lag_back_sync_used += 1
                lag_back_sync_hits = 0
                # 回退前先把「更早章首之前」这一截按当前章落盘：诗词选集里残留的
                # 旧章标题常挂在当前章正文之后，直接丢缓冲会把当前章整首丢掉
                # （刘克庄诗选「健忘一首」就是这么漏的）。
                kept_text = ""
                before_back, after_back = split_rewind_blocks(ch_blocks, back_title)
                if before_back:
                    n, _imgs, saved = await commit_chapter(
                        current_chapter, before_back,
                        note_suffix=" [回退前保留]")
                    if saved:
                        ch_idx += 1
                        kept_text = (
                            f"先落盘已抓到的「{(current_chapter or '')[:16]}」正文，"
                        )
                        await sleep_between_chapters(n)
                print(
                    f"    … 逻辑章「{(current_chapter or '')[:20]}」已超前、"
                    f"正文回到更早的「{back_title[:20]}」：{kept_text}"
                    f"清掉超前缓冲回退重抓"
                )
                adopt_chapter_blocks(after_back)
                current_chapter = (
                    resolve_chapter_title(back_title, catalog_titles) or back_title
                )
                page_num = 0
                stale = 0
                turn_method_idx = 0
                # 当前屏还没抓进新（更早）章，先原地抓这一屏，别立刻翻走
                skip_first_turn = True
                continue
            # 越位灌末章防护：逻辑章已到目录末项，正文/顶栏却仍在更早章节时，
            # 丢弃脏缓冲并重开会话续传，绝不把整本书写进末章
            if last_chapter_overrun_evidence(
                    ch_blocks, catalog_titles, current_chapter, new_chapter):
                last_chapter_behind_hits += 1
            else:
                last_chapter_behind_hits = 0
            if last_chapter_behind_hits >= LAST_CHAPTER_BEHIND_LIMIT:
                print(
                    f"    … 逻辑章已在目录末项「{(current_chapter or '')[:20]}」，"
                    f"正文仍停在「{(new_chapter or '')[:20]}」："
                    f"判定章节失同步，丢弃脏缓冲并重开会话续传"
                    f"（避免整本书灌进末章）"
                )
                adopt_chapter_blocks([])
                request_reopen = True
                break
            if new_chapter and should_follow_header_title(
                    catalog_titles, current_chapter, new_chapter):
                # 标题栏前进：先把已窜入上一章末尾的新章内容剥回
                # 注意：顶栏落后于内容切章时必须忽略，否则会目录回退死循环
                before, after = split_blocks_at_chapter_start(ch_blocks, new_chapter)
                if after:
                    # 仅剥掉 after，保留 before 为本章缓冲并同步去重集
                    ch_blocks = list(before or [])
                    chapter_seen_lines.clear()
                    chapter_seen_lines.update(chapter_text_line_set(ch_blocks))
                had_text = any(
                    b.get("type") == "text" and (b.get("text") or "").strip()
                    for b in (ch_blocks or [])
                )
                # 当前章还没抓到正文，顶栏却已到下一章：
                # 先原地重抓；仍空则空章前进（短诗/双页顶栏常见），禁止立刻重开死循环。
                if (not had_text) and (not after) and catalog_titles:
                    empty_header_resync += 1
                    print(
                        f"    … 顶栏「{new_chapter[:20]}」超前且「"
                        f"{(current_chapter or '')[:20]}」无正文，"
                        f"原地重抓（{empty_header_resync}/2）"
                    )
                    await force_reader_repaint(page)
                    await recover_reader_text_after_nav(
                        page, allow_nudge=empty_header_resync <= 1)
                    got_retry = await capture_current_page()
                    before2, after2 = split_blocks_at_chapter_start(
                        ch_blocks, new_chapter)
                    if after2:
                        ch_blocks = list(before2 or [])
                        chapter_seen_lines.clear()
                        chapter_seen_lines.update(chapter_text_line_set(ch_blocks))
                        after = after2
                    had_text = any(
                        b.get("type") == "text" and (b.get("text") or "").strip()
                        for b in (ch_blocks or [])
                    )
                    if (not had_text) and (not after):
                        if empty_header_resync <= 1 and not got_retry:
                            # 再给一轮键前捕获机会：不翻页 continue 到 capture 分支不成立
                            # 直接空章前进到顶栏章，避免卡死
                            print(
                                f"    … 仍无正文，空章跳过「"
                                f"{(current_chapter or '')[:20]}」→「{new_chapter[:20]}」"
                            )
                        else:
                            print(
                                f"    … 仍无正文，空章跳过「"
                                f"{(current_chapter or '')[:20]}」→「{new_chapter[:20]}」"
                            )
                        # fall through to commit empty + follow header
                    # 若重抓到了正文，fall through 正常 commit

                is_last = is_last_catalog_chapter(current_chapter, catalog_titles)
                # 顶栏已到下一章且当前缓冲仍空：允许写空章占位，避免续传死卡
                n, _imgs, saved = await commit_chapter(
                    current_chapter, ch_blocks,
                    allow_empty=not any(
                        b.get("type") == "text" and (b.get("text") or "").strip()
                        for b in (ch_blocks or [])
                    ),
                )
                if saved:
                    ch_idx += 1
                adopt_chapter_blocks(after)
                current_chapter = resolve_chapter_title(new_chapter, catalog_titles) or new_chapter
                page_num = 0
                stale = 0
                turn_method_idx = 0
                empty_header_resync = 0
                header_multi_ahead_hits = 0
                if not is_last and chapter_saved(n, _imgs):
                    await sleep_between_chapters(n)
                await capture_current_page()
                # 当前页也可能继续跨到再下一章
                while await split_if_next_chapter_started():
                    if reached_end:
                        break
                if is_last:
                    reached_end = True
                    break
                continue

            catalog_page_skipped = False
            got_new = await capture_current_page()
            if catalog_page_skipped and not got_new:
                # 书内印刷目录页：整页章名只是目录列举，已按规则丢弃，属正常翻页前进
                catalog_pages_skipped += 1
                catalog_page_skip_streak += 1
                if catalog_pages_skipped <= 1 or catalog_pages_skipped % 5 == 0:
                    print(
                        f"    … 印刷目录页（第 {catalog_pages_skipped} 页）："
                        f"页内章名属目录列举，整页跳过（当前「"
                        f"{(current_chapter or '')[:20]}」）"
                    )
                if is_catalog_page_runaway(
                    repeat_hits=catalog_page_repeat_hits,
                    skip_streak=catalog_page_skip_streak,
                ):
                    # 书末印刷目录页空转：翻页键已停在同一（或末两）页反复回读，
                    # 再继续「丢页 + 清零 stale」就是死循环。改按「本页无新内容」
                    # 处理，让 stale/文末收尾逻辑结束全书。
                    print(
                        f"    … 书末印刷目录页空转：累计跳过 {catalog_pages_skipped} 页，"
                        f"同一目录页重复 {catalog_page_repeat_hits} 次，"
                        f"不再清零 stale，改按本页无新内容收尾"
                        f"（当前「{(current_chapter or '')[:20]}」）"
                    )
                else:
                    stale = 0
                    empty_page_streak = 0
                    near_end_fail_streak = 0
                    turn_method_idx = 0
                    page_num += 1
                    continue
            # 偶发：页已翻但 fillText 迟到 → 短重绘再抓（禁止 repaint 后再 reset）
            # 注意：完整 recover（含左右键）绝不能每轮空翻都跑，否则单次 10s+ 像卡死。
            if not got_new:
                await force_reader_repaint(page)
                await asyncio.sleep(max(0.05, float(SLEEP_READER_PAGE_RENDER)))
                await wait_stable(page, 0, timeout=0.8)
                got_new = await capture_current_page()
                if not got_new and stale >= 2:
                    # 仅在连续空翻后做轻量 recover，仍禁止每轮左右键
                    n = await recover_reader_text_after_nav(page, allow_nudge=False)
                    if n and n > 0:
                        got_new = await capture_current_page()
                if got_new:
                    print(
                        f"    … 重绘后抓到新内容 当前「{(current_chapter or '')[:24]}」"
                    )
            split = False
            while await split_if_next_chapter_started():
                split = True
                if reached_end:
                    break
            if reached_end:
                break
            if split:
                # 内容切章成功说明本页已贡献进度，下轮继续翻页
                stale = 0
                turn_method_idx = 0
                page_num += 1
                continue
            n_lines = sum(
                1 for b in ch_blocks if b.get("type") == "text"
            )

            if got_new:
                page_num += 1  # 原先只在 split 分支 +1，导致有抓取也无页进度心跳
                stale = 0
                empty_page_streak = 0
                near_end_fail_streak = 0
                turn_method_idx = 0
                empty_header_resync = 0
                # 抓到正文 = 翻页确实前进了：目录页空转计数清零重算
                catalog_page_fps.clear()
                catalog_page_repeat_hits = 0
                catalog_page_skip_streak = 0
                if page_num == 1 or page_num % 2 == 0:
                    print(
                        f"    … 翻页中 p={page_num} 本章约 {n_lines} 行 "
                        f"「{(current_chapter or '')[:24]}」 key={turn_method}"
                    )

                # 线性策略：中途不点目录。顶栏/正文显示已越过当前章时，只按正文切开。
                recovered = False
                if (
                    catalog_titles
                    and current_chapter
                    and not is_last_catalog_chapter(current_chapter, catalog_titles)
                ):
                    delta = catalog_index_delta(
                        catalog_titles, current_chapter, new_chapter
                    )
                    if delta is not None and delta > 1:
                        header_multi_ahead_hits += 1
                    else:
                        header_multi_ahead_hits = 0

                    need_overrun_check = (
                        header_multi_ahead_hits >= HEADER_MULTI_AHEAD_CONFIRM
                        or bool(
                            skipped_next_chapter_evidence(
                                ch_blocks, catalog_titles, current_chapter
                            )
                        )
                        or is_soft_runaway_chapter(n_lines, page_num)
                    )
                    if need_overrun_check:
                        # 顶栏跨章很远时放大搜索窗口，否则默认 40 章够不到文末附录
                        max_ahead = 40
                        if delta is not None and delta > 1:
                            max_ahead = max(40, min(int(delta) + 5, 200))
                        while True:
                            hit = content_overrun_split(
                                ch_blocks,
                                catalog_titles,
                                current_chapter,
                                max_ahead=max_ahead,
                                header_title=new_chapter,
                            )
                            if not hit:
                                break
                            hit_title, before, after = hit
                            print(
                                f"    … 正文越章：逻辑「{(current_chapter or '')[:16]}」"
                                f"→「{hit_title[:16]}」（不点目录）"
                            )
                            if before:
                                n, _imgs, saved = await commit_chapter(
                                    current_chapter,
                                    before,
                                    note_suffix=" [正文越章切分]",
                                )
                                if saved:
                                    ch_idx += 1
                                    await sleep_between_chapters(n)
                            adopt_chapter_blocks(after)
                            current_chapter = resolve_chapter_title(
                                hit_title, catalog_titles
                            ) or hit_title
                            page_num = 0
                            stale = 0
                            header_multi_ahead_hits = 0
                            recovered = True
                            if is_last_catalog_chapter(
                                    current_chapter, catalog_titles):
                                break
                        while await split_if_next_chapter_started():
                            recovered = True
                            if reached_end:
                                break
                        if reached_end:
                            break

                    # 长章会超过软阈值：只要本页仍有新正文，就继续翻页，
                    # 绝不能丢弃缓冲重开（否则会在同一长章上死循环）。
                    n_lines = chapter_text_line_count(ch_blocks)
                    if (
                        not recovered
                        and not is_last_catalog_chapter(
                            current_chapter, catalog_titles
                        )
                        and is_soft_runaway_chapter(n_lines, page_num)
                        and (
                            page_num == 1
                            or page_num % 10 == 0
                            or is_hard_runaway_chapter(n_lines, page_num)
                        )
                    ):
                        print(
                            f"    … 本章较长 p={page_num} lines={n_lines} "
                            f"「{(current_chapter or '')[:20]}」，"
                            f"继续翻页抓取（不因长章重开）"
                        )

                # 翻页空转 / 顶栏落后：目录有限次纠偏，避免同行数膨胀
                if await break_page_cycle_or_lag():
                    if reached_end or request_reopen:
                        break
                    continue

                continue

            # ---- 本页无新内容 ----
            header_multi_ahead_hits = 0
            stale += 1
            # 统计「完全无字」空页：书末黑屏常见，与「有字但全被去重」区分
            try:
                n_chars_now = int(
                    await page.evaluate(
                        "() => (window.__wr_chars && window.__wr_chars.length) || 0"
                    )
                    or 0
                )
            except Exception:
                n_chars_now = 0
            if n_chars_now <= 0:
                empty_page_streak += 1
            else:
                empty_page_streak = 0

            is_terminal_now = is_export_terminal_chapter(
                current_chapter, catalog_titles)
            stale_limit = (
                LAST_CHAPTER_STALE_LIMIT if is_terminal_now else STALE_PAGE_LIMIT
            )
            if (
                stale == 1
                or stale in (3, 5, 8)
                or stale % 2 == 0
                or stale >= stale_limit
                or (is_terminal_now and empty_page_streak >= LAST_CHAPTER_EMPTY_STREAK)
            ):
                print(
                    f"    … 翻页无新内容 stale={stale}/{stale_limit} "
                    f"当前「{(current_chapter or '')[:24]}」 "
                    f"cycle={page_cycle_hits} empty={empty_page_streak} "
                    f"key={turn_method}"
                    + (" [文末]" if is_terminal_now else "")
                )
            if stale >= 2 and not is_terminal_now:
                turn_method_idx += 1

            # 末章/最后的附录等：黑屏或短时无新内容 → 直接收尾，避免书末空翻页反复重开
            if is_terminal_now and (
                empty_page_streak >= LAST_CHAPTER_EMPTY_STREAK
                or stale >= LAST_CHAPTER_STALE_LIMIT
            ):
                print(
                    f"    … 文末章「{(current_chapter or '')[:20]}」"
                    f"无更多正文（stale={stale}, empty={empty_page_streak}），"
                    f"按全书末尾收尾"
                )
                await commit_chapter(
                    current_chapter, ch_blocks, note_suffix=" [全书末尾]",
                    allow_empty=True)
                adopt_chapter_blocks([])
                reached_end = True
                break

            # 书末纯图页（左右栏皆图、canvas 无字）：进度已高时少次空抓即完成，
            # 避免双页图在左右/上下键间空转，不必等普通章 STALE_PAGE_LIMIT=8。
            if (
                not is_terminal_now
                and empty_page_streak >= IMAGE_ONLY_NEAR_END_EMPTY_STREAK
                and stale >= IMAGE_ONLY_NEAR_END_STALE_LIMIT
                and n_chars_now <= 0
            ):
                pct = await read_reader_progress_percent(page)
                if pct is not None and pct >= NEAR_END_PROGRESS_PERCENT:
                    print(
                        f"    … 近书末纯图/无字页（进度 {pct}%，"
                        f"stale={stale}, empty={empty_page_streak}），"
                        f"视为全书结束"
                    )
                    await commit_chapter(
                        current_chapter, ch_blocks,
                        note_suffix=" [近书末纯图页收尾]",
                        allow_empty=True)
                    adopt_chapter_blocks([])
                    reached_end = True
                    break

            # 仅在「足够多次整页重复」后才走空转处理；半页重叠的 stale 继续换翻页方式
            if page_cycle_hits >= MAX_PAGE_CYCLE_HITS and stale >= 4:
                if await break_page_cycle_or_lag():
                    if reached_end or request_reopen:
                        break
                    continue

            if stale < stale_limit:
                continue

            # stale 达上限：
            # 0) 近书末：进度≥99% 且连续失败 → 直接收尾
            # 1) 文末章 → 落盘收尾
            # 2) 中间章 → 落盘已抓内容并目录前进到下一章（避免同章无限重开）
            # 3) 无法定位 → 落盘后结束
            near_end_fail_streak += 1
            if near_end_fail_streak >= NEAR_END_FAIL_LIMIT:
                pct = await read_reader_progress_percent(page)
                if pct is not None and pct >= NEAR_END_PROGRESS_PERCENT:
                    print(
                        f"    … 阅读进度 {pct}% 且连续失败"
                        f"{near_end_fail_streak} 次（翻页停滞），"
                        f"视为全书结束"
                    )
                    await commit_chapter(
                        current_chapter, ch_blocks,
                        note_suffix=" [近书末连续失败收尾]",
                        allow_empty=True,
                    )
                    adopt_chapter_blocks([])
                    reached_end = True
                    break
            if is_export_terminal_chapter(current_chapter, catalog_titles):
                print(
                    f"    … 文末章「{(current_chapter or '')[:20]}」"
                    f"翻页停滞，落盘已抓内容并结束全书（不重开）"
                )
                await commit_chapter(
                    current_chapter, ch_blocks, note_suffix=" [全书末尾]",
                    allow_empty=True)
                adopt_chapter_blocks([])
                reached_end = True
                break
            if not catalog_titles or catalog_index(
                    catalog_titles, current_chapter) is None:
                await commit_chapter(
                    current_chapter, ch_blocks, note_suffix=" [无更多新内容]",
                    allow_empty=True)
                adopt_chapter_blocks([])
                reached_end = True
                break

            advance_to = resolve_stale_advance_target(
                current_chapter, catalog_titles
            )
            delta = catalog_index_delta(
                catalog_titles, current_chapter, new_chapter
            )
            why = (
                f"顶栏超前「{(new_chapter or '')[:16]}」"
                if delta is not None and delta > 0
                else "翻页无新内容"
            )
            # 先落盘本章，再按「磁盘进度之后的目录项」定前进目标：同名章
            # （两组乐章都有「迎神/送神」）用同名查找会把目标指回已导出章。
            n, _imgs, saved = await commit_chapter(
                current_chapter,
                ch_blocks,
                note_suffix=" [停滞前进]",
                allow_empty=True,
            )
            if saved:
                ch_idx += 1
                if chapter_saved(n, _imgs):
                    await sleep_between_chapters(n)
            adopt_chapter_blocks([])
            _advance_idx, target = disk_resume_target(
                md_dir, catalog_positions, current_chapter or "")
            if target:
                advance_to = target
            elif disk_catalog_progress(md_dir, catalog_positions):
                # 目录对齐已到末尾：本章就是末章，别再按同名查找回跳
                advance_to = ""
            if advance_to:
                print(
                    f"    … 停滞前进：{why}，「{(current_chapter or '')[:20]}」"
                    f"→「{advance_to[:20]}」（落盘后目录跳转，避免同章反复重开）"
                )
                landed = await jump_catalog_and_reanchor(
                    advance_to,
                    reason="停滞前进到下一章",
                    clear_buffer=True,
                    cat_idx=_advance_idx,
                )
                if landed:
                    current_chapter = landed
                    page_num = 0
                    stale = 0
                    turn_method_idx = 0
                    empty_page_streak = 0
                    empty_header_resync = 0
                    header_multi_ahead_hits = 0
                    await capture_current_page()
                    while await split_if_next_chapter_started():
                        if reached_end:
                            break
                    if reached_end:
                        break
                    continue
                # 已落盘：重开后外层会从下一章续传，不会再卡死在同一章
                print(
                    f"    … 目录跳到「{advance_to[:20]}」未确认，"
                    f"结束本会话重开续传（本章已落盘）"
                )
                request_reopen = True
                break

            # 无下一章可前进：按书末处理
            print(
                f"    … 翻页停滞且无下一章「{(current_chapter or '')[:20]}」，"
                f"按全书末尾收尾"
            )
            # 本章已在上面落盘（缓冲已采用新章），这里只收尾，别重复落盘
            reached_end = True
            break

        # reached_end 时若缓冲仍有未 commit 的正文，再落盘一次（避免与上面重复）
        if reached_end and ch_blocks:
            n, imgs, saved = await commit_chapter(
                current_chapter, ch_blocks, note_suffix=" [末章]", allow_empty=False)
            if saved:
                print(
                    f"  [{chapter_progress(ch_idx):>7}] "
                    f"{(current_chapter or '')[:32]:32s} {n:6d}字 [末章]"
                )

        await page.close(); await ctx.close()
        return book_title, book_author, chapters_this_session, total_chars, ch_idx, reached_end, request_reopen


async def capture_reader_page_blocks(page, seen_imgs=None):
    """抓阅读器当前页的有序块（不做章节级去重），供补漏逐页采集使用。"""
    chars = await page.evaluate("() => window.__wr_chars")
    rects = await page.evaluate(CANVAS_RECTS_JS)
    imgs = await page.evaluate(VIEWPORT_IMGS_JS)
    return build_page_blocks(
        chars, imgs, rects, seen_imgs if seen_imgs is not None else set()
    )


async def fill_missing_chapters(
    book_id, md_dir, raw_dir, catalog_path, *, headless=False,
    reader_width=None, reader_height=None, force_single_page=None,
    prefer_largest=None, max_chapters=12, max_pages=12,
) -> list[str]:
    """补漏：目录里有、章文件里没有的正文项，目录跳过去逐页补抓并插回原位置。

    线性翻页偶发跳过短章（顶栏读空、章名写法不同、回退重抓时丢缓冲），
    整本重抓代价大，这里只补缺口。返回仍缺的章名列表。
    """
    catalog_titles = load_catalog_titles(catalog_path) if catalog_path else []
    missing = missing_catalog_positions(md_dir, catalog_titles)
    if not missing:
        return []
    real_gaps, merged_like = split_fill_candidates(md_dir, missing)
    if merged_like:
        hint = "、".join(t[:12] for _i, t in merged_like[:5])
        print(
            f"\n  补漏：{len(merged_like)} 个目录项的同名章已在磁盘"
            f"（{hint}），正文多半已并进邻章，只报告不补抓"
            f"（要确认请跑 python detect_merged_chapters.py）"
        )
    if not real_gaps:
        return []
    hint = "、".join(t[:12] for _i, t in real_gaps[:5])
    print(
        f"\n  补漏：目录里 {len(real_gaps)} 个正文项没有章文件"
        f"（{hint}），目录跳转逐章补抓（上限 {max_chapters} 章）"
    )
    todo = chapters_to_fill(real_gaps, max_chapters)
    if len(todo) < len(real_gaps):
        print(
            f"  ⚠️  缺口 {len(real_gaps)} 章超过单次上限 {max_chapters}，"
            f"本次按目录顺序先补最前面 {len(todo)} 章；"
            f"剩余 {len(real_gaps) - len(todo)} 章建议整本重抓"
        )
    # 全书正文行集合：跳过去抓到的内容若已经在别的章里，就别再插一份重复章
    covered_lines = disk_covered_lines(md_dir)
    seen_imgs: set[str] = set()
    filled = 0
    async with async_playwright() as p:
        viewport = reader_viewport(
            reader_width, reader_height, prefer_largest=prefer_largest)
        ctx = await launch_weread_context(
            p, headless=headless, viewport=viewport)
        if not await ensure_logged_in(ctx, allow_interactive_login=not headless):
            await ctx.close()
            print("  ⚠️  补漏跳过：登录态不可用")
            return [t for _i, t in missing]
        page = await ctx.new_page()
        await page.add_init_script(CANVAS_HOOK)
        await page.goto(
            f"https://weread.qq.com/web/reader/{book_id}",
            wait_until="domcontentloaded",
            timeout=60000,
        )
        await asyncio.sleep(SLEEP_READER_AFTER_LOAD)
        await ensure_horizontal_paging_mode(page)
        await focus_reader_for_keyboard(page)
        # 倒序补：先补靠后的章，前面章的章号不受插入影响
        for cat_idx, title in reversed(todo):
            next_title = (
                catalog_titles[cat_idx + 1]
                if cat_idx + 1 < len(catalog_titles) else ""
            )
            landed = await goto_catalog_chapter(
                page, title, catalog_titles, cat_idx=cat_idx)
            for _ in range(3):
                await close_reader_catalog(page)
                if not await is_reader_catalog_open(page):
                    break
            await blur_reader_inputs(page)
            await focus_reader_for_keyboard(page)
            if not landed:
                print(f"  ⚠️  补漏「{title[:24]}」目录跳转未确认，跳过")
                continue
            # 跳转后页面已渲染：先抓当前页（绝不能先 __wr_reset）
            blocks: list[dict] = []
            last_fp = ""
            stale = 0
            for page_i in range(max_pages + 1):
                if page_i:
                    await page.evaluate(
                        "() => window.__wr_reset && window.__wr_reset()")
                    await turn_reader_page(page, method="arrow")
                    await asyncio.sleep(SLEEP_READER_PAGE_TURN)
                await wait_stable(page, 0, timeout=2.5)
                new_blocks = await capture_reader_page_blocks(page, seen_imgs)
                if not new_blocks and page_i == 0:
                    # 跳转后 canvas 可能还没重绘：重绘后再抓一次，别直接把整章判空
                    await force_reader_repaint(page)
                    await asyncio.sleep(SLEEP_READER_PAGE_RENDER)
                    await wait_stable(page, 0, timeout=1.5)
                    new_blocks = await capture_reader_page_blocks(page, seen_imgs)
                fp = page_blocks_fingerprint(new_blocks)
                if not new_blocks or (fp and fp == last_fp):
                    stale += 1
                    if stale >= 2:
                        break
                    continue
                last_fp = fp
                stale = 0
                blocks.extend(new_blocks)
                trimmed, boundary = split_off_next_chapter(
                    blocks, catalog_titles, title, next_title)
                blocks = trimmed
                if boundary:
                    break
            # 掐掉跳转前残留的上一章尾巴（split_off_next_chapter 已按章首切好）
            _pre, from_title = split_blocks_at_chapter_start(blocks, title)
            if from_title:
                blocks = list(from_title)
            reader_title = await read_chapter_title(page, catalog_titles)
            landed_ok = (
                chapter_title_match_key(reader_title)
                == chapter_title_match_key(title)
                or bool(from_title)
            )
            if not (landed_ok and blocks_have_content(blocks)):
                print(
                    f"  ⚠️  补漏「{title[:24]}」未抓到正文"
                    f"（顶栏「{(reader_title or '空')[:16]}」），跳过"
                )
                continue
            covered = blocks_already_covered(blocks, covered_lines)
            if covered:
                print(
                    f"  ⏭  补漏「{title[:24]}」{covered}，"
                    f"不再插入重复章（正文已并进邻章）"
                )
                continue
            target_k = insertion_file_index(md_dir, catalog_titles, cat_idx)
            shift_chapter_files(md_dir, raw_dir, target_k)
            n, imgs = save_chapter(title, blocks, target_k, md_dir, raw_dir)
            if chapter_saved(n, imgs):
                filled += 1
                note = f" +{len(imgs)}图" if imgs else ""
                print(f"  ✍️  补漏：{title[:28]} {n}字，插入章号 {target_k:04d}{note}")
            else:
                print(f"  ⚠️  补漏「{title[:24]}」落盘失败")
        await page.close(); await ctx.close()
    # 插章会留下空号：收尾统一重排成连续章号，续传/JSON 顺序都更干净
    renumbered = renumber_chapter_files(md_dir, raw_dir)
    if filled and renumbered:
        print(f"  章号已重排为连续 0001-{renumbered:04d}")
    # 并章项不算缺口（正文已在邻章），只有真缺口才算「仍缺」
    rest_real, _rest_merged = split_fill_candidates(
        md_dir, missing_catalog_positions(md_dir, catalog_titles))
    rest = [t for _i, t in rest_real]
    if rest:
        hint = "、".join(t[:12] for t in rest[:5])
        print(f"  补漏结束：补上 {filled} 章，仍缺 {len(rest)} 章（{hint}）")
    else:
        print(f"  补漏结束：补上 {filled} 章，目录已对齐")
    return rest


def download_all_images(raw_dir, img_dir):
    os.makedirs(img_dir, exist_ok=True)
    tasks = []
    for jf in sorted(os.listdir(raw_dir)):
        if jf.endswith(".json"):
            for img in json.load(open(os.path.join(raw_dir, jf))).get("images", []):
                tasks.append((img["url"], img["file"]))
    if not tasks:
        print("  (无图片)"); return 0
    print(f"\n  下载 {len(tasks)} 张图片...")
    ok = 0
    for url, fname in tasks:
        fp = os.path.join(img_dir, fname)
        if os.path.exists(fp) and os.path.getsize(fp) > 1000:
            ok += 1; continue
        try:
            req = urllib.request.Request(url, headers={
                "Referer": "https://weread.qq.com/", "User-Agent": "Mozilla/5.0"})
            raw = urllib.request.urlopen(req, timeout=20).read()
            if len(raw) > 500:
                open(fp, "wb").write(raw); ok += 1
                if ok % 20 == 0:
                    print(f"    {ok}/{len(tasks)}...")
        except Exception as e:
            print(f"    ⚠️  {fname} 失败: {e}")
    print(f"  ✅ 图片下载完成 {ok}/{len(tasks)}")
    return ok


def finalize_book_json(book_id, book_title, book_author, book_dir, out_dir):
    """从中间产物组装并写出兼容 JSON；返回写出路径。"""
    pairs = load_chapters_from_export_dir(book_dir)
    if not pairs:
        raise RuntimeError(f"未找到可写出的章节：{book_dir}/chapters")
    book = build_book_json_from_chapter_mds(
        book_id=book_id,
        title=book_title or book_id,
        author=book_author or "",
        chapter_files=pairs,
    )
    path = write_book_json(out_dir, book)
    return path, book


def load_shelf_meta(book_id, out_dir, other_dirs=()):
    """补漏重建 JSON 时取书名/作者：优先已有成品 JSON，其次书架清单。"""
    try:
        existing = find_existing_book_json_in_any([out_dir, *other_dirs], book_id)
    except Exception:
        existing = None
    if existing is not None:
        try:
            with open(existing, encoding="utf-8") as f:
                data = json.load(f)
            title = str(data.get("title") or "")
            author = str(data.get("author") or "")
            if title:
                return title, author
        except Exception:
            pass
    for line in _iter_shelf_list_lines():
        parsed = parse_shelf_line(line)
        if parsed and parsed[0] == book_id:
            return parsed[1] or book_id, parsed[2] or ""
    return book_id, ""


def _iter_shelf_list_lines():
    """依次读书架/新书清单里的行（补漏取名用，读不到就返回空）。"""
    for path in (DEFAULT_SHELF_BOOKS, DEFAULT_NEW_BOOKS):
        try:
            with open(path, encoding="utf-8") as f:
                yield from f.read().splitlines()
        except OSError:
            continue


async def export_one_book(
    book_id,
    *,
    out_dir=DEFAULT_BOOKS_DIR,
    search_dirs=None,
    force=False,
    download_images=False,
    shelf_title="",
    shelf_author="",
    headless=False,
    reader_width=None,
    reader_height=None,
    force_single_page=None,
    prefer_largest=None,
):
    """导出单本：中间产物写 output/<id>，成功后写 out_dir JSON。

    返回 ("skipped"|"ok", message)
    """
    out_dir = Path(out_dir)
    if not force:
        existing = find_existing_book_json_in_any(
            [out_dir, *(search_dirs or [])], book_id)
    else:
        existing = None
    if existing is not None:
        msg = (
            f"已存在 JSON（{describe_output_dir(existing.parent)}：{existing}），"
            f"跳过 {book_id}（使用 --force 可重导）"
        )
        print(f"  ⏭  {msg}")
        return "skipped", msg

    print("=" * 60)
    print("  weread-exporter — 精确图文导出 v3 + JSON")
    print("=" * 60)
    started_at = time.monotonic()
    os.makedirs(USER_DATA_DIR, exist_ok=True)
    book_dir = os.path.join("output", book_id)
    md_dir = os.path.join(book_dir, "chapters")
    raw_dir = os.path.join(book_dir, "raw")
    img_dir = os.path.join(book_dir, "images")
    for d in (md_dir, raw_dir, img_dir):
        os.makedirs(d, exist_ok=True)

    seen_imgs = set()
    for jf in os.listdir(raw_dir):
        if jf.endswith(".json"):
            for img in json.load(open(os.path.join(raw_dir, jf))).get("images", []):
                seen_imgs.add(img["url"])

    catalog_path = os.path.join(book_dir, "_catalog.json")
    book_title = shelf_title or ""
    book_author = shelf_author or ""
    session = 0
    stall_reopen_count = 0
    MAX_STALL_REOPENS = 6
    while True:
        session += 1
        last_title, last_idx = get_last_chapter_title(md_dir)
        start_idx = last_idx + 1 if last_idx > 0 else 1
        # 已落盘目录最后一章，或其后仅剩封底等无正文项：视为全书完成
        pre_catalog = load_catalog_titles(catalog_path) if os.path.isfile(catalog_path) else []
        # 进度按目录对齐定位：末章与前面某章同名（组诗）时，「同名第一项」会把
        # 已完成的书判成没抓完，续传锚点退回已导出章，白开阅读器空翻到失败。
        progress = disk_catalog_progress(md_dir, pre_catalog) if pre_catalog else None
        if progress:
            complete = is_disk_export_complete(md_dir, pre_catalog)
            done_title = progress[1]
            rest = list(pre_catalog[progress[0] + 1 :])
        else:
            complete = bool(
                last_title and pre_catalog
                and is_export_complete_after(last_title, pre_catalog)
            )
            done_title = last_title or ""
            rest = catalog_titles_after(pre_catalog, last_title) if pre_catalog else []
        if complete:
            assert_resume_artifacts_trustworthy(book_id, md_dir, pre_catalog)
            print(f"\n--- 会话 {session} ---")
            if not rest:
                if last_title and compact_title_key(last_title) != compact_title_key(
                        done_title):
                    # 目录同名去重后末项与产物末章可能不同名（组诗）：两个都报出来
                    print(
                        f"  上次已按目录对齐推进到末项「{done_title[:32]}」，"
                        f"产物末章「{last_title[:24]}」(编号 {last_idx})，"
                        f"全书导出完成。"
                    )
                else:
                    print(
                        f"  上次已是目录末章「{done_title[:32]}」(编号 {last_idx})，"
                        f"全书导出完成。"
                    )
            else:
                rest_hint = "、".join((t[:12] for t in rest[:3]))
                print(
                    f"  上次「{done_title[:32]}」(编号 {last_idx}) 后仅剩"
                    f"非正文目录项（{rest_hint}），全书导出完成。"
                )
            # 没开过阅读器就没读到书名，用书架/成品元数据补齐（别把 ID 当书名写进 JSON）
            if not book_title:
                book_title, book_author = load_shelf_meta(book_id, out_dir)
            break
        print(f"\n--- 会话 {session} ---")
        print(f"  上次: {last_title or '(无)'}, 编号: {last_idx}")
        goto_first = (session == 1 and last_idx == 0)
        title, author, added, chars_added, end_idx, reached_end, need_reopen = await run_session(
            book_id, md_dir, raw_dir, start_idx, seen_imgs,
            goto_first=goto_first, catalog_path=catalog_path, headless=headless,
            reader_width=reader_width, reader_height=reader_height,
            force_single_page=force_single_page,
            prefer_largest=prefer_largest)
        if title:
            book_title = title
        if author:
            book_author = author
        print(f"\n  本次: +{added} 章, +{chars_added:,} 字")
        if reached_end:
            print("\n  ✅ 已到全书最后一章，导出完成。")
            break
        if need_reopen:
            # 重开前再核一次进度：已覆盖到目录末尾就别再空转重开
            check_title, _check_idx = get_last_chapter_title(md_dir)
            check_cat = load_catalog_titles(catalog_path) if os.path.isfile(catalog_path) else []
            check_progress = (
                disk_catalog_progress(md_dir, check_cat) if check_cat else None
            )
            if check_progress:
                check_complete = is_disk_export_complete(md_dir, check_cat)
                check_done = check_progress[1]
            else:
                check_complete = bool(
                    check_title and check_cat
                    and is_export_complete_after(check_title, check_cat)
                )
                check_done = check_title or ""
            if check_complete:
                assert_resume_artifacts_trustworthy(book_id, md_dir, check_cat)
                print(
                    f"\n  ✅ 已导出「{check_done[:32]}」且无更多正文目录项，"
                    f"停止重开，全书完成。"
                )
                break
            stall_reopen_count += 1
            if stall_reopen_count > MAX_STALL_REOPENS:
                raise RuntimeError(
                    f"连续重开阅读器仍无法前进（{stall_reopen_count} 次）：{book_id}。"
                    "请检查登录态/目录，或删除最近异常章节后重试续传。"
                )
            print(
                f"  会话请求重开续传"
                f"（{stall_reopen_count}/{MAX_STALL_REOPENS}），"
                f"{SLEEP_READER_REOPEN} 秒后重新打开电子书..."
            )
            await asyncio.sleep(SLEEP_READER_REOPEN)
            continue
        if added == 0:
            # 若已有章节产物则视为完成（续传场景）
            if any(fn.endswith(".md") for fn in os.listdir(md_dir)):
                if pre_catalog:
                    assert_resume_artifacts_trustworthy(book_id, md_dir, pre_catalog)
                print("\n  无新章节，按已有产物收尾。")
                break
            raise RuntimeError(f"未能导出任何章节：{book_id}")
        # 有进度但未到末尾：正常重开会话续传
        stall_reopen_count = 0
        print(f"  {SLEEP_READER_REOPEN} 秒后自动重开继续...")
        await asyncio.sleep(SLEEP_READER_REOPEN)

    if download_images:
        download_all_images(raw_dir, img_dir)
    else:
        print("  （跳过图片下载；需要时加 --download-images）")

    # 线性翻页偶发跳过短章：抓完再按目录核对一边，缺的用目录跳转补回来，
    # 否则成品会静默少章。
    if os.path.isfile(catalog_path):
        try:
            still_missing = await fill_missing_chapters(
                book_id, md_dir, raw_dir, catalog_path,
                headless=headless,
                reader_width=reader_width,
                reader_height=reader_height,
                force_single_page=force_single_page,
                prefer_largest=prefer_largest,
            )
        except Exception as e:
            still_missing = []
            print(f"  ⚠️  补漏阶段异常（不影响已抓内容）: {e}")
        if still_missing:
            print(
                f"  ⚠️  目录仍有 {len(still_missing)} 章没有正文"
                f"（{'、'.join(t[:16] for t in still_missing[:6])}）；"
                "成品 JSON 缺这些章，建议用 detect_merged_chapters 复检后重抓。"
            )

    total_files = list_chapter_files(md_dir)
    if not total_files:
        raise RuntimeError(f"章节目录为空，无法写 JSON：{md_dir}")
    if not book_title:
        book_title = book_id

    # 仍写出合并 md，便于人工预览
    safe = re.sub(r'[<>:"/\\|?*]', '_', book_title)
    merged = os.path.join("output", f"{safe}.md")
    with open(merged, "w", encoding="utf-8") as out:
        out.write(f"# {book_title}\n\n**{book_author}**\n\n---\n\n")
        for fn in total_files:
            out.write(open(os.path.join(md_dir, fn), encoding="utf-8").read())
            out.write("\n\n---\n\n")

    json_path, book = finalize_book_json(
        book_id, book_title, book_author, book_dir, out_dir)
    img_count = len([f for f in os.listdir(img_dir) if not f.startswith(".")]) if os.path.isdir(img_dir) else 0
    elapsed = time.monotonic() - started_at
    word_count = int(book.get("word_count") or 0)
    print(f"\n{'=' * 60}")
    print(f"  ✅ 全书导出完成!  📖 {book_title} — {book_author}")
    print(f"  📄 {len(total_files)} 章, word_count={word_count},  🖼 {img_count} 张图")
    print(f"  📝 共 {word_count:,} 字，耗时 {format_elapsed(elapsed)}")
    print(f"  📦 md: {merged}")
    print(f"  📦 json: {json_path}")
    print(f"{'=' * 60}")
    return "ok", str(json_path)


async def export_batch(
    *,
    list_path=DEFAULT_NEW_BOOKS,
    out_dir=DEFAULT_BOOKS_DIR,
    search_dirs=None,
    book_type=None,
    force=False,
    download_images=False,
    book_interval=None,
    headless=False,
    reader_width=None,
    reader_height=None,
    force_single_page=None,
    prefer_largest=None,
):
    """批量导出 new_books：跳过已存在；失败即停。"""
    out_dir = Path(out_dir)
    list_path = Path(list_path)
    interval = SLEEP_BOOK_INTERVAL if book_interval is None else float(book_interval)
    books = iter_batch_book_ids(list_path)
    if not books:
        print(f"  清单为空或不存在：{list_path}")
        return 0
    books, forbidden = filter_forbidden_books(books)
    if forbidden:
        print(f"  禁止列表跳过 {len(forbidden)} 本：")
        for book_id, title, author in forbidden:
            label = f"{title} — {author}".strip(" —")
            if label:
                print(f"    - {book_id}  {label}")
            else:
                print(f"    - {book_id}")
    other_dirs = [d for d in (search_dirs or []) if Path(d) != out_dir]
    pending = (
        books if force
        else filter_pending_books(books, out_dir, other_dirs=other_dirs)
    )
    type_hint = f"[{describe_output_dir(out_dir)}]" if book_type else ""
    print(
        f"  清单 {len(books)} 本（已剔除禁止），待处理 {len(pending)} 本 "
        f"{type_hint}→ {out_dir}"
    )
    if not pending:
        print("  没有待导出的书。")
        return 0

    for i, (book_id, title, author) in enumerate(pending):
        print(f"\n##### 批量 {i + 1}/{len(pending)}  {book_id}  {title} — {author}")
        status, msg = await export_one_book(
            book_id,
            out_dir=out_dir,
            search_dirs=search_dirs,
            force=force,
            download_images=download_images,
            shelf_title=title,
            shelf_author=author,
            headless=headless,
            reader_width=reader_width,
            reader_height=reader_height,
            force_single_page=force_single_page,
            prefer_largest=prefer_largest,
        )
        if status == "ok" and i < len(pending) - 1:
            print(f"  书间等待 {interval:.0f}s ...")
            await asyncio.sleep(interval)
    return 0


def parse_args(argv=None):
    examples = """使用示例:
  # 导出单本（支持 book_id 或阅读器 URL；必须指定屏幕参数）
  python export_precise.py <book_id> --prefer-largest-screen
  python export_precise.py https://weread.qq.com/web/reader/<book_id> --prefer-largest-screen

  # 批量导出 data/new_books.txt（或用 --list 指定清单）
  python export_precise.py --prefer-largest-screen
  python export_precise.py --list data/new_books.txt --prefer-largest-screen

  # 指定电子书类型（默认 poetry/诗歌；可选 literature/文学）
  python export_precise.py <book_id> --book-type literature --prefer-largest-screen

  # 强制重导已存在的书 / 下载插图 / 无头模式
  python export_precise.py <book_id> --force --download-images --prefer-largest-screen
  python export_precise.py <book_id> --headless --prefer-largest-screen

  # 仅补漏：基于已有 output/<book_id>/ 补抓缺章并重建 JSON
  python export_precise.py <book_id> --fill-missing --prefer-largest-screen

  # 使用笔记本内建屏或自定义视口
  python export_precise.py <book_id> --no-prefer-largest-screen --reader-width 1470 --reader-height 900"""
    parser = argparse.ArgumentParser(
        description="微信读书导出为兼容 dedao/json 的书稿 JSON（并保留 md 中间产物）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=examples,
    )
    parser.add_argument(
        "book",
        nargs="?",
        default=None,
        help="book_id 或 weread reader URL；省略则批量处理 data/new_books.txt",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="即使诗歌/文学目录已存在同 id 的 JSON 也强制重导",
    )
    parser.add_argument(
        "--book-type",
        "--type",
        dest="book_type",
        type=normalize_book_type,
        default=BOOK_TYPE_POETRY,
        metavar="{poetry,literature}",
        help=(
            "电子书类型：poetry/诗歌（默认）→ BOOKS_DIR；"
            "literature/文学 → BOOKS_DIR_LITERATURE"
        ),
    )
    parser.add_argument(
        "--download-images",
        action="store_true",
        help="导出结束后下载插图（默认不下载）",
    )
    parser.add_argument(
        "--fill-missing",
        action="store_true",
        help="只补漏：按目录核对已有 output/<id>/chapters，缺的章目录跳转补抓后重建 JSON",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help=(
            "JSON 输出目录（默认按 --book-type 选择："
            f"诗歌 {BOOK_TYPE_DIRS[BOOK_TYPE_POETRY]}，"
            f"文学 {BOOK_TYPE_DIRS[BOOK_TYPE_LITERATURE]}）"
        ),
    )
    parser.add_argument(
        "--list",
        dest="list_path",
        default=str(DEFAULT_NEW_BOOKS),
        help=f"批量清单路径（默认 {DEFAULT_NEW_BOOKS}）",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="无头模式（仅当 cache/browser_profile 已有登录信息时生效；否则回退有头）",
    )
    parser.add_argument(
        "--reader-width",
        type=int,
        default=READER_VIEWPORT_WIDTH,
        help=(
            f"阅读器视口宽度（默认 {READER_VIEWPORT_WIDTH}，"
            "0=自动匹配本机屏幕宽度；来自 .env READER_VIEWPORT_WIDTH）"
        ),
    )
    parser.add_argument(
        "--reader-height",
        type=int,
        default=READER_VIEWPORT_HEIGHT,
        help=(
            f"阅读器视口高度（默认 {READER_VIEWPORT_HEIGHT}，"
            "0=自动匹配本机屏幕高度；来自 .env READER_VIEWPORT_HEIGHT）"
        ),
    )
    parser.add_argument(
        "--force-single-page",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "双页布局时是否收窄视口强制单页；默认读取 "
            f".env READER_FORCE_SINGLE_PAGE={int(bool(READER_FORCE_SINGLE_PAGE))}"
        ),
    )
    parser.add_argument(
        "--prefer-largest-screen",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "多显示器时是否优先外接大屏（--prefer-largest-screen）"
            "或笔记本内建屏（--no-prefer-largest-screen）；必须显式指定"
        ),
    )
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    if not raw_argv:
        parser.print_help()
        parser.exit(0)
    args = parser.parse_args(raw_argv)
    if args.out_dir is None:
        args.out_dir = str(book_type_dir(args.book_type))
    if args.prefer_largest_screen is None:
        parser.error(
            "必须指定 --prefer-largest-screen 或 --no-prefer-largest-screen"
        )
    return args


def resolve_book_id(raw: str) -> str:
    text = (raw or "").strip().rstrip("/")
    if not text:
        raise ValueError("empty book id")
    if "weread.qq.com" in text:
        return text.split("/")[-1]
    return text


async def async_main(argv=None):
    args = parse_args(argv)
    headless = resolve_headless(args.headless)
    search_dirs = book_type_search_dirs(args.book_type)
    print(
        f"  📚 电子书类型: {BOOK_TYPE_LABELS[args.book_type]}"
        f" → {args.out_dir}"
    )
    if args.headless and headless:
        print("  🕶️  无头模式已启用（检测到 cache 登录信息）")
    force_single_page = (
        READER_FORCE_SINGLE_PAGE
        if args.force_single_page is None
        else bool(args.force_single_page)
    )
    prefer_largest = bool(args.prefer_largest_screen)
    print(
        "  🖥️  目标屏幕: "
        + ("优先外接大屏" if prefer_largest else "优先笔记本内建屏")
    )
    if args.fill_missing:
        if not args.book:
            print("  ❌ --fill-missing 需要指定 book_id")
            return 2
        book_id = resolve_book_id(args.book)
        book_dir = os.path.join("output", book_id)
        md_dir = os.path.join(book_dir, "chapters")
        raw_dir = os.path.join(book_dir, "raw")
        catalog_path = os.path.join(book_dir, "_catalog.json")
        if not os.path.isfile(catalog_path) or not os.path.isdir(md_dir):
            print(f"  ❌ 缺少中间产物：{book_dir}（先跑一次导出）")
            return 1
        still_missing = await fill_missing_chapters(
            book_id, md_dir, raw_dir, catalog_path,
            headless=headless,
            reader_width=args.reader_width,
            reader_height=args.reader_height,
            force_single_page=force_single_page,
            prefer_largest=prefer_largest,
        )
        book_title, book_author = load_shelf_meta(
            book_id, args.out_dir, search_dirs)
        json_path, _book = finalize_book_json(
            book_id, book_title, book_author, book_dir, args.out_dir)
        print(f"  📦 json: {json_path}")
        if still_missing:
            print(f"  ⚠️  仍有 {len(still_missing)} 章未补上：{'、'.join(still_missing[:5])}")
            return 1
        return 0
    if args.book:
        book_id = resolve_book_id(args.book)
        print(f"  Book ID: {book_id}")
        status, msg = await export_one_book(
            book_id,
            out_dir=args.out_dir,
            search_dirs=search_dirs,
            force=args.force,
            download_images=args.download_images,
            headless=headless,
            reader_width=args.reader_width,
            reader_height=args.reader_height,
            force_single_page=force_single_page,
            prefer_largest=prefer_largest,
        )
        if status == "skipped":
            return 0
        return 0
    # batch
    await export_batch(
        list_path=args.list_path,
        out_dir=args.out_dir,
        search_dirs=search_dirs,
        book_type=args.book_type,
        force=args.force,
        download_images=args.download_images,
        headless=headless,
        reader_width=args.reader_width,
        reader_height=args.reader_height,
        force_single_page=force_single_page,
        prefer_largest=prefer_largest,
    )
    return 0


def main(argv=None):
    try:
        return asyncio.run(async_main(argv))
    except KeyboardInterrupt:
        print("\n已中断")
        return 130
    except Exception as e:
        print(f"\n❌ 导出失败: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
