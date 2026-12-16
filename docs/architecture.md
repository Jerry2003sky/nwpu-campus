# 架构与开发者复用指引

本文面向想了解项目代码结构、参与贡献，或直接复用西工大认证、规则清洗与浏览器通道底座的开发者。  
校内 6 个域名（统一认证 + 4 个业务系统）的接口参数、响应结构与实测注意事项请见 **[`docs/nwpu-api.md`](nwpu-api.md)**。

## 目录

- [1. 整体设计思路与模块分层](#1-整体设计思路与模块分层)
- [2. 三种复用方式](#2-三种复用方式)
  - [2.1 通过 CLI 消费标准 JSON（跨语言）](#21-通过-cli-消费标准-json跨语言)
  - [2.2 导入零第三方依赖的 Python 模块](#22-导入零第三方依赖的-python-模块)
  - [2.3 复用浏览器页内同源请求底座](#23-复用浏览器页内同源请求底座)
- [3. 认证、隔离与安全约定](#3-认证隔离与安全约定)

---

## 1. 整体设计思路与模块分层

项目本地缓存总量通常只有几百 KB，因此没有引入 SQLite 或重量级框架，而是采用纯 JSON 落盘，并坚持「**原始数据与业务规则解耦**」：

- **磁盘只保存校方原始字段**（经白名单裁剪），不把教室命名清洗、楼层解析、分区归属或非自习判定写死进缓存；修改业务规则后对现有缓存立即生效，无需重新抓取。
- **模块依赖单向无环**，所有层间边界由 `tests/test_data_layer_architecture.py` 通过 AST 静态检查强制约束。

```text
叶子层（仅依赖 errors 与标准库）
  errors.py / paths.py / axxt.py / sites.py / campus.py
        │
        ├──────────────────────────────┐
        ▼                              ▼
原始事实持久化层                 纯清洗与计算层（零 I/O）
  store.py                         rooms_clean.py / rooms_compute.py
        │                          bus_core.py / courses_core.py / catalog_core.py
        ▼                              │
认证与浏览器底座                        │
  auth.py    (依赖 axxt/store/paths)    │
  browser.py (依赖 auth/sites/store/paths)
        │                              │
        └──────────────┬───────────────┘
                       ▼
业务编排与入口
  rooms.py / bus.py / courses.py / catalog.py ──► cli.py ──► skills/nwpu-campus/SKILL.md
```

各层职责简览：

| 层级 | 包含模块 | 职责说明 |
| :--- | :--- | :--- |
| **叶子层** | `errors` / `paths` / `axxt` / `sites` / `campus` | 异常与退出码、跨平台路径、纯 HTTP 翱翔学堂客户端、三站点协议适配器、校区与教室命名规则 |
| **持久化层** | `store` | 本地 JSON 原子读写、跨平台文件锁（`store.lock`）、`schema_version` 迁移与损坏恢复 |
| **纯清洗与计算层** | `rooms_clean` / `rooms_compute` / `*_core` | 零 I/O，在内存中完成字段清洗、双源融合、连续时段/接力计算、校车 5 态判定与搜课过滤 |
| **认证与浏览器底座** | `auth` / `browser` | 30 天 `idToken` 与密码箱管理、账号隔离校验、本机 Chrome/Edge CDP 会话与 Profile 自愈 |
| **业务编排与入口** | `rooms` / `bus` / `courses` / `catalog` / `cli` | 缓存 TTL 策略、降级兜底、命令行参数解析与统一 JSON 输出 |

---

## 2. 三种复用方式

以下公开模块均显式声明了 `__all__` 导出清单，并由 `tests/test_repo_contracts.py` 校验导出符号与版本号保持一致。

### 2.1 通过 CLI 消费标准 JSON（跨语言）

所有查询命令均非交互运行，`stdout` 固定输出 UTF-8 JSON，启用 `--debug` 时将脱敏后的步骤日志（JSONL）输出到 `stderr`，不干扰主输出。

**成功响应**：

```json
{
  "ok": true,
  "fetched_at": "2026-12-16T14:05:12+08:00",
  "from_cache": true,
  "source": "idle-classroom",
  "warnings": [],
  "data": {}
}
```

**失败响应**（退出码非 0；`OUT_OF_SEMESTER` 额外附带 `reason` 字段）：

```json
{
  "ok": false,
  "error_code": "AUTH_REQUIRED",
  "message": "...",
  "hint": "...",
  "candidates": [],
  "diagnostic": {}
}
```

**退出码与错误码对照**：

| 退出码 | `error_code` | 含义 |
| :---: | :--- | :--- |
| `0` | — | 查询或配置成功 |
| `2` | `INVALID_ARGS` | 参数不合法，或显式指定的数据目录落入 Git 工作树 |
| `10` | `AUTH_REQUIRED` | 未登录、令牌过期或系统密码箱不可用 |
| `10` | `ACCOUNT_CHANGED` | 并发换号或退出导致在途旧请求被丢弃（可立即重试一次） |
| `11` | `OUT_OF_SEMESTER` | 目标日期超出当前已发布的教学周范围 |
| `12` | `AMBIGUOUS_TARGET` | 教室或楼栋名称存在多个匹配项，响应中附带 `candidates` |
| `20` | `UPSTREAM_ERROR` | 校方接口超时、返回异常或当前账号无访问权限 |
| `1` | `INTERNAL_ERROR` | 未预期的内部错误（错误信息已脱敏） |

### 2.2 导入零第三方依赖的 Python 模块

下表列出的公开能力仅依赖 Python 3.11+ 标准库，导入和调用均不会拉起 Playwright 或浏览器进程（`auth` 的非 macOS 系统密码箱后端按需加载 `keyring`）：

| 模块 | 主要公开能力 |
| :--- | :--- |
| `nwpu_campus.campus` | `parse_room_name`、`resolve_building_targets`、`resolve_effective_schedule`、`classify_non_study_purpose` 等校园命名与作息规则 |
| `nwpu_campus.paths` | `resolve_paths`、`AppPaths`（跨平台数据/缓存目录定位与 Git 工作树保护） |
| `nwpu_campus.axxt` | `AxxtClient`（`get_semesters`、`get_semester_weeks`、`get_week_schedule`、`fetch_weeks_schedule`）与 `SameOriginHttpsRedirectHandler`（防跨源或降级重定向泄漏 `x-cas-token`） |
| `nwpu_campus.auth` | 无状态认证协议：`request_idtoken_via_password`、`parse_jwt_claims`、`verify_token_with_upstream`、`hash_account_id`、`hash_token`、`JwtClaims` |

```python
from nwpu_campus.campus import parse_room_name, resolve_building_targets
from nwpu_campus.axxt import AxxtClient

# 规范化教室名称与门牌楼层
room = parse_room_name("changan", "教学西楼B1-201")
# ParsedRoomName(..., canonical_name='教西B1-201', join_key='changan:教西B1201', floor=2, zone='B1', ...)

# 展开楼栋组别名
buildings, zones, _ = resolve_building_targets("changan", "教西大楼")

# 已有 30 天 idToken 时，可直接通过纯 HTTP 访问翱翔学堂
# client = AxxtClient(id_token)
# semesters = client.get_semesters()
```

### 2.3 复用浏览器页内同源请求底座

`idle-classroom`、`jwxt`、`hq-bus` 三个站点均启用了动态 WAF，需要在真实浏览器页面上下文内发起同源 `fetch()`：

| 模块 | 主要公开能力 |
| :--- | :--- |
| `nwpu_campus.sites` | 仅依赖 `errors` 与标准库：三站点薄适配器（`IdleClassroomSite`、`JwxtSite`、`HqBusSite`）、严格 HTTPS/CAS URL 校验与页面状态分类 `classify_page` |
| `nwpu_campus.browser` | `BrowserSession`（封装 CDP 生命周期与 `in_page_fetch()`）、`find_browser_executable`（自动发现本机 Chrome/Edge/Chromium/Brave）、`desktop_user_agent`、`reset_browser_profile` |

```python
from nwpu_campus.auth import resolve_auth
from nwpu_campus.browser import BrowserSession
from nwpu_campus.paths import resolve_paths

paths = resolve_paths()
auth_ctx, _warnings = resolve_auth(paths)  # 需先完成 nwpu-campus auth login

with BrowserSession(paths, auth_ctx) as session:
    campuses = session.entry_a.get_json(
        "/api/idleclassroom/campus",
        endpoint_template="idle-classroom:campus",
    )
```

---

## 3. 认证、隔离与安全约定

- **凭证只放系统密码箱**：30 天 JWT `idToken` 保存在 macOS 钥匙串、Windows 凭据管理器、Linux SecretService 或用户传入的 `NWPU_CAMPUS_IDTOKEN` 中，项目自管 JSON 文件不存明文密码或令牌。
- **私有缓存按账号与会话隔离**：个人课表（`courses.json["my_courses"]`）与校车缓存（`bus.json`）均绑定单向摘要 `account_hash` 和随机 `session_id`。换号或退出时，先在双锁内持久化失效态并轮换 `session_id`，再清理缓存与浏览器目录，避免并发请求写串账号。
- **数据层与浏览器层分离**：凭证、业务 JSON 和独立 `chrome-profile/`（POSIX 下权限为 `0700`）彼此隔离，绝不挂载用户日常使用的 Chrome Profile。`browser.lock` 与 `store.lock` 分开加锁，读缓存和 `axxt` 纯 HTTP 请求不占用浏览器锁。
- **浏览器兼容与自愈**：按操作系统匹配桌面 `User-Agent` 与非零本地调试端口启动浏览器，并具备孤儿进程双参数校验及目录超限自动重置（具体兼容性要点见 [`docs/nwpu-api.md` §1.1](nwpu-api.md#11-瑞数-6-行为与无头浏览器兼容性要点)）。
- **日志与诊断严格脱敏**：`diagnostic`、`recent_errors`、`status` 和 `--debug` 仅输出固定路由模板与白名单字段，不打印原始 URL 参数、响应正文或本机用户目录路径，并由自动化金丝雀测试守卫。

---

## 相关链接

- 使用指南与命令示例：[`README.md`](../README.md)
- 校内只读接口与瑞数 6 实测手册：[`docs/nwpu-api.md`](nwpu-api.md)
- 贡献指南与本地测试：[`.github/CONTRIBUTING.md`](../.github/CONTRIBUTING.md)
