"""订单数据采集：循环翻页并提取每页订单字段，导出带时间戳的 JSON list。

字段提取约定（基于订单容器内子节点的 index 属性）：
- index=8  的子树：店铺名 / 下单时间 / 订单金额
- index=10 的子树：订单状态（无店铺实时角标时）
- index=11 的子树：订单状态（有店铺实时角标 index=9 时，index=10 为箭头图标）

采集策略（配合精确翻页去重）：
- 每页采集『除最后一个订单外』的所有订单（最后一个会成为下一页的第一个）。
- 到达列表底部（翻页前后布局不变）时，把最后一页的最后一个订单也补采进去。
- 每采到一单立即追加进总 list 并写盘（带时间戳文件名）。
- 任一字段（店铺名/订单状态/下单时间/订单金额）为空则立即停止采集。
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

from .layout import (
    PageLayout,
    _ACTION_BUTTON_TEXTS,
    _ORDER_STATUS_HINTS,
    get_last_order_nodes,
    get_page,
    layout_from_get_page,
)
from .scroll import precise_page_to_next
from .timing import get_tracker

console = Console()

ORDER_FIELDS = ("店铺名", "订单状态", "下单时间", "订单金额")

# 店铺名/订单状态：订单容器的『直接子节点』index（经真实层级核对）
INDEX_SHOP = 8      # 直接子节点 index=8 的下级 -> 店铺名（常规外卖/买药）
INDEX_SHOP_ALT = 3  # 问诊/秒问医生等：店铺在 index=3 header，index=8 为头像占位
INDEX_STATUS = 10   # 无店铺实时状态时，订单状态在 index=10
INDEX_STATUS_ALT = 11  # 有店铺实时状态（index=9）时，index=10 为箭头图标，状态在 index=11

_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
# 订单状态在卡片 header 右侧（店铺实时角标在 x≈660，状态在 x≈1020+）
_STATUS_MIN_RIGHT = 900
# header 行纵向范围（相对卡片 top，像素）
_HEADER_BAND_HEIGHT = 140
_SHOP_MAX_LEFT = 720

# 单车等：店铺/状态在 index=3 的子节点 index=1 / index=2
INDEX_SHOP_BIKE = 1
INDEX_STATUS_BIKE = 2

# 店铺实时角标常见文案（落在 index=9，不是订单状态）
_SHOP_LIVE_HINTS = frozenset({
    "接受预定", "营业中", "休息中", "即将打烊", "打烊", "已满", "暂停营业",
})

# 金额：¥12.34 / ￥12 / 12.34元 / 已抵扣￥1.5（注意金额常被拆成多个 TextView）
CURRENCY_RE = re.compile(
    r"(?:[¥￥]\s*\d+(?:\.\d+)?)|(?:\d+(?:\.\d+)?\s*元)|(?:已抵扣[¥￥]\s*\d+(?:\.\d+)?)"
)
# 纯数字片段（用于拼接被拆开的金额）
NUM_FRAG_RE = re.compile(r"[\d.]+")
DECIMAL_FRAG_RE = re.compile(r"^\.\d+$")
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


def _node_bounds_right(node) -> int:
    m = _BOUNDS_RE.search(node.get("bounds") or "")
    return int(m.group(3)) if m else 0


def _node_bounds(node) -> tuple[int, int, int, int] | None:
    m = _BOUNDS_RE.search(node.get("bounds") or "")
    if not m:
        return None
    return tuple(int(g) for g in m.groups())  # type: ignore[return-value]


def _nested_child_text(order_elem, parent_idx: int, child_idx: int) -> str:
    """订单容器 parent_idx 直接子节点下 child_idx 子节点的首个文本。"""
    for child in order_elem:
        if child.get("index") != str(parent_idx):
            continue
        for sub in child:
            if sub.get("index") != str(child_idx):
                continue
            for n in sub.iter():
                t = (n.get("text") or "").strip()
                if t:
                    return t
    return ""


def _is_shop_name_candidate(text: str) -> bool:
    if not text or "下单" in text:
        return False
    if text in _ACTION_BUTTON_TEXTS or text in _SHOP_LIVE_HINTS:
        return False
    if text in _ORDER_STATUS_HINTS:
        return False
    return True


def _extract_shop_by_geometry(order_elem) -> str:
    """卡片 header 最左侧标题（兼容单车等 index 与餐饮不一致的类型）。"""
    card = _node_bounds(order_elem)
    if card is None:
        return ""
    _, card_top, _, _ = card
    header_bottom = card_top + _HEADER_BAND_HEIGHT
    best_left = 10**9
    best_text = ""
    for n in order_elem.iter():
        t = (n.get("text") or "").strip()
        if not _is_shop_name_candidate(t):
            continue
        b = _node_bounds(n)
        if b is None:
            continue
        left, top, _right, _bottom = b
        if top >= header_bottom or left > _SHOP_MAX_LEFT:
            continue
        if left < best_left:
            best_left = left
            best_text = t
    return best_text


def _extract_shop(order_elem) -> str:
    """店铺名：常规单 index=8；问诊单 index=3 header；单车 index=3→1；最后几何兜底。"""
    shop = _direct_child_first_text(order_elem, INDEX_SHOP)
    if _is_shop_name_candidate(shop):
        return shop
    for idx in (INDEX_SHOP_ALT, 1):
        alt = _direct_child_first_text(order_elem, idx)
        if _is_shop_name_candidate(alt):
            return alt
    bike_shop = _nested_child_text(order_elem, INDEX_SHOP_ALT, INDEX_SHOP_BIKE)
    if _is_shop_name_candidate(bike_shop):
        return bike_shop
    for child in order_elem:
        if child.get("index") not in (str(INDEX_SHOP_ALT), "1"):
            continue
        for n in child.iter():
            t = (n.get("text") or "").strip()
            if _is_shop_name_candidate(t):
                return t
    geo = _extract_shop_by_geometry(order_elem)
    if geo:
        return geo
    return shop


def _looks_like_time_label(text: str) -> bool:
    return bool(text and ("下单" in text or "开锁" in text))


def _extract_status(order_elem) -> str:
    """订单状态：默认 index=10；有店铺实时角标时改 index=11；单车 index=3→2。"""
    for idx in (INDEX_STATUS, INDEX_STATUS_ALT):
        status = _direct_child_first_text(order_elem, idx)
        if (
            status
            and status not in _ACTION_BUTTON_TEXTS
            and not _looks_like_time_label(status)
        ):
            return status
    bike_status = _nested_child_text(order_elem, INDEX_SHOP_ALT, INDEX_STATUS_BIKE)
    if (
        bike_status
        and bike_status not in _ACTION_BUTTON_TEXTS
        and not _looks_like_time_label(bike_status)
    ):
        return bike_status
    # 几何兜底：header 右侧状态（按 TextView 自身 bounds，排除操作条）
    candidates: list[tuple[int, str]] = []
    for child in order_elem:
        if child.get("index") == str(INDEX_SHOP):
            continue
        for n in child.iter():
            t = (n.get("text") or "").strip()
            if not t or t in _SHOP_LIVE_HINTS or t in _ACTION_BUTTON_TEXTS:
                continue
            if _looks_like_time_label(t):
                continue
            right = _node_bounds_right(n)
            if right < _STATUS_MIN_RIGHT:
                continue
            candidates.append((right, t))
    for right, t in sorted(candidates, reverse=True):
        if t in _ORDER_STATUS_HINTS:
            return t
    return candidates[0][1] if candidates else ""


def _ordered_texts(order_elem) -> list[str]:
    """订单子树内所有非空文本，按文档顺序（深度优先）排列，不去重。"""
    out: list[str] = []
    for n in order_elem.iter():
        t = (n.get("text") or "").strip()
        if t:
            out.append(t)
    return out


def _extract_time(texts: list[str]) -> str:
    """下单/开锁时间：优先含『下单』或『开锁』的文本，否则任意时间格式。"""
    for keyword in ("下单", "开锁"):
        for t in texts:
            if keyword in t:
                m = TIME_RE.search(t)
                return m.group(0) if m else t
    for t in texts:
        m = TIME_RE.search(t)
        if m:
            return m.group(0)
    return ""


def _normalize_amount(raw: str) -> str:
    """从整段文案中抽出金额片段（如 已抵扣￥1.5 → ￥1.5）。"""
    m = re.search(r"[¥￥]\s*\d+(?:\.\d+)?", raw)
    return m.group(0).replace(" ", "") if m else raw.strip()


def _assemble_split_amount(symbol: str, texts: list[str], start: int) -> str:
    """拼接 ¥/￥ 后的整数与小数片段（小数可能在时间行之后，如问诊单 ¥9 + .9）。"""
    int_part = ""
    dec_part = ""
    for t in texts[start + 1 :]:
        if not int_part and NUM_FRAG_RE.fullmatch(t) and not DECIMAL_FRAG_RE.fullmatch(t):
            int_part = t
        elif DECIMAL_FRAG_RE.fullmatch(t):
            dec_part = t
            break
    return f"{symbol}{int_part}{dec_part}"


def _extract_amount(texts: list[str]) -> str:
    """订单金额：以 ¥/￥ 为锚点拼接片段；兼容已抵扣￥、小数片段被时间行隔开等。"""
    for i, t in enumerate(texts):
        if t in ("¥", "￥"):
            return _assemble_split_amount(t, texts, i)
        if "¥" in t or "￥" in t:
            amount = _normalize_amount(t)
            if re.search(r"[¥￥]\d", amount):
                return amount
            assembled = _assemble_split_amount(
                "¥" if "¥" in t else "￥", texts, i
            )
            if assembled != ("¥" if "¥" in t else "￥"):
                return assembled
            return amount
    for t in texts:
        m = CURRENCY_RE.search(t)
        if m:
            return _normalize_amount(m.group(0))
    return ""


def extract_order(node) -> dict:
    """从一个订单节点（lxml）提取字段。"""
    texts = _ordered_texts(node)
    return {
        "店铺名": _extract_shop(node),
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


class CollectFieldError(Exception):
    """采集到字段为空的订单时抛出，用于终止采集循环。"""

    def __init__(
        self,
        order: dict,
        fields: list[str],
        texts: list[str] | None = None,
    ) -> None:
        self.order = order
        self.fields = fields
        self.texts = texts or []
        super().__init__(f"字段为空: {fields}")


def _empty_fields(order: dict) -> list[str]:
    return [k for k in ORDER_FIELDS if not (order.get(k) or "").strip()]


def _dedup_key(order: dict) -> tuple:
    return (order["店铺名"], order["下单时间"], order["订单金额"])


def collect_pages(
    d: u2.Device,
    tolerance: int = 25,
    max_pages: int = 0,
    delay: float = 0.4,
    out_dir: str = ".",
    debug: bool = False,
    fast_scroll: bool = False,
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
        missing = _empty_fields(order)
        if missing:
            raise CollectFieldError(order, missing, _ordered_texts(node))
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
    aborted = False
    try:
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
            result = precise_page_to_next(
                d,
                tolerance=tolerance,
                before=current_layout,
                fast=fast_scroll,
            )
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
    except CollectFieldError as exc:
        aborted = True
        console.print(
            f"[red]订单字段 {exc.fields} 为空，停止采集。[/red]"
        )
        console.print(f"[dim]已解析: {exc.order}[/dim]")
        if exc.texts:
            preview = exc.texts[:25]
            suffix = " …" if len(exc.texts) > 25 else ""
            console.print(f"[dim]子树文本({len(exc.texts)}): {preview}{suffix}[/dim]")
        console.print(
            "[dim]提示：若为单车/骑行单，请确认已更新到含 index=3→1 与 header 几何兜底的版本；"
            "仍失败请在该页运行 --inspect 并提供 hierarchy XML。[/dim]"
        )

    with perf.step("io.write_json"):
        _write(out_path, all_orders)
    if aborted:
        console.print(
            f"[yellow]采集已中止：已保存 {len(all_orders)} 单 -> {out_path}[/yellow]"
        )
    else:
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
