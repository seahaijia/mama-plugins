# Mama Plugins

> **本仓库已拆分为两个独立插件仓库（AstrBot 需要单插件仓库根目录）**：
> - 妈妈的故事：https://github.com/seahaijia/astrbot_plugin_mama_story
> - 妈妈专属记忆：https://github.com/seahaijia/astrbot_plugin_mama_memory
>
> 两个插件必须同版本（v1.3.0）搭配使用；本仓库仅保留作历史归档。

AstrBot 4.29.x 配套的两个插件，必须按同一版本配套升级：

| 目录 | 插件显示名 | 包标识 | 版本 |
| --- | --- | --- | --- |
| `astrbot_plugin_mama_story/` | 妈妈的故事 | `astrbot_plugin_mama_story` | 1.3.0 |
| `astrbot_plugin_mama_memory/` | 妈妈专属记忆 | `astrbot_plugin_mama_memory` | 1.3.0 |

## 功能概览

- **妈妈的故事**：结构化故事管理、上下文注入、滚动摘要、剧情状态自动回写、人设成长反思与审批。
- **妈妈专属记忆**：角色核心人格、设定文档与知识库索引、语义检索、按知情权限过滤的长期记忆、主动事件池、日记与备份恢复。
- **管理页面**：两个插件都提供统一的银镜霁蓝管理页面（浅色 / 深色主题、线性 SVG 图标、响应式布局），在 AstrBot WebUI 的插件管理中打开。

## 环境要求

- AstrBot 4.29.x
- Python 3.10+（随 AstrBot 运行时即可）
- 本地 Ollama 与 `bge-m3` 模型（用于 Embedding，默认 `http://127.0.0.1:11434`）
- 一个可用的对话模型 provider（用于摘要、成长反思、记忆提取等后台任务）

依赖见各插件目录下的 `requirements.txt`。

## 安装

1. 停止 AstrBot。
2. 备份 `data/plugins/`（如已安装旧版）与 `data/plugin_data/`。
3. 将两个插件目录放入 AstrBot 的 `data/plugins/`：
   ```text
   data/plugins/astrbot_plugin_mama_story/
   data/plugins/astrbot_plugin_mama_memory/
   ```
4. 启动 AstrBot，在插件列表确认两个插件均已加载，并在 WebUI 中打开管理页面。

也可以使用 Release 中的 ZIP 包，解压后分别得到两个插件目录，再放入 `data/plugins/`。

### 从旧版「妈妈专属记忆」迁移

v1.3.0 起，记忆插件的内部标识由 `astrbot_plugin_suzhiwan_memory` 更名为 `astrbot_plugin_mama_memory`，不保留双名兼容：

1. 停止 AstrBot。
2. 移除旧插件目录 `data/plugins/astrbot_plugin_suzhiwan_memory/`，避免同一插件被加载两次。
3. 将旧数据目录 `data/plugin_data/astrbot_plugin_suzhiwan_memory/` 复制或重命名为 `data/plugin_data/astrbot_plugin_mama_memory/`。
4. 将旧配置 `data/config/astrbot_plugin_suzhiwan_memory_config.json` 复制为 `data/config/astrbot_plugin_mama_memory_config.json`。
5. 同时升级「妈妈的故事」到 1.3.0，启动 AstrBot 后在管理页面确认数据与配置正常。

## 配置说明

- 两个插件的配置位于 AstrBot 的 `data/config/` 下，文件名分别为 `astrbot_plugin_mama_story_config.json` 与 `astrbot_plugin_mama_memory_config.json`，也可以在 AstrBot 插件设置页编辑。
- 管理页面「运行设置」与插件配置同步；修改后建议在管理页面确认生效。
- 记忆插件默认使用本地 Ollama `bge-m3`（1024 维向量）；若 Embedding 不可用，管理页面会在总览中提示连接状态。

## 测试

测试依赖 AstrBot 源码，运行前设置环境变量 `ASTRBOT_ROOT` 指向 AstrBot 根目录（也可以把 AstrBot 源码放在仓库同级 `astrbot/` 目录）：

```powershell
$env:ASTRBOT_ROOT = "C:\path\to\astrbot"
cd astrbot_plugin_mama_memory
python -m pytest tests -q
```

部分历史用例依赖旧版本数据库结构或外部环境（Windows 临时文件锁、真实旧库目录），在非开发机上可能跳过或失败。

## 目录结构

```text
mama-plugins/
├─ astrbot_plugin_mama_story/
├─ astrbot_plugin_mama_memory/
├─ dist/                  # 本地构建的 Release ZIP（不提交）
├─ README.md
├─ LICENSE
└─ .gitignore
```

## 许可证

MIT License，详见 [LICENSE](./LICENSE)。