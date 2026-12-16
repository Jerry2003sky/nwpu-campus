# nwpu-campus

[![Tests](https://github.com/Jerry2003sky/nwpu-campus/actions/workflows/test.yml/badge.svg)](https://github.com/Jerry2003sky/nwpu-campus/actions/workflows/test.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

西北工业大学日常信息查询工具，支持查询**空教室、通勤校车、个人课表和全校课程**。  
既可以接入 Claude Code、Codex、Cursor 等 AI 助手用自然语言提问，也可以直接在终端作为命令行工具使用。

本工具为**只读查询**，不支持抢课或自动预约。命令行运行时只连接学校官方 `*.nwpu.edu.cn`，不经过本项目的服务器（接入 AI 助手使用时，查询结果会交给你所用的 AI 服务处理）。仅供个人本机使用，不建议在多人共用电脑上使用。

---

## 核心功能与特点

把西工大日常最常用的三类查询收到一个入口，支持组合筛选与联动规划：

| 场景 | 支持能力 |
| :--- | :--- |
| **空教室自习** | 跨楼栋按连续空闲时段、楼层、座位数筛选，过滤非自习场所与极小答疑间；无整段空闲时自动推荐中途换一间的接力方案；可查单间全天 1–13 节作息及可选课程线索反查 |
| **通勤校车** | 查长安 ↔ 友谊班次余位、`11:30` 放票倒计时、预约截止与个人预约记录，明确区分可约 / 满员 / 未放票 / 已截止 / 缓存过期 5 种状态 |
| **课表与全校搜课** | 查今日或本周个人课表，顺带衔接下课后的自习室与回校区校车；按课程名、课程代码或教师姓名搜索全校开课（含实验楼、体育场与线上课） |

**使用上的三个特点**：
- **记住个人偏好**：支持保存默认校区、常去楼栋顺序和楼层偏好，平时直接问“现在哪有空教室”就会按个人习惯优先排序。
- **标准 JSON 输出，风格可调**：底层统一输出结构化 JSON；接入 AI 后，一句话速答、精简列表或表格都能随时调整（或改 [`output-style.md`](skills/nwpu-campus/references/output-style.md) 固定），也方便脚本解析。
- **30 天免登与透明缓存**：复用系统已有浏览器，令牌存系统密码箱；优先读本地缓存并随时可 `--fresh` 刷新，结果均附带获取时间，不把旧缓存当实时结果。

> **对话示例**
>
> **你**：明天下午下完课想去教西附近自习，顺便看看晚上还能坐哪班校车回友谊。  
> **AI 助手**：明天下午 **15:40** 在教西 D 座下课：
> - **附近自习**：D203、C2-301 可一直空到末节（21:25）
> - **回友谊校车**：18:30（余 18 座，18:00 截止）· 20:30（余 34 座）· 21:30（余 41 座）
>
> <sub>以上为脱敏示例；由于底层输出标准 JSON，回复的详略和排版都可以按个人习惯让 AI 调整。</sub>

---

## 快速开始

### 准备
- **Chrome / Edge / Chromium / Brave** 任意一款（Windows 自带 Edge，无需另外下载浏览器）

### 让 AI 帮你装（推荐）

如果你已经在用 Claude Code / Codex / Cursor 等 AI 编程助手，直接把下面这段发给它即可（完成后只剩你自己执行登录）：

```text
请帮我安装西工大查询工具 nwpu-campus 和当前 AI 客户端的 Skill，仓库地址：https://github.com/Jerry2003sky/nwpu-campus
总原则：只补缺，不重装、不覆盖、不卸载已有软件；不用 sudo/管理员权限；不单独安装浏览器、Git、Node、Python（uv 自动管理的 Python 除外）或 Playwright 浏览器。
严禁事项：不要运行 nwpu-campus auth login、auth logout 或任何查询命令；不要读取、打印或索要我的学号、密码、短信验证码、idToken 或钥匙串。

请按顺序操作：
1. 先只读检查本机已有环境（nwpu-campus、uv、pipx 及 Python >= 3.11、node >= 22.20）并简要汇报，已有的直接复用。
2. 缺少 CLI 时，用免 Git 的 https://github.com/Jerry2003sky/nwpu-campus/archive/refs/heads/main.zip 安装（优先复用已有 uv 或 pipx；两者都不可用再用 uv 官方脚本装 uv）；仅当 PyPI 依赖下载失败时用清华镜像 https://pypi.tuna.tsinghua.edu.cn/simple 重试一次。
3. 只为当前正在使用的这一个客户端安装 Skill（判断不出先问我；目标目录已存在则跳过绝不覆盖）：若已有 Node.js 22.20+ 可运行 npx --yes skills add Jerry2003sky/nwpu-campus --skill nwpu-campus -g -a <claude-code|codex|cursor>；否则不要装 Node，直接把 main.zip 里的 skills/nwpu-campus/ 放到 ~/.agents/skills/nwpu-campus/（Codex 直接使用该目录无需链接；Claude Code / Cursor 建软链接指向它，Windows 用目录联接 Junction）并清理临时文件。
4. 最后只运行 nwpu-campus --version 确认可用，提醒我自己到终端运行 nwpu-campus auth login 完成登录并新开对话。
```

---

### 或者自己装

#### 1. 一键安装 CLI 与 Skill（免 Git / 免 Node.js）

脚本**只补缺、不重装**：会复用本机已有的 `nwpu-campus`、`uv` 或 `pipx`（仅未找到可用 `uv` 或 `pipx` + Python 3.11+ 时才自动安装 `uv`），**绝不覆盖已有目录，也不触碰登录与密码箱**。安装完 CLI 后会弹出编号菜单，由你自行勾选要接入的 AI 客户端（实存一份到 `~/.agents/skills/nwpu-campus/`，其余客户端放软链接 / Windows 目录联接）。

```bash
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/Jerry2003sky/nwpu-campus/main/scripts/install.sh | sh
```

```powershell
# Windows PowerShell
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/Jerry2003sky/nwpu-campus/main/scripts/install.ps1 | iex"
```

> 可先点开审阅 [`scripts/install.sh`](scripts/install.sh) / [`scripts/install.ps1`](scripts/install.ps1)。拉取脚本与源码归档仍需访问 GitHub，首次补装 `uv` 还需访问 `astral.sh`。

<details>
<summary>非交互指定客户端 / 国内 PyPI 镜像加速写法</summary>

```bash
# macOS / Linux：环境变量须写在管道后的 sh 之前（只装 CLI 可设 NWPU_CAMPUS_SKILL=none）
curl -fsSL https://raw.githubusercontent.com/Jerry2003sky/nwpu-campus/main/scripts/install.sh | \
  NWPU_CAMPUS_SKILL=claude-code,cursor UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple sh
```

```powershell
# Windows PowerShell：先设环境变量再执行（仅复用 pipx 时镜像变量为 $env:PIP_INDEX_URL）
$env:NWPU_CAMPUS_SKILL = "claude-code,cursor"
$env:UV_DEFAULT_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/Jerry2003sky/nwpu-campus/main/scripts/install.ps1 | iex"
```

*(注：`UV_DEFAULT_INDEX` 供 `uv` 使用，`PIP_INDEX_URL` 仅对 `pipx` 生效；二者仅加速 PyPI 依赖下载。)*

</details>

<details>
<summary>手动分步安装（uv / pipx / 镜像 / 单独装 uv）</summary>

如本机还没有 `uv`（会自动准备 Python 3.11+，装完重开终端）：

```bash
# macOS / Linux
curl -LsSf https://astral.sh/uv/install.sh | sh
```

```powershell
# Windows PowerShell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

然后安装 CLI（直接走 `main.zip`，无需安装 Git）：

```bash
uv tool install https://github.com/Jerry2003sky/nwpu-campus/archive/refs/heads/main.zip

# 仅加速 PyPI 依赖下载（拉取源码仍需访问 GitHub）
uv tool install --default-index https://pypi.tuna.tsinghua.edu.cn/simple https://github.com/Jerry2003sky/nwpu-campus/archive/refs/heads/main.zip

# 或使用 pipx（需本机已有 Python 3.11+）
pipx install https://github.com/Jerry2003sky/nwpu-campus/archive/refs/heads/main.zip
```

若提示 `nwpu-campus: command not found`，重新打开终端或运行 `uv tool update-shell`。

</details>

#### 2. 登录（约 30 天免重登）

```bash
nwpu-campus auth login
```

按提示输入**翱翔门户**学号/工号与密码（输入时不显示，属正常现象）以及短信验证码，再选默认校区（常去教学楼可直接回车跳过）。密码仅用于本次登录，不会保存在本地，约 30 天后重新登录即可。

> 不想输密码可用 `nwpu-campus auth login --qr` 扫码，但没有 30 天免登录，且研究生 / 教职工无法查个人课表，建议优先使用上面的方式。

登录后可运行 `nwpu-campus status`，确认输出中 `browser.found` 与 `auth.logged_in` 均为 `true`。

#### 3. 接入 AI 助手（第 1 步已选可跳过）

如果第 1 步选了只装 CLI，或希望用 `npx skills` 统一托管升级（需要 **Node.js 22.20+**），将命令中的 `claude-code` 替换为你的客户端（如 `codex`、`cursor`，可重复 `-a` 指定多个）：

```bash
npx skills add Jerry2003sky/nwpu-campus --skill nwpu-campus -g -a claude-code
```

安装后**新开一个对话**，就可以直接用自然语言提问，也可以随时让 AI 记住你的常去楼栋和楼层偏好（例如“以后默认查长安校区，优先教西 D、B2 的 2–3 楼”）。

<details>
<summary>没有 Node.js？手动放置 Skill 目录</summary>

下载本仓库后，把 `skills/nwpu-campus/` 放到 `~/.agents/skills/nwpu-campus/`（Windows 为 `%USERPROFILE%\.agents\skills\nwpu-campus\`），再按需为其他客户端创建软链接 / Windows 目录联接（或直接复制）：
- Claude Code：`~/.claude/skills/nwpu-campus/`（Windows：`%USERPROFILE%\.claude\skills\nwpu-campus\`）
- Codex：`~/.agents/skills/nwpu-campus/`（直接使用实体目录，无需链接）
- Cursor：`~/.cursor/skills/nwpu-campus/`（Windows：`%USERPROFILE%\.cursor\skills\nwpu-campus\`）

</details>

---

## 命令行常用示例

所有查询命令均非交互运行，并在 `stdout` 输出结构统一的标准 JSON（含 `fetched_at`、`from_cache`、`warnings`、`data`），方便 AI 助手按需组织回复，也方便配合 `jq` 或脚本处理。需要跳过本地缓存实时刷新时，在末尾加上 `--fresh`。

### 空教室
```bash
# 查找教西当前起连续空闲的 2–3 楼教室
nwpu-campus rooms free --building 教西 --now --floor 2-3

# 按固定节次与座位数筛选（例如明天下午 7–10 节、至少 100 座）
nwpu-campus rooms free --campus 长安 --building 教东 --date tomorrow --units 7-10 --min-seats 100

# 查看单间教室全天 1–13 节空/满时段（显示占用课程名需先同步开课索引）
nwpu-campus rooms detail --room 教西D301 --date today
```

### 通勤校车
```bash
# 查看明天长安 -> 友谊下午 5 点后当前可约班次
nwpu-campus bus trips --origin 长安 --date tomorrow --after 17:00 --available-only

# 查看个人已预约的校车记录
nwpu-campus bus reservations
```

### 课表与全校搜课
```bash
# 查看今天 / 本周个人课表
nwpu-campus courses mine --date today
nwpu-campus courses mine --week current

# 按课程名、课程代码或教师姓名全校搜课（覆盖实验楼 / 体育场 / 线上课）
nwpu-campus courses search --query 机器学习 --campus 全校
nwpu-campus courses search --teacher <教师姓名> --campus 长安

# 可选（需本科教务权限，每学期按栋同步一次）：为 rooms detail 提供离线占用课程线索
nwpu-campus courses sync-catalog --campus 长安 --building 教西
```

### 偏好设置
```bash
# 设置默认校区、常去楼栋优先顺序（如“教西大楼”对应 A/D/B2/C2）与楼层偏好
nwpu-campus config set --campus 长安 --buildings 教西大楼 --preferred-floors 2-3

# 查看当前配置
nwpu-campus config show
```

> 更多子命令和参数可直接运行 `nwpu-campus --help` 或 `nwpu-campus <子命令> --help` 查看。

---

## 适用范围与常见说明

| 功能 | 本科生 | 研究生 / 教职工 |
| :--- | :---: | :--- |
| 空教室查询 | 完整可用 | 可用（自动使用内置作息表与门牌楼层规则） |
| 通勤校车与个人预约 | 完整可用 | 完整可用 |
| 个人课表 | 完整可用 | 可用（自动切至翱翔学堂，需账号密码登录） |
| 全校搜课与教室占用索引 | 完整可用 | 需本科教务权限，无权限时会明确提示 |

- **平台支持**：已在 **macOS** 完成全流程真机测试；**Windows / Linux** 已完成适配并在 CI 通过自动化测试，欢迎反馈实际使用情况。
- **非官方项目**：与西北工业大学官方无隶属关系，请遵守学校信息系统使用规范。

<details>
<summary><strong>排障、升级与环境变量</strong></summary>

- **升级到最新版**：版本号更新后运行 `uv tool upgrade nwpu-campus`（强制拉取最新 `main`：`uv tool install --force --refresh https://github.com/Jerry2003sky/nwpu-campus/archive/refs/heads/main.zip`；`pipx` 用 `pipx install --force ...`）；Skill 若用 `npx skills` 装则跑 `npx skills update -g`，若用一键脚本装则只需删除 `~/.agents/skills/nwpu-campus/` 实体目录（保留客户端链接）后重跑安装脚本即可恢复更新
- **调试日志**：在 `nwpu-campus` 后加 `--debug` 可向 `stderr` 输出脱敏 JSONL 步骤日志，例如 `nwpu-campus --debug rooms free --building 教西D`
- **重置浏览器**：本地浏览器 Profile 卡死或异常时运行 `nwpu-campus system reset-browser`（不影响配置和业务缓存）
- **自定义浏览器**：设置 `NWPU_CAMPUS_BROWSER` 指向 Chrome / Edge 可执行文件路径
- **无桌面环境令牌**：无系统密码箱的 Linux / SSH 环境可通过 `NWPU_CAMPUS_IDTOKEN` 传入 30 天令牌

</details>

<details>
<summary><strong>本地目录与三步彻底卸载</strong></summary>

| 类别 | macOS | Windows | Linux |
| :--- | :--- | :--- | :--- |
| **凭证** | 系统钥匙串 | Windows 凭据管理器 | SecretService / `NWPU_CAMPUS_IDTOKEN` |
| **数据** | `~/.local/share/nwpu-campus/` | `%LOCALAPPDATA%\nwpu-campus\` | `~/.local/share/nwpu-campus/` |
| **缓存/浏览器** | `~/Library/Caches/nwpu-campus/` | `%LOCALAPPDATA%\nwpu-campus\Cache\` | `~/.cache/nwpu-campus/` |

**第 1–2 步：注销凭据并卸载 CLI / Skill**

```bash
nwpu-campus auth logout --all
uv tool uninstall nwpu-campus          # 或 pipx uninstall nwpu-campus
npx skills remove -g nwpu-campus       # 若通过 npx skills 安装
```

*(若通过一键脚本安装 Skill，请先删除已勾选客户端的链接 `~/.claude/skills/nwpu-campus`、`~/.cursor/skills/nwpu-campus`，再删除实体目录 `~/.agents/skills/nwpu-campus/`；Windows PowerShell 可依次对链接和实体目录执行 `Remove-Item`，`Remove-Item` 删目录联接不会误删实体目标；若是手工复制到客户端目录，也请一并删除对应副本。)*

**第 3 步：删除本地残留目录**

```bash
# macOS / Linux
rm -rf ~/.local/share/nwpu-campus ~/Library/Caches/nwpu-campus ~/.cache/nwpu-campus
```

```powershell
# Windows PowerShell
Remove-Item -Recurse -Force "$env:LOCALAPPDATA\nwpu-campus"
```

</details>

---

## 二次开发与接口手册

- 了解代码架构、复用 CLI 契约、零依赖 Python 模块或浏览器页内请求底座：见 **[`docs/architecture.md`](docs/architecture.md)**
- 查阅西工大统一认证与 4 个校内业务系统的只读接口实测记录：见 **[`docs/nwpu-api.md`](docs/nwpu-api.md)**

## 致谢与参考

本项目代码独立实现，立项与接口调研阶段参考了以下校内开源项目的思路与公开文档，特此致谢：

- [Lorcas-Zephyr/aoxiang-assistant](https://github.com/Lorcas-Zephyr/aoxiang-assistant)：参考了 30 天 `idToken` 单点登录流程、教务学生端接口整理与通勤校车接口结构
- [Jungod1121/nwpu-jwxt](https://github.com/Jungod1121/nwpu-jwxt)：参考了外部启动本机浏览器 + CDP 页面内同源 `fetch()` 的通道思路，以及 AI Agent Skill 实践与部分教务接口验证
- [qllokirin/nonebot-plugin-npu](https://github.com/qllokirin/nonebot-plugin-npu)：参考了空闲教室 REST 接口格式，以及纯 HTTP 逆向瑞数 6 路线的维护经验

---

开源许可：[MIT License](LICENSE) · 贡献指南与安全说明见 [CONTRIBUTING](.github/CONTRIBUTING.md) / [SECURITY](.github/SECURITY.md)。
