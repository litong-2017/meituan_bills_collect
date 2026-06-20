"""精确翻页：按 bounds 计算滑动距离，把最后一个订单上滑到第一个订单位置。

核心思想：
- 目标位移 distance = orders[-1].top - orders[0].top（内容需要上移的像素数）。
- 在 ScrollView 内做慢速、分步 swipe，慢速可近似 1:1 映射手指位移到内容位移、规避惯性 fling。
- 单次位移受滚动区可用高度限制，超出时自动分段。
- 滑动完成后复测残差，并按残差做最多若干次微调（支持上/下双向）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import uiautomator2 as u2

from .layout import Bounds, PageLayout, capture_layout, invalidate_hierarchy_cache
from .timing import get_tracker


@dataclass
class ScrollResult:
    success: bool
    requested_distance: int  # 计划位移（像素）
    moved_distance: int  # 实际复测到的内容位移（像素）
    residual: int  # 残差 = 新第一单 top - 目标 anchor
    tolerance: int
    passes: int  # 实际执行的滑动趟数
    before: PageLayout
    after: PageLayout
    message: str


def _corridor(scroll: Bounds) -> tuple[int, int, int, int]:
    """返回滑动安全走廊 (center_x, top_y, bottom_y, max_step)。

    上下各留边距，避免触发顶部下拉刷新或底部导航。
    """
    margin = max(60, int(scroll.height * 0.08))
    top_y = scroll.top + margin
    bottom_y = scroll.bottom - margin
    max_step = max(1, bottom_y - top_y)
    return scroll.center_x, top_y, bottom_y, max_step


def _drag_no_fling(
    d: u2.Device,
    cx: int,
    y_from: int,
    y_to: int,
    move_time: float = 0.18,
    hold: float = 0.12,
    move_steps: int = 12,
    settle: float = 0.12,
) -> None:
    """快速但无惯性的竖直拖拽（快又准的核心）。

    手指快速移动到终点后，在终点『停顿』一小段时间再抬手，使系统速度追踪器
    归零，从而不会触发 fling 惯性滑动；位移近似 1:1，整段约 0.3s。

    若底层 touch 接口不可用，回退到长 duration 的 swipe。
    """
    dist = y_to - y_from
    if dist == 0:
        return
    perf = get_tracker()
    with perf.step("scroll.drag"):
        try:
            d.touch.down(cx, y_from)
            per = move_time / max(1, move_steps)
            for i in range(1, move_steps + 1):
                y = int(round(y_from + dist * i / move_steps))
                d.touch.move(cx, y)
                time.sleep(per)
            time.sleep(hold)  # 末端停顿 -> 速度归零 -> 无 fling
            d.touch.up(cx, y_to)
        except Exception:  # noqa: BLE001 - 回退到普通 swipe
            duration = max(0.45, min(1.6, abs(dist) / 1200.0))
            d.swipe(cx, y_from, cx, y_to, duration=duration)
        time.sleep(settle)  # 等待布局稳定后再复测


def scroll_content(
    d: u2.Device,
    scroll: Bounds,
    dy: int,
    *,
    move_time: float = 0.18,
    hold: float = 0.12,
    move_steps: int = 12,
    settle: float = 0.12,
) -> None:
    """让内容竖直移动 dy 像素：dy>0 内容上移（看后面的内容），dy<0 内容下移。

    自动按走廊可用高度分段，每段用『无惯性快速拖拽』。
    """
    invalidate_hierarchy_cache()
    cx, top_y, bottom_y, max_step = _corridor(scroll)
    remaining = dy
    while abs(remaining) > 0:
        step = max(-max_step, min(max_step, remaining))
        if step > 0:
            # 内容上移：手指从下往上
            _drag_no_fling(
                d,
                cx,
                bottom_y,
                bottom_y - step,
                move_time=move_time,
                hold=hold,
                move_steps=move_steps,
                settle=settle,
            )
        else:
            # 内容下移：手指从上往下
            _drag_no_fling(
                d,
                cx,
                top_y,
                top_y - step,  # step<0 => 终点更靠下
                move_time=move_time,
                hold=hold,
                move_steps=move_steps,
                settle=settle,
            )
        remaining -= step


def precise_page_to_next(
    d: u2.Device,
    tolerance: int = 25,
    max_correction_passes: int = 2,
    before: PageLayout | None = None,
    fast: bool = False,
) -> ScrollResult:
    """把当前页最后一个订单上滑为下一页第一个订单。

    before: 若调用方已有当前页布局（如采集循环刚识别完订单），可传入以跳过翻页前 dump。
    返回包含计划位移、实际位移、残差与前后布局的 ScrollResult。
    """
    if before is None:
        before = capture_layout(d)

    if before.scroll_bounds is None:
        return ScrollResult(
            success=False,
            requested_distance=0,
            moved_distance=0,
            residual=0,
            tolerance=tolerance,
            passes=0,
            before=before,
            after=before,
            message="未找到 ScrollView，无法滚动。请确认停在美团订单列表页。",
        )
    if before.order_count < 2:
        return ScrollResult(
            success=False,
            requested_distance=0,
            moved_distance=0,
            residual=0,
            tolerance=tolerance,
            passes=0,
            before=before,
            after=before,
            message=f"当前页订单数为 {before.order_count}，不足以翻页。",
        )

    scroll = before.scroll_bounds
    anchor = before.orders[0].top  # 目标：把最后一单移动到这个 top
    requested = before.orders[-1].top - anchor

    if fast:
        # 快速模式：缩短末端停顿/稳定等待，并默认不做残差微调。
        # 仍保留翻页后一次 dump，用于到底判断和下一页缓存。
        drag_kwargs = dict(move_time=0.10, hold=0.05, move_steps=7, settle=0.06)
        max_correction_passes = 0
    else:
        drag_kwargs = {}

    # 主滑动：一次性把内容上移 requested（内部自动分段）
    scroll_content(d, scroll, requested, **drag_kwargs)
    passes = 1

    after = capture_layout(d, refresh=True)
    residual = (after.orders[0].top - anchor) if after.order_count else requested

    # 残差微调：可能因回弹/吸附没到位，按残差双向修正
    for _ in range(max_correction_passes):
        if abs(residual) <= tolerance:
            break
        # residual>0：第一单偏下，内容需再上移 residual；residual<0：上移过头，需下移
        scroll_content(d, scroll, residual, **drag_kwargs)
        passes += 1
        after = capture_layout(d, refresh=True)
        if after.order_count == 0:
            break
        residual = after.orders[0].top - anchor

    moved = (before.orders[-1].top - after.orders[0].top) if after.order_count else 0
    success = abs(residual) <= tolerance and after.order_count > 0

    if success:
        msg = f"翻页成功：残差 {residual}px（容差 {tolerance}px），共 {passes} 趟滑动。"
    else:
        msg = (
            f"翻页未达容差：残差 {residual}px（容差 {tolerance}px），共 {passes} 趟滑动。"
            "可能因列表回弹/吸附或到达列表末尾。"
        )

    return ScrollResult(
        success=success,
        requested_distance=requested,
        moved_distance=moved,
        residual=residual,
        tolerance=tolerance,
        passes=passes,
        before=before,
        after=after,
        message=msg,
    )
