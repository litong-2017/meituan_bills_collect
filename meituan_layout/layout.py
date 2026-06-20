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
from .timing import get_tracker

_SCROLLVIEW_CLASS = "android.widget.ScrollView"
_VIEWGROUP_CLASS = "android.view.ViewGroup"
_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")

# 最近一次 dump 的 hierarchy XML；滑动后失效，同屏多次解析可复用
_cached_xml: bytes | None = None
_last_order_nodes: list = []

_INDEX_SHOP = "8"
_MIN_ORDER_HEIGHT = 180

# 订单底部操作条常见文案（单独出现时不是一张订单卡片）
_ACTION_BUTTON_TEXTS = frozenset({
    "更多", "评价", "用药问问", "再来一单", "开发票", "删除订单", "申请退款",
    "联系客服", "查看物流", "立即付款", "确认收货", "去支付", "催单",
    "查看券码", "申请售后", "相似商家", "追加评价", "分享订单", "再次咨询",
    "可领奖励", "保险服务",
})

# 筛选面板/顶部 Tab 常见文案（ScrollView 内的小块，不是订单）
_FILTER_CHIP_TEXTS = frozenset({
    "近1个月", "近3个月", "近6个月", "选择起始时间", "选择终止时间",
    "按时间选择", "按服务选择", "外卖", "美食", "闪购/买药", "休闲玩乐",
    "小象超市", "跑腿", "美团打车", "电影/演出", "丽人/医美", "景点游玩",
    "旅游度假", "骑行", "全部", "待付款", "待收货/待使用", "待评价", "退款/售后",
    "清空", "确定", "搜索我的订单", "发票",
})

_ORDER_STATUS_HINTS = frozenset({
    "待评价", "已完成", "待付款", "订单完成", "已取消", "退款成功", "配送中",
    "待收货", "待使用", "商家已接单", "骑手已接单", "交易关闭",
})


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


def _subtree_texts(node) -> list[str]:
    return [(n.get("text") or "").strip() for n in node.iter() if (n.get("text") or "").strip()]


def _direct_child_has_text(node, idx: str) -> bool:
    for child in node:
        if child.get("index") == idx:
            if any((n.get("text") or "").strip() for n in child.iter()):
                return True
    return False


def _is_likely_shop_text(text: str) -> bool:
    """店铺/品类标题：排除时间行、金额、状态、操作按钮。"""
    if not text or len(text) < 2:
        return False
    if "下单" in text or "开锁" in text:
        return False
    if text in _ACTION_BUTTON_TEXTS or text in _FILTER_CHIP_TEXTS:
        return False
    if text in _ORDER_STATUS_HINTS:
        return False
    if text.startswith("¥") or text.startswith("￥"):
        return False
    if "共" in text and "件" in text:
        return False
    return True


def _direct_child_has_shop(node) -> bool:
    """是否存在像店铺名的文本（index=8 / index=3 header / index=3→1 单车）。"""
    for child in node:
        idx = child.get("index")
        if idx == _INDEX_SHOP:
            for n in child.iter():
                t = (n.get("text") or "").strip()
                if _is_likely_shop_text(t):
                    return True
        if idx == "3":
            for sub in child:
                if sub.get("index") == "1":
                    for n in sub.iter():
                        t = (n.get("text") or "").strip()
                        if _is_likely_shop_text(t):
                            return True
            for n in child.iter():
                t = (n.get("text") or "").strip()
                if _is_likely_shop_text(t):
                    return True
    return False


def _has_order_body(texts: list[str]) -> bool:
    """除时间行外，须含状态/金额/商品件数等业务内容。"""
    if any(t in _ORDER_STATUS_HINTS for t in texts):
        return True
    if any("¥" in t or "￥" in t for t in texts):
        return True
    if any("共" in t and "件" in t for t in texts):
        return True
    return False


def _is_action_footer(texts: list[str]) -> bool:
    """仅含下单/开锁时间 + 底部操作按钮的碎片。"""
    rest = [t for t in texts if "下单" not in t and "开锁" not in t]
    return bool(rest) and all(t in _ACTION_BUTTON_TEXTS for t in rest)


def _is_real_order_card(node) -> bool:
    """过滤筛选面板小块、订单底部操作条等非订单容器。"""
    b = _parse_bounds(node.get("bounds"))
    if b is None or b.height < _MIN_ORDER_HEIGHT:
        return False
    if not _node_has_text(node):
        return False

    texts = _subtree_texts(node)
    text_set = set(texts)

    # 纯操作条 / 纯筛选 chip（子树文本全是按钮或筛选项）
    if text_set and text_set <= (_ACTION_BUTTON_TEXTS | _FILTER_CHIP_TEXTS):
        return False
    if _is_action_footer(texts):
        return False

    has_marker = (
        any("下单" in t for t in texts)
        or any("开锁" in t for t in texts)
        or any("¥" in t or "￥" in t for t in texts)
        or any(t in _ORDER_STATUS_HINTS for t in texts)
        or any("共" in t and "件" in t for t in texts)
    )
    if not has_marker:
        return False

    if not _direct_child_has_shop(node):
        return False
    return _has_order_body(texts)


def _dedupe_nested_cards(items: list[tuple[Bounds, object]]) -> list[tuple[Bounds, object]]:
    """去掉被更大订单卡片完全包裹的重复节点。"""
    if len(items) < 2:
        return items
    sorted_items = sorted(items, key=lambda x: (-x[0].height, x[0].top))
    kept: list[tuple[Bounds, object]] = []
    for b, nd in sorted_items:
        if any(
            b.top >= kb.top and b.bottom <= kb.bottom and kb.height > b.height + 80
            for kb, _ in kept
        ):
            continue
        kept.append((b, nd))
    kept.sort(key=lambda x: x[0].top)
    return kept


def invalidate_hierarchy_cache() -> None:
    """滑动等改变 UI 后调用，强制下次 get_page 重新 dump。"""
    global _cached_xml
    _cached_xml = None


def get_last_order_nodes() -> list:
    """最近一次 get_page 解析出的订单 lxml 节点（与当前缓存 XML 对应）。"""
    return _last_order_nodes


def _parse_page(xml: bytes) -> tuple[Optional[Bounds], list[tuple[Bounds, object]]]:
    """从 hierarchy XML 解析滚动区与订单节点（不含 dump）。"""
    root = etree.fromstring(xml)

    cand = root.xpath(
        f'.//node[@class="{_SCROLLVIEW_CLASS}"]'
        f'/node[@class="{_VIEWGROUP_CLASS}"]/node[@class="{_VIEWGROUP_CLASS}"]'
    )
    items: list[tuple[Bounds, object]] = []
    for nd in cand:
        b = _parse_bounds(nd.get("bounds"))
        if b is None:
            continue
        if not _is_real_order_card(nd):
            continue
        items.append((b, nd))
    items.sort(key=lambda x: x[0].top)

    scroll_bounds: Optional[Bounds] = None
    if items:
        groups: dict = {}
        for b, nd in items:
            sv = next(
                (a for a in nd.iterancestors() if a.get("class") == _SCROLLVIEW_CLASS),
                None,
            )
            groups.setdefault(sv, []).append((b, nd))
        # 用『真实订单卡片数量』选 ScrollView，避免筛选面板 ScrollView 虚高
        best_sv, items = max(groups.items(), key=lambda kv: len(kv[1]))
        items = _dedupe_nested_cards(items)
        if best_sv is not None:
            scroll_bounds = _parse_bounds(best_sv.get("bounds"))
    if scroll_bounds is None:
        svs = root.xpath(f'.//node[@class="{_SCROLLVIEW_CLASS}"]')
        if svs:
            scroll_bounds = _parse_bounds(svs[0].get("bounds"))

    return scroll_bounds, items


def get_page(d: u2.Device, *, refresh: bool = True):
    """返回 (屏宽, 屏高, 滚动区 bounds, [(bounds, node), ...])。

    refresh=False 时复用同屏最近一次 dump 的 XML（跳过 adb RPC），
    适用于翻页刚结束、紧接着识别订单/采集字段的场景。
    """
    global _cached_xml, _last_order_nodes
    sw, sh = screen_size(d)
    perf = get_tracker()

    if refresh or _cached_xml is None:
        with perf.step("ui.dump_hierarchy"):
            _cached_xml = d.dump_hierarchy().encode("utf-8")
    else:
        with perf.step("layout.cache_hit"):
            pass  # 复用缓存，计次便于统计节省了多少次 dump

    with perf.step("layout.parse_filter"):
        scroll_bounds, items = _parse_page(_cached_xml)

    _last_order_nodes = [nd for _b, nd in items]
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


def layout_from_get_page(
    sw: int,
    sh: int,
    scroll_bounds: Optional[Bounds],
    order_nodes: list[tuple[Bounds, object]],
) -> PageLayout:
    """由 get_page 结果构建 PageLayout（不再 dump）。"""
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


def capture_layout(d: u2.Device, *, refresh: bool = True) -> PageLayout:
    """抓取当前页布局状态（只统计真实订单卡片）。"""
    sw, sh, scroll_bounds, order_nodes = get_page(d, refresh=refresh)
    return layout_from_get_page(sw, sh, scroll_bounds, order_nodes)
