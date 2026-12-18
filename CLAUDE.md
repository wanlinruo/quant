# CLAUDE.md

个人美股量化交易系统。完整设计见 `docs/PROJECT_PLAN.md`，开始任何工作前先读它。

## 当前阶段

Phase 4 模拟盘稳定性验收（并行推进 Phase 5 实盘只读通道验证）。服务器、CI/CD、交易主链、回测、面板与双 scheduler 实盘只读通道已上线；#100 完整交易日容量验收已通过，#34 新序列（自 2026-12-07 起）连续运行验收尚在进行中（以 #34 最新只读审计为准）。进度以 GitHub issue、部署和实际运行证据为准，不能仅凭 CI/容器健康判断数据已更新。`trading_enabled:live=false` 且实盘硬门禁保持启用，Phase 5 实盘下单仍需单独书面授权。

## 关键约束

- 券商：老虎证券 OpenAPI（`tigeropen`）。接口用法以官方文档为准：https://docs.itigerup.com/docs/prepare （AI 可读索引：https://docs.itigerup.com/llms.txt，页面 URL 加 `.md` 得到 Markdown）
- Mac 只做开发；服务器只运行 CI 部署的 Docker 镜像，不在服务器上改代码。
- Broker 抽象为接口；策略只输出目标仓位权重，纯计算、无 I/O。
- 回测与实盘共用同一个策略类。
- 面板只读，唯一写操作是提交回测任务。

## 安全规则（必须遵守）

- 禁止连接实盘账户下单。开发测试只用 `TRADING_MODE=sim` 或老虎模拟账户。
- 下单相关代码必须检查 `TRADING_MODE`；非模拟账户时拒绝执行。
- 不得把密钥、账户号、`.env`、私钥文件提交到仓库或写入日志。
- 遇到文档中标注【待确认】的事项，先问用户，不要自行假设。

## 常用命令

```
make check     # lint + test，与 CI 相同
make lint      # ruff check + ruff format --check + mypy
make test      # pytest（TRADING_MODE=sim）
make format    # 自动修复并格式化
make up        # 本地启动 postgres + 面板（http://localhost:8501，强制 TRADING_MODE=sim）
make web-dev   # 前端开发服务器（Vite，/api 代理到 localhost:8501）
make web-check # 前端 lint + 类型检查 + 测试 + 构建（make check 已包含）
make api-types # 修改接口模型后重新生成 web/src/api/types.ts
make down      # 停止本地服务（保留数据卷）
make logs      # 查看本地服务日志
make migrate   # 本地数据库执行迁移；表结构只能通过 Alembic 迁移修改
uv run quant backtest --start 2016-10-28 --no-db
               # 命令行回测；佣金默认取 configs/base.yaml（老虎固定式套餐，#5），结果默认写入 QUANT_DATABASE_URL
uv run quant job daily_data --date 2026-10-28   # 手动运行每日任务（遵守 job_runs 幂等，失败的加 --rerun-failed）
uv run quant baseline          # 把券商当前持仓记为对账基准（首次启用模拟盘）
uv run quant preview --strategy combo --sync [--universe sina]
               # 预览目标仓位（同步数据、不下单、不写数据库）；服务器上在 scheduler 容器内运行
uv run quant trading status    # 熔断开关；enable --yes 只能人工执行
uv run quant notify-test  # 发送测试通知（企业微信，需配置 QUANT_NOTIFY_WEBHOOK_URL）
make sync-data # 从服务器同步 Parquet 数据（Phase 4 起）
```

业务时间一律用美东时间（`America/New_York`），交易日与半日市以 `exchange_calendars` 的 `XNYS` 为准，不硬编码；不在盘前盘后下单。

## 工作方式

按阶段推进，满足当前阶段完成标准后再进入下一阶段。每完成一个任务，说明改了什么、如何验证、还有什么未完成。

## 开发流程（issue 驱动）

所有需求、任务、缺陷都先建 issue（GitHub：`wanlinruo/quant`），再开发。分支流向：`feat/*`、`fix/*` 等 --merge--> `test`（测试环境）--PR--> `main`（正式环境）。

1. **建 issue**：使用模板（需求/任务、缺陷、待确认事项），打 `type:*`、`area:*` 标签，挂到对应 Phase 里程碑。
   - 含【待确认】事项的加 `needs-confirmation`，确认前不得实施。
   - 涉及下单、交易模式、密钥的加 `safety`。
2. **开分支**：从 `test` 切出，命名 `<类型>/<issue号>-<简短描述>`，小写加连字符：
   - `feat/` 新功能，`fix/` 缺陷修复，`chore/` 杂项/工程配置，`docs/` 文档，`refactor/` 重构
   - 例：`feat/2-tiger-check`、`fix/15-calendar-half-day`
   - 不要用 `test/` 前缀（与 `test` 分支冲突）。
3. **合入 `test`**：本地 lint/test 通过后，直接合并进 `test` 并 push（不发 PR），push 触发 CI：
   ```
   git switch test && git pull && git merge --no-ff feat/2-tiger-check && git push
   ```
   commit message 中引用 issue（如 `Refs #2`）。合并后删除功能分支。
4. **`test` → `main`**：`test` 的 CI 通过、测试环境验证无误后，由 `test` 发 PR 合入 `main`（merge commit，不 squash）。PR 描述按模板列出本次包含的 issue，写 `Closes #2` 等；合入 `main` 时 issue 自动关闭。

**分支与环境**

| 分支 | 环境 | 规则 |
|---|---|---|
| `main` | 正式环境（Phase 4 起由 CI 部署），默认分支 | 只接受来自 `test` 的 PR，不直接 push |
| `test` | 测试环境 | 功能分支直接 merge 进来；不直接在 `test` 上写代码 |

**CI**（`.github/workflows/ci.yml`）：push 到 `test`/`main`、以及 PR 到 `main` 时运行 ruff check → ruff format --check → mypy → pytest，并构建 Docker 镜像做冒烟测试（`Docker build`）；PR 上另有 `Branch policy` 检查只允许 `test` → `main`。

**分支保护**（仓库暂时公开以使用免费 CI）：`main` 必须经 PR 合入，`Lint & test` 与 `Branch policy` 必须通过，对管理员同样生效；`test` 禁止强推与删除。将来改回私有后（免费版不支持分支保护），以上规则靠 CI 检查与自觉遵守，不要绕过。仓库公开期间，更要确保不提交任何密钥、账户号。
