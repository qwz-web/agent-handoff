# 常驻后端与插件接口

本模块已经从文件转换命令升级为本地后端：顶层 App 或插件绑定一次项目/源会话，之后只需发送任务 ID 和目标助手。后端维护两端的原生会话 ID，读取最新历史、调用对应转换器、持久化结果，返回目标会话的继续入口。

```mermaid
flowchart LR
    A[顶层 App] --> H[本机 HTTP API]
    P[Codex / Claude MCP 客户端] --> M[MCP stdio 接口]
    H --> B[任务绑定与切换队列]
    M --> B
    B --> C[Claude → Codex 官方导入与原线程追加]
    B --> D[Codex → Claude 原生记录写入器]
    B --> S[(SQLite 状态与请求收据)]
```

## 启动 HTTP 后端

```bash
cd /path/to/agent-handoff
python3 bridge_server.py serve --port 8765
```

默认只监听 `127.0.0.1`。直接在浏览器中打开 **http://127.0.0.1:8765/**，即可使用会话转换控制台。首页自动获取一个仅限该端口、有效期 8 小时的页面凭据，保存在页面内存中；原始持久 API token 不写入 HTML、URL 或浏览器存储。页面过期后刷新即可重新连接。

服务仍将地址和持久 API token 写到 `.session-bridge/backend/connection.json`，权限为当前用户可读写。外部客户端读取它后用 `Authorization: Bearer <token>` 访问接口，不需要用户每次操作文件或执行转换命令。

外部网页 Origin 默认不允许访问。如果本地前端运行在开发端口，可加 `--allow-origin http://localhost:5173`，并继续使用客户端的持久 API token。业务 API 仍需要鉴权；浏览器首页可直接打开，跨源 fetch 或嵌入页面不能领取页面凭据。JSON API 和 MCP stdio 是两个入口；这里的 HTTP API **不是 MCP Streamable HTTP**。

插件可以直接使用提供的 Python 客户端：

```python
from session_bridge.client import BridgeClient

bridge = BridgeClient('.session-bridge/backend/connection.json')

# 先查看最近会话，选中一条，读取它的 session_id 和真实 cwd。
choices = bridge.sessions(scope='recent')

# 第一次绑定使用所选原生会话的真实 cwd，代码保存目录可能与它不同。
task = bridge.bind(
    project='/所选会话返回的cwd',
    source_vendor='codex',
    session_id='选中的Codex会话ID',
)

# 对应总控台的「同步到 Claude」按钮。
job = bridge.switch(task['id'], 'claude', task['revision'])
result = bridge.wait_job(job['id'])
native_id = result['activation']['session_id']

# 后续切回 Codex，用最新任务状态携带的 revision。
task = bridge.get(task['id'])
job = bridge.switch(task['id'], 'codex', task['revision'])
```

`wait_job` 适用于独立前端进程。若在源 Codex 自己的当前模型轮次里调用 MCP，应提交任务后结束本轮；不要一边等待源轮次结束、一边在同一轮里持续轮询。

## HTTP 接口

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/` | 浏览器控制台，自动连接，无需手工填写 token |
| GET | `/health` | 服务状态和版本 |
| POST | `/v1/local/folder-picker` | macOS 原生文件夹选择；可选 initial_directory，返回 path / cancelled；需要鉴权且限本机控制台 Origin |
| GET | `/v1/sessions?scope=recent&vendor=both` | 跨项目列出最近原生会话，识别启动来源对话 |
| GET | `/v1/sessions?project=绝对路径&vendor=both` | 按原生项目归属及已关联历史目录筛选；不匹配的启动来源另放 related_sessions |
| GET | `/v1/sessions/{vendor}/{session_id}/history?project=实际cwd&offset=0&limit=50` | 只读原生会话历史，无需绑定共享任务。双栏附加 `include_tools=true` 查看工具记录 |
| POST | `/v1/conversations` | 绑定项目和一条源会话 |
| GET | `/v1/conversations` | 已绑定任务列表 |
| GET | `/v1/conversations/{id}` | 两端会话 ID、当前助手、revision |
| POST | `/v1/conversations/{id}/unlink` | 解除共享，保留两端原生会话。请求体为 `{}`，可重复提交 |
| GET | `/v1/conversations/{id}/history?offset=0&limit=100` | 当前历史，最多 500 条/页 |
| POST | `/v1/conversations/{id}/switch-jobs` | 推荐：立即返回异步转换任务 |
| GET | `/v1/jobs/{job_id}` | 查询进度和转换结果 |
| POST | `/v1/conversations/{id}/switch` | 同步切换；源必须空闲，可选 dry_run |
| POST | `/v1/projects/relocations` | current_path、previous_path，可选 apply（默认 false）；先预览两端会话数量，再保存目录关联 |
| GET | `/v1/projects/status?project=绝对路径` | 轻量检查已登记项目的当前位置与可用性，供页面恢复焦点时检测目录失效 |
| POST | `/v1/projects/sidebar` | 传入 `project_id` 和布尔值 `hidden`，保存侧栏移除或恢复状态 |
| POST | `/v1/projects/unlink` | current_path、previous_path，解除一个历史目录关联 |
| POST | `/v1/projects/resolve-file` | project、original_path，按已关联根目录映射当前文件位置；不读取文件内容 |
| POST | `/v1/local/reveal-file` | project、original_path；重新校验映射并在 macOS 访达定位现存文件，仅限控制台同源 |
| POST | `/v1/sessions/{vendor}/{session_id}/continuation` | project（当前目录）、original_cwd；只准备新历史分支的终端命令，不执行 |

`serve` / `mcp` 采用按需接力。网页首次点击会依次调用绑定和 `switch-jobs`。读列表、读任务和刷新页面均不触发原生对话写入。旧版持续巡检仅保留为嵌入式 Python API `Backend.start_sync()` 和 `Backend.sync_once()`，普通启动不会调用。

`serve` 默认在 macOS 通过 `codex://threads/<id>` 或 `claude://resume?session=<id>` 打开相应的目标会话，`--cli-only` 使用纯 CLI。MCP 继续通过 `--desktop` 启用 Claude Desktop。两端桌面链接分别使用当前用户的默认 `~/.codex` 和 `~/.claude` 目录。

`POST /v1/conversations/{id}/desktop/open`（同源或持久 token）可再次打开目标，`vendor` 默认为 `claude`。Codex 打开结果在 `codex_desktop`，接力响应在 `activation.desktop`。状态 `requested` 表示链接已交给桌面应用。Claude 的 `desktop` 字段包含 `status`、原生 `session_id`、`link` 和 `message` 等。接力时会按当前账户卡片的 `priorCliSessionIds` 跟随 Desktop 创建的新 CLI 会话，原端点以 `reason=desktop-fork` 记入 `endpoint_history`。

Codex 项目归属结果在 `project_assignment`，接力响应在 `activation.project_assignment`。按工作目录分组的桌面版可将已导入工作副本会话的 Codex 续聊目录设置为主项目，结果中的 `activation.cwd` 和 Codex 端点的 `cwd` 返回这个目录。Claude 端点继续使用绑定的 `project`。

`sync` 记录最近一次成功接力，`last_transfer` 包含来源、目标、原生会话 ID、接续命令、是否原位追加、是否复用和时间。进行中的等待原因或失败细节见 job 状态。各端保存独立的 `baseline_hash`，用于判断当前会话相较上次接力的变化，两个原生格式的哈希可以不同。

- **Codex → Claude** 通过 rollout 字节位置或分页消息前缀确定增量，核对来源条目、目标父链和文件内容后追加到原会话。显式接力遇到已打开且确认空闲的目标时返回 `conversion.reopen_claude=true`，提醒重新打开同一会话以更新缓存。正在生成或状态未知时等待。
- **Claude → Codex** 来源、目标和导入检查点一致，且整份文件可直接导入时优先使用官方追加。原线程没有匹配的检查点、已经往返，或源文件含废弃分支或混合的提问和工具结果时，`codex-native-append` 获取原生线程写入锁，检查目标 ID、文件、格式和历史前缀，在原 rollout 末尾追加界面事件及消息。工具调用和结果使用助手角色，按官方导入器的历史文字格式写入。分页记录由 Codex 重新加载并维护索引，后端回读核对投影后的消息哈希。已占用的目标返回 `target_in_use`，请释放原会话再试。
- **失败保护** 两端都偏离基线或已同步的历史发生改写时返回 `diverged_histories`。追加无法安全完成时保留原绑定，禁止转为整段导入。旧上下文接续任务仍返回 `retired_binding`。
- **自动解绑** 列出或读取共享任务、切换和打开目标时检查原生端点。确认本地会话被删除后，依照手动解绑的规则清理任务、队列和操作收据，保留原生记录和转换归档。发现删除的单条请求返回 `404 binding_removed`，之后访问旧 ID 返回 `404 not_found`。网页可见且空闲时每 5 秒检查一次，有删除时刷新对照列表。Claude 会话迁移、账户切换、归档、过滤和临时不可读都不能单独作为删除依据。
- **Claude 目录校验**：第一次记录的目录须与绑定目录一致。同一个会话中进入工作区的普通子目录仍可导入和追加。发现其他 Git 仓库、worktree 或工作区以外的路径时，接力会停止。

绑定请求：

```json
{
  "project": "/path/to/project",
  "source_vendor": "codex",
  "session_id": "native-thread-id",
  "title": "登录功能"
}
```

切换请求：

```json
{
  "target": "claude",
  "expected_revision": 0,
  "request_id": "每次新操作生成的UUID；网络重试时保持原值"
}
```

异步任务的状态依次为 `queued`、`running`，必要时进入 `waiting-for-source`，最后为 `succeeded` / `failed`。成功结果包含：

```json
{
  "status": "succeeded",
  "result": {
    "status": "switched",
    "conversation": {
      "id": "共享任务ID",
      "active_vendor": "claude",
      "revision": 1,
      "endpoints": {
        "codex": {"session_id": "Codex原生ID"},
        "claude": {"session_id": "Claude原生ID"}
      }
    },
    "activation": {
      "vendor": "claude",
      "session_id": "Claude原生ID",
      "cwd": "/path/to/project",
      "resume_command": ["claude", "--resume", "Claude原生ID"],
      "ui_switched": false
    }
  }
}
```

示例省略了哈希、归档路径和时间等字段，具体以服务实际 JSON 为准。

## 插件接入：MCP stdio

不需要先启动 HTTP 服务。支持 stdio MCP 的客户端可启动以下命令，由 MCP 进程直接复用同一个后端数据库：

```bash
/usr/bin/python3 '/path/to/agent-handoff/bridge_server.py' mcp
```

可合并的连接配置示例在 [mcp-server.example.json](../config/mcp-server.example.json) 和 [codex-mcp.example.toml](../config/codex-mcp.example.toml)。这些是项目中的连接模板，尚未改写你的全局 Codex / Claude 客户端配置，当前聊天中也不会自动增加工具。

可用工具：

| 工具 | 用途 |
| --- | --- |
| `bridge_sessions` | scope=recent 可跨项目发现会话；默认按 project 筛选 |
| `bridge_bind` | 建立共享任务，返回任务 ID 和 revision |
| `bridge_get` | 获取当前绑定 |
| `bridge_history` | 分页读取共享历史 |
| `bridge_switch` | 提交后台双向转换，返回 job ID |
| `bridge_job` | 查询转换进度和结果 |

stdio 入口实现固定的 MCP `2025-06-18` 协议版本及版本协商、初始化、工具列表/调用、结构化结果。依据 [MCP 官方 stdio 传输规范](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports) 和 [生命周期规范](https://modelcontextprotocol.io/specification/2025-06-18/basic/lifecycle)，stdout 只输出协议 JSON，通知不产生响应。未实现 MCP HTTP 传输或客户端 UI 插件包。

## 切换规则

首页默认按项目显示 Codex 和 Claude Code 对话，并显示各助手数量，可切换为单一助手。项目选择器从官方 `project/list`、当前 `codex_home` 的 Desktop 本地项目定义和已发现的 Claude 原项目目录加载文件夹与名称，也可手工输入其他目录。Codex 会话先按 Desktop 显式项目分配及官方 `projectId` 匹配，再按原始 cwd 回退；所以后来移入项目的已有对话也能显示，名称优先使用官方 `name`。Desktop 归属只从 `.codex-global-state.json` 读取，不写入该文件、不跨配置目录或远程 host 取归属。该兼容层失效时返回提示，保留仍可读取的原生项目和目录匹配。

Claude 发现遍历 `claude_home/projects/*/*.jsonl` 的元数据，避免只检查主目录而漏掉单独保存的 worktree 会话。除了 cwd 精确匹配，还识别 `<项目>/.claude/worktrees/<名称>`，并读取 `claude_home` 上一级用户目录下 `Library/Application Support/Claude` / `Claude-3p` 当前账户 Code 卡片的 `originCwd`。卡片须同时匹配 CLI session ID 与 cwd；使用卡片标题和归档状态，不读取其他账户来补齐。返回 `project_root` 和 `is_worktree`，页面标记“独立工作副本”，绑定仍使用 `cwd`。普通子目录、同名邻近项目不会仅凭名称匹配。

网页服务默认在项目列表和最近列表中仅展示当前账户未归档卡片对应的本地会话，响应中的 `claude_desktop_only` 为真。卡片目录为空时列表也为空。使用 `--cli-only` 或没有当前账户的卡片目录时，回退到本地 CLI 列表。已知归档和被替换的旧记录仍会隐藏，磁盘文件保持不变。

同一张卡片以 `cliSessionId` 指定当前分支。`priorCliSessionIds` 中的旧 ID 只有在相同工作目录内唯一指向这张卡片，且没有其他卡片使用该 ID 时，才通过 `prior_session_ids` 返回，供旧任务定位。Claude 用 `forkedFromSessionId` 单独保留的卡片标记为 `is_fork`，页面显示「独立分支」。不按标题合并。读取包含多个会话 ID 的分支时，校验原生文件位置、桌面卡片的继承关系和当前消息父链，无法确认归属时停止读取。

项目模式遍历全部未归档会话的元数据分页，不再默认限制 80 条；最近模式默认最多 80 条，并可额外保留启动来源会话。`CODEX_THREAD_ID` / `CODEX_SESSION_ID` 标记启动本服务的来源对话，该标记不代表跨窗口实时焦点。

列表返回 `cwd`、`is_current`、`updated_at`、`matches_project`、`original_directory_differs`，以及 `current_session`、`related_sessions`、`projects` 和带名称/路径/目录可用性的 `project_choices`。`projects` 只包含 `project_choices` 中的项目路径；会话的原始 cwd、Claude worktree 和无匹配归属的启动来源目录不会自动成为独立项目。页面允许用户通过“打开其他文件夹”明确添加经过检查的目录。无匹配归属的启动来源仍单列在 `related_sessions`，项目页面不将其混入对话列表。后来移入项目的会话标注“原始目录不同”，绑定和转换继续使用真实 cwd；代码文件、原生会话目录和其他项目不会被自动移动或合并。发现阶段允许读取到 Claude 正在追加的 JSONL，实际转换仍严格校验完整性。

- 第一次切换会转换最新可读历史，并记录两端的上下文基线。
- 后续没有新内容时，直接复用已有目标会话，避免每点一次就创建一个副本。
- 每次按请求的目标，从对应任务的另一端读取最新历史。来源有新增时，只追加到绑定的目标会话。
- 只有目标端新增内容时，直接回到该目标，保留它的新内容。
- 两端都新增内容时，返回 `409 diverged_histories`，并保留两条会话。
- 两个客户端同时切换时，`expected_revision` 只允许一个生效。落后的请求返回 `409 stale_revision`。
- 网络断开后重试同一个请求，保持 `request_id` 和请求参数不变。收据与绑定在一个 SQLite 事务中提交，成功的重试不会再次切换。
- 队列和成功结果持久化；进程重启后恢复未结束的任务。文件锁避免 HTTP、Codex MCP、Claude MCP 三个进程重复处理同一任务。等待会话可安全读写最多 5 分钟。

`activation` 是给顶层 App 的目标会话入口。后端已经完成历史转换和路由更新；可在目标会话列表或用返回的终端命令继续。启用 Claude Desktop 时，会额外通过链接打开 Claude 会话。

Codex 的运行中轮次会明确等待。Claude 目前只检查源文件至少 1 秒未更新，并校验读取期间内容稳定；这不能严格证明 Claude 的整轮生成已经结束。桌面列表登记通过 `claude://resume` 已在真实 Desktop 中验证显示与续聊；单次 `to-claude --desktop` 仍直接写卡片，要求 Claude Desktop 已退出。

## 本地验证

```bash
# 包含状态机、并发/重试、异步队列、重启、HTTP/MCP 和原有转换测试
python3 -m unittest discover -s tests -v

# 启用真实 Codex 运行时集成测试；临时目录，不调用模型
SESSION_BRIDGE_INTEGRATION=1 python3 -m unittest discover -s tests -v
```

真实后端集成用隔离的 Codex 和 Claude 原生记录验证 HTTP 接力、官方导入和同一目标追加，并检查重复请求的幂等性。实际 Desktop 和模型续聊需单独验收。

## 左右对照的原生历史读取

侧栏移除状态以总控台的稳定项目 ID 持久化，`project_choices` 和 `project_context` 提供 `sidebar_hidden`。被移除的项目仍可按路径打开，已有共享任务也能继续使用。

项目迁移关联存储在同一 SQLite 数据库的 `project_catalog` / `project_locations` / `project_identities` 中，不修改 Codex / Claude 的原生配置、会话 ID 或聊天正文。`sessions` 返回 `project_context`（稳定 ID、current_path、previous_paths）、`migration_candidates`、`missing_projects`、`requested_project` 和 `recovery_required`，并给会话补充 `current_project_path`、`original_directory_exists`、`current_directory_exists`、`previous_project_paths`。已登记项目的当前目录失效时，先刷新原生项目目录尝试识别新位置；仍不可用则返回完整只读历史和恢复状态，不截断为最近 80 条，也不创建不存在的目录。未登记且无法从原生元数据识别的无效路径仍拒绝。项目筛选覆盖当前和所有已关联历史目录；Claude worktree 仍按各自原项目根目录匹配。按助手和原生 session ID 去重，Codex 显式归属仍优先于 cwd。

`relocations` 默认只预览归组后的两端数量及标题示例，`retained_paths` 包含这次关联将保留的全部历史位置；`apply=true` 才保存。重复移动时，预览同时覆盖旧项目已经关联的更早目录，避免 A→B→C 时漏掉仍记录 A 的对话；`unlink` 可解除历史目录关联。已有原生项目 ID 的根目录后续发生单一有效路径迁移时，自动保留本地身份和历史路径；多有效根、同名项目及会话原始 cwd 差异不会单独触发自动合并。同名失效项目可以作为候选提示，必须经过用户检查与确认。对话原始 cwd 始终用于原生历史校验。Claude 同一个 session 的历史跨已关联项目根目录变化时，仅只读预览接受该变化，转换仍使用严格检查；无关根目录和多个 session ID 仍拒绝。

文件定位只接受当前及历史根目录内的绝对引用，按相对位置映射当前文件；路径穿越和符号链接越出当前根目录会被拒绝。不存在的文件返回缺失状态，不读取文件正文。访达定位重新校验文件存在和同源权限。接续接口核对原生会话归属和目录，再以本机 CLI `--help` 检查分支参数；只返回正确引用路径、配置数据目录的 `shell_command` 和 `executed=false`。后端不执行此命令；实际接续和模型生成由用户在终端运行。Python SDK 提供对应的 `relocate_project`、`unlink_project`、`resolve_project_file`、`continuation` 方法。

原生历史接口仍需要同源页面凭据或持久 API token。`vendor` 只能为 `codex` / `claude`，`session_id` 经过校验，`project` 必须使用所选会话返回的真实 cwd；返回角色、正文、时间、`source_hash`、`total`、`next_offset` 及 `is_running`。默认只返回用户与助手的普通消息，每页 50 条，最多 500 条。读取不会建立共享任务或执行转换。Codex 生成中的轮次可作为只读快照展示，转换仍严格等待源轮次完成。前端分别管理两端选择、分页与请求序号，丢弃切换后才返回的旧响应；分页时历史哈希变化会重新读取，避免把不同快照拼接。

双栏请求使用 `include_tools=true`，Python SDK 对应 `session_history(..., include_tools=True)`。此时 `history.messages` 按原顺序包含 `kind=tool_history` 的只读记录，计入分页和快照哈希。记录保留原角色、时间与 `source_id`。`tool` 提供来源 `source`、工具名 `name`、调用 ID `call_id`、错误标记 `is_error` 和阶段 `phase`。

- `call` 与 `result` 分别用 `text` 展示参数和结果。Claude 同一消息内的正文与工具块按顺序拆开。工具结果即使由 `user` 角色承载，也单独显示为工具卡片。带 Codex 来源标记的导入卡片仍标为 Codex。
- `call_result` 表示 Codex 在同一条目中提供调用和结果，参数在 `text`，结果在 `tool.output`。已经转换为普通文本的历史保持原文。
- 卡片只展示文本，不执行命令或打开文件。共享历史接口和接力转换保持原有行为。

Claude 对照预览允许同一 session ID 在原始工作目录及其子目录之间切换；跨无关目录或多个 session ID 仍拒绝。该只读容错不用于转换。只读原生历史接口的 `project` 必须是会话原始 cwd 的绝对路径，但该目录可以已被移动或删除；仍严格核对 session ID、助手和原始 cwd，不会改写路径或创建目录。已登记项目可在目录失效后只读查看历史；绑定、转换与接续继续要求可用工作目录。
