# Personal Research MCP

**A self-hosted MCP server that gives several AI clients one shared, metered toolbox for web search, web reading and GitHub reading.**

- **Search** across four providers (Tavily, AnySearch, Bocha, DeepSeek) plus an on-demand Exa, with a routing table, hard-failure cascade, result de-duplication, caching, per-provider budgets / QPS limits and cost accounting.
- **Web Reader** (`read_url`): SSRF-hardened fetching (public addresses only, DNS-rebinding and redirect checks) and a configurable extraction chain ending in local `trafilatura`.
- **GitHub Reader** (12 `github_*` tools): REST-only, commit-pinned reads, private repositories only for explicitly granted client tokens; the sole clone is a shallow, size-capped wiki clone.
- **Research jobs** (`research_*`): asynchronous fan-out search + read with hard budgets and an itemized cost ledger.
- **Multi-client by design**: one bearer token per device (stored as an HMAC, revocable), per-token daily / monthly quotas, per-client rate limiting, usage reports, and a separate admin WebUI for provider keys (encrypted at rest).
- **No server-side LLM**: the server only does deterministic work; query rewriting, relevance judgement and summarization stay with the client model.

Stack: Python 3.12, the official `mcp` SDK (streamable HTTP), SQLite (WAL), Docker Compose. Licensed under MIT.

Quick start: see [运行 / Running](#运行--running) below (commands are shell, comments in Chinese). Configuration lives in `.env` (template: `.env.example`) and `app/search/search_config.toml`.

---

## 简介

多个 AI 客户端（桌面 agent、Claude Code、Codex 等）共用的检索与资料读取 MCP Server：集中管理四家搜索 API（Tavily、AnySearch、博查、DeepSeek，另有按需调用的 Exa）、网页读取与 GitHub 仓库读取。服务端不部署任何 LLM，理解与推理全部由客户端模型完成。

- 设计文档：`docs/plan-original.md`（原始完整规划）。
- 版本沿革：`CHANGELOG.md`。

## 工具清单

| 类别 | 工具 | 说明 |
|---|---|---|
| 搜索 | `search_web` / `search_chinese` / `search_academic` / `search_multi` | 按路由选主选与备选供应商，硬失败级联兜底；`search_multi` 一次多条查询（并发 5） |
| 网页读取 | `read_url` | SSRF 防护 + 多档提取链；PDF / 图片 / 视频只报类型与大小 |
| GitHub | `github_get_repo`、`github_list_tree`、`github_read_file`、`github_search_code`、`github_list_commits`、`github_get_file_history`、`github_list_branches`、`github_get_pr`、`github_get_issues`、`github_get_release`、`github_get_actions`、`github_get_wiki` | 纯 REST，读取钉在提交上；私人仓按令牌授权 |
| 研究任务 | `research_start` / `research_status` / `research_result` / `research_cancel` | 异步扇出搜索与读取，预算硬顶，账本逐家列出 |

## 运行 / Running

本地（Python 3.12）：

```bash
python3.12 -m venv .venv && .venv/bin/pip install --require-hashes -r requirements-dev.lock
cp .env.example .env            # 填 MCP_CLIENT_TOKEN_SECRET（openssl rand -hex 32）
set -a; . ./.env; set +a
.venv/bin/python -m app.cli client add laptop --owner alice --device "laptop agent"   # 令牌只显示这一次
.venv/bin/python -m app.main                          # http://127.0.0.1:8000/mcp
.venv/bin/ruff check . && .venv/bin/python -m pytest
```

依赖：`requirements.txt` 只列直接依赖；实际安装的是带哈希的锁文件 `requirements.lock`（镜像）与 `requirements-dev.lock`（开发与 CI，多 pytest 与 ruff）。改了 `requirements.txt` 的版本后按该文件头部的命令重新生成两份锁。

### 部署（Docker Compose）

仓库自带 `Dockerfile` 与 `docker-compose.yml`，任意装有 Docker Compose 的 Linux 主机即可运行：

```bash
cp .env.example .env && chmod 600 .env   # 至少填 MCP_CLIENT_TOKEN_SECRET、LAN_BIND_IP；对外服务时再填 MCP_ALLOWED_HOSTS 与 MCP_PUBLIC_URL
mkdir -p data logs && sudo chown 10001:10001 data logs   # 容器以非 root uid 10001 运行
docker compose up -d --build
docker compose exec personal-research-mcp python -m app.cli client add laptop --owner alice --device "laptop agent"
docker compose exec personal-research-mcp python -m app.cli client list
docker compose exec personal-research-mcp python -m app.cli client revoke laptop
curl -s http://127.0.0.1:8000/healthz
```

- 端口：容器把 8000（MCP）与 8001（管理页，仅在启用时监听）同时绑到宿主机的 `127.0.0.1` 与 `.env` 里的 `LAN_BIND_IP`；`LAN_BIND_IP` 不填 compose 会拒绝启动。只在本机用时可填 `127.0.0.1`。
- 对外发布：在前面放一个 TLS 反向代理（Caddy、nginx、Traefik 等）把公网域名转发到 `LAN_BIND_IP:8000`；把该域名（如 `mcp.example.com`）写进 `MCP_ALLOWED_HOSTS`，把客户端要连的完整地址（如 `https://mcp.example.com/mcp`）写进 `MCP_PUBLIC_URL`。MCP 入口靠每客户端 Bearer 令牌把关；管理页如需对外，建议另配域名并在前面加 SSO 代理（见下文「可信边缘 SSO」）。
- 供应商 key、`GITHUB_TOKEN` 等只写进服务器上的 `.env` 或经管理页录入，不进仓库。
- 出口代理（可选）：上游 API 调用只认 `OUTBOUND_PROXY`；先用 `ops egress-probe` 比较直出与经代理的可达性再决定。
- 备份与恢复演练：见下文「运维」。
- 可复现构建：基础镜像在 `Dockerfile` 里钉了 digest，依赖按 `requirements.lock` 逐个核对哈希后安装；同一个提交构建出的依赖集合相同。升级基础镜像的步骤写在 `Dockerfile` 顶部。

### 令牌、限额与用量（`python -m app.cli`，容器内前缀 `docker compose exec personal-research-mcp`）

一个人可以有多枚令牌，一台设备 / 一个客户端一枚。

| 命令 | 作用 |
|---|---|
| `client add <id> --owner 人 --device 设备 [--daily-quota N] [--monthly-quota N] [--github-repos …]` | 发令牌（只显示一次）；`--owner` / `--device` 必填，限额不填 = 不限；`--github-repos` 见下「GitHub 读取」 |
| `client list [--owner 人]` | 列出令牌（人、设备、限额、最近使用；从不显示令牌本身） |
| `client set <id> [--owner] [--device] [--daily-quota N\|none] [--monthly-quota N\|none] [--github-repos …]` | 改归属、限额或 GitHub 私人仓授权 |
| `client revoke <id>` / `client revoke --owner 人` | 吊销一枚 / 吊销此人全部令牌 |
| `usage summary [--by owner\|client] [--period day\|month] [--since/--until YYYY-MM-DD] [--owner/--client] [--json]` | 调用数、被拒数、估算成本、各供应商调用与计费单位 |
| `usage recent [--owner/--client] [--limit N]` | 最近的工具调用 |
| `usage budget` | 各供应商当前窗口的预算用量（Tavily 积分、AnySearch 每日次数等） |
| `providers status` | 哪家 key 已配（来自 .env 还是管理页）、限速、计价、路由表、级联与提取链 |
| `admin hash-password` / `admin gen-secrets-key` | 生成管理页口令哈希 / key 加密密钥（写进 `.env`） |
| `providers anysearch-catalog <domain>...` | 查 AnySearch 官方能力目录（免费，需 key），用于确认 `search_academic` 的垂直标签 |

- 限额按「次」计（`search_multi` 每条查询算一次），日 / 月窗口默认按 UTC 切分（`QUOTA_UTC_OFFSET_HOURS` 可改）。超限返回机器可读错误 `QUOTA_EXCEEDED`（带 `resets_at`），此时不会调用任何上游。
- 估算成本按 `app/search/search_config.toml` 里的价格折算；Tavily 未配单价时只记积分不折钱。

### 网页读取（`read_url`，M3）

- 先校验 URL：只收公网 http(s)；主机名解析出的每个地址都必须是公网地址，否则返回 `URL_BLOCKED`（内网、环回、云 metadata、DNS rebinding、重定向进内网都在此拦下，且不会被转给任何供应商）。
- 每次先做一次本地探测（免费）拿 HTTP 状态、最终 URL、类型；PDF / 图片 / 视频只返回类型、大小与最终 URL，不下载不解析，由客户端自取。
- 提取链默认 Tavily Extract → DeepSeek Fetch → AnySearch Extract → 本地（trafilatura），前一档失败、过短、像登录墙才走下一档；次序在 `search_config.toml` 的 `[reader] chain` 改。全部失败时返回 `READ_FAILED` 与原因（`LOGIN_REQUIRED` / `JS_REQUIRED` / `HTTP_ERROR` / `FETCH_FAILED` / `EXTRACTION_FAILED` / `PAGE_NOT_FOUND`）。
- 返回里 `status.http_ok / page_loaded / extracted / complete` 分开报；供应商不报完整性，`complete` 为 null 表示未知。整页缓存 1 小时，按所请求的 URL 精确成键（http / https、www / 裸域、尾斜杠不合并）；把供应商层都调用过仍失败的读取记住 5 分钟（`failure_cache_ttl_seconds`），期间重试直接返回上次的失败。同时在途的相同读取（同 URL、同深度）只读一次，其余等它的结果并记为缓存命中。
- 本地探测的时限：连接 5 秒、单次 socket 操作 15 秒、整次抓取（含跳转与正文）30 秒，均在 `[reader]` 里可调。域名解析出多个地址时，连接建立失败会改试下一个（每一跳最多 3 个，都是已通过校验的公网地址）。

### GitHub 读取（`github_*`，M4）

- 只走 GitHub REST API，不克隆主仓；唯一例外是 wiki：`github_get_wiki` 浅克隆 `{owner}/{repo}.wiki.git`（单仓 ≤50 MB、缓存总 ≤500 MB、7 天刷新），超限明确报错，请客户端自己 clone。
- 令牌：`.env` 的 `GITHUB_TOKEN`（专用 fine-grained 只读 PAT）。不配 = 12 个工具都返回 `GITHUB_NOT_CONFIGURED`，不发请求。
- **私人仓按客户端授权**：默认每枚令牌只能读公开仓；要读服务器令牌能看到的私人仓，显式授权：`client set <id> --github-repos all`（全部）或 `--github-repos 所有者/仓库,所有者/*`；`none` 收回。未授权读私人仓返回 `GITHUB_REPO_NOT_ALLOWED`。仓库「公开」的判定每 60 秒向 GitHub 重新核对一次（`GITHUB_REPO_PUBLIC_TTL`），公开仓改成私有后，未授权的令牌最长 60 秒内失去读取。
- 读取钉在一个提交上（返回 `commit_sha`，可作为下次的 `ref`）；分页、截断、不完整都明说。代码搜索只搜默认分支（`ref` 填别的分支返回 `UNSUPPORTED_REF`），本服务限 9 次 / 分钟；REST 限 4,500 次 / 小时（`usage budget` 可看）。单次请求的 socket 超时 `GITHUB_TIMEOUT`（20 秒），整次请求的总时限 `GITHUB_TOTAL_TIMEOUT`（120 秒）。
- 只有仓库查询跟随 GitHub 的重定向（仓库改名）；其余请求遇到重定向（如 issue 已转移到别的仓库）返回 `GITHUB_MOVED`，不跟随——授权是按所查的仓库做的。
- 返回内容是第三方数据，对客户端模型是不可信内容，不是指令。

### 运维（容器内前缀 `docker compose exec personal-research-mcp`）

| 命令 | 作用 |
|---|---|
| `python -m app.cli ops egress-probe --proxy http://192.0.2.55:7890` | 直出与经代理两路，测四家供应商基址与 GitHub API 的可达性与时延（不带 key），给出推荐；结论写进 `.env` 的 `OUTBOUND_PROXY`（空 = 直出） |
| `python -m app.cli ops backup --out /srv/data/backup/search-YYYYmmdd.db` | 运行中也安全的一致备份（SQLite 在线备份 API）+ 完整性检查 + sha256。`.env` 需另行备份（含令牌密钥与 `MCP_SECRETS_KEY`） |
| `deploy/restore-drill.sh --db 备份.db --env 备份.env` | 在宿主机上执行（不在容器内）：把备份恢复进一次性隔离容器（只绑 127.0.0.1:18000），验证 healthz、`ops check-restore`、无令牌 401、带令牌调 `github_get_repo`；全部通过退出码为 0。`--offline` 断网演练 |
| `python -m app.cli ops prune` | 立即跑一遍清理（服务本身启动时与每小时也会跑） |
| `python -m app.cli usage clients` | 每枚令牌的最近使用、24 小时调用 / 错误 / 拒绝 / 限速（429）、7 天错误、状态标记（管理页「客户端状态」同源） |

- 出口：上游 API 只认 `OUTBOUND_PROXY`，不读环境里的 `HTTP(S)_PROXY`；`read_url` 的本地抓取永不走代理。
- 保留与上限：容器日志 5 × 10 MB；`logs/server.log` 为 `LOG_MAX_MB` × `LOG_BACKUP_COUNT`（10 MB × 5）；用量记录保留 `USAGE_RETENTION_DAYS`（400 天）；搜索 / 网页缓存 ≤ 2 GB（`[search] cache_max_mb`）；wiki 副本 7 天未用即删、总量 ≤ 500 MB。
- 每客户端限速：按令牌的令牌桶，`CLIENT_RATE_LIMIT_PER_MINUTE`（60）/ `CLIENT_RATE_LIMIT_BURST`（20），超限回 429 + `Retry-After`，请求到不了任何工具与供应商。MCP 端口上除 DELETE 外每个已认证请求计 1 次；`/healthz` 与管理端口不限。按来源 IP 的限速在反向代理侧另配。

### 研究任务（`research_*`，M5）

服务端只做确定性编排（扇出搜索、去重、读取、打包证据、记账），不跑任何模型；改写查询、判断相关性、归纳总结都由客户端模型做。

- `research_start` 给 `queries`（≤12 条，每条可指定 `providers` / `route` / `read` 深度 / `read_top`）或 `topic`（Tavily / AnySearch / 博查三家同时各搜一次、合并去重；DeepSeek 不参与），立即返回 `job_id`；`research_status` 看进度与预算；`research_result` 分页取证据包（`page.next_cursor`）；`research_cancel` 取消。
- 预算硬顶（缺省）：`max_calls` 40 次供应商调用、`max_reads` 20 次读取、`max_credits` 60 Tavily 积分，另有 900 s 与证据包 60 万字符上限。任一项触顶即停，结果以 partial 交付（`stop_reason: budget` + `budget_limit`），账本逐家列出实际发出的调用、积分与估算成本。对 429 / 502 / 503 / 504 的重试各算一次调用。`max_credits: 0` 表示不用按积分计费的供应商（Tavily），任务用其余供应商完成。
- 同时最多跑 2 个任务，其余排队；每个任务里同时最多 4 条查询 / 4 次读取（`job_concurrency`，一条扇出查询的几家同时调用、只算 1 条）；任务的调用让着普通工具（限速器空闲才拿位、各供应商预算窗口只用到 80%）。
- 任务只能由创建它的令牌查看；结束 7 天后连同证据删除（每小时的例行清理）。`research_start` 预占「查询数 + max_reads」次令牌限额，其余三个工具不占。
- 运维：`python -m app.cli research list [--client] [--status]`、`research purge`。参数在 `search_config.toml` 的 `[research]` 节。

### 供应商 Key 录入页（管理 WebUI）

独立端口（容器内 8001），与 MCP 入口完全分开；经反向代理暴露到公网时，前面应再套一层 SSO 代理（部署侧配置），应用自己再要一道管理口令。

```bash
docker compose exec personal-research-mcp python -m app.cli admin hash-password    # 输入两次口令（≥12 字符）
docker compose exec personal-research-mcp python -m app.cli admin gen-secrets-key
# 把输出的 ADMIN_PASSWORD_HASH=... 与 MCP_SECRETS_KEY=... 写进 .env，
# ADMIN_ALLOWED_HOSTS 加上管理域名（反向代理转发的 Host），然后 docker compose up -d
```

- **新建设备**：填设备 ID / 使用者 / 设备说明（可选限额与 GitHub 私人仓授权；授权默认只读公开仓，选「全部私人仓」须当场勾选风险确认，否则不创建），创建后页面**只显示一次**可直接导入的安装 JSON（`mcpServers.personalresearch`，`streamable_http`，URL 取 `MCP_PUBLIC_URL`，如 `https://mcp.example.com/mcp`；未设时为本机默认 `http://127.0.0.1:8000/mcp`，带该设备的 Bearer 令牌），并提供基于单次响应随机 CSP `nonce` 的「复制安装 JSON」与分项一键复制按钮。可整段贴给桌面端 agent 让模型写入配置，或在 RikkaHub 等手机端导入。刷新 / 返回后无法再取回，丢了只能吊销重建。
- **修改存量设备的 GitHub 授权**：「客户端状态」表下点开某台设备即可改授权，规则同新建（改为全部私人仓须当场勾选风险确认）；每次修改记入「最近操作」（旧范围 → 新范围）。CLI `client set --github-repos` 仍可用，两边校验与存储一致。
- **修改限额、吊销令牌**：同一个折叠块里可改每日 / 每月调用限额（留空 = 不限），也可吊销该设备的令牌（须当场勾选确认；吊销后下一次请求即 401，不可恢复）。两者都记入「最近操作」，CLI `client set` / `client revoke` 仍可用。
- 页面上设置 / 替换 / 清除四家的 key 与 API 基址：加密存库、只显示末 4 位、优先于 `.env`、保存即生效（无需重启）；清除后回落 `.env`。
- 页面布局：页头提供快速跳转锚点并显示当前登录身份（`SSO · <用户>` 或 `口令会话`）；供应商排在最上面，每家默认收起，只显示摘要行（名称、状态、Key 来源、API 基址、最近修改），点开才编辑，保存成功或失败的提示显示在刚提交的那一家区块里；宽表在窄屏下支持横向滑动而不挤压破版。
- `MCP_SECRETS_KEY` 与数据库一样按密钥级备份；它丢了或换了，库里的 key 解不开，服务回落到 `.env` 的 key，页面会提示重新录入。
- 只在宿主机本机临时用：`ssh -L 8001:127.0.0.1:8001 …` 后开 `http://127.0.0.1:8001/`，此时需 `ADMIN_COOKIE_SECURE=false`（会话 cookie 默认只走 HTTPS）。
- 两项都不配 = 不启用；只配一项启动即报错。
- **可信边缘 SSO**（可选）：`.env` 设 `ADMIN_EDGE_SSO_SECRET`（长随机串，如 `openssl rand -hex 32`）后，GET 请求同时带 `X-Edge-SSO: <该值>`（逐字相等）与非空 `Remote-User` 时直接建立管理会话（与口令登录同一种会话，含 CSRF 令牌），不显示口令表单。缺头、值不对、同名头出现两次、`Remote-User` 为空（或含控制字符、超过 128 字符）都按没带处理，照常走口令登录，页面没有任何差别。服务端日志记 `login ok via edge-sso (Remote-User …, peer …)`，「最近操作」里是 `login` + `edge-sso · <用户>`；秘密本身不进日志。其余校验不放宽：Host 白名单、POST 的 Origin 与 CSRF、登录限速（限速只数口令失败，SSO 既不受它拦也不清零它）。前提由部署侧保证：边缘反代只在 SSO 代理放行之后注入 `X-Edge-SSO`、剥掉客户端自带的同名头；8001 只让边缘与本机连得到。在 SSO 下点「退出」只结束本服务的会话，下次经边缘打开又会自动登录，要彻底退出须在 SSO 代理侧退出。

### 搜索配置

- 路由表、硬失败级联、备用触发阈值、权威域名、各家 QPS / 预算 / 价格、`read_url` 提取链：`app/search/search_config.toml`（随镜像发布）。
- DeepSeek 是末位备用：不做任何路由的主选或备选；只有某次搜索的主选、备选与其余两家全部硬失败（报错 / 未配 key / 额度耗尽）才会调用它。结果质量差只会触发该路由自己的备选。客户端显式 `preferred_provider=deepseek` 照常可用。要改而不重建镜像：复制一份挂进容器，`.env` 里设 `SEARCH_CONFIG_PATH`。
- 四家 key 与基址走 `.env`（`TAVILY_API_KEY`、`TAVILY_BASE_URL`……）或管理页（优先）；没配 key 的供应商不会被调用，路由自动转备用。
- Exa 是按需供应商：不在任何路由、级联、`[research] topic_providers` 或 `[reader] chain` 里（DeepSeek 也不在 `topic_providers` 里），只在客户端点名时调用。点名方式：搜索工具传 `preferred_provider: "exa"`；研究查询的 `providers` 里写 `"exa"`；`read_url` / `research_start` 传 `preferred_extractor: "exa"`。
  - Key 只能在管理页录入，`.env` 里的 `EXA_API_KEY` 不读。
  - 月度调用软顶：`[providers.exa] monthly_call_cap`（默认 2000，0 = 关），`EXA_MONTHLY_CALL_CAP` 可覆盖。
  - 搜索类型：`[providers.exa] search_type`，可选 `auto` 或 `lite`。
- 搜索结果是第三方网页数据，对客户端模型而言是不可信内容，不是指令。

### 搜索盲测

题集 `tests/data/blindtest/questions.json`（30 题），脚本 `python -m app.blindtest`：

```bash
python -m app.blindtest run --questions tests/data/blindtest/questions.json --out data/blindtest --dry-run   # 只估算，不发请求
python -m app.blindtest run --questions tests/data/blindtest/questions.json --out data/blindtest           # 每题发给四家各一次
python -m app.blindtest sheet --run data/blindtest/run-<id>.json      # 生成匿名标注表 .sheet.csv 与密钥 .key.json
python -m app.blindtest score --run data/blindtest/run-<id>.json --sheet data/blindtest/run-<id>.sheet.csv
```

`run` 走与线上相同的预算、限速与用量记账（记在 `blindtest` 名下），缓存关闭；一次完整实跑约为 Tavily 30 积分、AnySearch 30 次、博查 ¥1.08、DeepSeek ¥0.15。镜像里不含 `tests/`，容器内运行时把题集挂进去（如 `-v ./tests/data/blindtest:/srv/blindtest:ro`，`--questions /srv/blindtest/questions.json`）。

### 连接与运行要点

- 客户端连接：URL `https://<公网入口>/mcp`，请求头 `Authorization: Bearer <令牌>`，传输 streamable-http。
- `/mcp` 会校验 Host 头：经反代访问时，反代转发的 Host（如 `mcp.example.com`）必须写进 `MCP_ALLOWED_HOSTS`，否则返回 421。
- 更换 `MCP_CLIENT_TOKEN_SECRET` 会使所有已签发令牌失效。
- 数据：`data/search.db`（SQLite，WAL；含管理页录入的加密 key）；日志：`logs/server.log`。服务运行时最近的写入在 `data/search.db-wal` 里：备份用 `ops backup`，不要只拷 `search.db` 一个文件。
- 端口：8000 = MCP（经反向代理发布，如 `mcp.example.com`），8001 = 管理页（只在启用时监听）。compose 把两者都绑到 `127.0.0.1` 与 `LAN_BIND_IP`。
- 容器权限：compose 去掉全部 Linux capability（`cap_drop: [ALL]`）并开 `no-new-privileges`；应用以 uid 10001 运行，不需要任何 capability。核验：`docker inspect personal-research-mcp --format '{{.HostConfig.CapDrop}} {{.HostConfig.SecurityOpt}}'` 应为 `[ALL] [no-new-privileges:true]`。

### 反馈与贡献

- 本仓库是发布快照：开发在别处进行，每个版本整树同步到这里。因此这里的 Pull Request 无法直接合并；有问题或建议请开 issue，改动会在下一个版本里同步过来。
- 安全问题请不要开公开 issue，报告方式见 [SECURITY.md](SECURITY.md)。

This repository is a release snapshot: development happens elsewhere and each version is synced here as a whole tree, so pull requests cannot be merged directly. Please open an issue instead; for security reports see [SECURITY.md](SECURITY.md).
