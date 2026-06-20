"""CLI 入口：打印标记布局 + 精确翻页。

用法（依赖由用户自行 uv sync 下载）：
    uv run python -m meituan_layout.main            # 打印布局并精确翻页
    uv run python -m meituan_layout.main --no-scroll # 只看布局
    uv run python -m meituan_layout.main --launch    # 先尝试拉起美团
    uv run python -m meituan_layout.main --json out.json  # 额外导出布局 JSON
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
import time
from typing import Optional

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .device import DEFAULT_PACKAGE, DeviceError, connect, launch_app
from .layout import PageLayout, capture_layout
from .scroll import ScrollResult, precise_page_to_next
from .timing import get_tracker, reset_tracker

console = Console()


def _vis_style(visibility: str) -> str:
    if visibility == "FULL":
        return "green"
    if visibility.startswith("PARTIAL"):
        return "yellow"
    return "red"


def render_layout(layout: PageLayout, title: str = "当前页布局状态") -> None:
    """用表格标记输出布局状态。"""
    sb = layout.scroll_bounds
    header_lines = [
        f"屏幕尺寸 (Screen):   {layout.screen_width} x {layout.screen_height}",
    ]
    if sb is not None:
        header_lines.append(
            f"固定顶部 (Fixed top):    0..{sb.top}   高度 {layout.fixed_top_height}"
        )
        header_lines.append(
            f"滚动区域 (Scroll area):  {sb.top}..{sb.bottom}   高度 {sb.height}"
        )
        header_lines.append(
            f"固定底部 (Fixed bottom): {sb.bottom}..{layout.screen_height}   高度 {layout.fixed_bottom_height}"
        )
    else:
        header_lines.append("未检测到 ScrollView（可能不在订单列表页）")
    header_lines.append(f"订单数 (Orders): {layout.order_count}")

    console.print(Panel("\n".join(header_lines), title=title, border_style="cyan"))

    if not layout.orders:
        console.print("[red]当前页没有匹配到订单容器。[/red]")
        return

    table = Table(show_header=True, header_style="bold magenta")
    table.add_column("#", justify="right")
    table.add_column("top", justify="right")
    table.add_column("bottom", justify="right")
    table.add_column("height", justify="right")
    table.add_column("width", justify="right")
    table.add_column("visibility")

    for o in layout.orders:
        table.add_row(
            str(o.index),
            str(o.top),
            str(o.bottom),
            str(o.height),
            str(o.bounds.width),
            Text(o.visibility, style=_vis_style(o.visibility)),
        )
    console.print(table)


def render_scroll_result(result: ScrollResult) -> None:
    style = "green" if result.success else "yellow"
    lines = [
        f"计划位移 (requested): {result.requested_distance} px",
        f"实际位移 (moved):     {result.moved_distance} px",
        f"残差 (residual):      {result.residual} px  (容差 {result.tolerance} px)",
        f"滑动趟数 (passes):    {result.passes}",
        "",
        result.message,
    ]
    console.print(Panel("\n".join(lines), title="精确翻页结果", border_style=style))


def _scroll_result_dict(result: ScrollResult) -> dict:
    return {
        "success": result.success,
        "requested_distance": result.requested_distance,
        "moved_distance": result.moved_distance,
        "residual": result.residual,
        "tolerance": result.tolerance,
        "passes": result.passes,
        "message": result.message,
    }


def _page_signature(layout: PageLayout) -> list[tuple[int, int]]:
    """页面几何签名：各订单 (top, height)，用于判断是否真的发生了滚动。"""
    return [(o.top, o.height) for o in layout.orders]


def _pages_unchanged(a: PageLayout, b: PageLayout, eps: int = 3) -> bool:
    """翻页前后布局是否基本无变化（到达列表底部的判据）。"""
    sa, sb = _page_signature(a), _page_signature(b)
    if len(sa) != len(sb):
        return False
    return all(abs(t1 - t2) <= eps and abs(h1 - h2) <= eps
               for (t1, h1), (t2, h2) in zip(sa, sb))


def _run_loop(d, args, json_payload: dict) -> None:
    """循环翻页：连续翻页直到列表底部或达到 --max-pages。"""
    unlimited = args.max_pages <= 0
    limit_desc = "不限页数" if unlimited else f"最多 {args.max_pages} 页"
    console.print(
        f"\n[cyan]开始循环翻页（{limit_desc}，到底自动停止）...[/cyan]"
    )
    perf = get_tracker()
    pages: list[dict] = []
    page_iter = itertools.count(1) if unlimited else range(1, args.max_pages + 1)
    for page in page_iter:
        page_t0 = time.perf_counter()
        console.rule(f"第 {page} 次翻页")
        result = precise_page_to_next(
            d,
            tolerance=args.tolerance,
            fast=args.fast_scroll,
        )
        render_scroll_result(result)
        console.print()
        render_layout(result.after, title=f"第 {page} 次翻页后布局")
        pages.append(_scroll_result_dict(result))

        if _pages_unchanged(result.before, result.after):
            console.print("[yellow]布局未发生变化，已到达列表底部，停止循环。[/yellow]")
            break
        if result.after.order_count < 2:
            console.print("[yellow]当前页订单不足以继续翻页，停止循环。[/yellow]")
            break
        with perf.step("collect.inter_page_delay"):
            time.sleep(max(0.0, args.delay))
        console.print(f"[dim]第 {page} 次翻页耗时 {time.perf_counter() - page_t0:.2f}s[/dim]")
    else:
        console.print(f"[yellow]已达最大页数 {args.max_pages}，停止循环。[/yellow]")

    json_payload["loop"] = pages


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="meituan-layout",
        description="用 adb + uiautomator2 识别美团订单列表页布局并精确翻页",
    )
    parser.add_argument("--serial", help="指定 adb 设备序列号（多设备时必填）")
    parser.add_argument(
        "--launch",
        action="store_true",
        help="先尝试拉起美团 app（仍需人工到位订单列表页）",
    )
    parser.add_argument(
        "--package",
        default=DEFAULT_PACKAGE,
        help=f"--launch 使用的包名，默认 {DEFAULT_PACKAGE}",
    )
    parser.add_argument(
        "--no-scroll",
        action="store_true",
        help="只打印当前页布局，不执行翻页",
    )
    parser.add_argument(
        "--tolerance",
        type=int,
        default=25,
        help="翻页对齐容差（像素），默认 25",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="循环翻页：连续翻页直到列表底部（或达到 --max-pages）",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=0,
        help="循环翻页的最大页数保护，默认 0（不限页数，到底自动停止）",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.4,
        help="循环翻页每页之间的停顿秒数，默认 0.4",
    )
    parser.add_argument(
        "--fast-scroll",
        action="store_true",
        help="快速翻页：缩短拖拽等待并跳过残差微调（速度更快，极端页面可能对齐略差）",
    )
    parser.add_argument(
        "--collect",
        action="store_true",
        help="循环翻页并采集每页(除最后一个)订单数据，导出带时间戳 JSON",
    )
    parser.add_argument(
        "--out-dir",
        default=".",
        help="采集 JSON 的输出目录，默认当前目录",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="采集时打印每单提取到的原始文本，便于核对字段",
    )
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="探查订单 UI 层级结构（确定字段位置），不采集不翻页",
    )
    parser.add_argument(
        "--inspect-index",
        type=int,
        default=1,
        help="探查第几个订单（1-based），0 表示当前页所有订单，默认 1",
    )
    parser.add_argument(
        "--json",
        metavar="PATH",
        help="把布局导出为 JSON 文件（翻页时同时导出翻页前后两份）",
    )
    args = parser.parse_args(argv)

    perf = reset_tracker()

    try:
        console.print("[cyan]正在连接设备...[/cyan]")
        with perf.step("adb.connect"):
            d = connect(args.serial)
    except DeviceError as exc:
        console.print(f"[red]连接失败：[/red]{exc}")
        return 2

    if args.launch:
        console.print(f"[cyan]尝试拉起 {args.package} ...[/cyan]")
        try:
            with perf.step("adb.launch"):
                launch_app(d, args.package)
        except Exception as exc:  # noqa: BLE001
            console.print(f"[yellow]拉起 app 失败（可忽略，手动打开即可）：{exc}[/yellow]")

    if args.inspect:
        from .explore import explore

        explore(d, inspect_index=args.inspect_index, out_dir=args.out_dir)
        perf.render(console, title="探查效率统计")
        return 0

    if args.collect:
        from .collect import collect_pages

        out_path, count = collect_pages(
            d,
            tolerance=args.tolerance,
            max_pages=args.max_pages,
            delay=args.delay,
            out_dir=args.out_dir,
            debug=args.debug,
            fast_scroll=args.fast_scroll,
        )
        console.print(f"[green]采集完成：共 {count} 单，文件 {out_path}[/green]")
        if args.json:
            with open(args.json, "w", encoding="utf-8") as f:
                json.dump({"perf": perf.to_dict()}, f, ensure_ascii=False, indent=2)
            console.print(f"[green]效率统计已导出：{args.json}[/green]")
        return 0

    layout = capture_layout(d)
    render_layout(layout, title="当前页布局状态（翻页前）")

    json_payload: dict = {"before": layout.to_dict()}

    if args.loop:
        _run_loop(d, args, json_payload)
    elif not args.no_scroll:
        console.print("\n[cyan]开始精确翻页：把最后一个订单上滑为下一页第一个订单...[/cyan]")
        result = precise_page_to_next(
            d,
            tolerance=args.tolerance,
            fast=args.fast_scroll,
        )
        render_scroll_result(result)
        console.print()
        render_layout(result.after, title="当前页布局状态（翻页后）")
        json_payload["after"] = result.after.to_dict()
        json_payload["scroll"] = _scroll_result_dict(result)

    if args.json:
        json_payload["perf"] = perf.to_dict()
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(json_payload, f, ensure_ascii=False, indent=2)
        console.print(f"[green]布局已导出：{args.json}[/green]")

    perf.render(console)
    return 0


if __name__ == "__main__":
    sys.exit(main())
