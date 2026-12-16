# 贡献指南

欢迎为 `nwpu-campus` 提交问题反馈、跨平台实测结果或 Pull Request。提交前请先阅读以下约定。

## 项目底线（PR 必守）

1. **严格只读与域名边界**：仅允许直连官方 `*.nwpu.edu.cn`（与本机回环调试端口 `127.0.0.1`），**不接受**抢课、代点名、自动预约校车等任何写操作功能。
2. **原始事实与业务规则解耦**：本地磁盘缓存只持久化白名单裁剪后的原始事实，不将命名清洗、楼层解析或过滤结果固化落盘（详见 [`docs/architecture.md`](../docs/architecture.md)）。
3. **脱敏零泄漏**：所有测试必须使用脱敏模拟夹具；严禁在代码、测试、文档、提交说明或 Issue 中出现真实学号、姓名、手机号、Cookie、`idToken`、个人课表或本机绝对路径。
4. **面向用户变更同步升版本**：合并影响 CLI 行为或参数契约的改动到 `main` 时，同步递增 [`pyproject.toml`](../pyproject.toml) 与 [`src/nwpu_campus/__init__.py`](../src/nwpu_campus/__init__.py) 版本号，确保 `uv tool upgrade nwpu-campus` 能正确拉取更新。

## 本地开发与测试

```bash
# 1. Fork 后克隆仓库并进入目录
git clone https://github.com/<your-username>/nwpu-campus.git
cd nwpu-campus

# 2. 创建隔离虚拟环境
uv venv .venv

# 3. 安装开发依赖并运行全量测试（含架构依赖与契约守卫）
# macOS / Linux
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/python -m pytest -q

# Windows PowerShell
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
.venv\Scripts\python.exe -m pytest -q
```

> 建议直接调用 `.venv` 中的 Python 运行测试，避免在仓库根目录生成未追踪的 `uv.lock`。

## 技术文档索引

- 架构分层与公开 API 复用指引：[`docs/architecture.md`](../docs/architecture.md)
- 西工大校内只读接口与瑞数 6 实测手册：[`docs/nwpu-api.md`](../docs/nwpu-api.md)
- Skill 提示词与命令契约：[`skills/nwpu-campus/SKILL.md`](../skills/nwpu-campus/SKILL.md)
