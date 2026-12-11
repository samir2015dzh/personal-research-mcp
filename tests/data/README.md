# 测试数据登记

所有文件都是**人工构造**的，不是真实 API 返回：本仓不持有任何供应商 key（真实连通冒烟在部署验收时另做）。供应商响应夹具的字段结构按各供应商官方文档（2026-11-13 查阅）构造，内容（标题、URL、日期）为示例值。

| 文件 | 用途 | 结构依据（官方文档，2026-11-13 快照） | 字节 | sha256 |
|---|---|---|---|---|
| `providers/tavily_search.json` | Tavily `POST /search` 响应 | `tv-search.md`（OpenAPI response schema；`published_date` 用文档示例的 RFC 2822 格式） | 1585 | `8e5b21ec681e280c537be6881817c759250379d4cd2bcc3727b114984974eb2d` |
| `providers/anysearch_search.json` | AnySearch `POST /v1/search` 响应（`code:0` 信封） | `as-docs_api-endpoints_v1-search.md`、`as-docs_api-endpoints.md` | 732 | `da139673dd085bbda3c2054715bb1f9c87d0c02cecf1978d400d5b412cd4a692` |
| `providers/anysearch_subdomains_academic.json` | AnySearch `GET /v1/sub-domains?domain=academic` 响应 | `as-docs_api-endpoints_v1-sub-domains.md`（`academic.paper` 是文档 FAQ 确认的标签；其真实参数定义**未核实**，此处按「无专属参数」构造） | 326 | `ee3f7517daddbe7085fbcc12ee0cb567248b429f2dfe8698fff6624760939753` |
| `providers/bocha_web_search.json` | 博查 `POST /v1/web-search` 响应（Bing 兼容结构） | `bocha-web-search.txt`（`datePublished` UTC+8、`dateLastCrawled` 带误导性 `Z`） | 2047 | `eb7687ae0d881d13401189bcaddab5176ae6cdcdcb6654537b500304771f195b` |
| `providers/deepseek_search.json` | DeepSeek `POST /v1/tools/search` 响应 | `ds-api_search.md`（`rerank_score`、`authority`、`date` 等字段） | 1020 | `d6dfb070c20fc6e83ba0d9272e16f4c5142c8e9dc12cf90939640fb430412632` |
| `providers/tavily_extract.json` | Tavily `POST /extract` 成功响应（单 URL，M3） | `tv-extract.md`（`results[]` / `failed_results[]` 两个数组，`published_date` RFC 2822） | 867 | `50ed8b23843664467b29c00683537572ff5a9fb241ac8f86265c0ece928d503d` |
| `providers/tavily_extract_failed.json` | Tavily `POST /extract`：HTTP 200 但 URL 全部失败 | `tv-extract.md`（「HTTP 200 can have an empty results array」） | 224 | `4d12c7fd6166bae287a6e4c376a5a48ae69f7d14fff9e41cd41357f16d47cc70` |
| `providers/deepseek_fetch.json` | DeepSeek `POST /v1/tools/fetch` 响应 | `ds-api_fetch.md`（FetchResponse：`title` + Markdown `content`，均必有） | 364 | `f51eca48e2f918eb6add3163f9650006f2ba28159df0415d7fca28630a6d9ab7` |
| `providers/anysearch_extract.json` | AnySearch `POST /v1/extract` 响应（带截断标记） | `as-docs_api-endpoints_v1-extract.md`（`code:0` 信封、`data{url,title,content}`、HTML/文本截断加 `...(content truncated)`） | 490 | `087f18694ad1c38b6273c8804ffd866eaa9c161291685a56d57fda9ace10b0bd` |
| `providers/exa_search.json` | Exa `POST /search` 响应（第 8 轮：`highlights`、无 `score`、`costDollars.total`、`notices` / `warnings`） | Exa OpenAPI 2.0.0 的 `SearchResultsResponse` / `SearchResultOutput` / `CostDollarsOutput`（2026-11-16 查阅）；内容为示例值，**未经真实调用** | 1606 | `8aa634b987e96f783ee82d300bf37f21872f48de531f18c377359c7e31815a84` |
| `providers/exa_contents.json` | Exa `POST /contents` 成功响应（单 URL，text） | Exa OpenAPI 2.0.0 的 `ContentsResponse`（`results[]` + `statuses[]`，同上快照）；**未经真实调用** | 931 | `fdd911ee3f8060dc48543b462f2499d027a846e5462315a1b578bdba6f12d6eb` |
| `providers/exa_contents_failed.json` | Exa `POST /contents`：HTTP 200 但该 URL 在 `statuses` 里报错（`CRAWL_NOT_FOUND`） | Exa 文档 Error Codes「Content fetch status tags」（同上快照）；**未经真实调用** | 300 | `096ba7cadbb3e8ecab4b4609c8022236dbcc70b03c1c42563b4a0eb30dbace86` |
| `web/article.html` | 普通技术文档页：导航 / 广告 / 页脚噪声、表格、相对锚点、作者 / 发布时间 / canonical 元数据 | Claude 编写（原方案 15.2「普通网页 / 技术文档」） | 1564 | `985faba5a35ed9ee9ef9bdc62de6660d8fc9f6f49d81af199962323bf47875bd` |
| `web/news_zh_gbk.html` | 中文政策新闻页，**GBK 编码**、响应头不带 charset（只在 `<meta>` 里声明） | Claude 编写（原方案 15.2「新闻」；内容为示例） | 818 | `b53753b5192b2a0b1913facafdd7deb363bbbb2d3f5608f07207e00a8dc47d07` |
| `web/spa_shell.html` | JavaScript 渲染的空壳页（`<div id="root">` + `<noscript>`） | Claude 编写（原方案 15.2「动态网页」） | 435 | `723eac5d14d12adac1ac42886e501119b14eaeb3332b49e3ff2831936d0178ae` |
| `web/login.html` | 登录墙（密码框 + 登录文案） | Claude 编写（原方案 15.2「登录限制页面」） | 405 | `1a3eaaa4a908f63566e1d926806aa1ea467343fd992655a3662dd060ec9e9248` |
| `blindtest/questions.json` | 30 题盲测题集（原方案 3.10：5 类 × 6 题），`python -m app.blindtest` 的输入 | Claude 编写，2026-11-14；`judging_hint` 只给标注者看，不发给供应商 | 7850 | `f8df6294748e43af8ef05b5fdeb982d04de9f5711b529d9415cb6c5aadf43ca6` |
| `github/commits.json` | GitHub REST `GET /repos/{o}/{r}/commits` 列表（两条提交，含 parents） | GitHub REST 官方文档（API 版本 2022-11-28）的响应结构，按官方文档示例裁剪（**未经真实调用**） | 1317 | `510d4946ff56d8fc59e55d0937a3fb9ad0e3d6144b61a0a1799644eede4e3305` |
| `github/contents_file.json` | GitHub REST `GET /repos/{o}/{r}/contents/{path}` 文件（base64 内容，≤1 MB 情形） | GitHub REST 官方文档（API 版本 2022-11-28）的响应结构，按官方文档示例裁剪（**未经真实调用**） | 961 | `735939d5ad284c7c728463da1be93568d94976132ec0095bee16f84ce5c28887` |
| `github/issues.json` | GitHub REST `GET /repos/{o}/{r}/issues` 列表（一条 issue + 一条带 `pull_request` 键的 PR） | GitHub REST 官方文档（API 版本 2022-11-28）的响应结构，按官方文档示例裁剪（**未经真实调用**） | 1105 | `be30ebdbeed3ed4fc5227dbf4e52e36597c86a99548fd951e33f70465867be8e` |
| `github/pull.json` | GitHub REST `GET /repos/{o}/{r}/pulls/{n}` | GitHub REST 官方文档（API 版本 2022-11-28）的响应结构，按官方文档示例裁剪（**未经真实调用**） | 1055 | `938a949b4387e91832563277e006ba9ab5ec5762c6337b56b674a7abfab41de8` |
| `github/pull_files.json` | GitHub REST `GET /repos/{o}/{r}/pulls/{n}/files`（一条带 patch、一条无 patch 的二进制） | GitHub REST 官方文档（API 版本 2022-11-28）的响应结构，按官方文档示例裁剪（**未经真实调用**） | 553 | `87f043b84b28a14fc1c96dfbf12c781ec02f28294b0f4e6d156b41a6d2127baa` |
| `github/repo.json` | GitHub REST `GET /repos/{o}/{r}`（公开仓、has_wiki=true） | GitHub REST 官方文档（API 版本 2022-11-28）的响应结构，按官方文档示例裁剪（**未经真实调用**） | 1030 | `6aec1561e8a6228ca7e90d0257195a76f7ab6faf3e568e4bf5d1e0ac4205d481` |
| `github/search_code.json` | GitHub REST `GET /search/code`（text-match 媒体类型，带 `text_matches[].fragment`） | GitHub REST 官方文档（API 版本 2022-11-28）的响应结构，按官方文档示例裁剪（**未经真实调用**） | 1697 | `3fc7352c9909e6829ddeded2b238318bc323af264d12ca65dd05106ece470c3f` |
| `github/tree_recursive.json` | GitHub REST `GET /repos/{o}/{r}/git/trees/{sha}?recursive=1`（含目录、可执行文件、符号链接 120000、Submodule 160000/commit） | GitHub REST 官方文档（API 版本 2022-11-28）的响应结构，按官方文档示例裁剪（**未经真实调用**） | 1436 | `d3d7387e51df54e0962395f15cea6d45e5ebb2f643d2c5fe3111d4309edf5efe` |

复核：`sha256sum tests/data/providers/*.json tests/data/web/*.html tests/data/blindtest/questions.json tests/data/github/*.json`

`web/` 下的页面由测试里的假 DNS + 假站点（`tests/conftest.py` 的 `FakeWeb`）按 Host 头提供；PDF / 图片 / 视频、404、重定向链、重定向到内网等用例的响应在测试代码里内联构造（几十字节，不单独成文件）。

`github/` 夹具由 `tests/unit/test_github.py` 的 `FakeGitHub`（MockTransport）按路径提供；截断树、大文件、限流、重定向等边界响应在测试里内联构造。wiki 测试（`tests/unit/test_github_wiki.py`）不用夹具文件：每个用例用本机 `git` 现场建一个裸仓，经 `file://` 当作 GitHub 克隆（真实配置只接受 https）。
