# Security Policy / 安全策略

## 报告漏洞

请**不要**为安全问题开公开 issue，也不要在 issue、讨论或 PR 里贴出细节。

1. 首选：在本仓库页面进入 **Security → Report a vulnerability**（GitHub 的私密漏洞报告），报告只有维护者看得到。
2. 如果页面上没有这个按钮：开一个 issue，只写「有安全问题需要私下报告」，不写任何细节；维护者会与你约定私下的沟通方式。

报告里请写明：受影响的版本（`/healthz` 返回的 `version` 或提交号）、复现步骤、你观察到的影响。请不要附上真实的令牌、API key 或他人的数据，用占位符代替。

## 范围

本项目是自托管的 MCP 服务。以下属于本项目的安全边界，欢迎报告：

- 绕过每客户端 Bearer 令牌、限额或吊销；
- 未授权的令牌读到 GitHub 私人仓的内容；
- `read_url` 的 URL 校验被绕过（访问内网、环回、云 metadata 等）；
- 管理页的认证、CSRF、Host / Origin 校验被绕过，或密钥明文外泄（日志、响应、数据库）。

以下不在范围内：部署者自己的反向代理 / SSO 配置问题；第三方供应商 API 的问题；需要已持有管理口令或服务器 shell 才能实施的操作。

## 支持的版本

只修最新发布的版本；修复随下一个版本发布，并写进 `CHANGELOG.md`。

---

## Reporting a vulnerability

Please do **not** open a public issue for security problems. Use **Security → Report a vulnerability** on this repository (GitHub private vulnerability reporting). If that button is not available, open an issue that only says you have a security report, without any details, and the maintainer will arrange a private channel. Include the affected version, reproduction steps and the impact you observed; never include real tokens, API keys or other people's data. Only the latest release is supported.
