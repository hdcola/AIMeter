# AIMeter 最小 POC 可行性验证计划

状态：草案 v0.1　日期：2026-12-19
关联：[设计文档](design.md)（§3、§4、§6–§10、§12）、[开发与测试环境说明](dev-environment.md)（§5–§7）
适用版本：LiteLLM Proxy `ghcr.io/berriai/litellm:v1.108.2`

## 1. 目标、范围与非目标

### 1.1 目标
在现有本地 Docker Compose 环境中，用**最小成本、最快路径**验证 AIMeter 计费与限额架构所依赖的 LiteLLM 真实行为，消除决定架构成败的阻塞性不确定性，并为进入 M1（后端核心开发）提供明确的 **Go / No-Go** 结论。

### 1.2 已验证基线（不在本次重复验证）
以下项已由 `./dev/scripts/dev-env-check.sh` 与 `./dev/scripts/check-v4.sh` 验证通过，直接作为本 POC 的前提：

| 编号 | 已验证内容 | 脚本/结果 |
|---|---|---|
| V1 | `litellm`、`fakellm`、`postgres-litellm`、`postgres-aimeter` 健康；`/health/liveliness` 200；`/health/readiness` 数据库 `connected` | `dev-env-check.sh` |
| V2 | FakeLLM 确定性用量（`prompt_tokens = ceil(chars/4)`、`completion_tokens` 可控）、`[fake:error=503]`、`[fake:delay=1000]`、SSE `[DONE]` 与末 chunk `usage` | `dev-env-check.sh` |
| V3 | LiteLLM `GET /v1/models` 列出 `fake-small`、`fake-pro` | `dev-env-check.sh` |
| V4 | 创建 `internal_user_viewer` + `max_budget=10` + `auto_create_key=false`，发 key，调用 `fake-small`（400 字符 + `[fake:out=1000]`），`spend` 精确等于 `0.0021`（误差 `< 1e-9`），`max_budget` 保持 `10`，并记录单次记账延迟（已观测约 1–10s） | `dev-env-check.sh` / `check-v4.sh` |

### 1.3 非目标（不在本次最小 POC 范围）
- AIMeter 后端/前端代码实现、自建邮箱密码认证、Cookie 会话、CSRF、API 令牌。
- 支付网关（Stripe）对接、退款/拒付流程、站内通知与月度账单 UI。
- 真实上游模型调用与真实生产账单币种核对（本地仅使用 FakeLLM 固定 USD 单价；真实上游单价币种须在接入真实部署时核实）。
- 生产环境部署、高可用、备份恢复及性能压测。
- `design.md` §12 中属于 AIMeter 自身设计的评审待办（仅在 §5 列出后续衔接项，不在本 POC 中实现）。
- **多实例预算变更传播延迟（POC-12）**：项目采用单实例部署，不存在多实例，无需验证跨实例传播延迟。

## 2. 环境前提与快速准备

直接复用现有 Compose 环境与脚本（无需新建基础设施）：

- **默认常驻服务**（覆盖 POC-01 至 POC-11）：
  - `litellm`（`http://localhost:4000`，镜像锁定 `v1.108.2`）
  - `fakellm`（`http://localhost:9000`）
  - `postgres-litellm`（库 `litellm`，仅容器网络内访问）
  - `postgres-aimeter`（`localhost:5432`，库 `aimeter`）
- **可选多实例服务（本项目无需启用）**：
  - `compose.yaml` 中保留了 `profile: multi`（`redis:7-alpine` 与 `litellm-2`），但因本项目采用单实例部署、不存在多实例，**POC-12 无需执行，也无需拉取 `redis:7-alpine` 或启用 `--profile multi`**。
- **开发环境变量约定**（复用 `dev/scripts/lib.sh`，禁止写入真实生产密钥）：
  - `LITELLM_URL`（默认 `http://localhost:4000`）
  - `LITELLM_MASTER_KEY`（本地固定开发值见 `dev-environment.md` §2.3 / `.env`）
  - `FAKELLM_URL`（默认 `http://localhost:9000`）
- **工具要求**：`curl`、`jq`、`python3`、`awk`（均已在验收环境验证）。
- **测试数据隔离约定**：所有 POC 临时用户统一使用 `test-poc-<编号>-<时间戳>` 前缀（如 `test-poc-01-$(date +%s)`），每项测试结束后通过 `POST /user/delete` 清理（参考 `dev/scripts/check-v4.sh` 的 `trap` 做法），不修改或删除已有非本项创建的用户。

```bash
# 确认默认环境健康（若未启动则先执行 docker compose up -d --build --wait）
docker compose ps

# 如需基线回归，可执行：
./dev/scripts/dev-env-check.sh
./dev/scripts/check-v4.sh

# 注：项目不存在多实例，无需启用 --profile multi 或拉取 redis:7-alpine（POC-12 不执行）
```

## 3. 核心可行性验证矩阵

按重要性分为两组：
- **P0（Go / No-Go 阻塞项）**：任一项失败都会动摇 AIMeter「单一 `spend` 计数器 + `max_budget` 停服 + `internal_user_viewer` 隔离 + 并发 2 控制」的核心假设。
- **P1（方案校准项）**：不直接阻塞 Go，但结果会影响 DTO 字段、对账逻辑、`safety_reserve` 参数或安全加固方案，须在 M1 开发前明确。

> 凡本文未从 `design.md` / `dev-environment.md` 确认的精确请求参数、响应字段或错误码，均标注为**待实测确认**。

### 3.1 P0 阻塞项（决定 Go / No-Go）

| ID | 验证项与假设 | 对应设计 | 最小操作 / 接口验证思路 | 通过标准 | 失败兜底方案 |
|---|---|---|---|---|---|
| **POC-01** | **预算耗尽拒绝、`>=` 边界与恢复生效**<br>假设：将 `max_budget` 设为不高于当前 `spend` 可拒绝模型调用；不使用未实现的用户级 `blocked`；上调 `max_budget` 后恢复。 | §3、§4.4、§9、§10、§12 | 1. 建临时用户并生成 key。<br>2. 用 `POST /user/update` 将 `max_budget` 设为 `0`（开户初始停服态）后调 `/v1/chat/completions`。<br>3. 上调 `max_budget`（如 `0.0021`），发起一次 400 字符 + `[fake:out=1000]` 调用，等待 `spend` 落库达到 `0.0021`。<br>4. 在 `spend == max_budget` 时再发起调用，观察 HTTP 状态码与错误信息（**待实测确认**）。<br>5. 再次调用 `POST /user/update` 上调 `max_budget`（如 `10`），确认可立即恢复。 | - `max_budget == 0` 或 `spend >= max_budget` 时请求被稳定拒绝。<br>- 明确记录边界判定是 `>=` 还是 `>`。<br>- 上调 `max_budget` 后请求恢复成功（记录生效延迟）。 | 若 `spend == max_budget` 仍放行（判定为 `>`），则停服态写入改为略低于 `spend` 或统一对 `max_budget` 向下取整并预留最小 epsilon；若恢复存在明显延迟，在 UI 提示并评估缩短缓存/重试；若预算停服完全不可靠，则需评估 `/key/block` 或网关层拦截（No-Go 重评）。 |
| **POC-02** | **用户级 `max_budget` 跨多 key 生效**<br>假设：同一用户下多个不设自身 `max_budget` 的 key 共享用户级预算，任一 key 耗尽后其余 key 均被拒绝。 | §3、§4.4、§9、§10 | 1. 建临时用户并设置较小 `max_budget`（如 `0.0021`）。<br>2. 调用 `POST /key/generate` 为该用户生成 **key A** 与 **key B**（均不设 key 级 `max_budget`）。<br>3. 用 key A 消耗至 `spend >= max_budget` 并等待落库。<br>4. 分别用 key A、key B 调用 `fake-small`。 | key A 与 key B 均被拒绝；`/v2/user/info` 显示 `spend` 累计为两 key 之和（或仅 key A 的成功消耗）。 | 若用户级预算不跨 key 生效，则无法用「单一用户 `max_budget`」实现钱包余额限额，必须改为单用户限制 1 个 key、或每次调用后由外部代理/pre-call 钩子强控（触发架构重评）。 |
| **POC-03** | **`spend` 只增不减 & 修改 `max_budget` 不重置 `spend`**<br>假设：不设 `budget_duration` 时 `spend` 仅累加；`POST /user/update` 修改 `max_budget` 不会重置或修改 `spend`。 | §3、§4.8、§9、§10 | 1. 建临时用户（`budget_duration` 留空）并产生确定性消费（如 `0.0021`）。<br>2. 连续调用 `POST /user/update` 上调、下调、再上调 `max_budget`。<br>3. 每次更新后读取 `GET /v2/user/info` 核对 `spend` 与 `max_budget`。<br>4. 再次调用 `fake-small`（如 `0.0002`）确认 `spend` 在原值基础上累加。 | - 任何 `max_budget` 变更后 `spend` 保持不变。<br>- 新增调用后 `spend` 单调递增，不归零、不回退。 | 若特定参数会触发 `spend` 重置，立即锁定禁用对应参数并核查 `dev/litellm/config.yaml` 默认值；若 `/user/update` 会副作用修改 `spend`，需停止依赖 `spend` 作为权威计数器（No-Go 重评）。 |
| **POC-04** | **用户级 `max_parallel_requests=2` 跨多 key 生效**<br>假设：并发上限 2 作用于用户维度而非单 key 维度，防止用户多 key 绕过并发限制。 | §4.4、§4.9、§9、§10 | 1. 建临时用户并设置 `max_parallel_requests=2`、`max_budget=10`。<br>2. 为该用户生成 **key A** 与 **key B**。<br>3. 使用 `[fake:delay=3000]` 同时并发发出 4 个请求（key A 发 2 个、key B 发 2 个）。<br>4. 观察响应 HTTP 状态码、耗时分布及被拒数量（精确拒绝码**待实测确认**）。 | 同一时刻最多 2 个请求进入上游执行，其余请求被限流拒绝或排队（记录真实行为是拒绝还是排队）；多 key 无法叠加出 4 并发。 | 若 `max_parallel_requests` 仅在 key 级生效：v1 限制每用户最多 1 个有效 key（或 `safety_reserve` 乘以允许的最大 key 数），或改在网关层做用户级并发限制。 |
| **POC-05** | **`internal_user_viewer` 权限边界与 `allowed_routes` 限制**<br>假设：该角色的 key 可调模型但不可调管理接口；用户无密码无法登录 `/ui`；`allowed_routes` 可将 key 限制在模型调用路由内。 | §4.1、§4.4、§9、§10 | 1. 建 `internal_user_viewer` 用户（不传 `password`）。<br>2. 先用不带 `allowed_routes` 的 key 测试：调用 `/v1/chat/completions`（应 200），再尝试用该 key 调用 `/key/generate`、`/user/new`、`/user/update`（应被拒，具体状态码**待实测确认**）。<br>3. 核实无密码无法登录 `/ui`（或检查 `/user/info` 是否无可用 UI 凭据）。<br>4. 按 LiteLLM v1.108.2 实际支持的 `allowed_routes` 取值（**待实测确认**）生成受限 key，重复第 2 步。 | - key 可正常调用模型。<br>- 管理接口（至少 `/key/generate`、`/user/new`、`/user/update`）全部被拒绝。<br>- 记录 `allowed_routes` 的可用精确取值与拦截行为。 | 若 `internal_user_viewer` 仍能创建 key，则收紧 `allowed_routes` 并在网关层禁止终端用户访问管理路由；同时保留对账任务的 `unknown_key` 告警作为兜底防线。 |

### 3.2 P1 重点项（影响方案设计与参数校准）

| ID | 验证项与假设 | 对应设计 | 最小操作 / 接口验证思路 | 通过标准 | 失败兜底方案 |
|---|---|---|---|---|---|
| **POC-06** | **`spend` 记账延迟分布与浮点舍入边界**<br>假设：掌握异步记账延迟上界与并发超支幅度，确认浮点精度对 `spend >= max_budget` 的影响。 | §4.4、§4.9、§10、§12 | 1. 复用 V4 思路连续触发 5 次单请求与 1 次并发（2 并发 + `[fake:delay=2000]`）调用，记录每次从请求结束到 `/v2/user/info` 可见的延迟（s）。<br>2. 用带多位小数的 `max_budget`（如 `0.0021` 与 `0.0021000001`）核对 LiteLLM 存储/返回的小数位与边界判定。 | 获得最小/中位/最大记账延迟实测值；确认并发 2 场景下实际 `spend` 与理论值一致，无异常丢失或舍入翻转。 | 若记账延迟普遍较大（如持续 > 15s）或高频率下并发超支明显，则启用 `default_rpm_limit`/`default_tpm_limit` 缩小窗口，并记录需在 `design.md` §12 中固化的舍入规则（例如统一下发精度与容差）。 |
| **POC-07** | **`/v2/user/info` 与 `/user/list` 实际返回字段**<br>假设：确认响应字段结构与分页参数，以便实现 DTO 与对账扫描。 | §4.2、§4.4、§6、§9 | 1. 对测试用户调用 `GET /v2/user/info?user_id=...`，记录完整 JSON 顶层及嵌套结构（特别是 `spend`、`max_budget`、`max_parallel_requests`、`user_role`、`blocked` 是否存在）。<br>2. 调用 `GET /user/list`（含分页参数，具体参数名**待实测确认**），确认是否包含 `spend`、`max_budget` 及分页元信息。 | 字段与类型清晰记录，可直接用于 M1 适配层 DTO 定义；确认是否存在 `blocked` 字段或仅靠 `max_budget` 判断停服态。 | 若 `/user/list` 不返回完整 `spend`/`max_budget`，则对账扫描改为先拉 `user_id` 列表再并发调 `/v2/user/info`，或降低扫描频率并加短缓存。 |
| **POC-08** | **`GET /key/list` 按 `user_id` 过滤与去重标识**<br>假设：`GET /key/list` 支持按用户过滤并返回稳定标识用于 `user_keys.litellm_key_ref` 比对。 | §4.1、§4.4、§6、§7、§10 | 1. 为临时用户生成 2 个 key，记下 `POST /key/generate` 返回的标识字段（如 token hash/id，**待实测确认**）。<br>2. 调用 `GET /key/list`（测试 `user_id` 等过滤参数，**待实测确认**），核对是否仅返回该用户的 2 个 key。<br>3. 验证返回标识能否与 `/key/generate` 返回值一一对应，用于去重检测 `unknown_key`。 | 过滤精确、字段稳定、可用于 `user_keys` 比对与去重。 | 若 `GET /key/list` 过滤参数不同或无法直接返回 hash，则按实测返回字段调整 `user_keys.litellm_key_ref` 定义，或改为拉取列表后在 AIMeter 侧按 `user_id` 过滤。 |
| **POC-09** | **历史用量端点对比：`GET /user/daily/activity` vs `/aggregated` vs `/user/spend/report`**<br>范围说明：**本项仅针对「历史 / 按日 / 按模型或 key 拆分」**；查「当前总用量 / 余额」统一走 `GET /v2/user/info`（见 POC-07）。<br>版本差异提示：`http://aiserver.local:4000` 为 LiteLLM **`1.109.0`**，本地 `compose.yaml` 锁定 **`v1.108.2`**，实测时须先确认下述三个端点在 `v1.108.2` 中同样存在。<br>假设：确认三个候选端点的差异，选出最稳妥的自助端 Usage（月度 / 按日 / 按模型拆分）数据源。 | §4.3、§4.9、§9、§10 | 1. **确认端点可用性**：在本地 `v1.108.2` 分别调用三个端点，记录是否存在及 HTTP 状态码。<br>2. **`GET /user/daily/activity`（Beta）**：传 `user_id`、`start_date`、`end_date`、`timezone=0` 与 `timezone=-480`、`page`/`page_size`，并测试 `include_current_utc_day=true/false`；记录按日 `spend`/tokens/`api_requests` 及 model/provider/api_key 拆分结构（**待实测确认**）。<br>3. **`GET /user/daily/activity/aggregated`（非 Beta 标签、无需分页）**：传相同过滤参数（无 `page`/`page_size`），对比响应结构、是否有单页截断（如 `api_key_limit`）、是否同样支持 `timezone` 与 `include_current_utc_day`。<br>4. **`GET /user/spend/report`（非 Beta、按 `api_key` 分组含按模型拆分）**：传 `start_date`、`end_date`、`internal_user_id`，对比其字段（是否缺 `timezone` / 按日时间序列 / tokens / 请求数）与数据粒度。<br>5. 对比三者累计 `spend` 与 `GET /v2/user/info` 的 `spend` 差值。 | - 明确三个端点在 `v1.108.2` 的可用性与字段差异。<br>- 完成**选型评估点**打勾：① 字段完整性（spend/tokens/requests/model/key）；② 时区切日（`timezone` 符号与 `include_current_utc_day`）；③ 分页 / 截断风险；④ 是否能直接支撑自助端 Usage 月度 / 按日 / 按模型拆分视图。<br>- 给出主选端点（及与 `spend` 的口径差异说明）。 | 若 `aggregated` 在 `v1.108.2` 不存在或存在不可控截断，则回退至 `GET /user/daily/activity` 循环分页并锁定版本契约测试；若 `timezone` 符号与预期相反或行为异常，按实测修正适配层换算函数；若 `/user/daily/activity*` 因 Beta 变动不稳定，评估是否用 `/user/spend/report` 兜底汇总视图并辅以 `/spend/logs/v2` 拉明细。 |
| **POC-10** | **`GET /model_group/info` 与 `safety_reserve` 估算**<br>假设：模型元数据接口返回的单价和 token 上界与 `dev/litellm/config.yaml` 一致，可自动计算 `safety_reserve`。 | `dev-env` §3.1、§4.4、§4.9、§10 | 1. 调 `GET /model_group/info` 检查 `fake-small` 与 `fake-pro` 的 `max_input_tokens`、`max_output_tokens`、`input_cost_per_token`、`output_cost_per_token`（精确字段位置**待实测确认**）。<br>2. 按 `max_input_tokens × input_cost + max_output_tokens × output_cost` 核对 `fake-pro` 单请求最坏成本是否为 `$1.52`，并发 2 时 `safety_reserve` 是否为 `$3.04`。 | 元数据完整且与配置一致，自动估算结果可复现。 | 若字段缺失或与 `config.yaml` 不一致，或在真实长上下文模型下保留额过高，则 v1 切至 `safety_reserve_mode=fixed` 由管理员配置固定保留额。 |
| **POC-11** | **受限管理 key（`allowed_routes`）替代 master key**<br>假设：可用仅允许管理路由的受限 key 代替 master key 给 AIMeter 后端使用，缩小泄露影响面。 | §8.1、§10 | 1. 用 master key 调 `POST /key/generate` 创建受限管理 key（配置 `allowed_routes` 为 `/user/new`、`/user/update`、`/v2/user/info`、`/user/list`、`/key/*`、`/user/daily/activity`、`/model_group/info` 等，路由通配/精确写法**待实测确认**）。<br>2. 用该 key 依次调用上述管理接口，并尝试调用不在列表内的接口（如 `/v1/chat/completions` 或 `/user/delete`）。 | 所需管理接口全部成功，未授权接口被拒绝。 | 若受限 key 无法覆盖全部管理调用（例如权限校验仍强制要求 master key），则 v1 继续使用 master key，但严格限制仅后端环境变量持有且不对公网暴露管理端口。 |
| **POC-12** | **多实例预算变更传播延迟（无需执行 / 不适用）**<br>项目采用单实例部署，不存在多实例，无需验证跨实例预算变更传播延迟。 | §4.4、§9、§10、`dev-env` §5 | 无需执行（不启用 `--profile multi`）。 | 不适用（跳过）。 | 若未来架构演进为多实例部署，再重新启用本项并拉取 `redis:7-alpine` 实测。 |

## 4. 建议执行顺序与最小产出

### 4.1 建议执行顺序（预计 1–2 小时）
1. **基线确认（5 分钟）**：确认 `docker compose ps` 全绿，按需跑 `./dev/scripts/check-v4.sh`。
2. **P0 第一批——预算与计数器（20 分钟）**：依次跑 **POC-01 → POC-02 → POC-03**（若任一失败立即停下来定位，无需继续后续步骤）。
3. **P0 第二批——并发与权限（20 分钟）**：依次跑 **POC-04 → POC-05**。
4. **P1 核心接口与参数（30 分钟）**：并行或依次跑 **POC-06 → POC-07 → POC-08 → POC-09 → POC-10**。
5. **P1 安全增强（15 分钟）**：跑 **POC-11**。
6. **POC-12（跳过 / 无需执行）**：项目采用单实例部署，不存在多实例，不启用 `--profile multi`。

### 4.2 最小产出物
1. 本文件 §4.3 实测记录表填满（含实测日期、结论、关键原始响应摘要或状态码）。
2. 如需固化回归，可按 `dev/scripts/check-v4.sh` 风格（复用 `lib.sh` + `trap` 清理）将关键 P0 用例沉淀为独立脚本（**本计划阶段不要求先写脚本**）。
3. 将实测结论（尤其是 `>=` 边界、`allowed_routes` 取值、`timezone` 符号、`/key/list` 去重标识、`/model_group/info` 字段与记账延迟）回写至 `docs/design.md` 与 `docs/dev-environment.md`。

### 4.3 实测记录表模板

| ID | 优先级 | 状态 | 实测日期 | 关键实测结论（HTTP 码 / 字段 / 延迟） | 备注 / 后续动作 |
|---|---|---|---|---|---|
| POC-01 | P0 | `[ ]` 待测 | | | 记录 `>=` 或 `>` 及恢复延迟 |
| POC-02 | P0 | `[ ]` 待测 | | | |
| POC-03 | P0 | `[ ]` 待测 | | | |
| POC-04 | P0 | `[ ]` 待测 | | | 记录拒绝还是排队、HTTP 码 |
| POC-05 | P0 | `[ ]` 待测 | | | 记录 `allowed_routes` 实测取值 |
| POC-06 | P1 | `[ ]` 待测 | | | 记录 min/p50/max 记账延迟与舍入行为 |
| POC-07 | P1 | `[ ]` 待测 | | | 贴关键字段名与分页参数 |
| POC-08 | P1 | `[ ]` 待测 | | | 记录过滤参数与去重字段名 |
| POC-09a | P1 | `[ ]` 待测 | | `GET /user/daily/activity`（Beta） | 确认 `v1.108.2` 可用、`timezone` 符号、`include_current_utc_day`、分页字段、与 `spend` 差异 |
| POC-09b | P1 | `[ ]` 待测 | | `GET /user/daily/activity/aggregated`（非 Beta） | 确认 `v1.108.2` 是否存在、无分页是否截断、`api_key_limit`、字段完整性 |
| POC-09c | P1 | `[ ]` 待测 | | `GET /user/spend/report`（非 Beta） | 确认 `v1.108.2` 是否存在、按 `api_key`/模型字段、是否支持按日/时区、最终选型结论 |
| POC-10 | P1 | `[ ]` 待测 | | | 核对 `fake-pro` 最坏成本 `$1.52` / 保留额 `$3.04` |
| POC-11 | P1 | `[ ]` 待测 | | | 记录能否替代 master key |
| POC-12 | 不适用 | `[—]` 无需执行 | — | — | 项目采用单实例部署，不存在多实例，无需验证跨实例预算变更传播延迟 |

## 5. Go / No-Go 判定标准与关键风险

### 5.1 判定标准
- **Go（可进入 M1 开发）**：
  - **POC-01 至 POC-05 全部通过**（或在失败项上已确认可落地的兜底方案并得到评审同意，如单用户限制 1 个 key）。
  - **POC-06 至 POC-10** 至少拿到实测数据与字段结构，不存在无法绕开的口径矛盾。
- **Conditional Go（带条件进入 M1）**：
  - P0 全部通过，但 P1 中某项（如 POC-11 受限管理 key）未通过或暂缓；需在 M1 中先采用已明确的兜底方案（如继续用后端环境变量 master key）。POC-12 因项目采用单实例部署而不适用，不参与判定。
- **No-Go（暂停开发，回到设计评审）**：
  - 以下任一情况发生且无低成本兜底：
    - `max_budget` 停服/恢复无法稳定拒绝或放行请求（POC-01）；
    - 用户级 `max_budget` 不约束该用户下的多个 key，且无法限制单 key 或引入 pre-call 钩子（POC-02）；
    - `/user/update` 修改 `max_budget` 会意外清零/篡改 `spend`，导致单一计数器假设破产（POC-03）。

### 5.2 关键风险与 §12 评审待办衔接
1. **并发超支与异步记账延迟**（§4.4、§9）：LiteLLM 在请求完成后才记账，无法做到绝对零透支。若 POC-06 显示延迟偏大，应同步评估启用 `rpm_limit`/`tpm_limit` 并上调 `safety_reserve`。
2. **浮点精度影响停服边界**（§12）：LiteLLM 的 `spend`/`max_budget` 为浮点，需结合 POC-01/POC-06 结果确定统一下发舍入规则。
3. **BETA 接口与版本锁定**（§9）：`/user/daily/activity` 在规范中标注 BETA；生产与测试环境必须锁定同一 LiteLLM 版本，升级前重跑契约测试。
4. **`design.md` §12 中待后续设计/开发消化的项（非本次 POC 阻塞）**：
   - `/key/regenerate` 在 key 轮换与 API 表中的补齐（如 M1 使用，可在 POC 后顺带核实该接口）；
   - `billing_cycles` 同步状态字段（`synced_at`、最后下发的 `max_budget`、任务 run id）以及 `/user/new` + `/key/generate` 中途失败补偿；
   - 钱包充值冲正/退款状态（Stripe 拒付）；
   - API 表补全会话列表与管理员查看月度账单接口；
   - 安全加固：`DELETE /api/me/keys/{id}` 归属校验（IDOR）与 key 数量上限、管理员充值/调整二次验证、登录锁定防恶意锁号、`audit_log` 与 `topups`/`billing_cycles` 关联；
   - 风险表中 `max_internal_user_budget` 周期表述的重新措辞。
