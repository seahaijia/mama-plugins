# 妈妈的故事 v1.3.0 修改清单

## 版本与标识
- `metadata.yaml`：版本 1.3.0，更新 desc。
- `main.py`：`PLUGIN_VERSION = "1.3.0"`。
- `page_api.py`：文档串与接口返回 `version: 1.3.0`。
- `growth/memory_client.py`：配套插件标识改查 `astrbot_plugin_mama_memory`（不保留旧名兼容）。
- `page_api.py`：`get_registered_star("astrbot_plugin_mama_memory")`。
- `README.md`：标题/版本/配套插件名与 v1.3.0 更新说明。

## 管理页 UI 统一（`pages/story/`）
- `index.html`：重写结构，新增内联 SVG 雪碧图、线性图标按钮、品牌图标（书页 + 书签带圆角渐变 tile）、内联 SVG favicon、空状态占位、弹窗图标区；保留全部既有 ID。
- `style.css`：全量重写为银镜霁蓝统一 token（浅色基准 + `prefers-color-scheme: dark` 深湖蓝），统一字体/字号/字重/行高、圆角/阴影/边框/间距、按钮/输入框/下拉框/标签/弹窗、状态色、加载/成功/警告/错误反馈、空状态与响应式断点（1050/860/720/480）。
- `app.js`：默认版本号 1.3.0；新增图标/空状态/加载态/弹窗图标辅助；toast 支持 success/warn/error/info 四类带图标提示（兼容旧 `toast(msg, true)` 调用）；删除等危险确认弹窗切换警告图标与危险色；列表空状态改为图标 + 标题 + 说明；创建故事、立即反思、刷新按钮增加加载态与表单校验。

## 未改动
- 后端接口、数据结构、页面既有 ID 与交互逻辑不变。