# 安全与隐私说明

## 数据与隐私边界

- **CLI 本机直连**：`nwpu-campus` CLI 运行时仅直连西北工业大学官方域名（`*.nwpu.edu.cn`），无任何本项目维护的第三方中转、遥测或数据上报。
- **AI 客户端上下文边界**：将本工具作为 AI Agent Skill 使用时，命令返回的课表、教室与预约结果会进入你所用 AI 客户端的对话上下文，并交由对应 AI 服务商处理；如不希望查询结果经过外部 AI 服务，可直接在本地终端使用命令行。
- **凭据存储**：30 天 `idToken` 仅存入操作系统原生密码箱（macOS 钥匙串、Windows 凭据管理器、Linux SecretService）或用户显式提供的 `NWPU_CAMPUS_IDTOKEN` 环境变量，不写入项目自管 JSON 文件。
- **浏览器运行目录**：`chrome-profile/` 包含网页 Cookie 与 LocalStorage，在 POSIX 系统上权限收紧为 `0700`，应视同活跃凭证妥善保管，切勿上传至 Git、云盘或 Issue。
- **本机调试端口边界**：联网查询与扫码期间，无头浏览器会临时监听 `127.0.0.1` 的随机回环调试端口，因此**不建议在多人共用电脑上使用**。

## 报告安全问题

如果你发现了凭据泄漏、跨源令牌外泄、账号隔离绕过或其他安全隐患：

- **请勿在公开 Issue 中粘贴任何真实 Token、Cookie、抓包原文件或个人身份信息**；
- 请优先通过 GitHub 仓库的 **Security → Advisories → Report a vulnerability**（Private Vulnerability Reporting）提交私密报告；
- 若仅涉及已脱敏的逻辑缺陷（可由模拟数据复现），请通过 [问题反馈表单](https://github.com/Jerry2003sky/nwpu-campus/issues/new?template=bug_report.yml) 提交 Issue。
