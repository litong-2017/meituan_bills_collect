# 美团订单列表布局识别 + 精确翻页

用 `adb` + `uiautomator2` 识别美团 app 订单列表页的**布局状态**，并按 bounds 计算**精确滑动距离**，把当前页的最后一个订单上滑为下一页的第一个订单。

- 只取最顶层订单容器的 xpath：`//android.widget.ScrollView/android.view.ViewGroup/android.view.ViewGroup`
- 布局状态包含：固定组件（顶部/底部）高度、每个订单的 `top/bottom/height/width`、序号、可见性（`FULL` / `PARTIAL` / 被裁剪方向）。
- 翻页采用慢速分步 swipe（规避惯性 fling），滑动后复测残差并自动微调。

## 环境要求

1. **Android Platform Tools（adb）** 已安装并加入 `PATH`。
2. 手机用**数据线**连接电脑，开启**开发者选项 → USB 调试**，并在手机上**确认授权**。
3. 验证连接：

```bash
adb devices
```

应能看到设备且状态为 `device`。

4. 美团 app 打开并**停留在订单列表页**（脚本默认假设已到位）。

## 安装依赖（由你自行下载）

本项目用 [uv](https://docs.astral.sh/uv/) 管理依赖。依赖已写入 `pyproject.toml`，执行：

```bash
uv sync
```

> 首次连接时，`uiautomator2` 会自动向手机推送 `atx-agent`，请保持手机解锁并允许相关权限。

## 运行

```bash
# 打印当前页布局并精确翻页（默认行为）
uv run python -m meituan_layout.main

# 只识别布局，不翻页
uv run python -m meituan_layout.main --no-scroll

# 循环翻页：连续翻页直到列表底部（或达到 --max-pages）
uv run python -m meituan_layout.main --loop

# 循环翻页并限制最大页数、调整每页间隔
uv run python -m meituan_layout.main --loop --max-pages 10 --delay 0.5

# 探查订单 UI 层级结构（确定采集字段位置，不翻页不采集）
uv run python -m meituan_layout.main --inspect

# 探查当前页所有订单的结构
uv run python -m meituan_layout.main --inspect --inspect-index 0

# 采集订单数据：循环翻页并导出带时间戳的 JSON list
uv run python -m meituan_layout.main --collect

# 采集并指定输出目录 / 打印原始文本以核对字段
uv run python -m meituan_layout.main --collect --out-dir ./data --debug

# 先尝试拉起美团（仍需手动切到订单列表页）
uv run python -m meituan_layout.main --launch

# 多设备时指定序列号
uv run python -m meituan_layout.main --serial <SERIAL>

# 调整翻页对齐容差（像素）
uv run python -m meituan_layout.main --tolerance 30

# 额外导出布局/翻页结果为 JSON
uv run python -m meituan_layout.main --json result.json
```

## 参数说明

| 参数 | 说明 |
| --- | --- |
| `--serial` | 指定 adb 设备序列号，多设备时必填 |
| `--launch` | 先尝试拉起美团 app（包名见 `--package`） |
| `--package` | `--launch` 使用的包名，默认 `com.sankuai.meituan`（外卖为 `com.sankuai.meituan.takeoutnew`） |
| `--no-scroll` | 只打印当前页布局，不执行翻页 |
| `--tolerance` | 翻页对齐容差（像素），默认 `25` |
| `--loop` | 循环翻页直到列表底部（布局不再变化时自动停止） |
| `--max-pages` | 循环翻页最大页数保护，默认 `0`（不限页数，到底自动停止）；传入正整数则限制最大页数 |
| `--delay` | 循环翻页每页之间的停顿秒数，默认 `0.4` |
| `--fast-scroll` | 快速翻页：缩短拖拽等待并跳过残差微调，速度更快但极端页面可能对齐略差 |
| `--collect` | 循环翻页并采集每页(除最后一个)订单，导出带时间戳 JSON |
| `--out-dir` | 采集 JSON 的输出目录，默认当前目录 |
| `--debug` | 采集时打印每单提取到的原始文本，便于核对字段 |
| `--inspect` | 探查订单 UI 层级结构（确定字段位置），不翻页不采集 |
| `--inspect-index` | 探查第几个订单（1-based），`0` 表示当前页所有订单，默认 `1` |
| `--json PATH` | 导出布局/翻页结果 JSON（含 `perf` 效率统计字段） |

## 效率统计

运行结束时会自动打印各步骤耗时表，标出**瓶颈步骤**并给出**优化建议**。统计的叶子步骤包括：

| 步骤 | 含义 |
| --- | --- |
| `ui.dump_hierarchy` | 通过 adb/UIAutomator 抓取页面 XML（通常最耗时） |
| `layout.parse_filter` | lxml 解析与订单节点过滤 |
| `layout.cache_hit` | 复用同屏 hierarchy 缓存（跳过 dump，采集模式自动最大化） |
| `scroll.drag` | 无惯性拖拽翻页（含 settle 等待） |
| `collect.extract` | 单订单字段提取 |
| `io.write_json` | JSON 全量写盘 |
| `collect.inter_page_delay` | `--delay` 页间等待 |
| `adb.connect` / `adb.launch` | 设备连接与拉起 app |

每页还会打印一行 `[dim]第 N 页耗时 X.XXs[/dim]`。使用 `--json` 导出时，JSON 内附带 `perf` 字段（各步骤次数、总耗时、占比、瓶颈与建议）。

常见优化方向（按瓶颈优先级）：

1. **减少 `dump_hierarchy` 次数** — 采集模式已内置：跳过入口重复抓取、翻页传入已有布局、页间复用 hierarchy 缓存（见 `layout.cache_hit` 计数）。
2. **缩短 `scroll.drag` 等待** — 可加 `--fast-scroll` 缩短 settle/hold 并跳过残差微调；若对齐不稳再去掉该参数。
3. **批量写 JSON** — 避免每采一单全量写盘，改为页末或流程结束写入。
4. **降低 `--delay`** — 列表稳定时可设为 `0` 或更小值。

## 探查订单结构（--inspect）

在确定/校准采集字段位置时使用。对 `ORDER_XPATH` 匹配到的订单容器输出：

1. **直接子节点摘要**：每个子节点的 `index` + class + 其子树内的全部文本，可直接对应「`index=?` 的下级是哪个字段」。
2. **完整节点树**：`index / class / resource-id / text / content-desc / bounds`。
3. 同时把整页 hierarchy 存为 `hierarchy_<时间戳>.xml`，便于离线核对。

确认字段位置后，如与默认不符，可在 `meituan_layout/collect.py` 调整 `INDEX_SHOP_BLOCK` / `INDEX_STATUS` 常量或正则。

## 订单数据采集（--collect）

循环翻页的同时采集订单字段，导出为一个 JSON list 文件，文件名形如 `orders_20260620_224500.json`，每采到一单即追加写盘。

字段与提取规则（基于订单容器内子节点的 `index` 属性）：

| 字段 | 来源 |
| --- | --- |
| `店铺名` | 默认 `index=8`；问诊单改 `index=3` header；单车等改 `index=3→1` 或 header 几何最左标题 |
| `订单状态` | 默认直接子节点 `index=10`；有店铺实时角标（`index=9`，如「接受预定」）时 `index=10` 为箭头图标，改取 `index=11` |
| `下单时间` | 整单内含『下单』的文本里提取的日期时间（如 `2026-06-20 19:42`） |
| `订单金额` | 整单内以 `¥`/`￥` 为锚点，拼接其后连续数字片段（金额常被拆成 `¥`/`18`/`.9` 多个 TextView） |

采集与去重策略：

- 每页只采「除最后一个订单外」的所有订单（最后一个会成为下一页的第一个，留到下页采集，避免重复）。
- 到达列表底部（翻页前后布局不变）时，补采最后一页的最后一个订单。
- 任一字段（店铺名/订单状态/下单时间/订单金额）为空则立即停止采集，已采数据仍会写盘。
- 以 `(店铺名, 下单时间, 订单金额)` 为去重键兜底，防止翻页对齐误差导致重复。

输出示例（`orders_*.json`）：

```json
[
  {
    "店铺名": "示例小吃店",
    "订单状态": "已完成",
    "下单时间": "2026-06-20 12:34",
    "订单金额": "¥28.50"
  }
]
```

> 字段提取依赖具体页面层级，若某些字段抓偏，请加 `--debug` 跑一次，把打印的原始文本发给我据此校准 `index`/正则。

## 输出示例

```
当前页布局状态（翻页前）
屏幕尺寸 (Screen):   1080 x 2400
固定顶部 (Fixed top):    0..230   高度 230
滚动区域 (Scroll area):  230..2300   高度 2070
固定底部 (Fixed bottom): 2300..2400   高度 100
订单数 (Orders): 4

 #    top  bottom  height  width  visibility
 1    240    780     540   1020   FULL
 2    790   1330     540   1020   FULL
 3   1340   1880     540   1020   FULL
 4   1890   2300     410   1020   PARTIAL(clipped-bottom)

精确翻页结果
计划位移 (requested): 1650 px
实际位移 (moved):     1640 px
残差 (residual):      10 px  (容差 25 px)
滑动趟数 (passes):    2
翻页成功：残差 10px（容差 25px），共 2 趟滑动。
```

## 项目结构

```
meituan_layout/
  __init__.py   # 版本与 xpath 常量
  device.py     # adb 设备发现 / 连接 / 拉起 app
  layout.py     # 抓取 ScrollView 与订单 bounds，计算布局状态
  scroll.py     # 按 bounds 计算距离，慢速分步 swipe，复测校验
  main.py       # CLI 入口与 rich 标记输出
```

## 工作原理

- **固定组件高度**：以第一个 `ScrollView` 的 bounds 作为可滚动区域；固定顶部高度 = `scrollview.top`，固定底部高度 = `屏幕高度 - scrollview.bottom`。
- **订单几何**：xpath 取最顶层订单 `ViewGroup`，按 `top` 升序，逐个算高度并按是否被滚动区上下边裁剪标记 `FULL`/`PARTIAL`。
- **精确翻页**：目标位移 `distance = orders[-1].top - orders[0].top`；在滚动区内分段慢速 swipe（规避 fling），完成后复测新第一单 `top` 与原第一单 `top` 的残差，并按残差双向微调到容差内。

## 注意事项

- 不同机型/分辨率/系统的列表回弹与吸附行为不同，必要时可调大 `--tolerance`。
- 若已到达列表末尾，最后一页可能无法满额翻页，残差会偏大并在结果中提示。
- 本工具只读取布局几何，不抓取订单文本/业务状态。
