"""步骤耗时统计：聚合各阶段耗时、标出瓶颈并给出优化建议。"""

from __future__ import annotations

import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator, Optional

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

# 各步骤的优化建议（按瓶颈步骤匹配）
_OPTIMIZATION_HINTS: dict[str, list[str]] = {
    "ui.dump_hierarchy": [
        "dump_hierarchy 走 adb/UIAutomator RPC；采集模式已启用 hierarchy 缓存与翻页前布局复用，"
        "若仍占主导，可尝试主滑后用 bounds 估算残差、仅偏差大时再 dump 复测（有精度风险）",
    ],
    "layout.parse_filter": [
        "解析与 XPath 过滤通常很快；若占比异常升高，检查 hierarchy XML 是否过大或候选节点过多",
    ],
    "layout.cache_hit": [
        "已复用同屏 hierarchy 缓存，跳过一次 dump_hierarchy；采集循环会自动最大化 cache_hit 次数",
    ],
    "scroll.drag": [
        "拖拽含 move/hold/settle 等待（当前 hold≈0.12s、settle≈0.12s）；稳定前提下可略减以提速",
        "max_correction_passes 已降为 2；若残差常在容差内，可改为 1 进一步减少拖拽趟数",
    ],
    "collect.extract": [
        "字段提取为纯本地遍历，一般不是瓶颈",
    ],
    "io.write_json": [
        "当前每采一单即全量写盘；改为页末批量写入可略减 I/O（占比通常很低）",
    ],
    "collect.inter_page_delay": [
        "这是人为等待；降低 --delay（默认 0.4s）或设为 0，在列表稳定时通常可加速",
    ],
    "adb.connect": [
        "连接仅在启动时一次，通常可忽略",
    ],
}


@dataclass
class StepStat:
    name: str
    total: float = 0.0
    count: int = 0

    @property
    def avg(self) -> float:
        return self.total / self.count if self.count else 0.0


@dataclass
class PerfTracker:
    """累计各命名步骤的耗时（线程内单会话使用）。"""

    _steps: dict[str, StepStat] = field(default_factory=dict)
    _started_at: Optional[float] = None

    def reset(self) -> None:
        self._steps.clear()
        self._started_at = time.perf_counter()

    def mark_start(self) -> None:
        if self._started_at is None:
            self._started_at = time.perf_counter()

    def add(self, name: str, elapsed: float, count: int = 1) -> None:
        if elapsed < 0:
            return
        stat = self._steps.setdefault(name, StepStat(name=name))
        stat.total += elapsed
        stat.count += count

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        t0 = time.perf_counter()
        try:
            yield
        finally:
            self.add(name, time.perf_counter() - t0)

    @property
    def total_elapsed(self) -> float:
        if self._started_at is None:
            return sum(s.total for s in self._steps.values())
        return time.perf_counter() - self._started_at

    @property
    def accounted_time(self) -> float:
        return sum(s.total for s in self._steps.values())

    def sorted_stats(self) -> list[StepStat]:
        return sorted(self._steps.values(), key=lambda s: s.total, reverse=True)

    def to_dict(self) -> dict:
        stats = self.sorted_stats()
        accounted = self.accounted_time
        return {
            "total_elapsed_s": round(self.total_elapsed, 3),
            "accounted_s": round(accounted, 3),
            "steps": [
                {
                    "name": s.name,
                    "count": s.count,
                    "total_s": round(s.total, 3),
                    "avg_s": round(s.avg, 3),
                    "share_pct": round(100.0 * s.total / accounted, 1) if accounted else 0.0,
                }
                for s in stats
            ],
            "bottleneck": stats[0].name if stats else None,
            "hints": self.optimization_hints(),
        }

    def optimization_hints(self) -> list[str]:
        stats = self.sorted_stats()
        if not stats:
            return []

        hints: list[str] = []
        seen: set[str] = set()
        accounted = self.accounted_time or 1.0

        def _push(msg: str) -> None:
            if msg not in seen:
                seen.add(msg)
                hints.append(msg)

        top = stats[0]
        for msg in _OPTIMIZATION_HINTS.get(top.name, []):
            _push(msg)

        delay_total = sum(s.total for s in stats if "delay" in s.name)
        if delay_total / accounted >= 0.12:
            _push(f"页间等待累计 {delay_total:.2f}s（占比 {100 * delay_total / accounted:.0f}%），可降低 --delay")

        dump_total = sum(
            s.total for s in stats if s.name in ("ui.dump_hierarchy", "layout.parse_filter")
        )
        if dump_total / accounted >= 0.45:
            _push(
                f"UI 抓取+解析累计 {dump_total:.2f}s（占比 {100 * dump_total / accounted:.0f}%），"
                "优先减少 dump 次数"
            )

        drag_total = sum(s.total for s in stats if s.name == "scroll.drag")
        if drag_total / accounted >= 0.25:
            _push(
                f"拖拽滑动累计 {drag_total:.2f}s（占比 {100 * drag_total / accounted:.0f}%），"
                "可尝试 --delay 0，或略减拖拽 settle/hold 时间"
            )

        cache_hits = sum(s.count for s in stats if s.name == "layout.cache_hit")
        if cache_hits:
            _push(f"本 run 已通过 hierarchy 缓存跳过 dump {cache_hits} 次（优化已生效）")

        io_total = sum(s.total for s in stats if s.name == "io.write_json")
        if io_total / accounted >= 0.08:
            _push(
                f"JSON 写盘累计 {io_total:.2f}s（占比 {100 * io_total / accounted:.0f}%），"
                "建议改为批量写入"
            )

        if not hints:
            _push("当前无明显单点瓶颈，总耗时主要由多页翻页与多次 UI dump 叠加造成")

        return hints

    def render(self, console: Console, title: str = "效率统计") -> None:
        stats = self.sorted_stats()
        if not stats:
            console.print("[dim]无耗时数据[/dim]")
            return

        accounted = self.accounted_time
        table = Table(show_header=True, header_style="bold cyan", title=title)
        table.add_column("步骤", style="white")
        table.add_column("次数", justify="right")
        table.add_column("总耗时", justify="right")
        table.add_column("平均", justify="right")
        table.add_column("占比", justify="right")

        for s in stats:
            share = 100.0 * s.total / accounted if accounted else 0.0
            table.add_row(
                s.name,
                str(s.count),
                f"{s.total:.3f}s",
                f"{s.avg * 1000:.0f}ms",
                f"{share:.1f}%",
            )

        console.print()
        console.print(table)

        top = stats[0]
        console.print(
            f"\n[bold yellow]瓶颈步骤：[/bold yellow]{top.name} "
            f"（{top.total:.3f}s / {100 * top.total / accounted:.1f}%）"
        )
        console.print(
            f"[dim]会话总耗时 {self.total_elapsed:.3f}s，"
            f"已统计步骤合计 {accounted:.3f}s"
            f"（其余为 Rich 输出、逻辑判断等未埋点部分）[/dim]"
        )

        hints = self.optimization_hints()
        if hints:
            hint_lines = "\n".join(f"{i}. {h}" for i, h in enumerate(hints, 1))
            console.print(
                Panel(hint_lines, title="优化建议", border_style="green")
            )

        cache_hits = sum(s.count for s in stats if s.name == "layout.cache_hit")
        if cache_hits:
            console.print(
                f"[dim]本 run 通过 hierarchy 缓存跳过 dump {cache_hits} 次[/dim]"
            )


# 模块级默认追踪器（单进程 CLI 足够）
_tracker = PerfTracker()


def get_tracker() -> PerfTracker:
    return _tracker


def reset_tracker() -> PerfTracker:
    _tracker.reset()
    return _tracker
