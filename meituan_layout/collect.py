"""订单数据采集：循环翻页并提取每页订单字段，导出带时间戳的 JSON list。

字段提取约定（基于订单容器内子节点的 index 属性）：
- index=8  的子树：店铺名 / 下单时间 / 订单金额
- index=10 的子树：订单状态（无店铺实时角标时）
- index=11 的子树：订单状态（有店铺实时角标 index=9 时，index=10 为箭头图标）

采集策略（配合精确翻页去重）：
- 每页采集『除最后一个订单外』的所有订单（最后一个会成为下一页的第一个）。
- 到达列表底部（翻页前后布局不变）时，把最后一页的最后一个订单也补采进去。
- 每采到一单立即追加进总 list 并写盘（带时间戳文件名）。
- 另用 (店铺名,下单时间,订单金额) 作为去重键兜底，避免对齐误差导致重复。
"""

from __future__ import annotations

import itertools
import json
import re
import time
from datetime import datetime
from pathlib import Path

import uiautomator2 as u2
from rich.console import Console

from .layout import PageLayout, get_last_order_nodes, get_page, layout_from_get_page
from .scroll import precise_page_to_next
from .timing import get_tracker

console = Console()

# 店铺名/订单状态：订单容器的『直接子节点』index（经真实层级核对）
INDEX_SHOP = 8      # 直接子节点 index=8 的下级 -> 店铺名
INDEX_STATUS = 10   # 无店铺实时状态时，订单状态在 index=10
INDEX_STATUS_ALT = 11  # 有店铺实时状态（index=9）时，index=10 为箭头图标，状态在 index=11

_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
# 订单状态在卡片 header 右侧（店铺实时角标在 x≈660，状态在 x≈1020+）
_STATUS_MIN_RIGHT = 900

# 店铺实时角标常见文案（落在 index=9，不是订单状态）
_SHOP_LIVE_HINTS = frozenset({
    "接受预定", "营业中", "休息中", "即将打烊", "打烊", "已满", "暂停营业",
})

# 金额：¥12.34 / ￥12 / 12.34元（注意金额常被拆成 "¥"/"18"/".9" 多个 TextView）
CURRENCY_RE = re.compile(r"(?:[¥￥]\s*\d+(?:\.\d+)?)|(?:\d+(?:\.\d+)?\s*元)")
# 纯数字片段（用于拼接被拆开的金额）
NUM_FRAG_RE = re.compile(r"[\d.]+")
# 下单时间：2024-06-20 12:34(:56) / 06-20 12:34 / 2024.06.20 / 12:34
TIME_RE = re.compile(
    r"\d{2,4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s*\d{1,2}:\d{2}(?::\d{2})?)?"
    r"|\d{1,2}[-/.月]\d{1,2}日?\s*\d{1,2}:\d{2}"
    r"|\d{1,2}:\d{2}"
)


def _direct_child_first_text(order_elem, idx: int) -> str:
    """订单容器内『直接子节点 index=idx』子树里的首个非空文本。"""
    for child in order_elem:
        if child.get("index") == str(idx):
            for n in child.iter():
                t = (n.get("text") or "").strip()
                if t:
                    return t
    return ""


def _child_bounds_right(child) -> int:
    m = _BOUNDS_RE.search(child.get("bounds") or "")
    return int(m.group(3)) if m else 0


def _extract_status(order_elem) -> str:
    """订单状态：默认 index=10；有店铺实时角标时 index=10 为图标，改取 index=11。"""
    status = _direct_child_first_text(order_elem, INDEX_STATUS)
    if status:
        return status
    status = _direct_child_first_text(order_elem, INDEX_STATUS_ALT)
    if status:
        return status
    # 几何兜底：header 行最右侧文本（排除店铺名与左侧实时角标）
    best_right = -1
    best_text = ""
    for child in order_elem:
        if child.get("index") == str(INDEX_SHOP):
            continue
        right = _child_bounds_right(child)
        if right < _STATUS_MIN_RIGHT:
            continue
        for n in child.iter():
            t = (n.get("text") or "").strip()
            if not t or t in _SHOP_LIVE_HINTS:
                continue
            if right > best_right:
                best_right = right
                best_text = t
    return best_text


def _ordered_texts(order_elem) -> list[str]:
    """订单子树内所有非空文本，按文档顺序（深度优先）排列，不去重。"""
    out: list[str] = []
    for n in order_elem.iter():
        t = (n.get("text") or "").strip()
        if t:
            out.append(t)
    return out


def _extract_time(texts: list[str]) -> str:
    """下单时间：优先含『下单』的文本，否则任意匹配时间格式的文本。"""
    for t in texts:
        if "下单" in t:
            m = TIME_RE.search(t)
            return m.group(0) if m else t
    for t in texts:
        m = TIME_RE.search(t)
        if m:
            return m.group(0)
    return ""


def _extract_amount(texts: list[str]) -> str:
    """订单金额：以 ¥/￥ 为锚点，拼接其后连续的数字片段（兼容被拆成多个 TextView）。"""
    for i, t in enumerate(texts):
        if "¥" in t or "￥" in t:
            amount = t.strip()
            j = i + 1
            while j < len(texts) and NUM_FRAG_RE.fullmatch(texts[j]):
                amount += texts[j]
                j += 1
            return amount
    for t in texts:
        m = CURRENCY_RE.search(t)
        if m:
            return m.group(0)
    return ""


def extract_order(node) -> dict:
    """从一个订单节点（lxml）提取字段。"""
    texts = _ordered_texts(node)
    return {
        "店铺名": _direct_child_first_text(node, INDEX_SHOP),
        "订单状态": _extract_status(node),
        "下单时间": _extract_time(texts),
        "订单金额": _extract_amount(texts),
    }


def _page_snapshot(d: u2.Device, *, refresh: bool):
    """一次 get_page + layout，供本页采集与翻页共用（避免重复 dump）。"""
    sw, sh, scroll, order_nodes = get_page(d, refresh=refresh)
    layout = layout_from_get_page(sw, sh, scroll, order_nodes)
    nodes = [nd for _b, nd in order_nodes]
    return layout, nodes


def _dedup_key(order: dict) -> tuple:
    return (order["店铺名"], order["下单时间"], order["订单金额"])


def _is_empty(order: dict) -> bool:
    return not any(order.values())


def collect_pages(
    d: u2.Device,
    tolerance: int = 25,
    max_pages: int = 0,
    delay: float = 0.4,
    out_dir: str = ".",
    debug: bool = False,
) -> tuple[str, int]:
    """循环翻页采集订单，返回 (输出文件路径, 采集订单数)。"""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = Path(out_dir) / f"orders_{ts}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    all_orders: list[dict] = []
    seen: set[tuple] = set()

    def _append(node) -> None:
        with get_tracker().step("collect.extract"):
            order = extract_order(node)
        if debug:
            console.print(f"[dim]texts: {_ordered_texts(node)}[/dim]")
            console.print(f"[dim]parsed: {order}[/dim]")
        if _is_empty(order):
            return
        key = _dedup_key(order)
        if key in seen:
            return
        seen.add(key)
        all_orders.append(order)
        with get_tracker().step("io.write_json"):
            _write(out_path, all_orders)

    unlimited = max_pages <= 0
    limit_desc = "不限页数" if unlimited else f"最多 {max_pages} 页"
    console.print(
        f"[cyan]开始采集（{limit_desc}，到底自动停止）-> {out_path}[/cyan]"
    )

    perf = get_tracker()
    page_iter = itertools.count(1) if unlimited else range(1, max_pages + 1)
    need_refresh = True
    for page in page_iter:
        page_t0 = time.perf_counter()
        console.rule(f"第 {page} 页采集")
        current_layout, els = _page_snapshot(d, refresh=need_refresh)
        need_refresh = False
        if not els:
            console.print("[yellow]当前页未匹配到订单，停止。[/yellow]")
            break

        # 本页除最后一个外全部采集（最后一个 = 下一页第一个，留待下页采集去重）
        for el in els[:-1]:
            _append(el)
        console.print(f"本页采集 {max(0, len(els) - 1)} 单，累计 {len(all_orders)} 单。")

        # 尝试翻页（传入 current_layout，跳过翻页前重复 dump）
        result = precise_page_to_next(d, tolerance=tolerance, before=current_layout)
        reached_bottom = _pages_unchanged(result.before, result.after) or result.after.order_count < 2

        if reached_bottom:
            # 到底：复用翻页后最后一次 dump 的节点，补采末单
            final_els = get_last_order_nodes()
            if final_els:
                _append(final_els[-1])
            console.print(
                f"[yellow]已到达列表底部，补采末单，最终累计 {len(all_orders)} 单。[/yellow]"
            )
            break

        # 下一页开头复用翻页后缓存的 hierarchy（need_refresh 保持 False）
        with perf.step("collect.inter_page_delay"):
            time.sleep(max(0.0, delay))

        page_elapsed = time.perf_counter() - page_t0
        console.print(f"[dim]第 {page} 页耗时 {page_elapsed:.2f}s[/dim]")
    else:
        console.print(f"[yellow]已达最大页数 {max_pages}，停止采集。[/yellow]")

    with perf.step("io.write_json"):
        _write(out_path, all_orders)
    console.print(f"[green]采集完成：{len(all_orders)} 单 -> {out_path}[/green]")
    perf.render(console, title="采集效率统计")
    return str(out_path), len(all_orders)


def _pages_unchanged(a: PageLayout, b: PageLayout, eps: int = 3) -> bool:
    sa = [(o.top, o.height) for o in a.orders]
    sb = [(o.top, o.height) for o in b.orders]
    if len(sa) != len(sb) or not sa:
        return len(sa) == len(sb) and not sa
    return all(
        abs(t1 - t2) <= eps and abs(h1 - h2) <= eps
        for (t1, h1), (t2, h2) in zip(sa, sb)
    )


def _write(path: Path, orders: list[dict]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(orders, f, ensure_ascii=False, indent=2)
