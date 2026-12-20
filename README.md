# vscode-session-migration

把 VS Code **Agent Host / Copilot CLI** 对话会话从旧工作区目录迁移到新工作区目录的命令行工具（Windows）。

当工作区文件夹被**重命名或移动**（例如 `local.disk-sync-status-1.0.0` → `gqxastg.disk-sync-status-1.0.0`）之后，旧会话在 VS Code 会话列表里会消失或无法恢复：会话数据在多个 SQLite 数据库与文本文件中直接绑定了旧工作区路径，并且多处保存了由该路径派生出的 SHA-256 / SHA-1 哈希。本工具在完全关闭 VS Code 后，把这些位置安全、一致地迁移到新路径。

> 默认只读预演，不写任何文件；加 `--apply` 才会修改，并在修改前逐文件备份、修改后自动校验；出问题可用 `--restore` 回滚。
>
> 关于“剪切还是复制”：会话本体是用户级共享数据（按会话 UUID 存放，只有一份），本工具是**原地改写**其中的工作区路径与派生哈希；随后把轻量索引/缓存条目**复制**进新工作区的 `state.vscdb`。旧工作区存档不删除，但也不会生成第二份会话。

---

## 目录

- [功能特性](#功能特性)
- [环境要求](#环境要求)
- [快速开始](#快速开始)
- [命令行参考](#命令行参考)
- [涉及的数据位置](#涉及的数据位置)
- [迁移原理](#迁移原理)
- [安全机制与备份回滚](#安全机制与备份回滚)
- [自动校验内容](#自动校验内容)
- [兼容性预检与升级适配](#兼容性预检与升级适配)
- [验证记录](#验证记录)
- [目录结构](#目录结构)
- [限制与注意事项](#限制与注意事项)
- [常见问题](#常见问题)

---

## 功能特性

- **一条流程完成**：发现会话 → 预演 → 执行 → 校验 → （必要时）回滚。
- **安全优先**：
  - 默认预演（只读，打印将要做哪些修改）；
  - 执行前检查 VS Code / `copilot-runtime` 是否仍在运行，运行中拒绝执行；
  - 修改前逐文件完整备份（含 `-wal`/`-shm`/`-journal`），并生成 `manifest.json`；
  - 所有数据库修改在事务内完成，结束后自动校验，失败给出明确提示；
  - 不改动旧工作区的存档、其他会话、无关文件，也不改 `file_edits` 中被编辑文件的历史快照内容；
  - 备份清单记录当前格式基线与所有修改后哈希，`--restore` 恢复前会核对文件是否在迁移后又被修改过。
- **格式兼容性预检（`--doctor`）**：只读比对 VS Code 版本与存储格式指纹、用真实数据重算哈希/投影做自检、扫描可能未覆盖的路径残留位置。VS Code 升级后先跑一次即可判断工具是否仍适配。
- **自动处理派生哈希**：`sessions_v2.payload_hash`、`metadata.sessionStorageCatalogHash`、
  `catalog_sync_snapshot.acknowledged_hash`、`workingDirectoryScopeIds` 等全部按 VS Code 的算法重算。
- **自动处理派生哈希**：`sessions_v2.payload_hash`、`metadata.sessionStorageCatalogHash`、
  `catalog_sync_snapshot.acknowledged_hash`、`workingDirectoryScopeIds` 等全部按 VS Code 的算法重算。
- **覆盖完整会话数据**：包括 Agent Host 会话目录、会话内容库、Copilot SDK 事件流（含**用户输入**）、
  Copilot CLI 会话库与全文索引、全局会话缓存，以及目标工作区的索引/缓存登记。
- **两种指定方式**：`--session` 可传 VS Code 会话 ID 或 Copilot SDK 会话 ID（自动互查），也可用 `--all-sessions` 全量迁移。
- **幂等**：重复执行不会重复插入或破坏数据。
- **零第三方依赖**：只用 Python 标准库。

---

## 环境要求

| 项目 | 要求 |
|---|---|
| 操作系统 | Windows（当前版本按 Windows 的 VS Code 数据布局与进程检测实现） |
| Python | 3.8+（开发时使用 3.10.7；仅使用标准库：`sqlite3`、`pathlib`、`hashlib` 等） |
| VS Code | 使用 Agent Host 的本地会话（Local Agent Host / Copilot CLI，`copilotcli` provider）。在 VS Code 1.151.x 上验证通过 |
| 运行方式 | `--apply` / `--restore` 必须在**完全关闭 VS Code 之后**、于外部 PowerShell 或 cmd 中运行（VS Code 内置终端会随之关闭，不能用来关掉自身） |

> 会话数据目录默认按 `%APPDATA%\Code\...`、`%USERPROFILE%\.copilot\...` 解析（Copilot 目录支持 `COPILOT_HOME` 环境变量）。
> 如安装位置不同，可用 `--code-user-dir`、`--agent-session-data-dir`、`--copilot-home` 覆盖。

---

## 快速开始

```powershell
cd C:\Users\<用户名>\Documents\vscode-session-migration

# 0) 只读：格式兼容性预检（可选；VS Code 升级后建议先跑）
python migrate_vscode_session.py --doctor `
  --from "C:\Users\<用户名>\.vscode\extensions\old.name-1.0.0" `
  --to   "C:\Users\<用户名>\.vscode\extensions\new.name-1.0.0"

# 1) 只读：查看旧工作区下有哪些会话
python migrate_vscode_session.py --list-sessions `
  --from "C:\Users\<用户名>\.vscode\extensions\old.name-1.0.0" `
  --to   "C:\Users\<用户名>\.vscode\extensions\new.name-1.0.0"

# 2) 只读：预演（打印将要修改的文件与统计，不写任何文件）
python migrate_vscode_session.py `
  --from "C:\Users\<用户名>\.vscode\extensions\old.name-1.0.0" `
  --to   "C:\Users\<用户名>\.vscode\extensions\new.name-1.0.0" `
  --session 3dd84383-ea47-45ed-b5dd-257b48f6881e

# 3) 关闭所有 VS Code 窗口后，在外部 PowerShell / cmd 中执行
python migrate_vscode_session.py `
  --from "C:\Users\<用户名>\.vscode\extensions\old.name-1.0.0" `
  --to   "C:\Users\<用户名>\.vscode\extensions\new.name-1.0.0" `
  --session 3dd84383-ea47-45ed-b5dd-257b48f6881e --apply

# 4) 之后可随时只读校验
python migrate_vscode_session.py --verify `
  --from "C:\Users\<用户名>\.vscode\extensions\old.name-1.0.0" `
  --to   "C:\Users\<用户名>\.vscode\extensions\new.name-1.0.0" `
  --session 3dd84383-ea47-45ed-b5dd-257b48f6881e

# 5) 如需回滚（路径见 --apply 输出的“备份目录”）
python migrate_vscode_session.py --restore "C:\Users\<用户名>\Documents\vscode-session-migration\backups\20261220-100652_3dd84383"
```

执行成功后重新打开 VS Code 的新工作区：会话应出现在会话列表中，打开后按新路径恢复（可继续对话）。

---

## 命令行参考

```
python migrate_vscode_session.py [选项]
```

### 选项

| 选项 | 说明 |
|---|---|
| `--from OLD_FOLDER` | 旧工作区文件夹（本地路径或 `file:///` URI）。除 `--restore` 外必填；`--doctor` 中可选（提供时才做残留扫描） |
| `--to NEW_FOLDER` | 新工作区文件夹（本地路径或 `file:///` URI）。除 `--restore` 外必填；`--doctor` 中可选（提供时检查目标工作区） |
| `--session ID` | 要迁移的会话 ID：VS Code 会话 UUID 或 Copilot SDK 会话 UUID，可重复指定（`--doctor` 中用于限定自检范围） |
| `--all-sessions` | 自动发现并迁移旧工作区下的全部会话 |
| `--list-sessions` | 只列出旧工作区相关会话（只读） |
| `--doctor` | 只读格式兼容性预检：版本/结构指纹 + 哈希自检 + 残留扫描；可单独运行，也可加 `--from [--to]` 启用残留扫描 |
| `--apply` | 真正执行修改（默认只做预演，不写任何文件） |
| `--verify` | 只读校验迁移结果（通过返回 0，有失败返回 1） |
| `--restore BACKUP_DIR` | 从备份目录回滚（只需该参数，不需要 `--from`/`--to`；恢复前核对文件是否在迁移后又被改动） |
| `--force` | 跳过“VS Code 是否仍在运行”的检查；`--restore` 时也跳过“文件已被再次修改”的防呆检查（危险，不推荐） |
| `--verbose` | 打印更多细节（如逐个键的替换情况） |
| `--code-user-dir DIR` | 覆盖 VS Code 用户数据目录，默认 `%APPDATA%\Code\User` |
| `--agent-session-data-dir DIR` | 覆盖 `agentSessionData` 目录，默认 `<code-user-dir 的上一级>\agentSessionData` |
| `--copilot-home DIR` | 覆盖 Copilot 主目录，默认 `%COPILOT_HOME%` 或 `%USERPROFILE%\.copilot` |
| `--backup-root DIR` | 覆盖备份根目录，默认 `<脚本所在目录>\backups` |

补充行为：

- 同时未给 `--session` 与 `--all-sessions` 时，脚本会列出发现到的会话并以退出码 2 结束，提示你指定会话。
- `--from` / `--to` 支持直接粘贴 `file:///...` 形式的 URI（会自动解码与规范化）。
- 路径为同一父目录下的文件夹改名时使用“目录改名”替换模式；父目录也变化时自动切换为“完整路径多种写法”替换。

### 常用示例

```powershell
# 列出旧工作区所有会话（只读）
python migrate_vscode_session.py --list-sessions --from "<旧>" --to "<新>"

# 迁移单个会话（支持传 SDK 会话 ID）
python migrate_vscode_session.py --from "<旧>" --to "<新>" --session 0a3cb716-b5f1-44de-8874-ef4d15fcc969

# 迁移旧工作区下全部会话
python migrate_vscode_session.py --from "<旧>" --to "<新>" --all-sessions --apply

# 预演时查看每个键的替换明细
python migrate_vscode_session.py --from "<旧>" --to "<新>" --session <ID> --verbose

# VS Code 升级后做兼容性预检（只读；不带 --from 时只做指纹与哈希自检）
python migrate_vscode_session.py --doctor --from "<旧>" --to "<新>"
python migrate_vscode_session.py --doctor --session <ID>
```

### 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 成功（列出会话 / 预演完成 / 执行并校验通过 / 校验通过 / `--doctor` 全部通过或仅有提示 / 回滚完成） |
| `1` | 被拒绝执行（如检测到 VS Code 仍在运行）、无法解析 `--session` 指定的会话 ID、替换后 JSON 校验失败、校验未通过、`--doctor` 存在需复核/失败项、`--restore` 因文件已被再次修改而拒绝，或回滚失败 |
| `2` | 未指定会话（未给 `--session` 且未加 `--all-sessions`）、没有可迁移的会话，或命令行参数错误 |

---

## 涉及的数据位置

所有数据都在当前用户目录下，不涉及网络。下表列出工具会读取/修改的位置（`<sid>` 为 VS Code 会话 ID，`<sdk>` 为 Copilot SDK 会话 ID）：

| # | 位置 | 作用 | 是否修改 |
|---|---|---|---|
| 1 | `%APPDATA%\Code\User\globalStorage\agent-host.db` | Agent Host 会话目录 | ✅ 修改会话相关行 |
| 2 | `%APPDATA%\Code\User\globalStorage\state.vscdb` | 全局状态库 | ✅ 修改 `localAgentHost.cachedSessions.v5` |
| 3 | `%APPDATA%\Code\agentSessionData\<sid>\session.db` | 会话内容（turns、响应 parts、文件改动记录等） | ✅ 修改会话元数据、路径及历史文本 |
| 4 | `%APPDATA%\Code\agentSessionData\default-<base64>\session.db` | 会话 ↔ SDK 会话 ID 映射 | ❌ 仅读取（不含路径） |
| 5 | `%APPDATA%\Code\User\workspaceStorage\<目标工作区哈希>\state.vscdb` | 目标工作区索引/缓存 | ✅ 登记会话条目 |
| 6 | `%APPDATA%\Code\User\workspaceStorage\<无 workspace.json 的目录>\state.vscdb` | 空窗口会话缓存 | ✅ 替换其中的旧路径 |
| 7 | `%USERPROFILE%\.copilot\session-state\<sdk>\workspace.yaml`、`events.jsonl` | Copilot SDK/CLI 会话状态与完整事件流 | ✅ 文本替换 |
| 8 | `%USERPROFILE%\.copilot\session-store.db` | Copilot CLI 会话库（含全文索引） | ✅ 修改该 SDK 会话的数据 |
| — | `%APPDATA%\Code\User\workspaceStorage\<旧工作区哈希>\*` | 旧工作区存档 | ❌ 只读（用于复制会话索引/缓存条目） |

### 关于“用户输入在哪里”

`agentSessionData\<sid>\session.db` 的 `assistant_response_parts` 只保存模型输出（`reasoning` / `toolCall` / `markdown`）。
用户的原始输入保存在：

- `%USERPROFILE%\.copilot\session-state\<sdk>\events.jsonl` 中的 `user.message` 事件（原始内容与 `transformedContent`）；
- `%USERPROFILE%\.copilot\session-store.db` 的 `turns.user_message` 列。

这两处都在本工具的迁移范围内，迁移后历史对话中的用户消息、助手回复、工具调用记录都完整保留。

### 各位置的具体修改内容

#### 1. `globalStorage\agent-host.db`

- `sessions_v2`：`payload` 中所有旧路径替换为新路径（`project.uri`、`project.displayName`、
  `workingDirectories`、`_meta.githubData` 等）；`payload` 重新序列化为**规范 JSON**（键排序、无多余空白、UTF-8），
  并重算 `payload_hash = sha256(payload)`。`session_generation`、`source_revision`、`payload_version` 保持不变。
- `session_state_values`：替换该会话所有值与路径相关的行（`copilot.project.uri`、`copilot.project.displayName`、
  `copilot.customizationDirectory`、`configValues` 等）。
- `session_folder_state`：替换 `folder_key`（如 `github` 类型的目录键为工作区 URI）。
- `metadata`：
  - `sessionStateLegacyMirror:<uri>`：替换其中旧路径；
  - `sessionStorageCatalogHash:<uri>`：更新为 `[runtimeHash, storageHash]`（见[迁移原理](#迁移原理)）。
- `chats_v2`、`session_chat_state`、`session_chat_catalogs`、`session_state` 行本身不含路径，不需要修改
  （其中 `chats_v2.provider_data` 保存着 `sdkSessionId`，用于解析会话 ID 映射）。

#### 2. `globalStorage\state.vscdb`

只修改 `ItemTable` 中的 `localAgentHost.cachedSessions.v5`（JSON 数组）中 `session == "ahp-session:/<sid>"` 的条目：

- `workingDirectory`、`project.uri`、`project.displayName` 替换为新路径/新目录名；
- `githubData` 的键替换为新路径 URI（保持原有的路径大小写风格）；
- `workingDirectoryKeys`：重新生成为 `新 URI → 比较键`；
- `workingDirectoryScopeIds`：按 VS Code 算法重新计算哈希；
- 其余字段（`session`、`chats`、`changes`、`timing`、`status` 等）保持不变。

#### 3. `agentSessionData\<sid>\session.db`

- `session_metadata`（`turn_id IS NULL` 的全局键）：替换其中所有旧路径
  （如 `copilot.project.uri`、`copilot.project.displayName`、`copilot.workingDirectory`、`copilot.workingDirectories`、
  `copilot.customizationDirectory`、`agentHost.githubData`、`configValues`）；
  并把 `sessionStorageCatalogHash` 更新为与 `agent-host.db` 一致的 `[runtimeHash, storageHash]`。
- `catalog_sync_snapshot`（`singleton_id = 1`）：把 `acknowledged_hash` 更新为新的 `storageHash`
  （仅当 `pending_hash IS NULL`；`session_generation` / `source_revision` / `projection_version` 不变）。
- `file_edits`：只替换 `file_path`（以及存在时的 `original_path`）；
  **不修改** `before_content` / `after_content`（被编辑文件的历史快照内容保持原样）。
- `assistant_response_parts`：替换助手历史回复文本（`parts`）中的旧目录名（如文件链接），
  替换后校验仍为合法 JSON。
- `turns` 表只有 `id` / `event_id` / `checkpoint_ref`，不含路径。

#### 4. `agentSessionData\default-<base64>\session.db`

目录名是 `copilotcli:/<sid>` 的 base64（URL 安全变体等价），内含 `agentHost.chatProviderData = {"sdkSessionId": "..."}`。
此文件用于解析 VS Code 会话 ID ↔ SDK 会话 ID，不含路径，**只读不改**。

#### 5. 目标工作区的 `state.vscdb`

通过 `workspaceStorage\*\workspace.json` 中的 `folder` URI 定位新工作区的存储目录，修改其中：

- `chat.ChatSessionStore.index`：登记会话条目。优先从旧工作区（只读）中复制对应条目；
  旧工作区找不到时按会话元数据合成。目标工作区已有该条目则跳过。
- `agentSessions.model.cache`：登记会话缓存条目。优先复制旧工作区条目并改写其中的
  `workingDirectoryPath` / `projectPath`（转为反斜杠路径）；否则合成条目。插入到列表首位；已存在则跳过。

#### 6. 空窗口的 `workspaceStorage` 缓存

没有 `workspace.json` 的 `workspaceStorage\<id>\state.vscdb` 属于空窗口（Sessions 窗口等）。
若其 `agentSessions.model.cache` 中含有该会话且带旧路径，则替换为新路径。

#### 7. Copilot SDK 会话状态（`~\.copilot\session-state\<sdk>\`）

- `workspace.yaml`：替换 `cwd`、`git_root` 等字段中的旧路径（纯文本替换）。
- `events.jsonl`：按 UTF-8 整文件替换旧目录名（测试样例中共 1612 处），替换后逐行校验仍为合法 JSON 才写回。

#### 8. Copilot CLI 会话库（`~\.copilot\session-store.db`）

只修改 `session_id = <sdk>` 的相关数据：

- `sessions.cwd`；
- `turns.user_message`、`turns.assistant_response`；
- `session_files.file_path`；
- `search_index`（FTS5 全文索引）的 `content`。替换后执行 FTS 的 `integrity-check`。

提交后会把 WAL 合并回主库（`PRAGMA wal_checkpoint(TRUNCATE)`），避免旧 WAL 被重放。

---

## 迁移原理

### 1. 会话 ID 解析

VS Code 会话（`agentSessionData\<sid>`，`ahp-session:/<sid>`）与 Copilot SDK 会话
（`session-state\<sdk>`，以及 `session-store.db` 中的 `sessions.id`）通过 `sdkSessionId` 关联：

```text
VS Code 会话 <sid>
  ├─ agent-host.db → chats_v2.provider_data.sdkSessionId
  ├─ agentSessionData\<sid>\session.db → session_metadata.defaultChatProviderData.sdkSessionId
  └─ agentSessionData\default-<base64>\session.db → agentHost.chatProviderData.sdkSessionId
        ↘
        Copilot SDK 会话 <sdk>
          ├─ ~/.copilot/session-state/<sdk>/{workspace.yaml, events.jsonl}
          └─ ~/.copilot/session-store.db（sessions / turns / session_files / search_index）
```

`--session` 可以传其中任意一种 UUID，脚本会自动在两者间互查（也支持反向从 SDK ID 找到 VS Code 会话 ID）。
`--list-sessions` / `--all-sessions` 的发现来源包括：`agentSessionData` 中的元数据、
`agent-host.db` 的 `sessions_v2.payload`、`session-store.db` 的 `sessions.cwd`、`session-state` 的 `workspace.yaml`。

### 2. 路径替换策略

| 场景 | 模式 | 做法 |
|---|---|---|
| 同一父目录下文件夹改名（如 `...\extensions\old-1.0.0` → `...\extensions\new-1.0.0`） | 目录改名 | 直接替换文件夹名。由于所有写法都包含该文件夹名，可同时覆盖：原生反斜杠路径、JSON 双重转义路径、正斜杠路径、`file:///` 百分号编码 URI、大小写差异路径 |
| 父目录也变化（真正“移动”） | 完整路径 | 枚举常见写法分别替换：反斜杠路径（含盘符小写变体）、正斜杠路径、`file:///` URI（常规与路径小写变体） |

替换只发生在**该会话自身的数据**中；例如 `configValues` 中用户授权的 Edit 路径、日志中的工作区路径等都会同步到新目录。

### 3. 派生哈希的重算

这些哈希一旦与新路径不一致，Agent Host 会把会话判为失效、冲突或需要重放，所以必须同步更新：

| 位置 | 字段 | 计算方式 |
|---|---|---|
| `agent-host.db` → `sessions_v2` | `payload_hash` | `sha256(payload)`，`payload` 为规范 JSON（键排序、无空白、UTF-8） |
| `agent-host.db` → `metadata`、`session.db` → `session_metadata` | `sessionStorageCatalogHash` | JSON 数组 `[runtimeHash, storageHash]`：`storageHash` 即 `payload_hash`；`runtimeHash` 为把 `payload` 中的 chat 存储 URI（`ahp-chat://default/<base64>`）替换为其运行时 URI（`ahp-chat:/<uuid>`，来自 `agent-host.db` metadata 的 `chatStorageIdentity:*`）后的 `sha256` |
| `session.db` → `catalog_sync_snapshot` | `acknowledged_hash` | 置为 `storageHash`（`pending_hash` 为空时），使本地回执与中央目录一致、被视为“已确认” |
| `state.vscdb` → `cachedSessions` | `workingDirectoryScopeIds` | 值为 `sha1(JSON.stringify(排序去重后的小写比较键数组))`，复现 VS Code 内部实现（比较键为小写路径的 `file:///` URI） |
| `state.vscdb` → `cachedSessions` | `workingDirectoryKeys` | 重建为 `{ 原始 URI: 小写比较键 }` |

> 首次用新版 VS Code 打开迁移后的会话时，Agent Host 可能会根据自己的运行状态重新投影一次
> （`source_revision` 递增、`payload_hash` 更新为新值）。这是正常的自动同步行为，不是迁移出错。

### 4. 会话登记到目标工作区

Agent Host 的会话列表与编辑器索引依赖工作区级 `state.vscdb` 中的 `chat.ChatSessionStore.index`
与 `agentSessions.model.cache`。本工具从旧工作区（只读）复制这两处的会话条目并改写路径，
使目标工作区在启动时就能列出并打开该会话。即使旧工作区存档已被清理，也会按会话元数据自动合成条目。

### 5. 数据关联示意

```mermaid
flowchart LR
    subgraph Old["旧工作区（只读参与）"]
        OWS["workspaceStorage/旧哈希/state.vscdb<br/>会话索引与缓存条目"]
    end

    subgraph S["会话自身数据（被修改）"]
        AH["globalStorage/agent-host.db<br/>sessions_v2 / state / folder / metadata"]
        SD["agentSessionData/&lt;sid&gt;/session.db<br/>metadata / file_edits / parts / snapshot"]
        CS["~/.copilot/session-state/&lt;sdk&gt;/<br/>workspace.yaml + events.jsonl"]
        DB["~/.copilot/session-store.db<br/>sessions / turns / files / FTS"]
        GS["globalStorage/state.vscdb<br/>cachedSessions.v5"]
    end

    subgraph New["目标工作区（登记）"]
        NWS["workspaceStorage/新哈希/state.vscdb<br/>ChatSessionStore.index + model.cache"]
    end

    OWS -. 复制条目 .-> NWS
    AH <-->|"sdkSessionId / chat 存储 URI"| SD
    SD <-->|"sdkSessionId"| CS
    CS <-->|"session id"| DB
    AH --- GS
    AH --- NWS
```

---

## 安全机制与备份回滚

### 默认预演

不带 `--apply` 时脚本**只读**：打开数据库使用 SQLite 只读 URI（`mode=ro`），不写任何文件，只打印每个待修改位置及统计数量。

### 运行检查

`--apply` / `--restore` 开始前通过 `tasklist` 检查是否存在 `Code.exe`、`copilot-runtime.exe`、`Code - Insiders.exe`。
如果仍在运行则拒绝执行并提示先完全关闭 VS Code（包括所有窗口与后台进程）。
`--force` 可跳过该检查，但运行中的进程可能覆盖修改，强烈不建议。

### 备份与 manifest

执行前逐文件备份到 `<backup-root>\<YYYYMMDD-HHMMSS>_<会话ID前8位>\`（默认 `backups\` 在脚本目录下，已加入 `.gitignore`）：

- 每个文件连同其 `-wal` / `-shm` / `-journal` 附属文件一起复制；
- 生成 `manifest.json`（当前 `manifest_version = 2`），记录：
  - `source_workspace`、`target_workspace`、`sessions`；
  - `environment`：工具版本、Python/平台、检测到的 VS Code 版本与 commit、当前 `FORMAT_PROFILE` 基线、
    实际格式标记（各库 `user_version` / `schema_version`、`payload_version`、`projection_version`、`cachedSessions` key）
    以及 Copilot 运行时版本；
  - 每个备份文件的 `original`（原路径）、`backup`（备份文件名）、`size`、`sha256`（修改前）、
    `changes`（改动摘要）、`sha256_after`（修改后；所有被备份的主文件都会记录）。

示例结构：

```json
{
  "tool": "migrate_vscode_session.py",
  "manifest_version": 2,
  "version": "1.1",
  "created_at": "2026-12-20T12:05:18",
  "source_workspace": "C:\\Users\\...\\old.name-1.0.0",
  "target_workspace": "C:\\Users\\...\\new.name-1.0.0",
  "sessions": [{"session_id": "3dd84383-...", "sdk_session_id": "0a3cb716-...", "title": "..."}],
  "environment": {
    "python": "3.10.7",
    "platform": "win32",
    "vscode": {"version": "1.151.1", "commit": "...", "source": "...\\package.json"},
    "format_profile": {"name": "VS Code 1.151.x / Agent Host (copilotcli)", "agent_host_db_user_version": 22, "...": "..."},
    "format_markers": {
      "agent_host_db_user_version": 22,
      "session_db_user_versions": {"3dd84383-...": 20},
      "session_store_schema_version": 11,
      "payload_versions": [2],
      "projection_versions": [2],
      "cached_sessions_keys": ["localAgentHost.cachedSessions.v5"]
    },
    "copilot_versions": {"0a3cb716-...": "1.0.125-1.unstable..."}
  },
  "files": [
    {
      "original": "C:\\Users\\...\\globalStorage\\agent-host.db",
      "backup": "0001_agent-host.db",
      "size": 503808,
      "sha256": "...",
      "sha256_after": "...",
      "changes": ["sessions_v2/state/folder/metadata 路径迁移"]
    }
  ]
}
```

### 事务与一致性

- 每个 SQLite 数据库的修改在单个连接/事务内完成，提交后执行 `PRAGMA wal_checkpoint(TRUNCATE)`；
- 文本文件（`workspace.yaml`、`events.jsonl`）在内存中替换并校验（`events.jsonl` 逐行 JSON 合法）后写回；
- `--apply` 完成后立即执行 `--verify` 的全部检查，任何一项失败都会输出失败清单并返回退出码 1，提示可用 `--restore` 回滚。

### 回滚

```powershell
python migrate_vscode_session.py --restore "<备份目录>"
```

- **恢复前防呆**：逐个核对当前文件的 `sha256` 是否等于清单中的 `sha256_after`（迁移后状态）或 `sha256`（已是原始状态）。
  如果两者都不匹配（例如迁移后继续对话、VS Code 升级后重写了数据库），说明文件已被再次修改，
  默认**中止并列出这些文件**（不改动任何文件）；确认要用旧备份覆盖时才能加 `--force`。
  旧版（v1.0，`manifest_version = 1`）清单中个别文件没有 `sha256_after`，脚本会给出提示后按兼容策略继续。
- 输出清单中记录的备份时间、VS Code 版本；
- 先删除将被还原的数据库的 `-wal` / `-shm` / `-journal`（避免回滚后旧 WAL 被重放）；
- 按 `manifest.json` 把每个文件复制回原路径，并核对 `sha256` 与修改前一致；
- 不删除备份目录本身，便于重复回滚或留档。
- 注意：备份是**当时版本格式**的副本；如 VS Code 已升级并改变了存储格式，即使使用 `--force` 回滚也可能无法被新版正确读取。

---

## 自动校验内容

`--verify`（以及 `--apply` 结束时）会针对每个会话执行 50+ 项只读检查，包括但不限于：

**`agent-host.db`**
- `sessions_v2` 存在该会话；`payload_hash == sha256(payload)`；`payload` 为规范 JSON；
- `project.uri`、`project.displayName`、`workingDirectories`、`_meta.githubData` 指向新路径且不含旧路径；
- `metadata.sessionStorageCatalogHash == [runtimeHash, storageHash]`；`sessionStateLegacyMirror` 为合法 JSON 且无旧路径；
- `session_state_values` 全部无旧路径且项目相关键指向新路径；
- `session_folder_state` 无旧路径且 `github` 类型的目录键为新 URI；
- `chats_v2` 仍存在且无旧路径。

**`agentSessionData\<sid>\session.db`**
- `PRAGMA integrity_check` 为 `ok`；
- `session_metadata` 各键指向新路径且无旧路径；
- `sessionStorageCatalogHash` 与 `agent-host.db` 一致；`catalog_sync_snapshot` 已确认且无 pending；
- `file_edits.file_path` 无旧路径且已指向新路径；`assistant_response_parts` 无旧路径且均为合法 JSON。

**Copilot SDK 侧**
- `workspace.yaml` 无旧路径且 `cwd` / `git_root` 指向新路径；
- `events.jsonl` 无旧路径、已替换为新路径、每行均为合法 JSON；
- `session-store.db` `integrity_check` 为 `ok`；`sessions.cwd` 为新路径；该会话在 `turns` / `session_files` / `search_index` 中无旧路径。

**缓存与目标工作区**
- 全局 `cachedSessions` 中条目存在且路径指向新路径，`workingDirectoryScopeIds` 哈希与重算结果一致；
- 目标工作区 `chat.ChatSessionStore.index` 与 `agentSessions.model.cache` 已包含会话条目且路径正确；
- 空窗口缓存中无残留旧路径。

---

## 兼容性预检与升级适配

VS Code / Agent Host 的存储格式会随版本演进（新增表、列、元数据键，或升级 `payload_version` / 哈希算法）。
本工具把验证过的基线集中写在脚本顶部的 `FORMAT_PROFILE` 及相关表定义里，并提供只读的 `--doctor` 来尽早发现差异。

### `--doctor` 检查内容

```powershell
python migrate_vscode_session.py --doctor --from "<旧>" --to "<新>"            # 检查全部会话并做残留扫描
python migrate_vscode_session.py --doctor --session <ID>                       # 只检查指定会话
python migrate_vscode_session.py --doctor                                      # 只做指纹与哈希自检（跳过残留扫描）
```

`--doctor` 纯只读，分 5 部分输出：

| 部分 | 检查内容 |
|---|---|
| `[1/5] 环境与数据目录` | 检测 VS Code 版本（自动从安装目录/`code` 命令解析）是否在验证基线内；各数据目录/文件是否存在 |
| `[2/5] 格式指纹` | `agent-host.db` / `session.db` 的 `PRAGMA user_version`、`session-store.db` 的 `schema_version`、`sessions_v2.payload_version`、`catalog_sync_snapshot.projection_version`、必需表/列是否齐全、`cachedSessions` key 是否仍为已知版本（发现 `.v6` 等新 key 会提示）；出现未登记的表会给出提示 |
| `[3/5] 会话数据库结构` | 自检范围内每个会话的 `session.db` 的 `user_version`、必需表/列、`projection_version` |
| `[4/5] 哈希与投影自检` | 用**现有数据重算并比对**：`payload` 规范 JSON、`payload_hash == sha256(payload)`、`sessionStorageCatalogHash` 的 storage/runtime 哈希、`session.db` 的目录回执与 `catalog_sync_snapshot.acknowledged_hash`、`cachedSessions` 的 `workingDirectoryScopeIds`（SHA-1）与 `workingDirectoryKeys`、`events.jsonl` 首条事件格式与 Copilot 版本 |
| `[5/5] 残留扫描` | 仅当提供 `--from` 时执行：扫描会话相关存储（三个库的全部表列、`state.vscdb` 所有 key、`session-state` 目录文件）中旧目录名的出现位置，分为 **已覆盖 / 已忽略 / 未识别** 三类；出现“未识别”即代表新版可能新增了未适配的路径存放位置 |

输出标签与退出码：

- `[ OK ]` 通过；`[提示]` 信息（不影响退出码，如旧会话缺少 `chatStorageIdentity` 映射、部分会话没有 `events.jsonl`）；
- `[复核]` 与验证基线不一致、需要确认（如版本号变化、发现新版缓存 key、残留扫描出现未识别位置）；
- `[失败]` 预期结构/哈希不成立（如缺少必需表列、`payload_hash` 不匹配）；
- 退出码：`0` 仅当没有 `[复核]` 和 `[失败]`；否则为 `1`。

### 兼容性基线（工具 v1.1 验证）

| 项目 | 基线值 |
|---|---|
| VS Code 版本（实测） | 1.151.1（`FORMAT_PROFILE["validated_vscode"] = "1.151."`） |
| Copilot 运行时 | Agent Host bundled `copilotcli`（实测 `1.0.125-1.unstable...`） |
| `globalStorage\agent-host.db` `PRAGMA user_version` | `22` |
| `agentSessionData\<sid>\session.db` `PRAGMA user_version` | `20` |
| `~/.copilot/session-store.db` `schema_version` | `11` |
| `sessions_v2.payload_version` | `2` |
| `catalog_sync_snapshot.projection_version` | `2` |
| 全局会话缓存 key | `localAgentHost.cachedSessions.v5` |
| 工作区索引/缓存 key | `chat.ChatSessionStore.index`、`agentSessions.model.cache` |
| 哈希算法 | `payload_hash = sha256(规范 JSON)`；`sessionStorageCatalogHash = [runtimeHash, storageHash]`；`workingDirectoryScopeIds = sha1(JSON.stringify(排序去重的小写比较键))` |

> 以上数值由 `--doctor` 自动比对。它记录的是“已验证基线”，版本号变化时 `--doctor` 会要求复核。

### VS Code 升级后跟进清单

1. **先跑预检（只读）**：`python migrate_vscode_session.py --doctor --from "<旧>" --to "<新>"`。
   查看 `[复核]` / `[失败]` 项；如果只想检查某个会话，可加 `--session <ID>`。
2. **对照差异定位新版实现**：
   - 若报告 schema / 版本号变化，查看 VS Code 安装目录 `resources/app/out/vs/platform/agentHost/node/agentHostMain.js`
     中相关实现（搜索 `catalog_sync_snapshot`、`sessionStorageCatalogHash`、`workingDirectoryScopeIds`、`sessions_v2`、`payload_hash`、
     `localAgentHost.cachedSessions`），确认是否有新增字段、哈希算法或 key 变化。
   - `--doctor` 的 `[提示] 出现未登记的表` 与残留扫描的 `[未识别]` 位置，逐一判断是否是新的**路径绑定**位置
     （区分“对话内容 / UI 状态”与“需要替换的绑定路径”）。
3. **更新工具**：
   - 更新脚本顶部的 `FORMAT_PROFILE`、`*_REQUIRED_SCHEMA`、`*_KNOWN_TABLES`（以及必要的 `patch_*` / `verify_migration`）；
   - 新增的已确认“内容 / UI 状态”位置加入残留扫描的已忽略分类，新绑定位置加入 `patch_*` 与 `verify_migration`；
   - 同步更新本 README 的兼容性基线表与验证记录。
4. **沙箱验证**：复制数据（`--code-user-dir`、`--copilot-home`、`--backup-root` 指向沙箱）依次执行
   `--doctor` → `--apply --force` → `--verify` → `--doctor`（迁移后应无残留旧路径、无未识别项）→ `--restore`（含防呆测试）。
5. **真实实例验证**：以独立 `--user-data-dir` 与 `COPILOT_HOME` 启动真实 VS Code 打开新工作区，查看
   `agenthost.log` 是否按新路径成功 `resume`（`SDK resumeSession settled: ... outcome=success` / `Restored session ... with N turns`）。
6. **保留旧基线信息**：升级工具时可在 `FORMAT_PROFILE` 旁保留旧版本基线（或记录在本 README 的变更记录中），便于支持旧数据回滚。

---

## 验证记录

开发时在**隔离的副本沙箱**中完成了完整验证（通过 `--code-user-dir`、`--copilot-home`、`--backup-root` 指向沙箱，真实用户数据保持不变）：

1. **预演**：统计结果与人工清点一致（如 `events.jsonl` 1612 处、`session.db` 元数据 7 个键、`file_edits` 37/49 行等）。
2. **执行 + 校验**：`--apply` 后自动校验 **54/54 项通过**。
3. **幂等性**：再次 `--apply`，所有位置均为 0 处改动，已有索引条目自动跳过，校验仍全部通过。
4. **回滚**：`--restore` 后 14/14 个备份文件恢复并通过 sha256 核对，预演统计回到迁移前状态。
5. **真实 VS Code 实例测试**：以独立 `--user-data-dir` 与 `COPILOT_HOME` 启动真实 VS Code 打开新工作区，Agent Host 日志显示：
   - 会话出现在会话列表/索引中；
   - 打开会话后依次出现
     `Preparing SDK session: kind=resume …` → `Wiring 3 BYOK model(s) …` →
     `SDK resumeSession settled: … outcome=success` → `Resumed chat backing …` →
     `Restored session … with 4 turns`；
   - 不再出现迁移前“工作目录不存在，回退到磁盘历史”的警告。
6. **实际使用**：迁移真实会话并在新工作区继续多轮对话，未发现问题。
7. **v1.1 `--doctor` 验证**：
   - 真实环境（全部 24 个会话）：通过 27 项、需复核 0、失败 0；
   - 从 v1.0 备份重建的迁移前沙箱：准确列出 16 处已覆盖位置（`agent-host.db`、`session.db`、`events.jsonl`、`session-store.db`、`cachedSessions`、目标/空窗口缓存等）与 9 处已忽略位置，未识别 0 处；迁移后沙箱：已覆盖 0、未识别 0；
   - 人为制造变化（`user_version=999`、新增带旧路径的 metadata 键与表、新增 `cachedSessions.v6` key）后，`--doctor` 正确报出 `[复核]` / `[提示]` / `[未识别]` 并以退出码 1 结束。
8. **v1.1 备份 manifest 与恢复防呆验证**：新 manifest 为 `manifest_version: 2`，包含环境/格式基线，所有主备份文件均有 `sha256_after`；
   迁移后立即 `--restore` 成功（14/14）；人为修改 `events.jsonl` 后 `--restore` 默认拒绝（退出码 1、不改动任何文件），加 `--force` 后恢复成功。

---

## 目录结构

```
vscode-session-migration/
├─ migrate_vscode_session.py   # 主程序（单文件，仅依赖标准库）
├─ README.md                   # 本文件
├─ .gitignore                  # 忽略 /backups/ 与 Python 缓存
└─ backups/                    # 执行 --apply 时生成的本地备份（不纳入 git）
   └─ <时间戳>_<会话前8位>/
      ├─ manifest.json
      └─ 0001_... 等备份文件
```

---

## 限制与注意事项

- **仅针对 Windows 当前实现**：进程检查使用 `tasklist`；非 Windows 平台不会做运行检查。数据目录参数可自定义，但未在其它平台或非默认安装布局上验证。
- **仅处理 Agent Host 的 `copilotcli` 会话**：不处理 `claude` / `codex` 等其他 provider，也不处理经典本地聊天记录（`workspaceStorage\*\chatSessions\`）。
- **必须在关闭 VS Code 后执行修改**：VS Code 运行中其内存状态与 SQLite 连接可能覆盖修改；内置终端随 VS Code 关闭而关闭，请用外部 PowerShell / cmd。
- **只迁移会话自身数据**：旧工作区的 `workspaceStorage` 存档保持原样；其他会话（包括当前对话）不受影响。
- **不迁移 UI 记忆**：输入框历史/草稿（`memento/interactive-session` 等）、最近打开的编辑器、终端历史等属于界面状态，不随会话迁移。
- **历史文本中的路径会被替换**：`events.jsonl`、`session-store.db` 的 `turns`、`assistant_response_parts` 中的旧目录名会替换为新目录名（使文件链接/工具记录指向真实存在的新路径），这是有意行为。
- **不修改被编辑文件的内容快照**：`file_edits` 的 `before_content` / `after_content` 保持原样，只改路径字段。
- **内存占用**：`events.jsonl` 采用整文件读入后替换（通常几 MB 到几十 MB，无压力）。若极端大文件，请注意可用内存。
- **备份不自动清理**：`backups/` 已被 `.gitignore` 忽略；确认迁移稳定后可自行归档或删除。
- **不产生第二份会话**：会话本体是用户级共享数据（按 UUID 存放，只有一份），迁移是原地改绑到新工作区；目标工作区只是登记了从旧工作区复制并改写的轻量索引/缓存条目。修改前的文件副本保存在 `backups/`。
- **`--doctor` 的检查范围**：默认检查 `agent-host.db` 中 `sessions_v2` 的全部会话；未注册到其中的旧版 `session.db`（如 `user_version` 15/18 的旧结构）不在默认范围内，若用 `--session` 指定这类旧结构会被标记为结构不符。`[提示]` 项不影响退出码。
- **`--restore` 的防呆**：备份/迁移之后如果又使用过该会话（继续对话）或升级过 VS Code，相关文件哈希会变化，`--restore` 默认拒绝覆盖并列出文件；确认要旧备份覆盖时才加 `--force`。旧版清单（v1.0）缺失的个别“修改后哈希”按兼容策略提示后继续。

---

## 常见问题

**Q: 迁移是“剪切”还是“复制”？旧工作区还能看到这个对话吗？**
都不是文件级的剪切/复制。对话正文与元数据存放在用户级共享位置（按会话 UUID），整个系统里只有一份；脚本只是把这份数据里绑定的工作区路径和派生哈希原地改到新路径，让它归属新工作区。唯一被“复制”的是工作区级的轻量条目——目标工作区 `state.vscdb` 里的 `chat.ChatSessionStore.index`（标题、时间等）和 `agentSessions.model.cache`（摘要），它们从旧工作区存档读出后写入新工作区；旧工作区存档本身不删不改。因为会话本体只有一份且已改绑新路径，旧工作区无法再使用这条会话；若需要回滚，用 `--restore <备份目录>`。本工具不支持“两个工作区各保留一份同一对话”（需要复制并重新分配 UUID）。

**Q: 迁移后在新工作区的会话列表里没看到？**
先确认 `--verify` 全部通过；完全退出并重新打开 VS Code（确保只打开新工作区）；仍无则查看 `%APPDATA%\Code\logs\<最新>\agenthost.log` 中该会话 ID 的记录。

**Q: 提示“检测到以下进程仍在运行：code.exe, copilot-runtime.exe”？**
说明 VS Code 或其后台进程未完全退出。关闭所有窗口，并确认任务管理器里没有 `Code.exe` / `copilot-runtime.exe`；不要用 `--force`（除非明确知道风险）。

**Q: 可以在 VS Code 的集成终端里运行 `--apply` 吗？**
不可以——脚本要求关闭 VS Code，而关闭它也会关闭集成终端。请在 Windows 开始菜单中单独打开 PowerShell 或 cmd。

**Q: 如何撤销迁移？**
用 `--apply` 输出中提示的备份目录执行 `--restore <备份目录>`（同样需先关闭 VS Code）。

**Q: 怎么找到要迁移的会话 ID？**
运行 `--list-sessions`。也可以直接看目录名：`%APPDATA%\Code\agentSessionData\<uuid>` 是 VS Code 会话 ID；
`%USERPROFILE%\.copilot\session-state\<uuid>` 是 SDK 会话 ID；`--session` 两种都接受。
`agentSessionData\default-<base64>` 的 base64 解码结果形如 `copilotcli:/<VS Code 会话 ID>`。

**Q: 父目录也变了（不只是改名）可以用吗？**
可以。脚本会自动从“目录改名”模式切换为“完整路径多写法替换”模式。

**Q: 能一次迁移旧工作区的所有会话吗？**
可以：把 `--session <ID>` 换成 `--all-sessions`（建议先不加 `--apply` 预演确认）。

**Q: 迁移后首次打开会话时 Agent Host 日志里出现新的 hash / revision 变化正常吗？**
正常。那是 VS Code 自己根据当前状态重新投影并确认会话，属于运行期行为。

**Q: VS Code 升级后，怎么知道这个工具还能不能用？**
先运行只读的 `--doctor`（建议带 `--from "<旧>" --to "<新>"`）。它会自动检测 VS Code 版本、比对格式基线（`user_version` / `schema_version` / `payload_version` / `projection_version` / 缓存 key）、用现有数据重算哈希自检，并扫描旧路径是否出现在未识别的存储位置。若输出 `[复核]` / `[失败]` 或退出码非 0，请按[兼容性预检与升级适配](#兼容性预检与升级适配)中的升级清单处理。

**Q: `--restore` 提示“文件在备份/迁移之后又发生了变化”并拒绝执行？**
说明备份/迁移后文件又被修改过（常见于迁移后继续对话、打开过 VS Code，或 VS Code 升级重写了数据库）。脚本默认不会覆盖这些新变化：如仍需回滚，请先确认影响，再使用 `--restore "<备份目录>" --force`。注意旧格式备份不一定能被新版 VS Code 正确读取。

**Q: `--doctor` 的残留扫描里“[其他会话]”“已忽略”是什么意思？**
“[其他会话]”指旧目录名出现在本次自检范围之外的 Copilot CLI 会话文本里（如其他对话提到该路径），不属于本会话的路径绑定；“已忽略”指按设计不修改的位置（UI 状态、旧工作区存档、`file_edits` 的 `before/after` 内容快照、对话正文等）。只有 **[未识别]** 表示可能存在工具未适配的新路径绑定位置，需要人工复核。

---

## 变更记录

- **v1.0**：首个版本。支持发现/预演/执行/校验/回滚 Agent Host（Copilot CLI）会话的跨工作区迁移。
- **v1.1**：
  - 新增 `--doctor` 只读格式兼容性预检（版本/结构指纹、哈希与投影自检、旧路径残留扫描与未识别位置报告）；
  - 备份 manifest 升级为 `manifest_version: 2`，记录环境/格式基线并为所有主文件记录 `sha256_after`；
  - `--restore` 增加恢复前防呆（文件在迁移后被再次修改时默认拒绝，可用 `--force` 覆盖），并输出备份时间/VS Code 版本；
  - README 增加兼容性基线表与 VS Code 升级后跟进清单。
