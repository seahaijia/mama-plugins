# 妈妈专属记忆 v1.3.0 修改清单

## 插件改名与版本
- `metadata.yaml`：`name: astrbot_plugin_mama_memory`，`version: 1.3.0`。
- `__init__.py`：`__version__ = "1.3.0"`。
- `core/constants.py`：`PLUGIN_NAME = "astrbot_plugin_mama_memory"`，`PLUGIN_VERSION = "1.3.0"`。
- 全仓约 51 个文件将 `astrbot_plugin_suzhiwan_memory` 替换为 `astrbot_plugin_mama_memory`（含 `main.py` 文档串、`core/*`、`tools/*`、`tests/*`、`README.md` 等）；不保留旧名兼容。
- `tests/test_display_name.py`、`tests/test_v100_fixes.py`、`tests/test_v110.py`：版本断言同步为 1.3.0。
- `README.md`：标题、内部标识、版本号与 v1.3.0 更新/迁移说明。

## 管理页 UI 统一（`pages/memory/`）
- `index.html`：新增内联 SVG 雪碧图；品牌图标由文字「晚」改为星芒 + 倾斜星轨圆角渐变 tile；侧栏 6 项导航、刷新与主要操作按钮加线性图标；favicon 内联 SVG favicon；toast 增加可访问性属性；保留全部既有 ID 与文案。
- `style.css`：追加 v1.3.0 统一 token 与组件覆盖（浅色基准 + `prefers-color-scheme: dark` 深湖蓝），统一字体/字号/字重/行高、圆角/阴影/边框/间距、按钮/输入框/下拉框/标签/弹窗、状态色、加载/成功/警告/错误反馈、空状态与响应式断点（1050/860/720/480）；原 `.select` 箭头在统一背景后仍保留。
- `app.js`：新增图标/加载态辅助；toast 支持 success/warn/error/info 四类带图标提示（兼容旧 `toast(msg, true)` 调用）；弹窗增加图标区并区分普通/危险态；记忆重要度 `★` 改为线性 SVG 星标；事件池未生效 `⚠` 改为 SVG 警告；刷新与保存设置按钮增加加载态。

## 保留
- 后端接口、数据库结构、既有页面 ID 与交互逻辑不变；`main.py` 保留 1.2.5 的 `_pending_event_checks` 清理。