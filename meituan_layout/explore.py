"""UI 结构探查：打印订单容器的真实层级，用于确定采集字段的位置。

对 ORDER_XPATH 匹配到的订单容器，输出：
1. 直接子节点摘要：每个子节点的 index + class + 其子树内的全部文本
   （便于确认『index=? 的下级是哪个字段』）。
2. 完整节点树：index / class / resource-id / text / content-desc / bounds。
3. 同时把整页 hierarchy XML 存盘，便于离线核对。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import uiautomator2 as u2
from rich.console import Console
from rich.tree import Tree

from . import ORDER_XPATH
from .timing import get_tracker

console = Console()


def _short_class(node) -> str:
    tag = node.tag or ""
    return tag.split(".")[-1] if tag else "node"


def _short_rid(node) -> str:
    rid = (node.get("resource-id") or "").strip()
    return rid.split("/")[-1] if rid else ""


def _subtree_texts(node) -> list[str]:
    """子树内所有非空文本（text 优先，回退 content-desc），按出现顺序去重。"""
    texts: list[str] = []
    for n in node.iter():
        val = (n.get("text") or "").strip() or (n.get("content-desc") or "").strip()
        if val and val not in texts:
            texts.append(val)
    return texts


def _node_label(node) -> str:
    parts = [f"index={node.get('index')}", _short_class(node)]
    rid = _short_rid(node)
    if rid:
        parts.append(f"id={rid}")
    text = (node.get("text") or "").strip()
    if text:
        parts.append(f"text={text!r}")
    desc = (node.get("content-desc") or "").strip()
    if desc:
        parts.append(f"desc={desc!r}")
    bounds = node.get("bounds")
    if bounds:
        parts.append(bounds)
    return "  ".join(parts)


def _build_tree(node, branch: Tree) -> None:
    for child in node:
        sub = branch.add(_node_label(child))
        _build_tree(child, sub)


def _order_elements_sorted(d: u2.Device):
    els = d.xpath(ORDER_XPATH).all()
    return sorted(els, key=lambda e: e.bounds[1])


def explore_order(el, ordinal: int) -> None:
    """打印单个订单容器的结构。"""
    console.rule(f"订单 #{ordinal}  bounds={el.bounds}")

    # 1) 直接子节点摘要（最有用：直接对应 index=? -> 字段）
    console.print("[bold]直接子节点摘要（index -> 子树文本）：[/bold]")
    children = list(el.elem)
    if not children:
        console.print("  [yellow]该订单容器没有直接子节点。[/yellow]")
    for child in children:
        idx = child.get("index")
        cls = _short_class(child)
        rid = _short_rid(child)
        texts = _subtree_texts(child)
        rid_part = f" id={rid}" if rid else ""
        console.print(f"  [cyan]index={idx}[/cyan] {cls}{rid_part}  texts={texts}")

    # 2) 完整节点树
    console.print("\n[bold]完整节点树：[/bold]")
    root = Tree(_node_label(el.elem))
    _build_tree(el.elem, root)
    console.print(root)


def explore(d: u2.Device, inspect_index: int = 1, out_dir: str = ".") -> None:
    """探查订单结构。

    inspect_index: 1-based，指定第几个订单；传 0 表示探查当前页所有订单。
    """
    els = _order_elements_sorted(d)
    console.print(f"[cyan]当前页匹配到 {len(els)} 个订单容器（xpath: {ORDER_XPATH}）[/cyan]")
    if not els:
        console.print("[red]未匹配到订单容器，请确认停在美团订单列表页。[/red]")
        return

    if inspect_index <= 0:
        targets = list(enumerate(els, start=1))
    else:
        if inspect_index > len(els):
            console.print(
                f"[yellow]--inspect-index {inspect_index} 超出范围，改为探查第 1 个。[/yellow]"
            )
            inspect_index = 1
        targets = [(inspect_index, els[inspect_index - 1])]

    for ordinal, el in targets:
        explore_order(el, ordinal)

    # 3) 存盘整页 hierarchy XML
    try:
        with get_tracker().step("ui.dump_hierarchy"):
            xml = d.dump_hierarchy()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        xml_path = Path(out_dir) / f"hierarchy_{ts}.xml"
        xml_path.parent.mkdir(parents=True, exist_ok=True)
        xml_path.write_text(xml, encoding="utf-8")
        console.print(f"\n[green]整页层级已存盘：{xml_path}[/green]")
    except Exception as exc:  # noqa: BLE001
        console.print(f"[yellow]导出 hierarchy XML 失败（可忽略）：{exc}[/yellow]")
