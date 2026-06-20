"""布局识别：抓取美团订单列表页的几何状态。

输出包含：
- 屏幕尺寸
- 可滚动区域（ScrollView）的 bounds
- 固定顶部区 / 固定底部区的高度
- 每个订单（最顶层 ViewGroup）的 bounds / 高度 / 序号 / 可见性
"""

from __future__ import annotations

import re
from dataclasses import dataclass, asdict
from typing import Optional

import uiautomator2 as u2
from lxml import etree

from .device import screen_size

_SCROLLVIEW_CLASS = "android.widget.ScrollView"
_VIEWGROUP_CLASS = "android.view.ViewGroup"
_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


@dataclass
class Bounds:
    """像素 bounds，约定 left/top/right/bottom 为绝对屏幕坐标。"""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    @property
    def center_x(self) -> int:
        return (self.left + self.right) // 2

    @property
    def center_y(self) -> int:
        return (self.top + self.bottom) // 2


@dataclass
class OrderItem:
    """单个订单（最顶层 ViewGroup）的布局信息。"""

    index: int  # 从 1 开始的序号
    bounds: Bounds
    visibility: str  # FULL / PARTIAL(...) / HIDDEN

    @property
    def top(self) -> int:
        return self.bounds.top

    @property
    def bottom(self) -> int:
        return self.bounds.bottom

    @property
    def height(self) -> int:
        return self.bounds.height


@dataclass
class PageLayout:
    """当前页的整体布局状态。"""

    screen_width: int
    screen_height: int
    scroll_bounds: Optional[Bounds]
    fixed_top_height: int
    fixed_bottom_height: int
    orders: list[OrderItem]

    @property
    def order_count(self) -> int:
        return len(self.orders)

    def to_dict(self) -> dict:
        return {
            "screen_width": self.screen_width,
            "screen_height": self.screen_height,
            "scroll_bounds": asdict(self.scroll_bounds) if self.scroll_bounds else None,
            "fixed_top_height": self.fixed_top_height,
            "fixed_bottom_height": self.fixed_bottom_height,
            "order_count": self.order_count,
            "orders": [
                {
                    "index": o.index,
                    "bounds": asdict(o.bounds),
                    "top": o.top,
                    "bottom": o.bottom,
                    "height": o.height,
                    "visibility": o.visibility,
                }
                for o in self.orders
            ],
        }


def _parse_bounds(s: Optional[str]) -> Optional[Bounds]:
    m = _BOUNDS_RE.search(s or "")
    if not m:
        return None
    left, top, right, bottom = (int(x) for x in m.groups())
    return Bounds(left, top, right, bottom)


def _node_has_text(node) -> bool:
    """节点子树内是否含有非空文本（用于排除空白占位容器）。"""
    for n in node.iter():
        if (n.get("text") or "").strip():
            return True
    return False


def get_page(d: u2.Device):
    """单次 dump_hierarchy，返回 (屏宽, 屏高, 滚动区 bounds, [(bounds, node), ...])。

    订单节点 = `//ScrollView/ViewGroup/ViewGroup`，并过滤为『真实订单卡片』：
    - 含有文本（排除空白占位容器，解决之前虚高到 21 的问题）；
    - 只保留『真正承载订单的那个 ScrollView』里的订单（按订单卡片数量最多的
      ScrollView 选取），排除其它 ScrollView 页/ViewPager 兄弟页的重复匹配。
    返回的订单节点为 lxml 原始节点（含 index/text/bounds 属性），按 top 升序。
    """
    sw, sh = screen_size(d)
    root = etree.fromstring(d.dump_hierarchy().encode("utf-8"))

    cand = root.xpath(
        f'.//node[@class="{_SCROLLVIEW_CLASS}"]'
        f'/node[@class="{_VIEWGROUP_CLASS}"]/node[@class="{_VIEWGROUP_CLASS}"]'
    )
    items: list[tuple[Bounds, object]] = []
    for nd in cand:
        b = _parse_bounds(nd.get("bounds"))
        if b is None:
            continue
        if not _node_has_text(nd):
            continue
        items.append((b, nd))
    items.sort(key=lambda x: x[0].top)

    scroll_bounds: Optional[Bounds] = None
    if items:
        # 选出真正承载订单的 ScrollView：包含订单卡片最多的那个 ScrollView
        groups: dict = {}
        for b, nd in items:
            sv = next(
                (a for a in nd.iterancestors() if a.get("class") == _SCROLLVIEW_CLASS),
                None,
            )
            groups.setdefault(sv, []).append((b, nd))
        best_sv, items = max(groups.items(), key=lambda kv: len(kv[1]))
        items.sort(key=lambda x: x[0].top)
        if best_sv is not None:
            scroll_bounds = _parse_bounds(best_sv.get("bounds"))
    if scroll_bounds is None:
        svs = root.xpath(f'.//node[@class="{_SCROLLVIEW_CLASS}"]')
        if svs:
            scroll_bounds = _parse_bounds(svs[0].get("bounds"))

    return sw, sh, scroll_bounds, items


def _classify_visibility(item: Bounds, scroll: Optional[Bounds]) -> str:
    """根据是否被滚动区上下边裁剪判断可见性。"""
    if scroll is None:
        return "FULL"
    if item.bottom <= scroll.top or item.top >= scroll.bottom:
        return "HIDDEN"
    clipped_top = item.top < scroll.top
    clipped_bottom = item.bottom > scroll.bottom
    if clipped_top and clipped_bottom:
        return "PARTIAL(clipped-both)"
    if clipped_top:
        return "PARTIAL(clipped-top)"
    if clipped_bottom:
        return "PARTIAL(clipped-bottom)"
    return "FULL"


def capture_layout(d: u2.Device) -> PageLayout:
    """抓取当前页布局状态（只统计真实订单卡片）。"""
    sw, sh, scroll_bounds, order_nodes = get_page(d)

    if scroll_bounds is not None:
        fixed_top_height = max(0, scroll_bounds.top)
        fixed_bottom_height = max(0, sh - scroll_bounds.bottom)
    else:
        fixed_top_height = 0
        fixed_bottom_height = 0

    orders: list[OrderItem] = []
    idx = 1
    for b, _nd in order_nodes:
        vis = _classify_visibility(b, scroll_bounds)
        if vis == "HIDDEN":
            # 完全在滚动区之外的不计入当前页
            continue
        orders.append(OrderItem(index=idx, bounds=b, visibility=vis))
        idx += 1

    return PageLayout(
        screen_width=sw,
        screen_height=sh,
        scroll_bounds=scroll_bounds,
        fixed_top_height=fixed_top_height,
        fixed_bottom_height=fixed_bottom_height,
        orders=orders,
    )
