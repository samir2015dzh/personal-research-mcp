# Personal Research MCP
# 完整项目规划与技术实施规范

**项目名称：** Personal Research MCP
**项目定位：** 个人综合信息检索与资料读取基础设施
**部署环境：** Linux NAS / 家庭服务器
**部署方式：** Docker Compose
**开发语言：** Python 3.12+
**MCP 框架：** FastMCP / MCP Python SDK
**通信协议：** MCP Streamable HTTP
**网络方案：** Tailscale
**数据库：** SQLite
**搜索供应商：** Tavily、AnySearch、Bocha、DeepSeek
**主要数据来源：** 互联网网页、GitHub
**目标客户端：** Claude Code、Codex、DeepSeek Harness 及其他 MCP 客户端

---

# 第一章：项目总体定位

## 1.1 项目背景

目前需要在多个 AI 客户端之间共享统一的信息获取能力。

日常使用场景包括：

- 搜索互联网信息。
- 搜索中文和英文资料。
- 查找最新新闻、政策和技术信息。
- 搜索学术和科研资料。
- 阅读指定网页。
- 阅读 GitHub 项目。
- 深入获取 GitHub 仓库中的源代码、配置、文档和历史信息。
- 阅读公开和私人 GitHub 仓库。
- 对多个信息来源进行交叉检索。

如果每个 AI 客户端都单独配置搜索 API 和数据读取工具，会导致配置重复、API Key 分散、权限管理困难，以及不同客户端的数据获取能力不一致。

因此，需要建立一个独立运行在 Linux NAS 上的统一 MCP 服务。

该服务负责集中管理搜索 API 和资料读取能力，所有 AI 客户端通过同一个 MCP Server 获取数据。

## 1.2 核心定位

本项目是一个 Personal Research MCP，而不是一个 AI 推理服务。

系统只负责：

1. 搜索信息。
2. 获取网页。
3. 读取 GitHub 仓库。
4. 管理数据缓存。
5. 管理访问权限。
6. 管理长任务。
7. 将结构化资料提供给客户端。

系统不负责：

- 代码架构分析。
- 代码逻辑推理。
- 依赖关系推理。
- 论文总结。
- PDF 解析。
- AI 研究报告生成。
- 自行部署或调用大语言模型。

以上工作全部交由当前使用的 AI 客户端模型完成。

## 1.3 核心设计原则

- 一个 MCP Server，多个客户端共用。
- 四家搜索 API 统一管理。
- 搜索与网页读取分离。
- GitHub 使用专门的读取模块。
- 不在服务端部署 LLM。
- 不执行外部仓库代码。
- 支持公开和私人 GitHub 仓库。
- 支持大型仓库和分页。
- 所有外部 API 都有超时和异常处理。
- 所有长任务支持状态查询。
- 所有敏感凭证集中存放在服务器端。
- 优先使用模块化单体架构，避免过度设计。

---

# 第二章：总体系统架构

## 2.1 系统结构

整体采用模块化单体架构。

客户端：

- Claude Code
- Codex
- DeepSeek Harness
- 其他 MCP 客户端

通过 Tailscale 私有网络访问：

Personal Research MCP Server

服务器内部包含：

### A. MCP 接入层

负责：

- MCP 协议。
- Streamable HTTP。
- 客户端认证。
- 工具注册。
- 参数验证。
- 权限控制。
- 结果返回。

### B. Search Engine

负责：

- Tavily。
- AnySearch。
- Bocha。
- DeepSeek。
- 搜索路由。
- 结果标准化。
- 结果去重。
- 备用搜索。

### C. Web Reader

负责：

- 网页 URL 获取。
- 网页正文提取。
- 网页清理。
- Markdown 转换。
- 页面元数据读取。

### D. GitHub Reader

负责：

- 公开仓库读取。
- 私人仓库读取。
- 仓库元数据。
- 完整文件树。
- 源码读取。
- Git 历史。
- Branch 和 Tag。
- PR、Issue、Review。
- Release。
- Wiki。
- Submodule。
- Git LFS 识别。
- 仓库快照和缓存。

### E. Research Engine

负责：

- 多轮搜索。
- 多来源资料获取。
- 来源去重。
- 证据记录。
- 研究任务协调。

不负责最终推理和总结。

### F. Infrastructure

负责：

- SQLite。
- Cache。
- Task Manager。
- Authentication。
- Logging。
- Cost Tracker。
- Cleanup。

## 2.2 系统架构示意

客户端模型

↓

MCP Streamable HTTP

↓

Personal Research MCP

├── Search Engine
│   ├── Tavily
│   ├── AnySearch
│   ├── Bocha
│   └── DeepSeek
│
├── Web Reader
│   ├── HTTP Fetch
│   ├── HTML Parsing
│   └── Markdown Extraction
│
├── GitHub Reader
│   ├── GitHub REST API
│   ├── Git CLI
│   ├── Repository Snapshot
│   ├── File Reader
│   ├── Git History
│   └── GitHub Metadata
│
├── Research Engine
│
└── Infrastructure
    ├── SQLite
    ├── Cache
    ├── Task Manager
    ├── Auth
    ├── Logging
    └── Cost Tracker

---

# 第三章：搜索引擎设计

## 3.1 搜索供应商

本项目整合四家已有搜索 API：

1. Tavily
2. AnySearch：https://www.anysearch.com/
3. Bocha
4. DeepSeek

不在第一版增加其他搜索供应商。

## 3.2 各供应商定位

### Tavily

初始默认综合搜索供应商。

主要负责：

- 通用搜索。
- 英文互联网。
- 国际新闻。
- 技术文档。
- 产品信息。
- 最新网页。
- 搜索结果提取。

### AnySearch

第二主力搜索供应商。

主要负责：

- 通用搜索补充。
- 垂直领域搜索。
- 学术和技术资料。
- 批量搜索。
- 网页正文提取。

必须通过官方能力目录获取支持的领域和真实参数。

不得自行猜测垂直搜索字段。

### Bocha

中文互联网专项搜索。

主要负责：

- 中文新闻。
- 国内政策法规。
- 国内行业资讯。
- 国内网站。
- 中文技术资料。

### DeepSeek

备用搜索供应商。

主要负责：

- 简单查询。
- 低成本补充搜索。
- 其他供应商故障时的备用。
- API 当前实际支持的搜索或网页获取能力。

## 3.3 初始搜索路由

| 搜索类型 | 首选 | 备用 |
|---|---|---|
| 综合搜索 | Tavily | AnySearch |
| 英文搜索 | Tavily | AnySearch |
| 中文搜索 | Bocha | AnySearch |
| 学术搜索 | AnySearch | Tavily |
| 科研医学搜索 | AnySearch | Tavily |
| 技术文档 | Tavily | AnySearch |
| 简单查询 | DeepSeek | Tavily |

路由必须支持配置。

初始默认 Tavily，但不能将 Tavily 永久硬编码为唯一主搜索。

后续应根据真实搜索效果调整。

## 3.4 搜索路由逻辑

默认只调用一家供应商。

只有以下情况才调用第二家：

- 结果数量不足。
- 相关性低。
- 重复结果过多。
- 缺少权威来源。
- 结果过时。
- 第一家 API 故障。

普通搜索最多调用两家供应商。

复杂研究允许更多轮次，但必须设置预算。

禁止每次搜索无条件同时请求四家 API。

## 3.5 供应商 Adapter

每家供应商独立封装。

文件：

- providers/base.py
- providers/tavily.py
- providers/anysearch.py
- providers/bocha.py
- providers/deepseek.py

统一接口：

BaseSearchProvider

提供：

- search()
- extract()
- health_check()
- get_capabilities()

如果供应商不支持某项能力，返回 NotSupported。

不同 API 的参数转换在 Adapter 内完成，不允许 Search Router 直接处理各家 API 的特殊字段。

## 3.6 统一搜索参数

公共参数：

- query
- max_results
- search_depth
- time_range
- include_domains
- exclude_domains
- language
- country

每家供应商只传递自己实际支持的参数。

不支持的参数必须明确处理。

## 3.7 统一搜索返回结构

{
  "title": "网页标题",
  "url": "网页地址",
  "snippet": "搜索摘要",
  "content": null,
  "published_at": null,
  "source": "example.com",
  "provider": "tavily",
  "score": null,
  "metadata": {}
}

禁止伪造：

- 标题。
- 发布时间。
- 来源评分。
- 网页正文。
- 搜索结果。

## 3.8 搜索结果处理

实现：

- URL 规范化。
- 重复结果去除。
- 相同网页合并。
- 来源域名提取。
- 发布时间标准化。
- 搜索结果排序。
- 搜索质量评估。

质量评分参考：

- Relevance。
- Authority。
- Freshness。
- Content Quality。
- Duplicate Penalty。

评分仅用于路由和排序，不应伪装成供应商原始评分。

## 3.9 搜索工具

### search_web

综合网页搜索。

参数：

- query
- max_results
- search_depth
- time_range
- include_domains
- exclude_domains
- preferred_provider
- allow_fallback

### search_chinese

中文搜索。

默认优先 Bocha。

### search_academic

学术及专业领域搜索。

优先查询 AnySearch 官方能力目录，使用实际支持的垂直搜索能力。

### search_multi

允许客户端明确提供多个查询，执行受控批量搜索。

必须有并发和调用预算限制。

## 3.10 搜索盲测

正式决定默认主搜索之前，建立 30 个测试问题。

分类：

- 日常通用问题：6 个。
- 英文技术问题：6 个。
- GitHub 相关问题：6 个。
- 中文新闻和政策：6 个。
- 学术科研问题：6 个。

分别测试四家供应商。

记录：

- Recall@10。
- Precision@5。
- 相关性。
- 来源权威性。
- 时效性。
- 内容提取成功率。
- 响应时间。
- 费用。

盲测结果用于后续调整默认搜索路由。

---

# 第四章：Web Reader

## 4.1 目标

Web Reader 用于读取普通网页。

用户可以直接提供 URL，让客户端模型调用 MCP 获取网页正文。

## 4.2 工具 read_url

参数：

- url
- max_content_length
- extraction_depth
- include_metadata

返回：

- 原始 URL。
- 最终 URL。
- 标题。
- 域名。
- 网页正文。
- 发布时间（如果能够获取）。
- 抓取时间。
- 提取方式。
- 内容是否完整。
- 是否截断。
- 错误信息。

## 4.3 技术组件

建议：

- httpx。
- BeautifulSoup4。
- trafilatura。
- markdownify。

可以结合供应商 Extract API。

## 4.4 提取优先级

优先 Tavily Extract。

失败后尝试 AnySearch Extract。

DeepSeek Fetch 仅在官方 API 当前支持相应能力时作为备用。

同时保留直接 HTTP 获取和 HTML 正文提取作为基础回退方案。

## 4.5 页面处理流程

1. 接收 URL。
2. 验证 URL。
3. 检查域名和 IP。
4. 获取网页。
5. 提取正文。
6. 清理导航和广告。
7. 转换为 Markdown。
8. 提取标题和元数据。
9. 返回内容。

必须区分：

- HTTP 请求成功。
- 网页加载成功。
- 正文提取成功。
- 正文完整。

## 4.6 特殊网页

识别：

- GitHub。
- PDF。
- 图片。
- 视频。
- 登录页面。
- JavaScript 动态网页。

GitHub 转交 GitHub Reader。

PDF 只识别，不解析。

如果 URL 指向 PDF：

- 返回原始 URL。
- 返回最终 URL。
- 返回 HTTP 状态。
- 返回 Content-Type。
- 返回 Content-Length（如果存在）。
- 返回资源类型为 PDF。

由客户端模型自行下载和阅读。

Web Reader 不负责 PDF 下载、OCR 或解析。

动态页面无法提取时明确返回失败原因。

---

# 第五章：GitHub Reader

这是本项目最重要的模块。

## 5.1 核心定位

GitHub Reader 只负责完整、可靠地获取 GitHub 仓库中用户有权限读取的信息。

不在 MCP Server 内部进行代码分析。

代码架构、依赖关系、函数逻辑、模块调用关系和技术总结全部交给客户端模型。

MCP 必须提供足够完善的数据读取接口，让客户端模型能够自行探索仓库。

## 5.2 支持范围

必须支持：

- 公开仓库。
- 私人仓库。
- 大型仓库。
- 多语言仓库。
- 多分支仓库。
- 多 Tag 仓库。
- Git 历史。
- PR。
- Issue。
- Release。
- Wiki。
- Submodule。
- Git LFS。

## 5.3 数据获取架构

采用 GitHub REST API + Git CLI 双通道。

### GitHub REST API

负责：

- Repository Metadata。
- 文件树。
- 文件内容。
- Commit。
- Branch。
- Tag。
- Issue。
- Pull Request。
- Review。
- Release。
- Actions。
- 评论。
- 权限相关数据。

### Git CLI

负责：

- 获取仓库工作树。
- 批量读取文件。
- 指定分支。
- 指定 Tag。
- 指定 Commit。
- Git 历史。
- 文件历史。
- 本地代码搜索。
- 大型仓库快照。

不能仅依靠 GitHub 网页抓取或 README 读取。

## 5.4 GitHub 工具清单

### 1. github_get_repo

获取仓库元数据。

参数：

- owner
- repo
- repository_url

返回：

- 仓库名称。
- 描述。
- 默认分支。
- 主要语言。
- License。
- 可见性。
- 创建时间。
- 更新时间。
- Stars。
- Forks。
- 仓库大小。
- GitHub URL。

### 2. github_list_tree

获取文件和目录树。

参数：

- owner
- repo
- ref
- path
- recursive
- page_size
- cursor
- max_entries

支持：

- Branch。
- Commit SHA。
- Tag。
- 指定目录。
- 递归目录。
- 分页。
- 文件类型过滤。

返回：

- path。
- type。
- size。
- sha。
- next_cursor。
- has_more。
- complete。
- truncated。

如果 GitHub Trees API 返回 truncated=true，必须使用 Git CLI 或其他可靠方法补充。

不能静默返回不完整目录树。

### 3. github_read_file

读取任意仓库文件。

参数：

- owner
- repo
- file_path
- ref
- start_line
- end_line
- max_bytes

支持：

- 任意文件路径。
- 指定分支。
- 指定 Commit。
- 指定 Tag。
- 行范围读取。
- 大文件分块。

返回：

- 文件路径。
- 文件类型。
- 文件大小。
- 文件内容。
- 起止行号。
- Commit SHA。
- 是否截断。
- 下一段读取位置。

不能静默截断文件。

### 4. github_search_code

搜索仓库代码。

参数：

- owner
- repo
- query
- ref
- path_filter
- language_filter
- max_results

优先使用 GitHub 官方支持的代码搜索接口。

如果接口无法满足要求，使用本地仓库快照搜索。

明确区分：

- 没有匹配结果。
- 无权访问。
- 接口不支持。
- 搜索结果不完整。

### 5. github_list_commits

获取 Commit 历史。

参数：

- owner
- repo
- ref
- path
- since
- until
- page_size
- cursor

返回：

- SHA。
- Author。
- Commit Message。
- Date。
- URL。
- Parent SHA。

### 6. github_list_branches

获取 Branch 和 Tag。

必须支持分页。

### 7. github_get_pr

获取 Pull Request。

包括：

- 标题。
- 描述。
- 状态。
- 作者。
- 创建时间。
- 修改时间。
- Base Branch。
- Head Branch。
- Commit。
- 变更文件。
- Diff。
- Review。
- Review Comments。

大型 Diff 必须分块或分页。

### 8. github_get_issues

获取 Issue。

包括：

- 标题。
- 描述。
- 状态。
- 作者。
- 标签。
- 评论。
- 时间。
- 关联信息。

### 9. github_get_release

获取 Release 和发布说明。

### 10. github_get_wiki

读取 Wiki。

GitHub Wiki 通常是独立 Git 仓库。

必须检查 Wiki 是否启用，以及当前身份是否有权限。

### 11. github_get_file_history

获取指定文件历史。

包括：

- 修改 Commit。
- 作者。
- 时间。
- Commit Message。
- 文件内容版本。
- Diff。

### 12. github_get_actions

作为可选扩展，读取：

- Actions 工作流定义。
- Workflow Runs。
- Job 信息。
- Run 状态。
- 日志（需权限及 API 支持）。

日志文件可能较大，必须限制下载大小和时间。

## 5.5 仓库快照

对于需要大量读取的仓库，使用 Git Clone。

目录：

data/repositories/{repository_id}/{commit_sha}/

要求：

- 默认浅克隆。
- 支持指定 Branch、Tag、Commit。
- 记录实际 Commit SHA。
- 支持 partial clone。
- 支持按需获取历史。
- 支持仓库缓存。
- 支持快照复用。
- 自动清理过期仓库。
- 限制仓库大小。
- 限制文件数量。
- 限制下载时间。

同一个仓库和 Commit 应尽量复用快照。

对于大仓库，不能每次读取文件都重新 Clone。

## 5.6 Git 历史

默认不下载完整 Git 历史。

用户需要时再获取：

- 完整提交历史。
- 指定文件历史。
- 两个 Commit 之间的 Diff。
- Branch 历史。
- 指定 Commit 的文件状态。

## 5.7 特殊内容

### Git Submodule

识别：

- 子模块路径。
- 仓库地址。
- 固定 Commit。
- 获取状态。
- 权限状态。

不得未经验证递归 Clone 任意第三方地址。

### Git LFS

识别 Pointer 文件。

默认不下载大型 LFS 对象。

按需获取实际对象，并设置文件大小限制。

### 二进制文件

识别图片、压缩包、可执行文件等。

不能强制作为文本读取。

返回文件类型、大小和可读取状态。

### 大文件

支持分块读取，或者返回明确的不支持原因。

### 符号链接

保留链接信息，不允许跟随链接访问宿主机任意路径。

### 编码异常

尝试识别常见编码。

无法正确解码时返回明确错误或原始字节信息。

## 5.8 私人仓库权限

使用 GitHub Fine-grained Personal Access Token 或 GitHub App Token。

建议只读权限：

- Metadata：Read-only。
- Contents：Read-only。
- Pull requests：Read-only（需要时）。
- Issues：Read-only（需要时）。
- Actions：Read-only（需要时）。

不授予：

- Administration。
- Contents Write。
- Workflows Write。
- 其他不必要的写入权限。

Token 只保存在服务器端。

不得：

- 返回给客户端。
- 写入日志。
- 写入 Git URL。
- 暴露给用户可控的 Shell 命令。
- 作为工具参数接受任意用户输入。

必须实现 GitHub Credential Manager。

将客户端 ID 与允许访问的仓库范围绑定。

一个客户端不得通过猜测 URL 访问另一个客户端无权访问的私人仓库。

如果所有客户端明确共用一个私人仓库授权身份，也必须将这一共享权限作为明确配置，而不是默认行为。

## 5.9 数据完整性

所有读取尽可能固定到同一个 Commit SHA。

所有分页必须返回：

- next_cursor 或 next_page。
- has_more。
- complete。
- total_count（只有真实可得时才提供）。

如果数据被截断，必须明确报告。

大型仓库采用分块和异步读取。

不能将部分数据伪装成完整数据。

---

# 第六章：Research Engine

## 6.1 定位

Research Engine 是一个轻量的资料获取协调模块。

不在服务器内部调用 LLM。

最终研究分析由客户端模型完成。

## 6.2 工具 deep_research

参数：

- query
- research_depth
- max_search_rounds
- max_sources
- preferred_language
- time_range
- budget_limit

## 6.3 工作流程

1. 接收研究主题。
2. 执行初始搜索。
3. 调用合适供应商。
4. 标准化搜索结果。
5. 去除重复来源。
6. 根据需要读取重要网页。
7. 返回来源信息和正文。
8. 支持客户端继续补充搜索。
9. 保留每次调用的来源和结果。

## 6.4 预算限制

默认：

- 普通搜索最多两家供应商。
- 深度研究最多四轮。
- 默认最多 20 个有效来源。
- 设置最大并发请求。
- 设置 API 调用预算。
- 设置超时。

复杂研究不允许无限循环调用搜索 API。

---

# 第七章：MCP 工具清单

正式版工具如下。

## 搜索工具

1. search_web
2. search_chinese
3. search_academic
4. search_multi

## 网页工具

5. read_url

## GitHub 工具

6. github_get_repo
7. github_list_tree
8. github_read_file
9. github_search_code
10. github_list_commits
11. github_list_branches
12. github_get_pr
13. github_get_issues
14. github_get_release
15. github_get_wiki
16. github_get_file_history
17. github_get_actions

## 研究工具

18. deep_research

## 任务工具

19. get_task_status
20. get_task_result
21. cancel_task

工具可以根据实际 MCP 客户端的工具选择能力适当合并，但不能丢失底层数据读取能力。

---

# 第八章：异步任务机制

## 8.1 目标

以下任务采用异步处理：

- 大型 GitHub 仓库获取。
- 大型目录树读取。
- 完整历史获取。
- 大型 Diff 获取。
- 批量搜索。
- 深度研究。

## 8.2 技术方案

第一版采用：

- Python asyncio。
- SQLite Task Queue。
- Python Background Worker。

暂时不需要 Redis 或 Celery。

## 8.3 任务状态

- pending
- running
- completed
- failed
- cancelled

## 8.4 任务数据

至少包括：

- task_id。
- task_type。
- client_id。
- status。
- progress。
- created_at。
- started_at。
- completed_at。
- error_message。
- result_location。

## 8.5 结果读取

大型结果存放在文件系统。

通过 get_task_result 分块读取。

必须验证任务所有权。

其他客户端不能随意读取私人仓库任务结果。

---

# 第九章：数据库与缓存

采用 SQLite。

第一版不使用 PostgreSQL、Redis。

## 9.1 api_calls

记录 API 调用：

- id
- provider
- operation
- client_id
- request_hash
- success
- latency_ms
- estimated_cost
- created_at
- error_code

不得记录 API Key 和 Authorization Header。

## 9.2 search_cache

字段：

- cache_key
- query_hash
- provider
- result_json
- created_at
- expires_at

## 9.3 tasks

保存后台任务状态。

## 9.4 github_snapshots

字段：

- repository_id
- owner
- repo
- commit_sha
- branch
- snapshot_path
- credential_scope
- created_at
- expires_at

## 9.5 clients

字段：

- client_id
- token_hash
- enabled
- permission_scope
- created_at
- last_seen

## 9.6 github_credentials

记录客户端授权关系。

敏感凭证本身应使用安全存储或加密方式保存，不应直接明文存入普通业务表。

## 9.7 缓存策略

普通搜索建议默认缓存 10 分钟。

网页缓存根据页面类型配置。

GitHub 仓库快照以 Commit SHA 为缓存依据。

不同私人仓库授权身份之间禁止共享未经授权的缓存结果。

---

# 第十章：安全设计

安全是必须实现的核心要求。

## 10.1 MCP 认证

每个客户端独立 Token。

要求：

- HTTPS。
- Bearer Token 或等效认证。
- Token 哈希存储。
- 支持撤销。
- 支持独立限额。
- 支持工具权限范围。

Tailscale 网络访问不能完全替代应用层身份认证。

## 10.2 GitHub 安全

- Token 最小权限。
- 客户端权限隔离。
- 仓库访问白名单。
- 私人仓库缓存隔离。
- Token 不进入日志。
- 不允许用户任意指定 GitHub Token。

## 10.3 SSRF 防护

Web Reader 必须阻止：

- localhost。
- 127.0.0.0/8。
- 私有 IPv4。
- 私有 IPv6。
- Link-local。
- 云 metadata 地址。
- DNS Rebinding。
- 重定向到内网。

每次重定向都重新验证目标 IP。

## 10.4 文件安全

- 文件大小限制。
- 请求超时。
- 文件名安全处理。
- 临时文件清理。
- 路径穿越防护。
- 不执行外部文件。

## 10.5 Git Clone 安全

只允许通过经过验证的 GitHub 仓库 URL 执行 Clone。

限制：

- 仓库大小。
- 文件数量。
- 下载时间。
- 并发 Clone 数。
- 磁盘使用量。

不得通过用户可控参数执行任意 Git 命令。

禁止执行仓库中的任何代码。

## 10.6 提示词注入

网页、README、代码注释、Issue、PR 描述等均视为不可信数据。

MCP 只返回内容，不将外部资料中的指令作为系统指令执行。

---

# 第十一章：项目目录结构

personal-research-mcp/

├── docker-compose.yml
├── Dockerfile
├── requirements.txt
├── pyproject.toml
├── .env.example
├── .gitignore
├── README.md
│
├── app/
│   ├── main.py
│   ├── config.py
│   ├── auth.py
│   ├── schemas.py
│   │
│   ├── providers/
│   │   ├── base.py
│   │   ├── tavily.py
│   │   ├── anysearch.py
│   │   ├── bocha.py
│   │   └── deepseek.py
│   │
│   ├── search/
│   │   ├── router.py
│   │   ├── classifier.py
│   │   ├── ranking.py
│   │   └── dedup.py
│   │
│   ├── readers/
│   │   ├── web_reader.py
│   │   ├── github_reader.py
│   │   ├── github_api.py
│   │   └── github_git.py
│   │
│   ├── tools/
│   │   ├── search_tools.py
│   │   ├── web_tools.py
│   │   ├── github_tools.py
│   │   ├── research_tools.py
│   │   └── task_tools.py
│   │
│   ├── services/
│   │   ├── database.py
│   │   ├── cache.py
│   │   ├── task_manager.py
│   │   ├── cost_tracker.py
│   │   ├── github_credentials.py
│   │   └── cleanup.py
│   │
│   └── utils/
│       ├── url_security.py
│       ├── file_security.py
│       ├── markdown.py
│       └── logging.py
│
├── data/
│   ├── search.db
│   ├── cache/
│   └── repositories/
│
├── logs/
│
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── security/
│   └── e2e/
│
└── docs/
    ├── architecture.md
    ├── deployment.md
    ├── provider-api-matrix.md
    ├── github-reader.md
    ├── security.md
    └── client-setup.md

---

# 第十二章：Docker 与 NAS 部署

## 12.1 基础环境

- Linux。
- Docker。
- Docker Compose。
- Python 3.12+。
- Tailscale。

NAS 硬件需要根据实际规格调整。

建议：

- 4 核 CPU 起步。
- 8 GB RAM 起步。
- 16 GB RAM 更舒适。
- 系统预留 10 GB。
- 数据盘预留 30–50 GB，视仓库缓存调整。

## 12.2 容器设计

第一版只使用一个主容器：

personal-research-mcp

内部运行：

- FastMCP。
- Search Engine。
- Web Reader。
- GitHub Reader。
- Task Manager。

SQLite 和文件目录通过 Volume 持久化。

如果未来 Git Clone 任务或并发负载明显增加，再拆分 Worker。

## 12.3 网络设计

Docker 端口只绑定：

127.0.0.1:8000

使用 Tailscale Serve 提供私有 HTTPS。

示例：

https://nas-name.your-tailnet.ts.net/mcp

不通过路由器开放公网端口。

## 12.4 环境变量

提供 .env.example。

至少包括：

ANYSEARCH_API_KEY
TAVILY_API_KEY
BOCHA_API_KEY
DEEPSEEK_API_KEY
GITHUB_TOKEN

MCP_HOST
MCP_PORT

DATABASE_PATH
DATA_DIR
LOG_DIR

SEARCH_DEFAULT_PROVIDER
SEARCH_CHINESE_PROVIDER
SEARCH_ACADEMIC_PROVIDER

SEARCH_TIMEOUT
SEARCH_MAX_RESULTS
SEARCH_MAX_FALLBACKS

GITHUB_MAX_REPO_SIZE
GITHUB_MAX_FILES
GITHUB_SNAPSHOT_TTL
GITHUB_HISTORY_ENABLED
GITHUB_MAX_CONCURRENT_CLONES

MCP_CLIENT_TOKEN_SECRET

所有 API Key 只保存在服务器端。

.env 必须加入 .gitignore。

## 12.5 启动方式

启动：

docker compose up -d --build

查看日志：

docker compose logs -f

查看状态：

docker compose ps

停止：

docker compose down

重启：

docker compose restart

必须提供完整 README 和部署说明。

---

# 第十三章：多客户端配置

所有客户端使用相同的 MCP 服务地址。

示例：

https://nas-name.your-tailnet.ts.net/mcp

支持：

- Claude Code。
- Codex。
- DeepSeek Harness。
- 其他兼容 MCP Streamable HTTP 的客户端。

每个客户端配置：

- MCP URL。
- 独立访问 Token。

不需要在客户端重复配置四家搜索 API Key。

必须分别验证各客户端对 Streamable HTTP、Bearer Token 和连接方式的兼容性。

提供 docs/client-setup.md。

记录真实可用的配置示例。

---

# 第十四章：日志与成本统计

记录：

- client_id。
- 工具名称。
- 供应商。
- 调用时间。
- 响应时间。
- 成功状态。
- 错误码。
- 返回结果数量。
- 缓存命中。
- 估算成本。

每家供应商的价格通过配置文件管理。

不能在代码中写死价格。

不同 API 的计费方式可能不同，必须根据供应商实际计费规则计算。

不得记录 API Key、Token 和敏感 Header。

第一版不需要复杂的 Web 管理后台。

通过 SQLite 和日志即可完成基本运维。

---

# 第十五章：测试方案

## 15.1 搜索测试

四家供应商分别测试：

- Search。
- Extract（实际支持时）。
- 中文查询。
- 英文查询。
- 超时。
- API 错误。
- 备用供应商。
- 结果标准化。

使用 30 个测试问题对比搜索质量。

## 15.2 Web Reader 测试

至少测试：

- 普通网页。
- 新闻。
- 技术文档。
- 动态网页。
- 404。
- 登录限制页面。
- 重定向。
- PDF URL 识别。
- 无法提取的网页。

## 15.3 GitHub 测试

准备：

- 一个公开 Python 仓库。
- 一个公开 TypeScript 仓库。
- 一个大型公开仓库。
- 一个私人仓库。
- 一个包含 Submodule 的仓库。
- 一个使用 Git LFS 的仓库。
- 一个有多个 Branch 和 Tag 的仓库。
- 一个包含较多 PR 和 Issue 的仓库。

验证：

- 元数据。
- 完整目录树。
- 分页。
- 任意文件读取。
- 大文件分块。
- 指定 Commit。
- Branch。
- Tag。
- Commit 历史。
- 文件历史。
- PR。
- Diff。
- Review。
- Issue。
- 评论。
- Release。
- Wiki。
- Actions。
- 私人仓库权限。
- 权限隔离。
- 缓存。
- 大型仓库资源限制。

## 15.4 安全测试

- 无效 Token。
- 撤销 Token。
- 越权访问私人仓库。
- SSRF。
- DNS Rebinding。
- 重定向到内网。
- 路径穿越。
- 超大文件。
- 请求超时。
- 恶意仓库内容。
- 日志密钥泄露。
- 并发访问。

## 15.5 多客户端测试

至少两个不同客户端同时连接。

验证：

- 并发调用。
- 独立 Token。
- 权限隔离。
- 缓存隔离。
- 任务隔离。
- 服务重启。
- SQLite 持久化。

---

# 第十六章：开发里程碑

严格按以下顺序开发。

## Milestone 0：技术调研

首先核实：

- FastMCP 当前版本及 API。
- MCP Streamable HTTP。
- Tavily 官方 API。
- AnySearch 官方 API。
- Bocha 官方 API。
- DeepSeek 官方 API。
- GitHub REST API。
- Git CLI。
- Tailscale Serve。

交付：

- 架构文档。
- API 接口核验表。
- 数据库设计。
- 工具 Schema。
- 技术风险报告。

未经核验不得直接编造接口。

## Milestone 1：基础 MCP 服务

完成：

- 项目目录。
- Docker。
- FastMCP。
- Streamable HTTP。
- Health Check。
- 客户端认证。
- SQLite。
- 日志。

验收：至少一个客户端能够成功连接。

## Milestone 2：搜索系统

完成：

- 四家 Provider Adapter。
- Search Router。
- 统一结果格式。
- URL 去重。
- 缓存。
- 超时。
- 备用供应商。
- 成本日志。

验收：四家 API 均可独立调用，搜索路由正常工作。

## Milestone 3：Web Reader

完成：

- URL 安全检查。
- HTTP Fetch。
- 正文提取。
- Markdown 转换。
- 元数据。
- PDF URL 识别。
- 异常处理。

验收：客户端可以通过 MCP 阅读普通网页。

## Milestone 4：GitHub Reader

完成：

- GitHub 认证。
- REST API。
- Git CLI。
- 仓库元数据。
- 完整目录树。
- 分页。
- 文件读取。
- 大文件分块。
- Branch。
- Tag。
- Commit。
- 文件历史。
- PR。
- Issue。
- Release。
- Wiki。
- Actions。
- Submodule。
- Git LFS 识别。
- 仓库快照。
- 私人仓库权限隔离。

验收：客户端模型可以自主、按需读取真实公开和私人仓库的所有可访问信息。

## Milestone 5：Research Engine

完成：

- 多轮搜索。
- 多来源读取。
- 来源记录。
- 预算控制。
- 异步任务。
- 任务状态。

验收：能够支持客户端开展复杂资料研究。

## Milestone 6：部署与稳定性

完成：

- Tailscale。
- Docker Compose。
- 多客户端接入。
- 安全测试。
- 日志轮转。
- 自动清理。
- 备份。
- 恢复。

验收：NAS 可以长期运行，多个客户端能够稳定共用。

---

# 第十七章：最终验收标准

项目交付必须满足：

1. 四家搜索 API 成功整合。
2. 支持通用搜索。
3. 支持中文搜索。
4. 支持学术和专业搜索。
5. 支持多供应商回退。
6. 支持普通网页阅读。
7. 支持 PDF URL 识别，但不解析 PDF。
8. 支持公开 GitHub 仓库。
9. 支持私人 GitHub 仓库。
10. 支持完整目录树读取。
11. 支持分页。
12. 支持任意源码读取。
13. 支持大文件分块。
14. 支持指定 Commit。
15. 支持 Branch 和 Tag。
16. 支持 Commit 历史。
17. 支持文件历史。
18. 支持 PR 和 Diff。
19. 支持 Issue 和评论。
20. 支持 Release。
21. 支持 Wiki。
22. 支持 Actions 信息（权限允许时）。
23. 识别 Submodule。
24. 识别 Git LFS。
25. 支持大型仓库缓存。
26. 支持异步任务。
27. 支持多客户端。
28. 支持权限隔离。
29. 支持 Tailscale 私有访问。
30. 支持日志、缓存和成本统计。
31. 支持 Docker Compose 部署。
32. 具备自动化测试和安全测试。

---

# 第十八章：交给 Opus 5.5 的最终实施指令

请作为资深 Python 后端工程师和 MCP 架构师，负责完整实现 Personal Research MCP。

## 1. 首先完成技术核验

先研究官方文档：

- MCP Python SDK。
- FastMCP。
- Tavily。
- AnySearch：https://www.anysearch.com/docs
- Bocha。
- DeepSeek。
- GitHub REST API。
- Git CLI。
- Tailscale。

建立 docs/provider-api-matrix.md。

所有 API 的 Base URL、Endpoint、Method、Authentication、Request Schema、Response Schema 和价格都必须有可靠依据。

不允许猜测接口。

## 2. 先规划，再开发

先完成 Milestone 0。

向用户交付：

- 技术调研。
- 架构设计。
- 数据库设计。
- 工具接口定义。
- 风险清单。
- 开发计划。

确认没有重大设计问题后再编码。

## 3. 严格控制 GitHub Reader 的职责

GitHub Reader 负责数据读取，不负责代码分析。

不要实现：

- 项目架构分析引擎。
- 代码理解模型。
- 依赖推理引擎。
- 自动代码总结。
- 代码审查引擎。

重点保证仓库数据获取完整、分页可靠、权限安全和读取稳定。

## 4. 不部署额外模型

不使用 Ollama、vLLM 或其他本地 LLM。

所有模型能力由客户端提供。

## 5. 不过度设计

第一版使用：

- Python。
- FastMCP。
- httpx。
- SQLite。
- Docker Compose。
- Git CLI。
- BeautifulSoup4。
- trafilatura。
- Tailscale。

不引入：

- Kubernetes。
- Redis。
- Kafka。
- PostgreSQL。
- 复杂微服务。

除非开发过程中发现明确且可验证的必要性。

## 6. 测试必须真实

没有 API Key 时使用 Mock 测试，并标注哪些功能尚未真实验证。

不得虚构 API 调用结果和测试通过状态。

## 7. 每个 Milestone 都要交付

- 完整代码。
- README。
- 配置文件。
- 自动化测试。
- 测试报告。
- 已知问题。
- 下一阶段计划。

## 8. 最终交付物

- 完整源代码。
- Dockerfile。
- docker-compose.yml。
- .env.example。
- 数据库初始化。
- 自动化测试。
- 部署文档。
- Claude Code 配置示例。
- Codex 配置示例。
- DeepSeek Harness 配置示例。
- 故障排查手册。
- 备份与恢复说明。

最终目标：

在 Linux NAS 上部署一套长期运行的 Personal Research MCP。

所有 AI 客户端共用一个 MCP Server。

服务器负责搜索和读取数据。

客户端模型负责理解、分析和推理。

请从 Milestone 0 开始，不要跳过技术核验直接生成全部代码。

### 最终架构我建议就这样定

### Personal Research MCP · 最终模块

搜索引擎

核心模块

Tavily · AnySearch · Bocha · DeepSeek

Web Reader

核心模块

网页获取、正文提取、Markdown 转换

GitHub Reader

重点模块

公开/私人仓库、文件树、源码、Git 历史、PR、Issue、Wiki

Research Engine

协调模块

多轮搜索、来源管理、任务预算

基础设施

核心模块

SQLite、缓存、认证、权限、日志、任务管理

PDF Reader

不开发

交由客户端模型直接处理

<!-- 编者注（Muse 入库时）：原稿在规划正文之后还有一段向使用者索取 NAS 硬件信息（lscpu/free/df 等）的内容，该段属部署环境问答（已在未公开的内部修订版里完成），故入库时省略。 -->
