# 本地 Codex 官方导入机制与本模块的对应关系

研究对象是 OpenAI Codex 官方开源源码（`codex-rs`），以及已安装 `codex app-server generate-json-schema --experimental` 生成的协议。Claude → Codex 首次导入使用本机官方运行时，已有绑定优先使用官方追加。

## 调用路径

1. 启动 `codex app-server --listen stdio://`，完成 `initialize` / `initialized` 握手，声明实验接口能力。
2. 调用 `externalAgentConfig/detect`，`migrationSource="claude"`，包含用户目录会话。仅保留用户明确选择的一个 `SESSIONS` 项，不导入设置、MCP、权限、技能或其他会话。
3. 调用 `externalAgentConfig/import`，等待对应 `importId` 的 completed 通知。客户端会保存提前到达的通知，使用超时并清理子进程。
4. 从 Codex 自己维护的 `external_agent_session_imports.json` 读取源路径 + SHA256 对应的目标 thread ID，再通过官方 `thread/read` 验证目标可读取。

协议类型位于上游 `codex-rs/app-server-protocol/src/protocol/v2/config.rs`。本模块对应 [rpc.py](../session_bridge/rpc.py) 和 [service.py](../session_bridge/service.py)。

## 官方如何变换记录

- `codex-rs/external-agent-migration/src/sessions/records_cla.rs`：读取 Claude Code JSONL 的 `user` / `assistant`，跳过 `isMeta` 和 `isSidechain`，提取 cwd、标题和时间。工具结果可归为助手历史。
- `codex-rs/external-agent-migration/src/sessions/records_common.rs`：把工具调用和输出包装成带标签的文本，处理不支持的内容块，跳过思考内容。当前参考源码工具结果上限为 4000 字符，其他说明也可能限长，具体以安装版本为准。
- `codex-rs/external-agent-migration/src/sessions/export.rs`：将统一的文字消息变成 Codex 原生 turn、UserMessage / AgentMessage 事件和 ResponseItem，写入导入完成标记与统计。
- `codex-rs/external-agent-migration/src/sessions/ledger.rs`、`codex-rs/external-agent-migration/src/sessions/append.rs`：记录来源路径、内容哈希、目标 thread，检查已有导入并处理更新。更新是否能复用旧线程取决于官方验证，不由本模块伪造。

## 总控台如何处理工具记录

- [history.py](../session_bridge/history.py) 沿最近一条对话的父链选择当前分支。并行调用可能各有一条指向自身的结果。只有纯工具结果、调用 ID 和结果唯一、父记录与当前分支中的并行调用匹配时，才按原顺序补回父链外的结果。旧绑定仅在原父链前缀哈希完全匹配时更新同步位置。
- [sync_native.py](../session_bridge/sync_native.py) 优先提交原文件。确有旧分支，或同一条用户记录同时含提问和工具结果时，首次接力会生成临时文件，保留当前分支的 `tool_use` 和 `tool_result` 结构并分开提问。临时文件只在内容未变时移除。原始记录与临时导入副本保留在私有归档。
- [claude_to_codex.py](../session_bridge/claude_to_codex.py) 为不能用官方接口追加的原线程生成助手侧工具说明。[codex_append.py](../session_bridge/codex_append.py) 用同一份消息生成界面事件和模型记录。工具结果不会单独开启用户轮次，用户自己输入的相似标签仍保留原文。官方导入和本地追加都只写历史，不执行工具。
- 已经写入的旧气泡不改写。Codex 原生记录中的工具说明可能显示为带标签的助手文字，显示方式由客户端决定。反向接力的已配对工具使用 Claude 原生工具块。

## 新版分页历史

本机协议中的 `thread/read includeTurns=true` 已提示不建议对分页线程整段加载。模块先读取 metadata：legacy 用完整读取，paginated 用 `thread/turns/list` 和 `thread/items/list` 的升序游标遍历，以 `turnId` 关联消息，并拒绝重复游标和读取期间新增的轮次。

旧 JSONL 中 `response_item` 与 UI 事件可能重复：同一轮优先使用 response items。只有 typed `item_completed` 的记录会读它的 `UserMessage` / `AgentMessage` 等内容。遇到分页 rollout，要求用户传 `--thread`，避免把不完整文件当作完整对话。

## 实测范围

- 真实本机 Codex 官方导入、账本、官方读取和往返转换：已验证，全部使用临时源/目标数据目录，不调用模型，不改真实聊天。
- 分页多页和 turn 归属：通过协议样例单元测试；尚未用一个真实多页生产会话验证。
- Claude Code JSONL：检查父链、角色、ID、项目路径和文字保持，且可再次被官方 Claude 导入器读取。未以 Claude 模型生成验证续聊。
- Claude Desktop 卡片：支持普通 `Claude` 和 `Claude-3p` 目录，依据当前账户选择模板，不跨账户回退。通过本机 `Claude-3p` 的真实卡片目录识别与无写入预览，以及样例卡片生成测试；未写入真实卡片，也未验证 Desktop 界面显示/续聊。当前 App bundle 中也包含 `claude-code-sessions`、`local_` 和 `cliSessionId` 对应的本地记录逻辑。
