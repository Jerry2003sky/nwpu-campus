# 西工大校内系统只读接口与瑞数 6 实测手册

本文整理了西北工业大学（NWPU）统一身份认证与 4 个校内核心业务系统（共 6 个域名）的只读接口实测记录（2026-11-27 至 2026-12-06 真机实测）。内容与具体实现语言无关，可供 Python、TypeScript、Go 等项目直接参考。

> **合规说明**：本文仅记录只读查询与身份认证接口，各域名均支持公网直连访问。请合理控制请求频率；校方如有异议，欢迎通过 Issue 或私密通道联系，将及时配合调整。  
> **关联文档**：上手使用见 [`README.md`](../README.md) · 架构与代码复用见 [`docs/architecture.md`](architecture.md)

## 速览导航

| 系统 | 接入方式 | 适用身份 | 章节 |
| :--- | :--- | :--- | :---: |
| 统一认证（`uis` + `token`：CAS / 30 天 `idToken`） | 纯 HTTP | 全校通用 | [§2](#2-统一身份认证30-天-idtoken-与-cas-单点登录) |
| 空教室（入口 A `idle-classroom` + 入口 B `jwxt`） | 真实浏览器页内同源请求 | 入口 A 全校通用；入口 B 需本科教务权限 | [§3](#3-空教室入口-a动态矩阵-入口-b静态字典与兜底) |
| 通勤校车（`hq-bus`） | 真实浏览器页内同源请求 | 全校通用 | [§4](#4-校车系统hq-busnwpueducnh5全校通用) |
| 课表与全校开课（`jwxt` + `axxt`） | 浏览器 + 纯 HTTP | `axxt` 全校通用；`jwxt` 需本科教务权限 | [§5](#5-课表与全校开课查询jwxt-与-axxt) |

> 注：文中标注日期的条数、班数属于当时实测快照（会随学期变化）；接口路径、参数、返回结构与数据怪癖可作为长期参考。

---

## 1. 全站点可达性与瑞数 6 WAF 实测特征

| 域名 / 入口 | 桌面 UA 直接请求 | Android UA + Token | 接入方式与结论 |
| :--- | :--- | :--- | :--- |
| `https://uis.nwpu.edu.cn/cas/login` | `HTTP 200` (`nginx`) | — | 统一身份认证（CAS），无瑞数 412 |
| `https://token.nwpu.edu.cn/mfa/detect` | `HTTP 405` JSON (`nginx`) | — | 移动端 30 天 `idToken` 服务，无瑞数 412，可纯 HTTP 直连 |
| `https://axxt.nwpu.edu.cn/third-api/v1/learn-space/semester/list` | `HTTP 412` | `HTTP 200`（配 `x-cas-token`） | **零浏览器纯 HTTP 直连**（8 学期、20 周教学历与个人课表），无空教室接口 |
| `https://idle-classroom.nwpu.edu.cn/api/...` | `HTTP 412` (`server=******`) | `HTTP 412` (`server=******`) | 瑞数 6 动态防护（`<meta ... r='m'>`），需在真实浏览器页内发起同源 `fetch()` |
| `https://jwxt.nwpu.edu.cn/student/for-std/room-free` | `HTTP 412` (`server=******`) | `HTTP 412` (`server=******`) | 瑞数 6 动态防护，需经真实浏览器访问（本科教务，研究生/教职工可能无权） |
| `https://hq-bus.nwpu.edu.cn/h5/` | `HTTP 412` (`server=******`) | — | 瑞数 6 动态防护，需在真实浏览器页内发起同源 `POST` |

### 1.1 瑞数 6 行为与无头浏览器兼容性要点

1. **URL 查询参数自动加密**  
   `idle-classroom`、`jwxt`、`hq-bus` 的请求参数由页面内瑞数 6 前端脚本自动加密成动态随机键值对（键名与密文每次不同）。在真实 Chrome/Edge 页面上下文里照常传明文参数发 `fetch()` 即可，由页面脚本自动处理，无需逆向加密算法。
2. **DevTools 调试断点**  
   手动打开 DevTools 会触发循环 `debugger`（可在 Chrome Sources 面板开启「停用断点 / Deactivate breakpoints」，macOS 快捷键 `Fn + ⌘ + F8` 后继续）；**不影响 Playwright CDP 无断点页内 `fetch()`**。
3. **无头模式 4 条兼容性实测**（2026-11-28 三站实测）：
   - 裸 `--headless=new` 默认 UA 包含 `HeadlessChrome` 会返回 `400`；指定标准桌面 Chrome `--user-agent` 后 `navigator.webdriver=false`，三站均可正常返回（热启动 `0.35–0.8s`）。
   - 裸 `--remote-debugging-port=0` 会使 Chromium 自动置 `navigator.webdriver=true` 并返回 `400`，必须显式指定非零回环端口。
   - `--disable-blink-features=AutomationControlled` 虽然也能改回 `webdriver=false`，但会触发顶部“不受支持的命令行标记”提示条并改变浏览器环境，因此保持非零端口且**不加**该标记。
   - `page.goto()` 首次命中瑞数 `412` 会抛出 `ERR_HTTP_RESPONSE_CODE_FAILURE`，需要 `try/except` 捕获后等待页面自动重载完成。

---

## 2. 统一身份认证：30 天 `idToken` 与 CAS 单点登录

整套认证流程可纯 HTTP 直连，无瑞数 412（协议参考 [`Lorcas-Zephyr/aoxiang-assistant`](https://github.com/Lorcas-Zephyr/aoxiang-assistant) `AxxtSession.java`，2026-11-28 实测签发有效期 30.0 天的 JWT）。

> **安全边界提示**：以下第 1、3、4 步按校方原有接口约定经 HTTPS Query 传参（包含密码或 `idToken`）。TLS 保障链路加密，但无法控制校方接入层是否记录 URL Query，请仅在个人受控环境按需调用。

| 步骤 | 方法与端点 | 说明 |
| :---: | :--- | :--- |
| 1 | `POST https://token.nwpu.edu.cn/mfa/detect?username=<学号>&deviceId=<随机UUID>&password=<密码>` | 检测是否需要二次验证，并返回 `state` |
| 2a | `GET https://token.nwpu.edu.cn/mfa/initByType/securephone?state=<state>` | （需短信验证时）获取 `gid` |
| 2b | `POST https://uis.nwpu.edu.cn/attest/api/guard/securephone/send` | 发送短信验证码 |
| 2c | `POST https://uis.nwpu.edu.cn/attest/api/guard/securephone/valid` | 校验验证码，须同时满足 `code == 0 && data.status == 2` |
| 3 | `POST https://token.nwpu.edu.cn/password/passwordLogin?...&appId=com.lantu.MobileCampus.nwpu&mfaState=<state>` | 换取 30 天 JWT `idToken`（Payload 含过期时间戳 `exp` 与学号/工号 `sub`） |
| 4 | `GET https://uis.nwpu.edu.cn/cas/login?service=<目标服务URL>&idToken=<idToken>` | 业务短 Cookie 失效时，在浏览器中静默签发业务站票据 |

*备选人工登录方式：也可参考 App 扫码接口 `uis.nwpu.edu.cn/cas/qr/init`、`qrcode`、`comet`。*

---

## 3. 空教室：入口 A（动态矩阵）+ 入口 B（静态字典与兜底）

空教室数据由两个数据源互补组成：
- **入口 A（Entry A）**：`idle-classroom.nwpu.edu.cn`，全校通用的动态整周空闲矩阵；
- **入口 B（Entry B）**：`jwxt.nwpu.edu.cn`，本科教务的官方作息表、教室座位数档案与单切片兜底。

### 3.1 入口 A：`idle-classroom.nwpu.edu.cn`（全校通用，手机 App 同源）

- **鉴权方式**：访问 `GET https://idle-classroom.nwpu.edu.cn/cas/login?redirect_uri=https://idle-classroom.nwpu.edu.cn/ui/` 后跳转至 `/ui/leisureClassroom`。
- **独立令牌**：请求头 `X-Id-Token` 是该应用独立签发的令牌（**不等于** 30 天 `idToken`），缓存在 `localStorage.getItem("token")` / `sessionStorage.getItem("token")`。热会话直读约 `0.37s`，缺失或返回 `401` 时重走 `/cas/login`。

5 个只读 REST 接口（2026-11-28 无头 Chrome 全数 `HTTP 200`）：

| 方法 | 路径 | 实测返回与要点 |
| :---: | :--- | :--- |
| `GET` | `/api/idleclassroom/campus` | 校区列表：`["友谊校区", "长安校区"]` |
| `GET` | `/api/idleclassroom/building/{campus}` | 教学楼列表：长安 8 栋（`教学东楼A~D座`、`教学西楼A~D座`，290 条原始记录 / 289 间物理教室）；友谊 2 栋（`研究生西馆`、`诚字楼`，73 间） |
| `GET` | `/api/idleclassroom/week/{campus}` | 23 周教学周表（2026 秋实测 `2026-08-10` 至 `2027-01-17`） |
| `GET` | `/api/idleclassroom/unit/{campus}` | 仅返回节次编号 `[1..13]`，**不含起止时刻** |
| `GET` | `/api/idleclassroom/classroom` | 拉取单栋楼整周 7×13 矩阵（详见下方） |

**`/api/idleclassroom/classroom` 请求参数与响应**：
- **明文参数**（由页面脚本自动加密）：`building`、`campus`、`weekOfSemester`、`startDateOfWeek`、`endDateOfWeek`、`roomType=-2`、`seatCode=-2`
- **耗时参考**：与楼内教室数成正比——小楼 9–18 间约 `0.14–0.55s`，大楼 40–64 间约 `1.5–1.9s`；6 并发拉取长安 8 栋约 `2.0s`，4 并发分两批约 `3.7s`。
- **响应骨架**（`countMap` 的键 `"1"`–`"7"` 依次对应周一至周日，下例仅展示周一；每条仅含 3 个教室字段，不含座位数、类型与占用事由）：

```json
{
  "success": true,
  "code": 200,
  "data": {
    "countMap": {
      "1": [
        {
          "classroomName": "教东A108（玛丽）",
          "unitList": ["1", "2", "13"],
          "isIdle": true
        }
      ]
    }
  }
}
```

### 3.2 入口 B：`jwxt.nwpu.edu.cn/student/for-std/room-free`（本科教务元数据与单切片兜底）

访问前须先经 `uis.nwpu.edu.cn/cas/login?service=.../student/sso-login&idToken=...` 进入 `/student/home`（热 Profile 约 `0.39s`；无会话直访 `/room-free` 会跳转至本地 `/student/login`），再进入 `/student/for-std/room-free`（约 `1.7s`）。以下参数均已对照 `/student/static/roomfree/js/room-free.js?v=07` 源码核实。

#### 1. 官方作息表与换季日
- **请求**：`GET /student/ws/room-borrow/get-table-layout-campus?campusId=<id>`（长安 `3`、友谊 `2`）
- **响应骨架**：

```json
{
  "startDate": "2026-08-31",
  "changeMonth": null,
  "changeDayOfMonth": null,
  "courseUnits": [
    {
      "time": "08:30-09:15",
      "changeTime": "00:00-00:00",
      "name": "第一节",
      "value": "1",
      "dayPart": "MORNING"
    }
  ]
}
```

- **官方换季规则**（核对 `reGetUnits()` 源码）：仅当 `changeMonth` 和 `changeDayOfMonth` 均非空，且查询日期 ≥ 切换日（或跨年）时才切到 `changeTime`，否则一律使用 `time`。**不要硬编码 `5/1` 或 `10/1`**——实测 `2026-2027秋` 两校区 `changeMonth` 均为 `null`，友谊校区 `time` 直接是冬令时 `14:00-14:50`，`changeTime` 反而是夏令时 `14:30-15:20`。

#### 2. 教学楼清单
- **请求**：`GET /student/ws/room/get-buildings?campusId=<id>&hasDataPermission=false`
- **说明**：接口返回全校所有场地（长安 74 栋、友谊 36 栋）；`room-free.js` 的 `needBuildings` 精确限定了 10 栋核心教学楼，与入口 A 的 10 栋楼一致（长安 8 + 友谊 2）：
  - 长安：教东 A–D（`560 / 147 / 148 / 149`）、教西 A–D（`130 / 131 / 132 / 133`）
  - 友谊：研究生西馆（`123`）、诚字楼（`125`）

#### 3. 教室结构化档案
- **请求**：`GET /student/ws/room/get-rooms?buildingId=<id>&hasDataPermission=false&hasUsableDepartPermission=false`
- **响应骨架**（顶层为数组，下例为单个元素）：

```json
{
  "id": 1427,
  "nameZh": "教西D-101",
  "code": "D-101",
  "floor": 1,
  "virtual": false,
  "seatsForLesson": 260,
  "enabled": true,
  "experiment": false
}
```

- **容量字段口径**：核对页面表头与 `room-free.js`，校方“上课用座位数 / 最低容量”唯一采用 `seatsForLesson`（不要与 `free-list` 的 `seats` 混用）；`roomType` 仅出现在 `free-list` 中。

#### 4. 指定时段空闲列表（单切片）
- **请求**：`POST /student/ws/room-borrow/free-list`
- **说明**（核对 `queryFreeList()` 源码）：只支持 `POST` 单一时间切片 `dateTimeSegmentCmd`（按周次或起止日期），返回 `roomList[]`（附带 `building` / `roomType` / `seats`，但 `week` / `weekday` / `date` / `units` / `weekNum` 均为 `null`），无法一次拉取整周 7×13 矩阵。

### 3.3 空教室上游数据实测 6 大怪癖（踩坑必读）

1. **两源教学周相差 3 周**  
   入口 A 返回 23 周（`2026-08-10` 起，把 8 月新生报到/军训算进第 `1–3` 周），而官方校历、`jwxt` `startDate` 与 `axxt` 均为 20 周（`2026-08-31` 起）。例如 `2026-11-28` 在入口 A 是第 16 周、在教务是第 13 周。**严禁跨源复用周次号**，统一按 `YYYY-MM-DD` 在各自周表里独立换算。
2. **`floor` 字段全为占位值 `1`**  
   长安与友谊后端返回的 `"floor"` 基本全是 `1`。楼层必须从房号末段 3 位门牌首位解析（例如 `教西B1-201` → `201` → 2 楼、`教东D2-502` → `502` → 5 楼），切忌先删除连字符把 `1201` 误判为 1 楼。
3. **命名不统一与错别字**  
   两源混用全简称（`教学东楼A110` vs `教东A110`、`教学西楼D-101`）、错别字（`诚子楼404` 实为 `诚字楼404`）和括号备注（`教东A108（玛丽）`、`诚字楼310(48)`）。常规教室也会带容量括号，不可按括号一刀切过滤。
4. **全天无空闲显式返回空数组**  
   2026-11-28 实测第 10 周长安 8 栋全量 `290 × 7 = 2030` 条（周一至周日每栋房数恒为 `9/18/12/40/64/47/46/54`），直接观测到 12 条 `isIdle: false` + `unitList: []`（如 `教西A-101`、`教西D-103`、`教东D2-502`）。说明全天占满会显式返回空数组；只有漏行或 `unitList` 非数组才属于未知异常。
5. **第 5–6 节为午休时段**  
   长安 `12:20–13:50`（官方名 `第五节（中午）`/`第六节（中午）`）、友谊 `12:10–13:50`，默认几乎全校空闲。
6. **同名幽灵教室 `教西B1-503`（2026-12-01 实测）**  
   `教学西楼B座` 在入口 A（64 条）与入口 B（64 条）均包含两条同名 `教西B1-503`：活跃教室 `id=2079`（`code="教西B1-503"`, `seats=35`，周一 3–5 节、周二 5–8 节真实排课）与历史改名残留 `id=1454`（`code="教西B1-503原506"`, `seats=50`，全周 1–13 节永远空闲且排在后面）。若按名字做后覆盖前（last-wins），会把真实排课洗白成全天空闲；必须对同名行空闲节次取交集（占用取并集）。

---

## 4. 校车系统：`hq-bus.nwpu.edu.cn/h5/`（全校通用）

无头 Chrome 经 CAS `idToken` 进入约需 `2.1s`。以下 3 个只读接口均在 H5 同源页面内以 `POST` 调用（`Content-Type: application/x-www-form-urlencoded; charset=UTF-8`，由页面脚本自动附加动态参数与请求头；2026-11-28 / 2026-12-02 实测）。

> **身份参数注意**：参数 `no` / `gh` / `YYRGH` 在正常登录后位于 `localStorage.NO`，但 **2026-12-02 实测全新无头 Profile 下 `localStorage.NO` 为空**；回退取 30 天 `idToken` JWT 的 `sub` 声明在实测中稳定可用。

### 4.1 线路与提前预约天数
- **请求**：`POST /api/GetRouteByType`（表单参数：`type=通勤车&no=<no>`）
- **返回要点**：
  - `data.filteredBusRoutes`：2 条线路（`友谊到长安`、`长安到友谊`），含 `Objid`、`StartStation`、`EndStation`、`StudentCharge`、`TeacherStaffCharge`。
  - `data.reservationDays.TQYYXZTS`：通勤车实测为 `2`（支持今/明/后天共 3 天；实测 `+3` 天也可预览排班与放票提示）。

### 4.2 按日班次与实时余位
- **请求**：`POST /api/GetReserveInfoList`（表单参数：`rq=YYYY/M/D&xllx=通勤车&xlId=<Objid>&gh=<no>&no=<no>`）
- **返回要点**：返回 `data` 数组（单行不含 `rq`，以请求日期为准），字段包括 `objId`、`fcsj`（发车时刻如 `"07:00"`）、`yyrs`（已预约整数如 `46`）、`kyyrs`（总名额**字符串**如 `"50"`，须转 `int`）、`sfkyy`、`tsxx`、`yyjzxx`、`xshyrs`、`jshyrs`、`zhyrs`、`bcms`。
- **满员怪癖（2026-12-02 实测）**：满员班次（如 `2026/12/3 21:00` `70/70`、`2026/12/4 06:40` `30/30`）服务端固定返回 `sfkyy: false`。因此判定“满员”必须优先于“服务端关闭”，否则所有满员班次都会被误判为关闭。
- **放票与截止文案**：通勤车提前 2 天于 `11:30` 放票。未放票班次 `tsxx` 形如 `"2026-12-03 11:30 开放预约"`、`yyjzxx` 为 `null`；已开放班次 `yyjzxx` 形如 `"2026-12-02 13:30截止预约"`。

### 4.3 个人预约记录
- **请求**：`POST /api/GetMyAppointment`（先传 `YYZT=待核验`，再传 `YYZT=""` 补查全部）
- **返回要点**：顶层含 `isSuccess` / `data`，列表位于 `data.list`。返回包含 `yktyfddh` 等敏感字段，持久化或展示前须先过滤。

---

## 5. 课表与全校开课查询：`jwxt` 与 `axxt`

### 5.1 本科教务 `jwxt.nwpu.edu.cn`（需浏览器 + 本科教务权限）

> **多学籍选择页处理**：若账号下有多条学籍（例如已毕业主修 + 在读二学位/跨阶段学籍），访问 `/student/for-std/course-table` 或 `/student/for-std/lesson-search` 会先进入学籍选择页（课表页含 `学籍信息` + `在籍在校`，开课查询页含 `学籍状态` + `在籍在校`）。需检测并点击包含 `在籍在校` 卡片的 `查看详情` 按钮（开课查询点击后会经表单跳转至 `/student/for-std/lesson-search/index/{identify}`）。

#### 个人课表（2026-12-02 实测修正）
- `/student/for-std/student-portrait/getStdInfo` 实测返回服务端错误，**不可作为主入口**。
- 改为直接从 `/student/for-std/course-table` 页面上下文读取 `window.dataId`（辅以 `window.studentId` / `#studentId` / performance 资源 URL 兜底）以及平铺数组 `window.semesters`。
- **切勿序列化 `window.currentSemester`**：该对象递归嵌套 `prevSemester`，序列化体积高达约 `1.8 MB`。
- **课表接口**：`GET /student/for-std/course-table/semester/{semesterId}/print-data/{studentId}`  
  返回整学期 `studentTableVm.activities`（空数组表示合法空课表；日志中应脱敏为路由模板，避免记录 `studentId`）。

#### 全校开课查询（2026-11-28 / 2026-12-06 实测）
- **页面上下文**：`/student/for-std/lesson-search/index/{identify}` 没有 `window.semesters`，当前学期与可选学期位于 `#semester` 的 `selectize.options` / `<option>`；完整学期起止日（`id` / `code` / `nameZh` / `startDate` / `endDate`）随每条结果的 `row.semester` 返回。
- **查询端点**：`GET /student/for-std/lesson-search/semester/{semesterId}/search/{identify}?queryPage__=1,1000&...`

| 查询参数 | 实测作用与备注 |
| :--- | :--- |
| `queryPage__` | 分页参数（如 `1,1000`）；服务端接受单页 1000 条，10 栋核心教学楼均可单页完整返回 |
| `courseNameZhLike` | 课程名模糊搜索 |
| `courseCodeLike` | 课程代码模糊搜索（不含 `.01` 班号后缀） |
| `codeLike` | 教学班号模糊搜索（如 `UMSG11001.01`） |
| `teacherNameLike` | 教师姓名模糊搜索（无需先查 `/ws/teacher/query-by-term` 换教师 ID） |
| `campusAssoc` / `buildingAssoc` | 校区 ID（长安 `3` / 友谊 `2`）与楼栋 ID |

- **响应结构与字段注意**：
  - 分页信封为 `{"data": [...], "_page_": {"currentPage", "rowsInPage", "rowsPerPage", "totalRows", "totalPages"}, "_sorts_": [...]}`。尚未发布排课的学期（如 2026-12-06 请求 `381`）会返回 HTTP 200、`totalRows: 0` 与空 `data`（此时无行内 `semester`）。
  - 外层 `credits` 恒为 `null`，真实学分在 `course.credits`，总学时在 `requiredPeriodInfo.total`。
  - 教师纯姓名位于 `teacherAssignmentList[].person.nameZh` / `teacherAssignmentString`（**切勿持久化**带工号的 `teacherAssignmentStr`）。

- **排课文本 `scheduleText.dateTimePlaceText.textZh` 实测变体**  
  多时段以 `;\n` 分隔；`dateTimePlacePersonText.textZh` 按分周教师拆段；无固定教室时该字段为 `null`。

| 变体类型 | 实测示例 |
| :--- | :--- |
| 标准节次 | `4~8周 周三 第一节~第四节 友谊校区 诚字楼227` |
| 午休节名 | `第五节（中午）~第七节`、`第六节（中午）~第九节` |
| 时钟时刻（晚间课等场景） | `10~17周 周四 18:30~22:00 长安校区 教东C-207`、`6~7,9~17周 周五 09:00~12:40 长安校区 教西C3-201` |
| 离散周次 / 单双周 / 单节 | `2~5,7~8,10~11周`、`10~14(双),15~19周`、`第七节~第七节` |
| 线上 / 无地点 / 噪声段 | `线上授课`、`6周 周二 第七节~第十节`、独立 `#1` 噪声段 |

<details>
<summary>2026-12-06 实测数据量快照（随学期变化）</summary>

- `2026-2027秋`（`semesterId=362`）全校未加楼栋筛选合计 `5265` 条（每页 50 条约 105 页）。
- 按楼栋筛选长安 8 栋 + 友谊 2 栋合计 `3995` 行（跨栋课程会重复计入；最大单栋教东 B `754` 行，按 50 条需 16 页；教西 D `163` 行、诚字楼 `269` 行）；实测教西 D、诚字楼两次 50 条翻页与 `queryPage__=1,1000` 单页结果行 ID 集合一致。
- 大课体量参考：《大学物理》121 班、《物理实验》98 班、《程序设计》81 班、《大学英语》43 班、《体育》33 班、《微积分》27 班、《机器学习》25 班。

</details>

### 5.2 翱翔学堂 `axxt.nwpu.edu.cn`（零浏览器纯 HTTP，跨身份通用）

请求携带 `x-cas-token: <30天 idToken>` 与 Android Mobile `User-Agent` 即可避开桌面 UA 的 `HTTP 412`（2026-11-28 / 2026-12-02 实测；建议配合同源 HTTPS 重定向守卫防令牌外泄）：

| 接口 | 方法与路径 | 说明 |
| :--- | :--- | :--- |
| **学期列表** | `GET /third-api/v1/learn-space/semester/list` | 返回 `current_semester`（如 `"2026-2027学年秋季"`）与 `semester_list`（实测 8 个学期） |
| **教学周列表** | `GET /third-api/v1/learn-space/semester/week/list?semester=<name>` | 返回 `week_list`；2026-12-06 实测支持 `semester_list` 内历史学期，非法学期名返回 `{"status": 400, "message": "学期信息不存在"}` |
| **按周个人课表** | `GET /third-api/v1/learn-space/my/course-schedule?semester=<name>&week=<n>` | 返回指定周个人课表（无全校空教室接口；`semester_list` 不含未开始的下学期，历史学期课表返回情况受测试账号限制尚未验证） |
