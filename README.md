# Handoff (AI 应用总控台)

<p align="center">
  <strong>简体中文</strong> | <a href="README_EN.md">English</a>
</p>

<p align="center">
  <img alt="Python 3.9+" src="https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white" />
  <img alt="Zero Dependencies" src="https://img.shields.io/badge/Dependencies-Zero-2EA44F" />
  <img alt="Local First" src="https://img.shields.io/badge/Local--First-127.0.0.1-6F42C1" />
  <img alt="License MIT" src="https://img.shields.io/badge/License-MIT-blue.svg" />
</p>

在 **Codex** 和 **Claude Code** 之间按需无缝接力的本地控制台与后端服务。选择一条对话，点击一次目标助手的同步按钮，总控台就会把最新历史转换成目标助手的原生会话格式、记住两端配对关系，并直接唤起目标客户端继续对话。

```mermaid
flowchart LR
    A[在 Codex 开始对话] -->|点击「同步到 Claude」| B[总控台转换并写入原生会话]
    B --> C[在 Claude Code / Desktop 继续]
    C -->|点击「同步到 Codex」| D[增量追加回原 Codex 线程]
    D --> A
```

## 界面预览

![AI 应用总控台双栏对照与工具卡片预览](docs/assets/console-preview.jpg)

> 左右双栏独立对照 Codex 与 Claude 原生会话，顶部一键双向同步并管理「共享任务」，工具调用与结果按原顺序以只读卡片展示。

---

## 核心特性

- **一键按需双向接力**：普通启动和浏览不写入任何原生会话；点击「同步到 Claude」或「同步到 Codex」时才读取最新历史并同步。首次点击自动建立配对，后续重复点击幂等复用或仅追加新消息。
- **左右双栏对照浏览**：左侧 Codex、右侧 Claude，按项目组织对话，各自独立搜索、切换与分页刷新；用户消息靠右、助手消息靠左，工具调用与结果按原顺序以只读折叠卡片展示。
- **尽量保留原生体验与工具历史**：
  - **Codex → Claude**：读取 Codex rollout / 官方分页历史，将带结果的命令、文件修改、MCP 调用、图片查看与网页搜索转换为 Claude 原生 `tool_use` / `tool_result` 工具卡片，同时自动剔除 Codex 注入的 `AGENTS.md` 和环境前言。
  - **Claude → Codex**：首次接力优先调用本机 `codex app-server` 官方导入器；已绑定会话支持原位增量追加，保留工具记录且避免将工具结果误判为用户提问。
- **桌面端免退出直达**：macOS 下默认通过 `claude://resume?session=<ID>` 和 `codex://threads/<ID>` 直接打开目标桌面会话，也提供终端续聊命令与 `--cli-only` 纯命令行模式。
- **安全隔离与冲突保护**：同项目的不同对话独立配对、绝不混写；两端同时出现未同步改动时报告冲突并保留原记录；本地删除任意一端会话时自动解除共享绑定，不破坏另一端历史。
- **项目移动 / 改名恢复**：通过本地 SQLite 维护稳定项目 ID 与历史目录映射，项目文件夹移动或改名后仍可预览旧历史并一键重新关联。
- **纯标准库 & 本地隐私**：仅需 Python 3.9+，零第三方依赖，无需 `pip install`；服务默认仅监听 `127.0.0.1`，所有聊天记录和状态均保存在本机。

---

## 环境要求

- **操作系统**：推荐 **macOS**（桌面端直达唤起、Claude Desktop 卡片识别、访达文件定位与系统文件夹选择器均面向 macOS 适配；命令行转换与历史读取依赖本机对应数据目录）。
- **Python**：`Python 3.9+`（零第三方运行依赖）。
- **本机助手**：已安装 **Codex**（CLI 或 ChatGPT / Codex 桌面版，支持自动从 `PATH` 以及 `/Applications`、`~/Applications` 下探测内置 `codex` 可执行文件）和/或 **Claude Code**（CLI / Claude Desktop）。

---

## 快速开始（Web 控制台）

### 1. 获取代码并启动服务

```bash
git clone https://github.com/qwz-web/agent-handoff.git
cd agent-handoff

# 启动本地 Web 控制台与 HTTP 后端（默认端口 8765）
python3 bridge_server.py serve --port 8765
```

启动后，在浏览器中打开：

👉 **http://127.0.0.1:8765/**

> 如仅使用命令行会话、不唤起桌面应用，可加上 `--cli-only`：
>
> ```bash
> python3 bridge_server.py serve --port 8765 --cli-only
> ```

### 2. 日常接力三步走

1. **选择项目**：在左侧「我的项目」列表中点击项目（或点击左下角「打开其他文件夹」通过系统选择器加载任意项目目录）。
2. **Codex → Claude**：在左栏选中一条 Codex 对话，点击顶部操作栏的 **「同步到 Claude」**。同步完成后，默认会请求 Claude Desktop 直接打开目标会话，页面也会同时给出 `claude --resume <ID>` 终端命令。
3. **Claude → Codex**：在 Claude 中继续几轮对话后，回到总控台，在右栏选中对应对话并点击 **「同步到 Codex」**。完成后总控台会增量追加到对应 Codex 会话，请求 Codex 桌面端打开目标线程，并给出终端接续命令。

### 3. 控制台常用功能

- **查看配对与筛选**：已绑定两端的对话会标出「共享会话」，点击「查看配对」可同时定位两端对话；开启「仅看共享」可快速筛掉未配对对话。
- **解除共享**：点击顶部「共享任务」打开侧栏，选中任务后点击「解除共享」。解除后两端原生会话及已同步的消息都会原样保留，互不影响。
- **整理侧栏**：点击「我的项目 → 整理」可将暂时不关注的项目从侧栏收起，随时可在「已移除」中恢复，不删除任何文件或记录。
- **项目移动或改名后恢复**：
  - 若原项目目录已失效，默认隐藏在导航中，可通过「显示失效目录」展开查看只读历史，并点击「重新定位项目」绑定到新路径；
  - 若先打开了移动后的新目录但看不到旧对话，可点击「关联历史项目」从已有失效项目中预览并恢复关联。
- **Claude 桌面分支识别**：默认按 Claude Desktop 当前账户的未归档卡片展示；遇到重试或回退分叉时自动跟随当前分支，保留的独立分支会标注「独立分支」。

---

## 按需同步规则一览

| 场景 | 总控台处理方式 |
| --- | --- |
| 首次点击同步 | 自动创建共享任务，转换完整历史并建立双端绑定 |
| 源端无新增消息时重复点击 | 直接复用已有目标会话，不重复写入或创建副本 |
| 源端有新增消息 | 核对已同步前缀后，**原位追加**新轮次到已绑定的目标会话 |
| 仅目标端有新增消息 | 保留目标端新增内容并直接切回目标会话 |
| 两端同时有未同步修改 / 改写历史 | 报告冲突（`diverged_histories`），**保护两端原记录不覆盖** |
| 目标会话正在生成或被占用 | 自动等待释放或在界面提示等待原因 / 关闭占用后重试 |
| 在本地删除任意一端整条会话 | 自动检测到删除并解除共享绑定，另一端原生记录不受影响 |

> **提示**：当 Codex 新轮次原位追加到已在 Claude 中打开的会话时，已打开窗口可能仍保留旧内存缓存，请在 Claude 中重新打开同一条会话确认新消息可见后再继续。

---

## 进阶用法

### 1. CLI 命令行

所有转换命令默认**只做检查与预览（dry-run）**，确认无误后在末尾加上 `--apply` 才会真正写入目标原生目录。

```bash
# 查看所有命令帮助
python3 -m session_bridge --help

# 列出最近会话（返回每条会话的 session_id、path 与真实 cwd）
python3 -m session_bridge sessions --recent

# 按项目路径筛选会话
python3 -m session_bridge sessions --project '/path/to/your-project'

# 检查单条会话摘要（加 --full 输出统一格式的完整消息）
python3 -m session_bridge inspect \
  --from claude \
  --source '/Users/you/.claude/projects/<encoded-project>/<session-uuid>.jsonl' \
  --project '/path/to/your-project'

# Claude → Codex（先预览；确认后加 --apply 实际导入）
python3 -m session_bridge to-codex \
  --source '/Users/you/.claude/projects/<encoded-project>/<session-uuid>.jsonl' \
  --project '/path/to/your-project' \
  --apply

# Codex → Claude（推荐使用 --thread，完整支持分页历史；确认后加 --apply）
python3 -m session_bridge to-claude \
  --thread '<codex-thread-id>' \
  --project '/path/to/your-project' \
  --apply
```

常用高级参数：
- `--codex-bin <path>`：显式指定本机 `codex` 可执行文件路径。
- `--codex-home <dir>` / `--claude-home <dir>`：指定自定义数据目录（默认使用 `~/.codex` 和 `~/.claude`）。
- `--state-dir <dir>`：指定本地状态与归档目录（默认使用仓库内 `.session-bridge/`）。
- `--desktop` / `--cli-only` / `--desktop-support <dir>`：控制是否联动桌面端或指定 `Claude` / `Claude-3p` 应用数据目录。
- `--allow-origin <origin>`：`serve` 模式下允许额外的本地前端 Origin（可重复传入）。

<details>
<summary>清理早期版本的上下文接续钩子（如曾使用旧版）</summary>

```bash
# 预览将移除的钩子条目
python3 bridge_server.py remove-hooks

# 备份原文件并仅移除本应用写入的条目
python3 bridge_server.py remove-hooks --apply
```

</details>

### 2. MCP 接入（stdio）

总控台提供符合 MCP `2025-06-18` 规范的 stdio 服务入口，无需预先启动 HTTP 服务，可直接与 Web 控制台共享同一个本地 SQLite 状态库：

```bash
python3 /path/to/agent-handoff/bridge_server.py mcp
```

仓库内置了两份可直接修改路径后合并使用的配置模板：
- Codex 配置示例：[config/codex-mcp.example.toml](config/codex-mcp.example.toml)
- 通用 MCP JSON 示例：[config/mcp-server.example.json](config/mcp-server.example.json)

提供的 MCP 工具包括：`bridge_sessions`、`bridge_bind`、`bridge_get`、`bridge_history`、`bridge_switch`、`bridge_job`。

### 3. HTTP API 与 Python SDK

启动 `bridge_server.py serve` 后，服务会将本机监听地址和持久 API token 写入 `.session-bridge/backend/connection.json`（仅当前用户可读）。外部工具或脚本可通过内置 Python 客户端调用：

```python
from session_bridge.client import BridgeClient

bridge = BridgeClient(".session-bridge/backend/connection.json")
choices = bridge.sessions(scope="recent")

task = bridge.bind(
    project="/path/to/your-project",
    source_vendor="codex",
    session_id="<codex-thread-id>",
)
job = bridge.switch(task["id"], "claude", task["revision"])
result = bridge.wait_job(job["id"])
print(result["activation"]["resume_command"])
```

完整 HTTP 接口表、状态机说明与错误码见 [docs/backend-api.md](docs/backend-api.md)。

---

## 离线体验示例

如果你想在不触碰自己真实项目的前提下体验跨助手多轮接力（含工具调用输出传递、失败测试复现与跨助手复核），可以运行仓库自带的离线示例生成器：

```bash
python3 examples/interview/prepare.py
```

命令会在被 Git 忽略的 `work/面试演示/` 目录下创建两份独立的合成 Git 仓库（`voice-replay` 车控回放与 `order-audit` 门店对账），可对照以下引导脚本逐轮体验：
- 快速入门 4 组轻对话：[docs/interview-demo.md](docs/interview-demo.md)
- 带工具调用的 7 轮实战脚本：[docs/interview-tools.md](docs/interview-tools.md)

---

## 数据安全与转换边界

| 内容类型 | 处理方式 |
| --- | --- |
| 用户提问、助手回复、角色、顺序、时间 | 完整转换到目标原生会话 |
| 项目 `cwd`、分支信息 | 保留并校验与所选项目一致 |
| Codex 工具调用、输出、文件修改、图片查看、网页搜索 | 有结果的调用转为 Claude 原生 `tool_use` / `tool_result` 工具卡片；无结果的调用退回可读文字，避免孤立调用 |
| Claude 工具记录 → Codex | 按官方导入格式保存为助手侧带标签的历史记录，原始记录保留在本地归档 |
| 公开推理摘要 | Codex → Claude 方向可保留 |
| 私有推理、签名、模型内部状态 | 不作为目标模型上下文，原始输入保留在本地归档 |
| 图片、音频、附件、子代理侧文件 | 不复制附件本体，保留可读路径/引用说明 |
| 历史命令与代码补丁 | **仅作历史展示，绝不重新执行命令或应用补丁** |
| 同项目多个独立对话 | 各自独立追踪与配对，绝不自动合并 |

**隐私提示**：
- 转换收据、原始快照、SQLite 数据库与本机 API token 均存放在 `.session-bridge/` 目录中。该目录已加入 `.gitignore`，切勿将其提交到任何公开仓库。
- Claude Desktop 卡片元数据识别属于只读兼容层；不同版本桌面客户端目录结构可能存在差异，遇到异常时随时可用 `--cli-only` 退回纯 CLI 模式。

---

## 项目结构

```text
.
├── bridge_server.py            # 统一启动入口（Web / HTTP / MCP / CLI）
├── pyproject.toml              # Python 包元数据（纯标准库，无外部依赖）
├── session_bridge/             # 核心后端、发现、转换与前端实现
│   ├── web/index.html          # 单页双栏 Web 控制台
│   ├── backend.py              # 任务绑定、状态机与 SQLite 持久化
│   ├── http_server.py          # 本地 HTTP API 与首页鉴权
│   ├── mcp_server.py           # MCP stdio 协议服务端
│   ├── cli.py / client.py      # 命令行入口与 Python 客户端 SDK
│   ├── discovery.py            # Codex / Claude 会话与桌面卡片发现
│   ├── codex_to_claude.py      # Codex rollout → Claude 原生 JSONL 转换器
│   ├── claude_to_codex.py      # Claude → Codex 历史转换与工具格式化
│   ├── codex_append.py         # Codex 原生线程增量追加写入
│   ├── rpc.py / native.py      # Codex app-server 官方导入与读取封装
│   ├── sync.py / sync_native.py# 双向增量同步、冲突检测与锁保护
│   ├── projects.py / desktop.py# 项目目录迁移恢复与桌面端唤起
│   └── history.py              # 统一消息模型与父链解析
├── config/                     # MCP 客户端连接配置模板
├── docs/                       # 后端 API、官方导入机制与演示脚本
├── examples/                   # 离线演示用的合成示例项目
└── tests/                      # 单元测试与隔离运行时集成测试
```

---

## 开发与测试

```bash
# 运行常规单元测试（不触碰真实用户会话，不调用模型）
python3 -m unittest discover -s tests -v

# 启用本机 Codex 运行时集成测试（全程在临时目录读写，不调用模型）
SESSION_BRIDGE_INTEGRATION=1 python3 -m unittest discover -s tests -v
```

---

## 相关文档

- [常驻后端与插件接入说明（HTTP API / MCP）](docs/backend-api.md)
- [本地 Codex 官方导入机制与转换细节](docs/official-import.md)
- [快速体验接力对话脚本](docs/interview-demo.md)
- [带工具调用的多轮协作实战脚本](docs/interview-tools.md)

---

## 致谢与开源协议

- Codex → Claude 转换器改编自 [claudeimportfromcodex](https://github.com/FredrikAhman/claudeimportfromcodex)（MIT License, Copyright (c) 2026 FredrikAhman）。
- Claude → Codex 导入链路基于本机安装的 OpenAI Codex `codex app-server` 官方导入协议。
- 本项目基于 [MIT License](LICENSE) 开源。
