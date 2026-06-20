"""美团订单列表布局识别 + 精确翻页。

使用 adb + uiautomator2 抓取美团订单列表页的布局状态（固定组件高度、
每个订单的高度/bounds/可见性），并按 bounds 计算精确滑动距离，把当前页
最后一个订单上滑为下一页第一个订单。
"""

__version__ = "0.1.0"

# 只取最顶层订单容器的 xpath
ORDER_XPATH = "//android.widget.ScrollView/android.view.ViewGroup/android.view.ViewGroup"
SCROLLVIEW_XPATH = "//android.widget.ScrollView"
