# Changelog

## 0.12.0（2026-12-29）

### 第二轮评审：单次调用开销减半，修复 30 个经复现的潜在缺陷（无 schema 变更，仍为 7）

依据：所有者 2026-12-29 直接指示（重新审视整个项目：性能、代码量、潜在缺陷、设计），没有对应的工单。21 个工具、参数与返回结构都不变；新增一个错误码 `GITHUB_MOVED`，一处语义变化（研究任务 `max_credits = 0`，见下）。

性能：

- 数据库连接改为常驻的小连接池（空闲最多留 16 个，后进先出）。此前每次数据库操作各开各关一个连接，而 WAL 库在最后一个连接关闭时会做一次完整的检查点并 fsync——等于每步操作都做一次。一次缓存命中的搜索里 5 步数据库操作合计 4.9 毫秒 → 约 0.5 毫秒。没有用「每线程一个连接」：工作线程会来去，线程结束后留下的连接要等垃圾回收才关（实测 1,000 个短命线程后仍有约 60 个文件描述符开着）；连接池里每个连接要么空闲、要么只在一个调用方手里，停机时全部关闭。
- 端到端（`python -m tests.bench.overhead`：真实服务进程，上游用即时返回的替身，限速关闭；4 核沙箱上0.11.0 两轮、0.12.0 四轮的范围）：

  | 场景 | 0.11.0 | 0.12.0 |
  |---|---|---|
  | `research_status`，单路，中位时延 | 8.2–8.6 ms | 4.0–4.4 ms |
  | 缓存命中的搜索，单路，中位时延 | 10.7–11.8 ms | 5.5 ms |
  | 缓存命中的 `read_url`，单路，中位时延 | 10.7–11.4 ms | 4.9 ms |
  | 未命中的搜索，单路，中位时延 | 18.9–19.0 ms | 8.1–8.6 ms |
  | 未命中的搜索，16 路并发，吞吐 | 50–51 次/秒 | 88–92 次/秒 |
  | 未命中的搜索，16 路并发，p99 | 468–492 ms | 274–312 ms |

  这是服务自身的开销；真实调用的时延由上游决定（0.3–3 秒），所以用户感受到的变化在 1–5% 量级。剩下的约 4 毫秒是 MCP SDK 与 HTTP 栈本身（不执行任何工具代码的 `tools/list` 就要 4.2–4.6 毫秒）。
- 单条自动提交的写也排进进程内写锁（`Database.write()`）。吞吐不变，中位时延高约 10%，16 路并发时的 p99：缓存命中的搜索 260–380 → 150–170 毫秒，未命中的 640–800 → 255–265 毫秒。**这推翻了 0.11.0「评估后未改」的结论**：当时的测量被「每次操作一个连接」的开销主导，连接常驻后重测，结论相反；`app/services/database.py` 里的旧注释已改正。
- 评估后未采用：`uvloop` + `httptools`、MCP 的 JSON 应答模式（各自只快 10–15%，在噪声范围内，且要加依赖或改协议行为）；`synchronous=NORMAL`（每次调用再省约 0.3 毫秒，代价是断电时可能丢最后几条记账）。

GitHub 读取：

- **越权读取**：GitHub 对已转移的 issue / PR 返回重定向，此前会被跟随，于是经过授权检查的是甲仓、读到的却是乙仓的内容（可以是调用方无权读的私人仓）。现在只有仓库查询本身跟随重定向（改名），其余请求遇到重定向返回新错误码 `GITHUB_MOVED`。
- 私人仓改名后，拒绝信息不再带出它的新名字。
- 目录树、文件、diff 与 wiki 的缓存键加入仓库 ID：仓库删除后原名被另一个仓库占用时，不再读到旧仓库的内容。
- wiki 克隆卡住时到时限即结束并释放锁（此前可一直占住该仓的 wiki 读取）；缓存目录是相对路径或符号链接时不再误报「越界」。
- wiki 页只读了一部分时不再报 `complete: true`；PR diff 翻页落在多字节字符中间时不再原地不动；行号按 `\n` 计（与 git 一致，此前 `\r`、换页符等也算换行）；名字形如清理残留目录的仓库，其 wiki 不再被当残留删掉。

搜索与记账：

- 429 / 502 / 503 / 504 的重试改在网关里逐次计量：每次重试各占一个限速名额、一条预算记录，在研究任务里各算一次调用。此前重试发生在适配器内部，三者都看不见——`requests` 预算 3 次实际可发出 6 次，`max_calls` 2 实际发 4 次。重试被本地预算或限速拒绝时，报告的仍是供应商的应答。
- 请求已发出而没等到应答（读超时、连接中途断开、总时限）时保留预占的额度，与「调用方取消」同一规则（预算宁多记不少记）。连接都没建立的失败仍记 0。
- 调用方恰在供应商应答到达的同一时刻离开时，记账行不再停在 `pending`。
- 排队等限速名额的调用被取消后归还名额。此前 21 个被取消的等待者会让 4 QPS 的限速器「饱和」5 秒，下一次搜索直接走付费的后备供应商。
- 供应商返回超出 UTC 可表示范围的日期（如东八区的公元 1 年 1 月 1 日）时按「无日期」处理，此前整次调用在付费之后报 `INTERNAL_ERROR`。
- 查询串不是 UTF-8（如 GBK 编码的中文参数）的不同页面不再被当成同一页去重。
- 供应商 JSON 里的孤立代理字符（被 UTF-16 后端截成半个的 emoji）替换为 U+FFFD。此前它会让已付费的调用在写缓存时失败，并让整个研究任务以 `INTERNAL_ERROR` 结束、丢掉全部证据。缓存写入失败也不再丢掉已拿到的结果。
- AnySearch 能力目录获取失败后记住 60 秒，不再在每次学术搜索前重取；遇到 429 / 502 / 503 / 504 先再试一次，仍失败才记住。

研究任务：

- 任务的调用名额改在供应商预算检查通过之后才占用。此前先占名额再查预算，期间另一条调用会撞上「`max_calls` 已满」并使整个任务停止——而一个请求都没发出。
- 搜索阶段被打断（关停、异常）时，已完成查询的结果照样入库，与提示语「已收集的证据保留」一致；单条查询的意外错误只记为该条查询的错误，不再连带取消其余查询。
- 只合并真正相同的查询：`time_range`、`max_results` 不同的同名查询不再被悄悄丢弃；只有读取设置不同的，合并为一条并取较强的读取设置。
- `budget.max_credits = 0` 现在表示「不用按积分计费的供应商」，任务照常用其余供应商完成。此前第一次尝试即令任务停止：一个请求不发，限额照扣。
- `research_cancel` 优先于任务已经触发的预算上限：最终状态为 `cancelled`，与返回的提示一致。
- 运行中的 `progress.reads_done` 只数已完成的读取（此前把刚开始的也算上）；`budget.reads_used` 仍是已占用数。
- 过期任务由每小时的例行清理删除。此前只在提交或结束另一个任务时才清，空闲的服务上过期任务一直可读。

读取器、管理端与运维命令：

- **拒绝服务**：一个 50 KB 的特制页面可让本地抽取的一条正则回溯数秒（200 KB 约 48 秒；按平方推算，5 MB 的下载上限对应数小时），期间整个服务无响应（正则执行不释放 GIL）。已改为线性匹配。本地抽取另限 4 个并发线程，解析缓慢的页面占不满处理认证与数据库的线程池。
- 本地抽取抛出的任何异常记为该层失败（`EXTRACTION_ERROR`）并照常记住失败，不再让整次调用在付费层跑完之后报 `INTERNAL_ERROR`、且每次重试都重新付费。`charset` 标签不是文本编码、JSON 嵌套过深时按原文返回。
- 没有 Content-Type 的 HTML 按 HTML 抽取（此前原样返回标记）。URL 里的 DEL 字符在校验阶段拒绝。
- 研究任务停止后降级到本地层读到的副本不再写入共享缓存（此前其他客户端一小时内读同一页都拿到这份降级副本）。
- 管理页登录限流在并发请求下失效：60 个并发猜测全部被校验（上限 10 次），藏在其中的正确口令可以登录。现在逐个校验，轮到时再查一次上限。
- `ops backup` 失败后不留空文件（此前重试会报「已存在」），SQLite 错误按普通错误报告；`ops egress-probe` 补上缺失的退出码。

代码量：

- 删除一个无调用方的辅助函数。扫描结果：`app/` 12,278 行非空非注释代码中，跨文件重复的 6 行片段 26 处（0.2%），无调用方的代码仅此一处——没有可以「白删」的部分。本版 `app/` 净增约 450 行，几乎都是上述修复。

对本次改动自身的独立复审（合并前，针对上面这些改动引入的问题；4 项，均已修复并留回归测试）：

- **连接池引入的缺陷**：读研究结果的一处查询没有读完游标就归还连接，下一个借到这条连接的写操作会失败（`database is locked`），极少数时机下写入被静默丢弃（压力测试：25,950 次写丢 17 次；0.11.0 每次关闭连接，没有这个问题）。现在连接归还时一律结束未读完的游标，同一压力测试 23,335 次写丢 0 次。
- 本地抽取的并发上限让「供应商层已答复的读取」排队等一个抽取名额（只为顺带取页面标题与元数据）。名额占满时改为跳过这一步：那一次的结果可能没有标题与元数据，正文不受影响。
- 重试移到网关后，AnySearch 能力目录查询失去了重试（见上）。
- 仓库改名或转移后，元数据缓存里的旧名在过期前（最长 10 分钟）让该仓的每次调用都报 `GITHUB_MOVED`。现在遇到 `GITHUB_MOVED` 且仓库来自缓存时重新查一次仓库再试；真正转移走的 issue / PR 仍然报 `GITHUB_MOVED`。GitHub 对改名仓库的应答方式依据其文档，未用真实 API 核实。

未解决 / 已知限制：

- 一个标签带上万个属性的页面会让 HTML 解析器（libxml2）耗时按平方增长（16,000 个属性约 4 秒）。解析时不占 GIL，并发上限 4 也挡住了线程池被占满，但单次读取本身没有时限。
- GitHub 对不存在的 `ref` 可能返回 422（映射为 `GITHUB_INVALID_REQUEST`）而不是 404；未用真实 API 核实，未改。

部署注意：

- 无 schema 变更，无新配置，无新依赖。镜像须重新构建（`docker compose up -d --build`）。
- **服务运行期间 `data/search.db-wal` 会一直存在且有内容**（此前每步操作后都被清空，几乎总是空的）。备份请用 `ops backup`（在线备份，不受影响）；若直接拷贝文件，必须连 `search.db-wal` 一起拷，或先正常停止服务——正常停止（以及每条 CLI 命令结束）时连接全部关闭，WAL 并回主文件后删除。被强杀时 WAL 留在原处，下次打开由 SQLite 自动恢复，不丢数据。

## 0.11.0（2026-12-23）

### 评审改进（无 schema 变更，仍为 7）

依据：所有者 2026-12-23 直接指示（先做一轮代码评审，再把评审列出的十项全部落地），没有对应的工单。

安全与正确性：

- GitHub：仓库「公开」的判定只缓存 60 秒（`GITHUB_REPO_PUBLIC_TTL`，0–600，0 = 每次都问 GitHub），其余仓库元数据仍缓存 10 分钟。此前公开仓改成私有后，未授权的令牌最长还能读 10 分钟，现在最长 60 秒。代价：持续读同一个公开仓时，每分钟多一次 `GET /repos/{owner}/{repo}`。
- GitHub：仓库元数据缓存设上限 256 条（最久未用的先淘汰）。此前没有上限，可被随意构造的仓库名撑大。
- 上游调用加总时限。单次操作超时每收到一块数据就重新计时，慢速滴流的响应此前可以无限期占住一次工具调用：
  - 供应商请求：每次尝试的总时限 = 2 × 该次的超时（搜索默认 30 秒，提取默认 70 秒），超时报 `TIMEOUT`；
  - GitHub 请求：`GITHUB_TOTAL_TIMEOUT`（默认 120 秒），超时报 `GITHUB_TIMEOUT`。

管理页：

- 「客户端状态」表下每台设备的折叠块里新增两项，此前都只能用 CLI：
  - **调用限额**：改每日 / 每月限额（留空 = 不限），与 `client set --daily-quota / --monthly-quota` 同路；
  - **吊销令牌**：须当场勾选确认；吊销后该设备下一次请求即 401，不可恢复，记录保留。
- 两项都写审计（`client_quota_changed`：旧限额 → 新限额；`client_revoked`），带操作者；表单带上打开时的值，期间被 CLI 或另一页面改过则 409、不覆盖。Host / Origin / CSRF / 登录校验与其余表单相同。

读取：

- `read_url` 合并同时在途的相同读取（同 URL、同深度）：先到的去读，其余等它的结果并记为缓存命中，不再各自走一遍提取链、各付一次费。它失败时等待者重新查看（失败已被记住就直接返回，否则自己读一次），不继承它的异常，也只等这一次。普通调用不等研究任务的读取。页面缓存关闭时同样生效。
- `read_url` 的本地抓取在连接建立失败时改试下一个已校验的地址（每一跳最多 3 个）。此前只连解析出的第一个地址，AAAA 不通而 A 可用的站点会直接失败。只用 URL 校验已放行的地址；连接建立之后的失败与 TLS 失败不换地址。

构建与工程：

- 依赖锁文件：`requirements.lock` / `requirements-dev.lock` 把直接与间接依赖全部钉版本并带哈希，镜像与 CI 用 `pip install --require-hashes` 安装。此前只钉了 5 个直接依赖，其余间接依赖（锁文件共 44 个包）每次构建取当时的最新版。改 `requirements.txt` 后须重新生成锁（命令在该文件头部）。
- `Dockerfile` 的基础镜像钉到 digest（`python:3.12-slim` 2026-12-23 的多架构 index）。
- 新增 CI（`.github/workflows/ci.yml`）：`ruff check` + 全量 `pytest`，并构建一次镜像做导入检查。新增 lint 配置（`pyproject.toml` 的 `[tool.ruff]`：pyflakes、pycodestyle、bugbear、import 顺序；不卡行宽）。
- 新增开发依赖 `ruff==0.17.8`（只在开发与 CI 用，不进镜像）。

评估后未改的一项：

- 「单条自动提交的写（缓存写入、用量收尾、审计等）没有走进程内写锁」：实测让它们也排进写锁并没有好处，故不改，结论与数据写在 `app/services/database.py` 的 `transaction()` 注释里。5 路并发连续调用时总耗时 0.8 秒 → 2.7 秒（300 次调用）；16 路并发、每次调用中间隔 200 毫秒上游时延时，整次调用的 p99 为 260 毫秒 → 317 毫秒。

公开门面：

- 新增 `SECURITY.md`（漏洞报告方式）；README 末尾新增「反馈与贡献」。
- 文档、注释、管理页文案与测试夹具里残留的内部称呼换成中性说法。

部署注意：

- 无 schema 变更，无必填的新配置；两个新环境变量都有默认值。
- 镜像须重新构建（`docker compose up -d --build`）；构建时会按 digest 拉取基础镜像。

## 0.10.3（2026-12-11）

### 第 14 轮：公开化脱敏与公开门面（无功能变更，schema 仍为 7）

- 去标识：代码、配置样例、测试夹具与文档里的部署专用标识（真实入口域名、内网地址、客户端 ID、使用者称呼、设备标签、具体反代 / SSO / 网关产品名）一律换成中性占位（`mcp.example.com`、RFC 5737 文档地址段、`test-client` / `测试员` / `test device` 等）；SSRF 测试样本换成功能等价的非真实私网地址。行为逻辑不变。
- `MCP_PUBLIC_URL` 的代码默认值改为本机地址 `http://127.0.0.1:8000/mcp`；真实部署必须在 `.env` 里显式设置 `MCP_PUBLIC_URL`（以及 `MCP_ALLOWED_HOSTS`）。
- schema 迁移 v2 去掉了一条只针对单一部署的硬编码回填语句：已迁移过的库（v2 及以上）不受影响，新装初始化结果相同；只有现在才从 v1 升级的库，其存量客户端的使用者 / 设备说明留空，可用 `client set --owner --device` 补上。
- 删除内部部署规划文档 `docs/plan-adapted.md`（原始规划 `docs/plan-original.md` 保留）。
- 公开门面：新增 MIT `LICENSE`；README 改写为公开版（英文首屏简介、工具清单、通用 Docker Compose 部署说明），按轮次的开发沿革以本文件为准。

## 0.10.2（2026-11-29）

### 第 13 轮：管理页修改存量客户端的 GitHub 授权（无 schema 变更）

- 管理页「客户端状态」表新增「GitHub 授权」列；表下每台设备一个默认收起的折叠块，点开即可修改它的私人仓授权。三选一与新建设备相同：只读公开仓（NULL）/ 指定仓库 / 全部私人仓（`*`）。
- 改为「全部私人仓」与新建同规：风险提示在选中该项时立即出现在其正下方（纯 CSS），须勾选同处的确认框才保存，拒绝原因显示在同处；从「全部」收窄、在指定仓库之间修改或改回只读公开仓不需确认。
- 结果原地呈现：被拒时整页重绘，该设备的折叠块保持展开，原因写在块内，表单保留输入；保存成功后 303 回到 `/#cg-<设备 ID>`，成功提示只在该块内显示一次，刷新不会重复提交。表格同步显示新范围。
- 存储与校验与 CLI `client set --github-repos` 完全同路：都经 `ClientRegistry.update` → `normalize_repo_rule`，同一输入在两条路径存出的值一致，非法输入报同一条错误。
- 审计：每次修改写一条 `client_grant_changed`，说明为「设备 ID · GitHub：旧范围 → 新范围 · 操作者」（操作者为 `SSO <用户>` 或 `口令会话`；时间与来源地址照常记录）。改为全部私人仓时服务端另记一条 WARNING 日志。未变化的提交不写审计。
- 防覆盖：表单带上打开时的授权值；若期间已被 CLI 或另一页面改过，返回 409、不覆盖，并把表单换成当前值请管理员重新确认。
- 授权单选在窄屏下不再把圆点和文字拆到两行（新建设备表单同样受益）：原生单选保留在 DOM 中供键盘与表单使用，但不占行内空间，圆点改由标签的 `::before` 绘制。相关 CSS 改用类名与单选值选择器，不再绑定 `#gh-*`，以支持一页多个授权控件。
- 测试：`test_healthz_is_public` 改为对比 `app.__version__`（0.10.1 发版时该用例因写死 `0.10.0` 而失败）。

## 0.10.1（2026-11-28）

### 管理后台界面与易用性优化（无 schema 变更）

- 视觉层次与动效：补齐 `<details>` 折叠箭头旋转、`::details-content` 高度过渡与内容面板淡入动效（兼容 `prefers-reduced-motion: reduce`）；建立绿（正常/已配置/保存成功）、琥珀（从未使用/7 天未见/全部私人仓警示）、红（错误偏多/危险操作）、灰（未配置/次要操作）四级语义胶囊；`:root` 显式绑定 `color-scheme: light` / `dark` 并定制 `7px` 圆角细滚动条，消除浅色卡片出现深色原生粗滚动条的问题。
- 布局与窄屏适配：页头显示当前会话来源（`SSO · <用户>` 或 `口令会话`）与页内锚点速跳条；登录页改为 `410px` 居中窄卡片；供应商编辑与新建设备改为桌面双列自适应网格（指定仓库输入框仅在选中「指定仓库」或回显授权错误时展开），危险操作右推隔离防误触；宽表格外包横向滚动容器与纯 CSS 边缘阴影，窄屏表单字号调至 `16px` 避免 iOS Safari 聚焦时强制放大视口。
- 一次性安装页复制体验：`POST /clients` 返回的「设备已创建」页通过每响应独立随机的 CSP `script-src 'nonce-…'` 为「安装 JSON」「URL」「请求头」提供一键复制按钮与 `✓ 已复制` 反馈（兼容 Clipboard API 与本地 SSH 隧道回退复制）；管理首页 `/` 与登录页 `/login` 仍保持 100% 零脚本。

### 第 12 轮：令牌面收窄与容器加固（无 schema 变更）

- 容器加固：`docker-compose.yml` 给应用容器加 `cap_drop: [ALL]` 与 `security_opt: [no-new-privileges:true]`。应用本来就以非 root 的 uid 10001 运行，不需要任何 capability；wiki 浅克隆的 `git` 子进程在新限制下照常工作。
- 管理页新建设备的 GitHub 私人仓授权：原来的自由文本框改为三选一——只读公开仓（默认，存 NULL）/ 指定仓库（`owner/repo`、`owner/*`）/ 全部私人仓（`*`）。选「全部私人仓」时，风险提示立即显示在该选项下面（纯 CSS，无脚本），提交时必须勾选同一处的风险确认框，否则不创建，拒绝原因也显示在同一处。旧表单（没有单选项）在文本框里填 `all` / `*` 同样需要确认。审计记录与成功页写明授权范围，授予全部时服务端记一条 WARNING 日志。
- 行为变化：WebUI 上「填 all 一步创建」不再可行，需多勾一个确认框。CLI（`client add/set --github-repos all`）不变。

### 维护修复

- 备份用独占创建预留目标文件名，避免并发覆盖；源路径按文件 URI 转义，新备份在 POSIX 上仅所有者可读写。
- 管理页对非 ASCII CSRF 与一次性令牌、畸形 Origin、过多表单字段、非法基址及非十进制额度返回原有拒绝反馈，不再抛内部异常。并发创建相同设备 ID 在一个写事务里检查并插入。
- 公网 IPv6 字面量的 HTTP Host 与网页缓存标识保留方括号。
- `research_result(include_content=false)` 不再从 SQLite 读取正文列。搜索工具说明区分两家质量回退与硬失败级联，路由规则不变。
- 删除路由偏好分支内不可达的第二次相等判断。工具清单、默认配置、响应格式、版本号及 schema 不变。

## 0.10.0 — 性能与并发（并行化、合并重复请求、缓存统计不再全表扫描）+ 第 11 轮管理后台供应商页折叠（schema v7）

依据：性能与并发部分是所有者 2026-11-19 直接指示（先做评估，再把评估里的优化项一并实现；需裁定的四项由所有者当面裁定，见下），没有对应的工单。第 11 轮工单按所有者同日指示并入本版本：工单原定版本号 0.9.1，因为与本轮同一分支交付，统一为 0.10.0。

### 所有者裁定（2026-11-19）

- `search_multi` 并发数 2 → **5**（`[search.multi] concurrency`）。
- 研究任务 topic 模式三家**同时发**；一条扇出查询（topic，或查询里写了 `providers`）占 **1 个** `job_concurrency` 名额。
- `[research] job_concurrency` 2 → **4**（同一任务里同时进行的查询 / 读取数）。
- 缓存体积统计改为**新增 `size_bytes` 列**（schema v7），不用依赖 SQLite 版本的 `octet_length()`。

### 并行化

- 研究任务扇出（`SearchRouter.fanout`）：原来一家调完再调下一家，现在名单里的供应商同时调用；各家仍走自己的 QPS 限速器与预算。返回里的 attempts、notes 和合并顺序仍按名单顺序，与谁先返回无关。按真机中位延迟（Tavily 1.1 s / AnySearch 2.7 s / 博查 220 ms）估算，topic 每条查询约 4.0 s → 约 2.7 s（未在生产实测）。
- `search_multi`：5 条查询同时发出（原来两条两条跑）。按 Tavily 中位延迟估算约 3.3 s → 约 1.1 s。
- 研究任务内部的查询与读取并发 2 → 4。总调用次数、花费与各项预算硬顶不变；任务的调用照旧让着普通调用（QPS 只在空闲时拿，供应商预算只用到 80%）。
- `read_url`：供应商提取成功后，标题、日期与元数据原来要对探测拿到的页面再跑一遍完整的本地提取（解析 4 次，生成的 Markdown 直接丢掉），而且是在供应商返回之后串行跑。现在改为只取元数据（`extract_html_metadata`：一次 lxml 解析 + trafilatura 的元数据提取），并且在探测拿到页面后就放进工作线程，与供应商调用同时进行，不再占读取的关键路径。
  - 实测（本机）：这一步小文章 3.2 → 0.4 ms，GBK 中文页 11.7 → 0.5 ms，800 KB 大页面 1150 → 517 ms。标题、日期与元数据与完整提取逐项一致（测试覆盖四个夹具页面）。
  - 元数据提取出错不再让一次已付费的读取失败：记一条日志，`title` 等为空。
  - 本地层排第一时（`preferred_extractor: "local"`）不另跑元数据：本地层自己会提取。
- GitHub：`github_get_file_history(include_diff=true)` 的逐个提交详情、`github_get_issues(issue_number=…)` 的正文与评论，改为最多 3 个请求同时发（原来逐个）。GitHub 建议同一令牌的请求尽量串行，以免触发次级限流，所以并发压在 3。出错时报调用顺序上的第一个错误，与原来逐个请求时一致。

### 多设备同时调用

- 相同搜索合并：同一供应商、同一请求（与缓存同一个键）同时在途时，只有第一个真的调用上游，其余等它的结果，记为缓存命中（不计费、不占供应商预算）。原来 10 台设备同时搜同一个词会调 10 次上游、计 10 次费。
  - 第一个调用失败或没有结果时，不把错误转给等待者：等待者中的一个自己再调一次，与没有合并时每个调用方各调各的结果一致。
  - 普通调用不等研究任务的调用（后者让着普通调用，可能要等最多 60 秒才拿到 QPS 名额）；研究任务可以等普通调用。
  - 只在本进程内合并；跨进程（CLI）不合并。
- SQLite 写锁排队：同一进程里对同一数据库文件的写事务（`Database.transaction()`）先在进程内的一把锁上排队，再进 SQLite。原来同时到达的写事务在 SQLite 内部互相碰撞，忙等处理器按最多 100 ms 一档退避睡眠。
  - 实测（本机，20 个调用同时到达，上游 0 延迟）：单次写事务最长等待 637 ms → 89 ms，20 个调用总耗时 0.73 s → 0.41 s。
  - 其他进程（CLI）照旧走 SQLite 的忙等处理。

### 缓存体积统计（schema v7）

- 问题：缓存清理（每 50 次写入一次 + 维护任务每小时一次）与 `stats()` 用 `SUM(LENGTH(CAST(result_json AS BLOB)))` 算总字节数，要把整张缓存表（上限 2 GB）的内容全部读一遍。实测 725 MB 表约 458 ms（页缓存已热），冷盘更慢，还会冲掉系统页缓存。
- 修复：`search_cache` 新增 `size_bytes`（UTF-8 字节数，写入时记下），并建覆盖索引 `idx_search_cache_size (created_at, size_bytes, expires_at, cache_key)`，替换原来的 `idx_search_cache_created`。统计、按字节淘汰、按条数淘汰、`stats()` 都只读索引。
  - 只加列不够：新列在行尾、排在大字段 `result_json` 后面，读它仍要顺着溢出页把整行走一遍（实测 151 ms）。有覆盖索引后：求和 0.6 ms，按创建时间排序的淘汰扫描 3.4 ms。
  - 迁移对已有缓存行回填一次 `size_bytes`（升级时扫一次全表）。

### Bug 修复

- 研究任务读取数到上限（`max_reads`）时，引擎原来立刻把整个任务置为停止，于是已经开始、本在上限之内的读取的供应商调用全部被拒，悄悄降级到本地提取，提取不到就直接失败。现在读到上限只停止安排新的读取，等在途读取跑完再记 `max_reads` 停止。`job_concurrency` 为 2 时也会发生（在途读取尚未调供应商、下一个候选就撞上限时），调到 4 后更常见；现有测试 `test_max_reads_cap` 在并发 4 下复现了它。

### 第 11 轮：管理后台供应商页折叠（交接仓第 11 轮工单，所有者 2026-11-19 提）

- 每个供应商改为可折叠区块，默认全部收起。收起时只显示摘要行：名称、已配置状态、Key 来源（含末 4 位）、API 基址、最近修改；点开才显示编辑区（新 Key、API 基址、保存 / 删除 / 恢复按钮）。
- 供应商区块整体移到页面最上面（标题下方），作为紧凑总览，代替工单里的“顶部锚点”：1080p 下首屏能看到全部 5 家的摘要行（实测最低一行底边在 432 px），任何一家一次点击即可展开。客户端状态、新建设备、最近操作依次排在后面，内容不变。
- 折叠组件 `_fold(id, summary, body, open_=)` 可复用：用的是浏览器原生 `<details>`，不需要脚本（管理页的 CSP 本来就禁止脚本），键盘可操作。
- 保存反馈跟着区块走：保存成功、或 Key / 基址格式不对时，消息显示在刚提交的那一家区块里，并把那一家展开；摘要行（最近修改、Key 来源等）随页面刷新即时更新。
  - 重定向地址不变（`/?m=saved-<供应商>`、`/?m=badkey` 等）。错误消息不带供应商名，是按会话记住“最近提交的是哪一家”来定位的；本会话没提交过表单时，消息照旧显示在页面顶部。
- 后端接口、表单字段、保存语义都没动；原有 59 个后台测试一条没改、全部通过。
- 手机宽度（iPhone 13 模拟）：收起和展开都没有横向溢出。

### 测试修正

- 上一个提交把版本号改成 0.10.0 后没有重跑全量测试，`test_http_auth.py::test_healthz_is_public` 里写死的版本号仍是 0.9.0，导致那一提交实际有 1 个测试失败。本提交照项目惯例把它改成 0.10.0。

### 部署注意

- **schema 6 → 7**：启动时自动迁移。升级前照常备份数据库。0.9.0 打不开 v7 数据库（启动报 “newer than this code”），回滚须用升级前的备份。
- 迁移时间与缓存大小成正比（回填要把缓存表读一遍）：缓存接近 2 GB 时，升级后首次启动会慢几秒到几十秒（未实测），期间 `/healthz` 还没起来。
- 无新增依赖，无新增环境变量。`search_config.toml` 两项默认值变了（见上）；用 `SEARCH_CONFIG_PATH` 挂了自定义配置的，要自己改。
- 本轮测试全部为 mock / 本机实测；上面的延迟数字除标明“实测”的以外，都是按 DONE.md 里 M2 的真机中位延迟估算的。

## 0.9.0 — 第 10 轮：管理后台可信边缘 SSO（无 schema 变更）

依据：第 10 轮工单（所有者要求过了 SSO 代理不再输后台口令）。

- 新设置 `ADMIN_EDGE_SSO_SECRET`（`.env`；不设 = 功能关，带头也无效）。
- 条件：GET 请求恰好带一个 `X-Edge-SSO`，其值与设置逐字节相等（常量时间比较，大小写、前后缀都算不等），且恰好带一个去掉首尾空白后非空的 `Remote-User`。满足时：
  - `GET /`：当场建立与口令登录同一种服务端会话（含 CSRF 令牌、建设备表单的一次性 nonce），直接渲染后台首页并下发与口令登录相同属性的会话 cookie（HttpOnly、SameSite=Strict、Secure、TTL 同 `ADMIN_SESSION_TTL`）。之后的请求只靠 cookie，不再需要这两个头。直接渲染而不是 303 跳转：浏览器若不收 cookie，也不会进跳转死循环。
  - `GET /login`：303 回 `/`，由首页建会话（同一处建、只记一条审计）。
- 条件不满足（缺任一头、值不对、同名头出现两次、`Remote-User` 为空或只有空白）→ 完全走原口令流程：`/` 跳 `/login`，`/login` 显示与平时逐字节相同的口令表单，不报错、不提示差别。
  - 额外收紧（工单未写，见 PR 说明）：`Remote-User` 含控制字符或超过 128 字符也按没带处理——这个值要进日志和审计表。
- 可辨识：服务端日志 `admin: login ok via edge-sso (Remote-User <用户>, peer <来源地址>)`；审计表 `admin_audit` 记 `action=login`、`detail="edge-sso · <用户>"`（管理页「最近操作」可见；口令登录的 `login` 行 detail 为空）。`Remote-User` 按 UTF-8 还原后再记。秘密值不进日志、审计和 `repr(Settings)`。
- 不放宽的部分：
  - Host 白名单照旧先查，带 SSO 头也一样（`Host: wrong.example.com` 仍回 421）。
  - SSO 只在 GET 上生效：没有会话的 POST 带着 SSO 头照样跳 `/login`，什么也不改；POST 的 Origin 校验与 CSRF 令牌照旧强制。
  - 登录限速只数口令失败：SSO 登录不受限速拦截，也不清零失败计数。
- 登出：照旧结束本服务的会话、清 cookie。但边缘下次请求仍会带头，所以再打开后台会自动重新登录；要彻底退出须在 SSO 代理侧退出。

### 部署注意

- 无 schema 变更，无新增依赖；新增环境变量 `ADMIN_EDGE_SSO_SECRET`（可选，已写进 `.env.example`）。compose 用 `env_file: .env`，不用改 compose。
- 本服务不看来源地址：谁能把正确的秘密送到 8001，谁就能进后台。边缘必须在 SSO 代理放行之后才注入 `X-Edge-SSO`，并且覆盖（不是追加）客户端自带的 `X-Edge-SSO` 与 `Remote-User`；客户端多送一份同名头时本服务会拒绝 SSO（两份即不认），但不能依赖这一点兜底。
- 防火墙（未核实，请部署时实测）：compose 里 8001 是 Docker 端口发布（`LAN_BIND_IP:8001`），Docker 的 DNAT 走 FORWARD 链，通常绕过宿主机 INPUT 链上的 ufw / iptables 规则；要把 8001 收紧到只让 192.0.2.30 访问，规则可能得写进 `DOCKER-USER` 链，写完从局域网另一台机器实测连不上。同理，经 Docker 转发后应用看到的 peer 地址可能是网桥网关而不是 192.0.2.30，日志与审计里的「来源地址」仅供参考。
- 秘密建议 ≥32 字节随机（`openssl rand -hex 32`）；本服务对长度不做校验。

## 0.8.1 — 代码评审修复：一处越权、六处 bug、四处优化（无 schema 变更）

依据：所有者 2026-11-17 直接指示（先做全量代码评审，再修掉评审发现的全部问题）。没有对应的工单。

### 安全：`github_search_code` 可越权读到未授权的私有仓

- 问题：工具把查询限定在一个已做过授权检查的仓库里，靠的是拦截 query 里的 `repo:` / `org:` / `user:` 等限定符。旧的拦截只认前面是行首、空白或 `(` 的限定符；而 GitHub 会把紧贴在引号后的限定符照常解析（`"x"repo:o/r`），多个 `repo:` 取并集。于是没有私有仓授权的客户端可以对任意公开仓调用搜索，在 query 里夹带另一个 `repo:`，拿到服务器 PAT 可读的私有仓的代码片段。
  - 上游行为实测（2026-11-17，公开仓）：`"addEventListener"repo:jquery/jquery repo:<另一个仓>` 返回了 7 条 jquery/jquery 的结果。
- 修复（两层）：
  - 结果过滤：只返回 GitHub 标注的 `repository.full_name` 与已授权检查的仓库一致的结果，其余一律丢弃（缺 `repository` 字段的也丢）。这是不依赖 query 解析的硬保证。丢弃时返回 `out_of_scope_dropped`、`complete: false` 和一条说明，并记一条 warning 日志（仓库、客户端、条数）。
  - 拦截规则：限定符前面只要不是字母、数字或下划线就拦（引号、逗号、括号、分号、零宽空格等都算），且后面要紧跟取值。顺带少了一类误拦：`def f(user: str)` 这类冒号后是空格的代码不再被拒。

### Bug 修复

- `read_url` 的本地提取（lxml + trafilatura）原来直接跑在事件循环上，提取期间 `/healthz`、鉴权和其他客户端的请求全部停住。现在放到工作线程。实测 4.4 MB 页面：事件循环最长停顿从 2.16 秒降到约 0.5 秒；440 KB 页面约 43 毫秒。剩下的停顿来自提取库里单次持有 GIL 的 C 调用，线程解决不了。
- 本地抓取没有总时限：`fetch_timeout_seconds` 只约束单次 socket 操作，持续滴流的响应永远不会超时（实测 `timeout=1s` 的抓取跑了 8.1 秒；研究任务的 `max_seconds` 也拦不住在途调用）。新增 `[reader] fetch_total_timeout_seconds`（默认 30，0 = 不限），覆盖所有跳转和正文，超时报 `FETCH_TIMEOUT`，提取链照常继续走供应商层。
- 被取消的工具调用（客户端超时、断开、主动取消）原来把 usage 行留在 `pending`，直到下次重启才被标成 `interrupted`。现在即时落为 `cancelled`（error_code `CANCELLED`），在途的上游行（搜索 / 提取 / GitHub 请求）同样落为 `cancelled`。
  - 被取消的调用仍计入令牌限额，与之前的 `pending` 一致。
  - 被取消的上游调用保留预占的计费单位：请求可能已发出并被计费，预算宁可多记不少记。
  - `usage.status` / `usage_upstream.status` 多了一个取值 `cancelled`（列本来就没有取值约束，不需要迁移）。
- `read_url` 读 GitHub 链接时的提示还写着 “GitHub Reader, M4: not implemented yet”，会让客户端模型不去用早已实现的 `github_*` 工具。改为指向具体工具。
- `read_url` 整页缓存的键原来复用搜索去重用的 URL 归一化，会把 http / https、www / 裸域、有无尾斜杠当成同一页，可能把另一个页面的缓存内容返回给调用方，返回里的 `url` 也是别人请求的那个。现在按“所请求的页面”精确成键，只折叠不影响响应的部分（协议与主机名大小写、默认端口、片段）；缓存命中时 `url` 字段回填本次请求的 URL。
- `github_read_file` / `github_get_wiki`：带 UTF-8 BOM、后面却不是合法 UTF-8 的文件会抛未捕获的 `UnicodeDecodeError`，工具返回 `INTERNAL_ERROR`。现在落到编码探测，探测不出时照常返回 `ENCODING_UNKNOWN`。
- wiki 缓存：仓库名可以以点开头（如 `.github`），而过期清理和容量淘汰原来跳过所有点开头的目录，这类仓的 wiki 克隆永不过期、也不计入 500 MB 上限。现在只跳过替换检出时留下的 `.old-*`。

### 优化

- 上游连接复用：每个供应商适配器和 GitHub 客户端各持有一个长驻 HTTP 客户端，空闲连接保留 30 秒；原来每个请求新建客户端、各做一次 TCP + TLS 握手。
  - 实测（本机真实 socket）：连续 5 次供应商调用从 5 条连接降为 1 条；对端关闭空闲连接后，下一次调用自动重连成功。真实握手耗时未在生产环境测量。
  - 客户端仍只由 `_client()` 构造（`trust_env=False` + `OUTBOUND_PROXY`）。管理页改 key / 基址时新适配器接管旧连接；停机时关闭连接池；连接池不跨事件循环复用（CLI 多次 `anyio.run`）。
- `read_url` 本地探测新增 `[reader] fetch_connect_timeout_seconds`（默认 5）：目标站连不上时 5 秒就放弃，轮到供应商层，原来要等满 15 秒。
- 读取失败短时记忆：一次读取把提取链里的供应商层都真正调用过、仍然失败，会被记住 `[reader] failure_cache_ttl_seconds`（默认 300，0 = 关闭）；期间同一 URL、同一深度、同一 `preferred_extractor` 的重试直接返回上次的失败（`cache_hit: true`，带说明），不再把三层供应商各等一遍。
  - 换一个 `preferred_extractor` 视为另一次读取，立即真读。
  - 只要有一层供应商是在本地被拒的（没配 key、供应商预算或研究任务预算用完、QPS 占满），这次失败就不记：那一层没真正试过，下一个调用方可能读得出来。URL 被拒和 404 也不记（没走到供应商层）。
- `github_get_pr(part="diff")` 翻页：原来每一页都重新下载整份 diff（上限 10 MB）。现在第一页下载后保留 5 分钟（≤4 MB 的 diff），后续页直接切片；不带 cursor 的新请求总是重新下载。缓存命中前仍先做私有仓授权检查。

### 没做

- 没有给研究任务加“到点强杀在途调用”：仍是协作式停止（在途调用跑完并记账）。本地抓取有了总时限后，单次读取的时长已有上界。
- 没有把本地提取挪到子进程：超大页面上剩余的事件循环停顿（4.4 MB 约 0.5 秒）仍在。
- 没有让本地探测与第一层供应商并发：探测结果决定最终 URL、404 短路和二进制识别，并发会改变计费行为。
- 评审里测过、结论是不值得动的两项没有改：SQLite 记账写入（单次调用约 10 ms，`synchronous=NORMAL` 只省约 15%）、缓存清理（492 MB 的表清理一遍约 0.1 秒）。

### 部署注意

- 无 schema 变更，无新增依赖，无新增环境变量。
- `[reader]` 新增三个可选配置项：`fetch_connect_timeout_seconds`、`fetch_total_timeout_seconds`、`failure_cache_ttl_seconds`。自定义 `SEARCH_CONFIG_PATH` 的文件不写就用默认值。
- 升级后已有的 `read_url` 页面缓存键全部失效（键的算法变了），最多 1 小时内自然过期；期间只是多读一次，不会读错。
- 生产 PAT 是 All repositories、新客户端默认只读公开仓，越权那一条在生产上是可利用的，建议尽快部署。服务端日志里搜 `github search: dropped` 可以看到升级后被丢弃的越界结果；升级前的调用只能从 `usage` 表里 `github_search_code` 的记录和客户端侧的 query 排查，服务端不存 query 原文。
- 用量报表里会出现新的状态 `cancelled`；巡检若按状态枚举做断言需要加上它。

## 0.8.0 — 第 9 轮：topic 模式排除 DeepSeek（无 schema 变更）

依据：所有者 2026-11-17 裁定。该裁定与 2026-11-14「DeepSeek 只作兜底」的立场一致。

- `research_start` 的 `topic` 模式现在只扇出三家：Tavily、AnySearch、博查，各搜一次，合并去重。
  - `[research] topic_providers` 的默认值与随附 `search_config.toml` 均改为 `["tavily", "anysearch", "bocha"]`。
  - 研究任务的预算是逐次调用预占、按实际发出的调用记账，所以 topic 任务不再为 DeepSeek 预占或记账：没有 DeepSeek 的 usage_upstream 行，账本 `providers` 里也没有 DeepSeek。
  - 一次 topic 任务的上游搜索调用从 4 次降为 3 次（`ledger.calls_total`）。
- DeepSeek 供应商本身不变：
  - 仍是搜索硬失败级联的末位兜底（`[search.cascade] last_resort = "deepseek"`）。
  - `read_url` 默认提取链里的 DeepSeek Fetch 不变（`tavily → deepseek → anysearch → local`）。
  - 客户端点名时照常调用：`search_web` 等工具传 `preferred_provider: "deepseek"`，或研究任务某条查询的 `providers` 里写 `"deepseek"`。
- **配置硬拒**（所有者 2026-11-17 裁定）：`[research] topic_providers` 里只要写了 `deepseek`，加载配置时就抛 `ConfigError`，报错写明「topic mode does not use DeepSeek」。三家默认与其他合法名单（如 `["bocha", "tavily"]`）照常通过。
- 不改：`python -m app.blindtest run` 的默认供应商仍是原四家（含 DeepSeek）。所有者 2026-11-17 裁定保留：盲测是离线人工评测，目的就是逐家比较。
- 部署：自定义 `SEARCH_CONFIG_PATH` 指向的文件若在 `topic_providers` 里写了 `"deepseek"`，服务会启动失败，需先删掉这一项。用随附 `search_config.toml` 的部署不受影响。

## 0.7.0 — 第 8 轮：新增按需供应商 Exa（无 schema 变更）

Exa 是**按需调用的补充供应商**。以下默认行为全部不变：现有四家（Tavily / AnySearch / 博查 / DeepSeek）的路由、硬失败级联、研究任务 topic 扇出、`read_url` 默认提取链，以及盲测默认供应商。Exa 只在客户端点名时调用。

接口依据：Exa 官方文档与 OpenAPI 2.0.0，2026-11-16 抓取，快照在交接仓 `samples/round8-exa-docs/`。

适配器（`app/providers/exa.py`，provider 名 `exa`）：
- 搜索 `POST /search`：`query`、`type`、`numResults`、`contents.highlights`（作摘要）。
  - `type` 只取 `[providers.exa] search_type` 配置项，可选 `auto`（默认）或 `lite`，其他值配置加载时报错。
  - 时间范围映射到 `startPublishedDate`；包含 / 排除域名映射到 `includeDomains` / `excludeDomains`；国家映射到 `userLocation`（两位代码）。
  - `numResults` 封顶 10：超过 10 条的结果 Exa 逐条另计费。
  - 语言、`search_depth`、`vertical` 不支持，忽略并在 notes 里说明。
  - Exa 的 `notices` 随结果放进 notes；`warnings` 不传给客户端（官方要求只记日志）。
  - 结果没有相关性分数，`score` 为 null。
- 抓取 `POST /contents`：只取 text，单 URL，每次调用最多 10 万字符（与 read_url 上限一致），达到上限时标记截断。
  - 页面级失败在 HTTP 200 的 `statuses` 里返回，映射为 `EXTRACT_FAILED`，并带 Exa 的 tag 与目标页状态码；这类失败不计费。
- 错误映射沿用现有分类：400 → BAD_REQUEST、401 / 403 → AUTH_FAILED、402 → INSUFFICIENT_BALANCE、429 → RATE_LIMITED、5xx → UPSTREAM_ERROR、504 → TIMEOUT。错误体从不外露。
- 出口：走共用的 `_client()`（`trust_env=False` + `OUTBOUND_PROXY`），没有新增任何 HTTP 客户端。`ops egress-probe` 自动把 api.exa.ai 纳入实测。

点名方式（工具面）：
- `search_web` / `search_chinese` 等的 `preferred_provider` 增加 `exa`：先调 Exa，路由主选作后备。
- `research_start` 每条查询的 `providers` 可含 `exa`：显式扇出，Exa 失败按现有扇出语义降级，其余供应商的结果照常交付，失败记录可见。
- `read_url` 与 `research_start` 新增 `preferred_extractor`，取值为任一提取档，含新的 `exa` 档（Exa /contents）。
  - 指定的档先试，失败后继续走默认提取链。
  - 一小时内读过的页面照旧从缓存返回。
  - `reader.chain` 配置现在也允许写 `exa`，但默认链不含它。

Key 与额度：
- **只经管理 WebUI 录入**（Fernet 加密存库）。环境里的 `EXA_API_KEY` 不读。未录 key 时，所有调用在发出前以 `NOT_CONFIGURED` 拒绝，不预占、不记账。管理页 Exa 卡片注明「按需供应商」，删除 key 即停用，不回落 `.env`。
- **月度调用软顶**：`[providers.exa] monthly_call_cap = 2000`，统计 UTC 自然月内的搜索与 contents 调用合计，0 = 关闭；`EXA_MONTHLY_CALL_CAP` 可覆盖。
  - 到顶后在发出前以 `BUDGET_EXHAUSTED` 拒绝，信息里带上限值。
  - 实现为既有供应商预算机制里的一条「次数 / 月」预算，并发下也不会超发。
  - 研究任务与其他预算一样只能用到 80%。
- QPS 上限 9（Free 档官方上限 10）。

用量与成本：
- 每次上游调用写一行 usage_upstream：provider `exa`，单位 request，成功调用计 1。
- 估算成本取 Exa 响应里的 `costDollars.total`（美元）；响应缺这一项时按价目表：搜索 auto $0.007 / lite $0.004，contents $0.001。
- 网关新增通用规则：供应商自报成本时优先用自报值，其余供应商不受影响。
- Exa **不计入** Tavily 积分（研究任务的 `max_credits` 语义不变），只计入 `max_calls`。

其他：
- 补测（第 7 轮评审尾巴）：保留期清理里「仍被 research_jobs 引用的 usage 行不删」的守卫现在有专门测试。去掉守卫后该测试为红（外键约束失败）。
- `python -m app.blindtest run` 的默认供应商仍是原四家，Exa 需用 `--providers` 点名。

## 0.6.0 — 第 7 轮：每客户端限速 + M5 取消竞态修复（schema v6）；含第 6 轮 M6

本版 = 第 5 轮（0.5.0，下方）+ 第 6 轮 M6（下一节，原「未发版」，按其说明在与第 5 轮合并时定号，定为 0.6.0）+ 第 7 轮。

每客户端限速（第 7 轮，所有者 2026-11-16 批准参数）：
- 按客户端令牌（不按 IP）的令牌桶：持续 60 次 / 分钟、突发 20；超限回 **HTTP 429 + `Retry-After`**（秒，向上取整，最少 1），JSON 体 `{"error": "rate_limited", "retry_after": N, ...}`。
- 位置：认证中间件之后、MCP 应用之前（`app/ratelimit.py`）。被限的请求到不了任何工具，也就到不了供应商网关、令牌限额与用量记账——不产生任何上游调用或 usage 行。
- 计数口径：MCP 端口上每个已认证请求都计 1 次，DELETE（关闭会话）除外——它不做事，拒掉反而让会话在服务端挂着。一个 MCP 会话本身要 `initialize` + `notifications/initialized` 两次（客户端若开服务端推送流再加一次 GET），之后每次工具调用 1 次。
- 不限：`/healthz`（认证前直接应答）；管理端口 8001（独立应用，有自己的入口控制）；研究任务的后台调用（只有 `research_start` 这一次请求计数，任务自己的供应商调用受任务预算约束）。
- 令牌桶语义：桶容量 = 突发 20，每秒回填 1 个（60 / 分钟）。空闲后最多一次连发 20；突发额度用完后，持续高于 60 / 分钟即被限（稳态 61 / 分钟大约每分钟被拒 1 次）。
- 参数进配置：`CLIENT_RATE_LIMIT_PER_MINUTE`（默认 60，0 = 关闭）、`CLIENT_RATE_LIMIT_BURST`（默认 20）。
- 可观测：429 按「令牌 × 分钟」计数存 `rate_limit_hits`（schema v6），管理页「客户端状态」与 `usage clients` 新增「24h 限速」列。计数先记内存、每 5 秒最多落库一次（另在管理页读取前与停机时落库），避免一个狂刷的客户端变成每请求一次写库。每令牌每分钟只记一行 WARNING 日志。保留期随 `USAGE_RETENTION_DAYS` 由定期清理删除。

M5 取消竞态修复（第 5 轮评审发现，低危）：
- 现象：取消落在「任务已被调度器认领（库里已是 running）、但任务协程尚未启动（预算对象未注册）」的窗口时，`research_cancel` 找不到预算可停，而 `_run` 只看认领时的快照标志，任务会照常跑完。
- 修法：`_run` 注册预算后、发出任何调用前回查一次库里的 `cancel_requested`（`ResearchStore.cancel_requested`）。此后再来的取消能找到已注册的预算直接停。
- 回归测试 `test_cancel_between_claim_and_task_start_is_not_lost`：用闸门把任务卡在「已认领、未进 `_run`」，此时取消；旧代码上该测试失败（任务以 done 跑完并发出调用），新代码上为 cancelled、0 次调用。

数据库：schema v6（只加表 `rate_limit_hits`），启动时自动迁移，既有表与行不动。

## 第 6 轮：M6 部署与稳定性收尾（无 schema 变更；随 0.6.0 发布）

运行时出口：
- 新增 `OUTBOUND_PROXY`（空 = 直出，或如 `http://192.0.2.55:7890`），作为所有上游 API 调用唯一的出口设置。覆盖四家搜索、Extract / Fetch、GitHub REST、wiki 克隆。
- 这些客户端不再读取环境里的 `HTTP(S)_PROXY`（`trust_env=False`），wiki 的 git 也只从该设置取代理。`read_url` 自己的网页抓取照旧永不走代理（SSRF：连接钉在已校验地址上）。
- **部署注意**：若部署实例的 `.env` 里曾设过 `HTTPS_PROXY` 并依赖它出网，部署本版后须改设 `OUTBOUND_PROXY`。
- `python -m app.cli ops egress-probe [--proxy URL] [--rounds N] [--json]`：分直出和经代理两路，对每家供应商的基址与 GitHub API 发不带 key 的 GET。每路报告可达率、HTTP 状态、中位 / p95 / 最大时延，并按规则给出推荐。

备份与恢复：
- `ops backup --out FILE`：用 SQLite 在线备份 API 生成一致副本（WAL 里未落盘的写入也在其中），再做 `integrity_check`，输出 sha256；不覆盖已有文件。
- `ops check-restore`：检查恢复后的数据目录能否上岗，包括完整性、schema、令牌数，以及库存 Key 能否用当前 `MCP_SECRETS_KEY` 解开。
- `ops drill-call`：演练用的 MCP 客户端：不带令牌应返回 401；带令牌依次 initialize、列工具、调一个只读工具。
- `deploy/restore-drill.sh --db 备份 --env .env [--offline] [--keep]`：在一次性隔离容器里恢复并验证，只绑 127.0.0.1:18000，`--offline` 时为 `--network none`。不碰生产容器、数据目录和端口；演练令牌只发在恢复副本里，随工作目录一起删除。

日志轮转与保留：
- compose 为容器 stdout 加上 `json-file` 5 × 10 MB 的上限。
- `logs/server.log` 的轮转改为可配：`LOG_MAX_MB`（默认 10）× `LOG_BACKUP_COUNT`（默认 5）。
- 用量 / 成本记录（usage、usage_upstream、admin_audit）保留 `USAGE_RETENTION_DAYS` 天（默认 400，下限 35，保证月窗口限额与预算不受影响）。仍被较新记录引用的 usage 行不删。

缓存清理：
- 新增 `[search] cache_max_mb = 2048`：搜索 / 网页缓存表按存储字节封顶 2 GB，最旧先清（adapted §三），与原有的条数上限、TTL 并行。
- wiki 缓存新增定期清理：7 天未用的副本删除；中断克隆遗留的 `.tmp-* / .old-*`（超过 1 小时）删除；空的 owner 目录删除；然后执行 500 MB 上限。
- 服务启动时先跑一遍清理，之后每 `MAINTENANCE_INTERVAL` 秒（默认 3600，0 = 关闭）跑一遍；也可用 `ops prune` 手动跑。

客户端异常可见性（adapted §二）：
- 管理页新增「客户端状态」：每枚令牌的最近使用时间、24 小时内调用 / 错误 / 限额拒绝数、7 天错误数、最近一次错误（时间、工具、错误码）。
- 每枚令牌带一个状态标记：正常 / 近 24 小时错误偏多 / 7 天未见 / 从未使用 / 已吊销。
- CLI 对应命令：`usage clients [--json]`。

安全复核：新增 `tests/unit/test_security_review.py`，把复核项写成可执行检查：
- 未认证面：8000 端口上除 `/healthz` 外，所有路径和方法一律返回 401；`/healthz` 只含 4 个字段。
- 双端口：按 socket 端口分流，管理路由不在 8000 上应答，MCP 不在 8001 上应答。
- compose：只绑 127.0.0.1 与 `LAN_BIND_IP`。
- 镜像：非 root 运行，不含密钥。
- `.env.example`：密钥项均为空。
- SSRF：回归用例仍在。
## 0.5.0 — 第 5 轮：M5 Research Engine（schema v5）

研究任务四件套（由占位转真实实现；按第 5 轮工单改名，见下「接口变更」）：
- `research_start`：入参二选一——`queries`（≤12 条；字符串或对象，每条可指定 `providers`（只发这几家、各一次、合并，不走回退）、`route`、`read`（none / basic / advanced 读取深度）、`read_top`、`max_results`、`time_range`）或 `topic`（单主题，机械扇出：`[research] topic_providers` 四家各搜一次，合并去重）。可选 `read_order`（`by_query` 默认 / `round_robin`）、`max_chars_per_source`、`max_reads`、`budget`（`max_calls` / `max_reads` / `max_credits`）。立即返回 `job_id`。
- `research_status`：queued / running / done / failed / cancelled、进度（已搜查询 / 已读页面 / 来源数）、已用预算；排队中给 `queue_position`。
- `research_result`：证据包——查询（每家供应商的尝试记录）、去重后的来源（查询词、供应商、URL、标题、摘要、读取正文或未读原因、抓取时间、`seen_in` 其他查询命中）与账本；按正文体积分页（`page.next_cursor`，每页 ≤10 万字符；`include_content=false` 只取清单）。未完成时返回当前状态（`ready: false`），不报错。
- `research_cancel`：排队中的立即取消；运行中的不再发起新调用，已发出的调用照常完成并记账，已得证据保留。
- 查询类工具（status / result / cancel）不占令牌限额；`research_start` 预占 `查询数 + max_reads` 次限额（任务的最大可能用量）。

执行模型（服务端不跑任何模型，只做确定性编排）：
- 两段：先跑完所有查询（复用 Search Router 的路由、备用与硬失败级联；或按指定供应商扇出），再把全部结果按规范化 URL 去重成一份来源清单（先出现者保留），然后按查询逐条读取 top 结果（复用 `read_url` 的整条管线：SSRF 校验、本地探测、提取链、整页缓存）。同一 URL 只读一次。
- **预算硬顶**（`app/research/budget.py`）：`max_calls`（实际发出的供应商调用，缓存命中不计；缺省 40）、`max_reads`（读取次数；缺省 20）、`max_credits`（Tavily 积分，搜索 + Extract 合计，basic 1 / advanced 2；缺省 60）、`max_seconds`（900 s 后不再发起调用）、`max_package_chars`（证据包正文总量 60 万字符）。供应商网关是所有付费调用的唯一出口，任务预算在那里于每次调用前检查；任一项触顶即停（之后所有调用都拒，不再排新步骤），以 partial 交付：`status=done`、`stop_reason=budget`、`budget_limit` 指明哪一项。
- **账本**：任务有自己的 usage 行（`tool=research_job`，quota 0），它名下的每次上游调用都记在 usage_upstream；账本直接从那里汇总（每家调用数、错误数、缓存命中、按操作分、计费单位与估算成本、Tavily 积分），所以与实际发出的调用逐条对得上。停止原因：completed / budget / cancelled / error。
- **调度**：同时运行 ≤2 个任务（其余排队），单任务内同时 ≤2 个搜索 / 读取。不挤占普通工具：任务的调用只在限速器空闲时拿位（普通调用最多在它后面等一个间隔，`RateLimiter.acquire_background`），且每个供应商预算窗口任务只能用到 80%（`provider_budget_reserve_ratio = 0.2`），余量留给普通工具。GitHub 令牌桶等既有约束不变（研究任务不调 GitHub）。
- 任务以 asyncio 任务跑在服务进程的事件循环里（随 Starlette lifespan 启停）。服务重启：运行中的任务标 failed（`INTERRUPTED`，已得证据可读），排队中的照常继续；正常停机时运行中的任务停止发起新调用，给 10 s 让在途调用完成并记账（`SERVER_SHUTDOWN`）。
- 任务只属于创建它的令牌：别的令牌查 / 取 / 取消一律 `JOB_NOT_FOUND`（不透露是否存在）。`job_id` 为不可猜的随机串。
- 保留：结束后 7 天删除（任务与证据一起），每次新建 / 结束任务与启动时清理；CLI `research purge` 可手动清。
- 配置全部落 `search_config.toml` 新增的 `[research]` 节（缺省值即工单口径）。

运维：CLI 新增 `research list [--client] [--status] [--limit]`（状态、进度、预算用量、停止原因、过期时间）与 `research purge`。

接口变更：原规划第七章的 4 个占位工具 `deep_research` / `get_task_status` / `get_task_result` / `cancel_task`（此前只返回 `NOT_IMPLEMENTED`）移除，改为工单命名的 `research_start` / `research_status` / `research_result` / `research_cancel`，工具总数仍为 21。`app/tools/task_tools.py` 删除。

数据库：schema v5（只加表：`research_jobs`、`research_sources`），启动时自动迁移，既有表与行不动。

## 0.4.0 — 第 4 轮：WebUI 一次性安装 JSON + M4 GitHub Reader + Extract 计费修正（schema v4）

WebUI 新建设备 + 一次性安装 JSON（所有者 2026-11-15 需求）：
- 管理页（8001）新增「新建设备」：设备 ID、使用者、设备说明、日 / 月限额、可读的 GitHub 私人仓。创建成功的那次 POST 响应里一次性显示可直接导入的 `mcpServers` JSON（服务器名 `personalresearch`、type `streamable_http`、url 取 `MCP_PUBLIC_URL`（如 `https://mcp.example.com/mcp`）、`headers.Authorization: Bearer <令牌>`），另列 URL / 请求头分项。
- 纪律照旧：令牌服务端只存 HMAC；明文只在这一次响应体里出现，不进 URL、重定向、会话、数据库、审计表与日志（审计记 `client_created` + 设备 ID / 使用者 / 设备说明）。响应 `Cache-Control: no-store, no-cache, must-revalidate, private, max-age=0` + `Pragma: no-cache` + `X-Robots-Tag: noindex` + `<meta name=robots content=noindex>`；表单带一次性 nonce，刷新 / 重复提交 / 旧标签页重放一律 409，不再创建、不再显示令牌。
- 新增可选环境变量 `MCP_PUBLIC_URL`（只用于安装 JSON）。令牌列表、吊销、用量总览、接入说明页不在本轮（所有者定的另一里程碑）。

M4 GitHub Reader（12 个 `github_*` 工具由占位转真实实现，纯 REST API，adapted 第〇节）：
- `github_get_repo` / `github_list_tree` / `github_read_file` / `github_search_code` / `github_list_commits` / `github_list_branches`（分支或标签）/ `github_get_pr`（overview / files / diff / commits / reviews / review_comments / comments 按 part 取）/ `github_get_issues` / `github_get_release` / `github_get_file_history`（可带每次提交的 patch 与 blob SHA）/ `github_get_actions`（workflows / runs / jobs，不下载日志）/ `github_get_wiki`。
- 读取钉在同一提交：`ref`（默认默认分支）先解析为 commit SHA，整次调用用它并返回 `commit_sha`；分页一律带 `has_more` / `next_cursor`，列表带 `complete` / `truncated`，文件按行 + 字节分块并给 `next_start_line`，从不静默截断（原方案 5.9）。Trees API 递归被截断时按子树逐个续拉，仍超限则明说 `complete=false`（`TREE_TOO_LARGE`）。
- 特殊内容只识别、只报元信息：二进制、符号链接（报 target 不跟随）、Submodule（报 URL 与固定提交）、Git LFS 指针（报 oid / size，不下载对象）；非 UTF-8 文本按 BOM / 编码探测解码，解不开明确报 `ENCODING_UNKNOWN`。1–100 MB 文件走 raw 媒体类型，超过 `GITHUB_MAX_FILE_MB`（默认 10）报 `GITHUB_FILE_TOO_LARGE`、不下载。
- `github_search_code`：只搜本仓（查询里禁止 repo:/org:/user:/owner:/is: 限定符）；`ref` 参数保留，非默认分支返回 `UNSUPPORTED_REF`（所有者 2026-11-14 裁定 b）；区分无匹配 / 结果不完整 / 还有下一页。
- 限额：服务器自己的滚动预算记在 usage_upstream —— REST ≤4,500 次 / 小时（provider `github`）、Code Search ≤9 次 / 分钟（provider `github-search`），用尽即返回 `GITHUB_RATE_LIMITED`（`scope: server_budget`），不去撞 GitHub 的限；GitHub 自己的限流（403/429 + `x-ratelimit-remaining: 0` / `retry-after`）同码返回并带 `resets_at`。`usage budget` 与 `providers status` 显示这两项。
- 未配 `GITHUB_TOKEN`：12 个工具一律返回 `GITHUB_NOT_CONFIGURED`（`status: not_configured`），不发任何请求。错误码：`GITHUB_AUTH_FAILED` / `GITHUB_FORBIDDEN` / `GITHUB_NOT_FOUND` / `GITHUB_CONFLICT` / `GITHUB_INVALID_REQUEST` / `GITHUB_UPSTREAM_ERROR` / `GITHUB_TIMEOUT` / `GITHUB_NETWORK_ERROR` 等；只记状态码与 GitHub request id，不读、不记、不返回错误响应体；重定向只在 API 主机内手动跟随，令牌不会被带到别处。
- **私人仓按客户端授权**（原方案 5.8）：schema v4 给 clients 加 `github_repos`（NULL = 只读公开仓；`*` = 服务器令牌能读的全部；或 `owner/repo,owner/*`）。私人仓对未授权的令牌返回 `GITHUB_REPO_NOT_ALLOWED`。CLI `client add|set --github-repos none|all|owner/repo,...`，`client list` 显示；WebUI 新建设备可填。存量令牌迁移后为「只读公开仓」，需显式授权。
- Wiki 窄例外（`app/github/github_wiki.py`）：只浅克隆 `{owner}/{repo}.wiki.git`（depth 1、单分支、无 tag），单仓 ≤50 MB（克隆过程中盯体积，超了立即杀掉清理并报 `WIKI_TOO_LARGE`）、缓存总 ≤500 MB（按最近使用淘汰）、TTL 7 天、同时只克隆 1 个；刷新失败时退回旧副本并标 `stale`。令牌不进 URL 与命令行（经 `GIT_CONFIG_*` 环境变量以 `http.<host>/.extraHeader` 传，只对 GitHub 主机生效）；禁用凭据助手 / 交互提示 / 系统与全局 git 配置 / 其他协议；`core.symlinks=false`，读页面限定在副本目录内；克隆完删除 `.git`。返回页面清单或指定页 Markdown 原文（分块）。
- 镜像新增 `git`（apt，仅 wiki 例外使用）。新增可选环境变量 `GITHUB_API_URL` / `GITHUB_API_VERSION`（默认 `2022-11-28`）/ `GITHUB_TIMEOUT` / `GITHUB_MAX_FILE_MB` / `GITHUB_WIKI_*`。

Tavily Extract 计费口径修正：
- 记账常量 basic 0.2 → **1.0 积分 / 次**（所有者 2026-11-15 核网关控制台：实扣 1 / 次），advanced 0.4 → 2.0（沿用 basic:advanced = 1:2，未对网关核实）。**自 0.4.0 部署起生效**；此前 usage_upstream 里的记录不回改。

数据库：schema v4（`clients.github_repos`，只加列），启动时自动迁移。

## 0.3.0 — 第 3 轮：M3 Web Reader + DeepSeek 降为末位备用 + key 录入 WebUI（schema v3）

DeepSeek 降为末位备用（所有者 2026-11-14 裁定）：
- `simple` 路由由 deepseek → tavily 改为 **tavily → anysearch**；配置校验禁止任何路由以末位供应商为主选或备选。
- 路由器新增**硬失败级联**（`[search.cascade]`）：某路由的主选与备选都硬失败（报错 / 未配 key / 预算、额度或本地限速耗尽）时，依次试 Tavily / AnySearch / 博查中尚未试过的；三家全部硬失败才调用 DeepSeek（`role: last_resort`，记在 `providers` / attempts 里）。
- 质量触发（结果少、相关性低、重复多、无权威源、过时）照旧只到该路由的备选，不进级联、不触达 DeepSeek。`allow_fallback=false` 时不级联；`search_multi` 走同一路由器自动继承；客户端显式 `preferred_provider=deepseek` 照常执行，且失败后不会再被当作末位重复调用。

M3 Web Reader（`read_url` 由占位转真实实现）：
- URL 安全（原方案 10.3）：只收 http(s)、拒带用户名密码、拒 localhost / `.local` / `.internal` 等主机名与十进制 / 十六进制等数字主机写法；解析出的**每一个**地址都必须是公网（私有、环回、链路本地、CGNAT、云 metadata、组播、保留、NAT64 / 6to4 / Teredo 内嵌私网等全拒）。校验在调用任何供应商之前，内网 URL 也不会被发给第三方。
- 本地抓取：连接**钉在已校验的 IP** 上（URL 改写为 IP，`Host` 头与 TLS SNI / 证书校验仍用原域名），防 DNS rebinding；重定向手动跟随（≤5 跳），**每一跳重新校验**；不走环境代理；正文流式读取并按解压后字节封顶（默认 5 MB）；PDF / 图片 / 音视频不下载正文。
- 提取链（`[reader] chain`，默认按 adapted 方案：Tavily Extract → DeepSeek Fetch → AnySearch Extract → 本地 trafilatura）：每次先做一次免费的本地探测拿 HTTP 状态、最终 URL、Content-Type；404 / 410 直接返回 `PAGE_NOT_FOUND`、不花供应商的钱；PDF 等只识别（类型、大小、最终 URL），不解析、不发给供应商（原方案 4.6）。
- 结果区分 HTTP 成功 / 网页加载 / 正文提取 / 内容完整（原方案 4.5）；供应商不报告完整性，供应商档 `complete` 为 null（AnySearch 截断标记例外）。登录墙、JS 空壳、过短正文不算成功，换下一档；全失败返回 `READ_FAILED` 与明确原因（`LOGIN_REQUIRED` / `JS_REQUIRED` / `HTTP_ERROR` / `FETCH_FAILED` / `EXTRACTION_FAILED`）及每档尝试记录。
- 本地提取：trafilatura 出 Markdown（保留表格与链接，链接先由 lxml 绝对化），失败时 lxml 纯文本兜底；编码按响应头 → `<meta charset>` → UTF-8 → 自动检测；元数据（作者、描述、站点、语言、canonical、关键响应头）按 `include_metadata` 返回。GitHub 链接附 `github_*` 工具提示（M4 前仍按网页读取）。
- 三家供应商适配器新增 extract：Tavily `/extract`（每成功 URL 0.2 积分，advanced 0.4）、DeepSeek `/v1/tools/fetch`（403 = 安全策略拒绝 `EXTRACT_REFUSED`，404 = 无正文；独立 20 QPS 限速）、AnySearch `/v1/extract`（请求体只含 url；422 = 提取失败；识别并剥除截断标记）。extract 调用与搜索共用供应商预算、限速与用量记账；失败不计费；错误响应体一律不进日志。
- 整页缓存 1 小时（按规范化 URL + 提取深度），命中记一笔 `reader` 缓存记录。

key 录入 WebUI（所有者 2026-11-14 定：独立端口 + 反向代理前置 SSO 代理 + 应用侧管理口令；key 加密存库）：
- 独立监听 `ADMIN_PORT`（默认 8001），按请求到达的**本地端口**分发（取自套接字，不看请求头）：MCP 端口上没有管理页，管理端口上没有 MCP；MCP Bearer 令牌对管理页无效。只有同时配置 `ADMIN_PASSWORD_HASH` 与 `MCP_SECRETS_KEY` 才启用，只配一个启动即报错。
- 管理口令 scrypt 哈希（`python -m app.cli admin hash-password`）；全局登录限流（15 分钟 10 次失败）；服务端会话（HttpOnly、SameSite=Strict、Secure，重启即失效）；每个 POST 带 CSRF 令牌；Host 白名单（`ADMIN_ALLOWED_HOSTS`）与 Origin 校验；严格安全头（无脚本 CSP、禁嵌入、不缓存）。
- 四家 key / API 基址可在页面设置、替换、清除：key 用 Fernet（`MCP_SECRETS_KEY`，`python -m app.cli admin gen-secrets-key` 生成）加密存库，只显示末 4 位、不进日志；页面值优先于 `.env`，清除后回落 `.env`；保存后对运行中的服务**立即生效**，无需重启或改 `.env`。`MCP_SECRETS_KEY` 丢失 / 更换时库里的 key 解不开，自动回落 `.env` 并在页面提示。所有修改写入审计表（不含值）。
- schema v2 → v3（迁移自动执行）：新表 `provider_secrets`、`admin_audit`。
- `providers status` 显示 key 来源（env / webui）、级联与 read_url 提取链。

部署：
- docker-compose 收编 VM 上的局域网绑定：端口 8000 / 8001 各绑 `127.0.0.1` 与 `${LAN_BIND_IP}`（`.env` 必填，如 192.0.2.10；缺了 compose 直接拒绝启动）。
- 新增依赖：`trafilatura==2.3.1`（正文提取，带 lxml 等）、`cryptography==50.0.2`（Fernet）。

## 0.2.0 — M2 搜索层 + 多人数据层（schema v2）

搜索层：
- 四家 Provider Adapter（`app/providers/`）：Tavily `/search`、AnySearch `/v1/search`（+ `/v1/sub-domains` 能力目录）、博查 `/v1/web-search`、DeepSeek `/v1/tools/search`。统一结果结构（原方案 3.7，供应商不给的字段一律 null，不伪造）；各家不支持的参数在结果 `notes` 里逐条说明；AnySearch / DeepSeek 无法上传的域名过滤改为本地后过滤并注明。
- AnySearch：无 key 时拒绝调用（防匿名模式 402 泄露自动生成的凭据）；垂直标签只在官方能力目录确认后才用。所有供应商的 4xx/5xx 响应体一律不进日志、不回给客户端，只留状态码与 request id。
- 博查 403 读作「余额不足」；DeepSeek 过滤条件以查询语法拼入 128 字符上限内，放不下时降级为本地过滤。
- Search Router（`app/search/router.py`）：初始路由表 + 触发式备用（结果不足 / 相关性低 / 重复过多 / 缺权威来源 / 结果过时 / 首家故障），默认一家、最多两家；路由表、触发阈值、权威域名、限速、预算、价格全部在 `app/search/search_config.toml`（`SEARCH_CONFIG_PATH` 可换文件）。
- URL 规范化去重、跨供应商合并（合并时按本地分 `metadata.local_score` 排序，不冒充供应商分）。
- SQLite 搜索缓存（默认 10 分钟，条数上限修剪）。
- 供应商预算（DB 计数，重启不丢）：Tavily 按网关实际限额（5 分钟 / 小时请求数、日 / 月积分），AnySearch 每日次数，博查 QPM / QPD；进程内 QPS 限速（AnySearch 9、博查 4、DeepSeek 90）。预算用尽在调用前拒绝并转备用。
- 工具转真实实现：`search_web`（`query_type` 选路由）、`search_chinese`、`search_academic`（`field`：academic / medical）、`search_multi`（每次至多 5 条、并发 2、默认不备用）。
- 盲测（原方案 3.10）：30 题题集 `tests/data/blindtest/questions.json` 与 `python -m app.blindtest run|sheet|score`（匿名标注表 + 指标计算）。本版不含实跑结果。

多人数据层（schema v1 → v2，迁移自动执行）：
- `clients` 加 `owner_name` / `device_label`（一人多设备、一设备一令牌）与 `daily_quota` / `monthly_quota`（NULL = 不限）；当时还为一条部署专用的存量客户端回填了使用者与设备说明（该回填已于 0.10.3 移除，见该版说明）。
- 新表 `usage`（每次工具调用一笔）、`usage_upstream`（每次上游调用或缓存命中一笔，含计费单位与估算成本）、`search_cache`。
- 每令牌限额在调用任何上游之前检查（检查与占位在同一写事务内，无并发竞态）；超限返回 `QUOTA_EXCEEDED`（含 scope / limit / used / resets_at），并记一笔被拒记录。
- CLI：`client add` 必填 `--owner` / `--device`，可设限额；`client list --owner`；`client set`；`client revoke --owner`（按人全部吊销）；`usage summary`（按人 / 按令牌 × 日 / 月，调用数与估算成本）、`usage recent`、`usage budget`；`providers status`、`providers anysearch-catalog`。

其他：`httpx2` 由间接依赖改为显式锁定（适配器直接使用；随 mcp 已安装，无新包）。

## 0.1.0 — M1 基础骨架

- MCP 服务（官方 `mcp` Python SDK 2.3.0 的 `MCPServer`，即 1.x 的 FastMCP）以 streamable-http 暴露在 `MCP_PATH`（默认 `/mcp`）。
- 每客户端 Bearer 令牌：随机生成、只显示一次；库内只存 HMAC-SHA256（密钥 `MCP_CLIENT_TOKEN_SECRET`）；可吊销；`last_seen` 按间隔节流更新。
- 管理命令 `python -m app.cli`：`init-db`、`client add|list|revoke`。
- SQLite（WAL），迁移以 `PRAGMA user_version` 记版本；schema 版本 1：`clients` 表。
- `GET /healthz`（免鉴权）：返回版本、数据库状态与 schema 版本。
- Host 头校验（防 DNS rebinding），允许列表由 `MCP_ALLOWED_HOSTS` 配置。
- 21 个工具按方案第七章全部注册为占位：调用返回 `isError` 与 `NOT_IMPLEMENTED` 载荷，标明交付里程碑（M2–M5）。参数 schema 为暂定，在各自里程碑定稿。
- 日志：stdout + `LOG_DIR/server.log`（10MB×5 轮转），带 Bearer/令牌脱敏过滤。
- Dockerfile（python:3.12-slim，非 root uid 10001，内置 healthcheck）与 docker-compose.yml（绑 `127.0.0.1:8000`、`mem_limit: 2g`）。
