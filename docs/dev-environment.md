# AIMeter 开发与测试环境说明

状态：草案 v0.2　日期：2026-12-05
实现状态：compose、LiteLLM 配置、FakeLLM 已实现；`dev-env-check.sh` 已覆盖 V1–V4。其余验证项待 POC，暂不列入验收。
关联：[设计文档](design.md)（尤其第 9、10 节 M0 验证项）

## 1. 目的与范围

用 Docker Compose 在本机拉起一套**完全离线、零成本、结果可预期**的环境，供 AIMeter 的开发、自动化测试和设计文档 M0 验证使用：

- **LiteLLM Proxy**：真实的被集成对象（版本锁定，见 3.1）。
- **FakeLLM**：一个自研的假上游模型服务，兼容 OpenAI API，token 用量和延迟可控，LiteLLM 把它当真模型调用。
- **PostgreSQL（LiteLLM 用）**：LiteLLM 必须有数据库才有用户、key、预算、花费。
- **PostgreSQL（AIMeter 用）**：AIMeter 后端的开发库，与 LiteLLM 的库**分开**（设计 2.1：独立数据库、独立账号）。

不在范围内：AIMeter 后端/前端本身的容器化（开发期在宿主机直接运行，连接本环境）；生产部署。

## 2. 架构与端口

### 2.1 架构图

```mermaid
flowchart LR
    subgraph HOST["宿主机（开发者机器）"]
        direction TB
        AIM["AIMeter 后端 / 前端<br/>（开发期直接运行，未容器化）"]
        TEST["pytest / 契约测试<br/>dev-env-check.sh / curl"]
        USER["模拟终端用户<br/>（持有 virtual key）"]
    end

    subgraph COMPOSE["Docker Compose 网络"]
        direction TB
        LL["litellm<br/>v1.108.2<br/>:4000"]
        FK["fakellm<br/>OpenAI 兼容假上游<br/>:9000"]
        PGL[("postgres-litellm<br/>库 litellm<br/>:5432 不暴露")]
        PGA[("postgres-aimeter<br/>库 aimeter<br/>:5432")]
        RD[("redis<br/>可选 profile: multi")]
        LL2["litellm-2<br/>可选 profile: multi"]
    end

    USER -- "① 模型调用 /v1/*<br/>virtual key" --> LL
    AIM -- "② 管理调用<br/>master key" --> LL
    TEST -- "管理调用 + 验收" --> LL
    LL -- "③ 转发为 OpenAI 请求<br/>fakellm:9000/v1" --> FK
    FK -- "④ 返回确定的 usage" --> LL
    LL -- "用户 / key / 预算 / spend" --> PGL
    AIM -- "⑤ 账本 / 周期 / 会话<br/>（SQLAlchemy + asyncpg）" --> PGA
    TEST -. "直测 FakeLLM（V2）" .-> FK
    LL -. "仅多实例验证" .-> RD
    LL2 -. "仅多实例验证" .-> RD
    LL2 -.-> PGL
    LL2 -.-> FK

    AIM x--x PGL
```

图中最后一条 `x--x` 表示**禁止**：AIMeter 不得直连 LiteLLM 的数据库，只能通过 LiteLLM API（设计 2.1）。

### 2.2 数据流说明

| 编号 | 路径 | 说明 |
|---|---|---|
| ① | 终端用户 → LiteLLM | 数据面。用户只用自己的 virtual key 调 `fake-small` / `fake-pro`，受用户预算与并发限制约束 |
| ② | AIMeter → LiteLLM | 管理面。开户、发 key、改 `max_budget`、查 `spend`；只用 master key，只存在于后端 |
| ③④ | LiteLLM ↔ FakeLLM | LiteLLM 把 FakeLLM 当作 `openai/*` 上游；FakeLLM 返回确定性的 `usage`，LiteLLM 乘以固定单价入账 |
| ⑤ | AIMeter → AIMeter 库 | 账本、`billing_cycles`、会话等，只存 AIMeter 自己的数据 |

对照设计文档第 2 节：数据面（①）与管理面（②）在此环境中同样分离，FakeLLM 取代真实上游模型，其余链路与生产一致。

### 2.3 端口与服务一览

| 服务 | 容器内端口 | 宿主机端口 | 说明 |
|---|---|---|---|
| `litellm` | 4000 | 4000 | 数据面 `/v1/*` 与管理面 |
| `fakellm` | 9000 | 9000 | 假上游 |
| `postgres-aimeter` | 5432 | 5432 | 库 `aimeter`，账号 `aimeter` / `aimeter` |
| `postgres-litellm` | 5432 | 不暴露 | 库 `litellm`，仅 LiteLLM 使用；AIMeter 不得直连（设计 2.1） |
| `redis`（可选，profile `multi`） | 6379 | 不暴露 | 仅多实例传播延迟验证时启用 |

固定的开发凭据（**仅限本地环境，禁止用于任何真实部署**）：

| 项 | 值 |
|---|---|
| LiteLLM master key | `sk-dev-master-1234` |
| LiteLLM 地址（宿主机） | `http://localhost:4000` |
| LiteLLM 地址（容器内） | `http://litellm:4000` |
| AIMeter 开发库连接串 | `postgresql+asyncpg://aimeter:aimeter@localhost:5432/aimeter` |

## 3. 组成细节

### 3.1 LiteLLM

- 镜像固定为 `ghcr.io/berriai/litellm` 的 **v1.108.2**（与设计文档所依据的 OpenAPI 版本一致）。具体 tag 写在 `compose.yaml`，**升级时必须先跑本文第 6 节的全部验收项**（设计第 9 节“BETA 接口变动”）。
- 配置文件 `dev/litellm/config.yaml`，要点：
  - `general_settings.master_key: sk-dev-master-1234`，`database_url` 指向 `postgres-litellm`。
  - **不设置** `budget_duration`、`max_internal_user_budget` 及任何会重置 `spend` 的默认用户参数（设计第 3 节约束）。
  - 默认用户参数不给 `max_budget`，由开户流程显式设置。
- 开放两个假模型，均指向 FakeLLM，**单价固定**，使花费可精确预期：

| 模型名（对用户） | 上游 | 输入单价 / token | 输出单价 / token | `max_input_tokens` | `max_output_tokens` |
|---|---|---|---|---|---|
| `fake-small` | `openai/fake-small` @ `http://fakellm:9000/v1` | `0.000001`（$1 / 百万） | `0.000002`（$2 / 百万） | 16000 | 4000 |
| `fake-pro` | `openai/fake-pro` @ `http://fakellm:9000/v1` | `0.00001`（$10 / 百万） | `0.00003`（$30 / 百万） | 128000 | 8000 |

  单价与 `max_*_tokens` 写在 `model_info`，供 `/model_group/info` 返回，以便验证设计 4.9 的 `safety_reserve` 自动计算。按上表，`fake-pro` 单请求最坏成本 = 128000×0.00001 + 8000×0.00003 = **$1.52**，并发 2 时 `safety_reserve = $3.04`（待 POC 校对）。

### 3.2 FakeLLM

目录 `dev/fakellm/`，一个小型 Python（FastAPI）服务，接口兼容 OpenAI：

- `POST /v1/chat/completions`：支持非流式与流式（SSE，末尾 chunk 带 `usage`，需配合 `stream_options.include_usage`）。
- `GET /v1/models`、`GET /health`。
- **用量规则（确定性）**：
  - `prompt_tokens` = 所有 messages 的 `content` 总字符数 ÷ 4，向上取整。
  - `completion_tokens` 默认 20；可被“魔法指令”覆盖。
  - 返回的 `usage` 严格按上述值填写，LiteLLM 据此乘以单价入账，所以**花费可由请求精确算出**。
- **魔法指令**（写在最后一条 user 消息里，可组合）：

| 指令 | 作用 |
|---|---|
| `[fake:out=500]` | 返回 `completion_tokens = 500`（内容为 500 个占位 token） |
| `[fake:delay=3000]` | 响应前延迟 3000 ms（用于并发、记账延迟测试） |
| `[fake:error=429]` / `500` / `503` | 直接返回对应 HTTP 错误（用于重试/容错测试） |

  选用消息内指令而不是自定义请求头，是因为 LiteLLM 默认不把客户端请求头转发给上游。

### 3.3 目录结构（计划）

```
compose.yaml                 # 或 docker-compose.yml
dev/
  litellm/config.yaml
  litellm/config.multi.yaml  # 多实例验证用，在 config.yaml 基础上加 Redis
  fakellm/{Dockerfile,app.py,requirements.txt}
  scripts/
    dev-env-check.sh         # 一键验收（第 6 节 V1–V4）
    lib.sh                   # 公共函数（调用 LiteLLM 的 curl 封装、断言）
.env.example                 # 端口与凭据覆盖
```

## 4. 前置条件

- Docker Engine / Docker Desktop，含 Compose v2（`docker compose version` ≥ 2.20）。
- 宿主机端口 4000、5432、9000 空闲；冲突时通过 `.env` 覆盖（`LITELLM_PORT`、`AIMETER_PG_PORT`、`FAKELLM_PORT`）。
- `curl`、`jq`（验收脚本使用）。
- 首次启动需联网拉取镜像；之后可离线运行。

## 5. 操作方法

```bash
# 启动（后台）并等待全部服务健康
docker compose up -d --build --wait

# 查看状态与日志
docker compose ps
docker compose logs -f litellm fakellm

# 一键验收（V1–V4，见第 6 节）
./dev/scripts/dev-env-check.sh

# 停止，保留数据
docker compose down

# 彻底重置（删除两个数据库的全部数据，回到干净状态）
docker compose down -v

# 多实例传播延迟验证（M0）：额外启动第二个 LiteLLM 与 Redis
LITELLM_CONFIG=config.multi.yaml docker compose --profile multi up -d --wait   # litellm-2 在 :4001
```

测试隔离约定：自动化测试创建的用户统一使用 `test-` 前缀的 `user_id`；每个测试用例自行开户、自行清理，**不依赖其他用例留下的数据**。需要完全干净环境时用 `down -v` 重置。

## 6. 验收标准

环境“运行正常”的定义：**V1–V4 全部通过**。每项给出操作和通过标准；`dev-env-check.sh` 按此顺序自动执行并输出通过/失败汇总，任何一项失败则退出码非零。以下命令中 `MK=sk-dev-master-1234`、`LL=http://localhost:4000`。

### V1 服务启动与健康
- 操作：`docker compose up -d --build --wait` 后 `docker compose ps`。
- 通过：`litellm`、`fakellm`、`postgres-litellm`、`postgres-aimeter` 均为 `healthy`；`curl -s $LL/health/liveliness` 返回 200；`curl -s $LL/health/readiness` 的 JSON 中数据库状态为已连接。

### V2 FakeLLM 行为正确（绕过 LiteLLM 直测）
- 操作：
  ```bash
  curl -s localhost:9000/v1/chat/completions -H 'content-type: application/json' \
    -d '{"model":"fake-small","messages":[{"role":"user","content":"hello world hello world [fake:out=50]"}]}' | jq .usage
  ```
- 通过：`completion_tokens == 50`，`prompt_tokens == ceil(字符数/4)`，`total_tokens` 为两者之和；`[fake:error=503]` 返回 HTTP 503；`[fake:delay=1000]` 耗时 ≥ 1 秒；`"stream":true` 时返回 SSE 且以 `data: [DONE]` 结束，末尾 chunk 含 `usage`。

### V3 LiteLLM 能列出模型
- 操作：`curl -s $LL/v1/models -H "Authorization: Bearer $MK" | jq -r '.data[].id'`
- 通过：输出恰好包含 `fake-small`、`fake-pro`。

### V4 端到端调用与计费精确
- 操作：直接运行独立脚本（复用 `dev/scripts/lib.sh`，支持通过 `LITELLM_URL`、`LITELLM_PORT`、`LITELLM_MASTER_KEY` 覆盖）：
  ```bash
  ./dev/scripts/check-v4.sh
  ```
  脚本内部流程：
  1. `POST /user/new`：创建带时间戳的临时用户 `user_id=test-v4-<时间戳>`（`user_role=internal_user_viewer`、`max_budget=10`、`auto_create_key=false`），避免与历史测试用户冲突。
  2. `POST /key/generate`：为该用户生成 virtual key。
  3. 用该 key 调 `fake-small`，内容 400 字符（`prompt_tokens=100`），带 `[fake:out=1000]`。
  4. 轮询 `GET /v2/user/info?user_id=$USER_ID`（最长 30 秒，间隔 1 秒）直到 `spend > 0`。
  5. 退出时通过 `trap` 调用 `POST /user/delete` 清理测试用户及关联 key。
- 通过：`spend` 等于 `100×0.000001 + 1000×0.000002 = 0.0021`（误差 < 1e-9）；`max_budget` 仍为 `10`。同时记录从请求完成到 `spend` 可见的**记账延迟**（设计 M0 项，输出到报告，不作为失败条件）。

### 待 POC 验证的项目（暂不列入验收）

以下项目依赖 LiteLLM 的真实行为，需先做 POC 弄清楚，结论确定后再转为验收项并写入脚本：

- 预算耗尽拒绝与恢复，`max_budget == spend` 的边界判定（设计 4.4）
- 用户级预算是否覆盖该用户的所有 key
- `internal_user_viewer` 的权限边界（不能创建 key、不能调管理接口）
- daily activity、`/user/list`、`/key/list` 的返回结构与过滤
- `/model_group/info` 与 `safety_reserve` 估算
- 用户级 `max_parallel_requests` 是否覆盖所有 key
- AIMeter 开发库的持久化与重置

### 通过后的输出示例

```
V1  服务健康 ........................ PASS
V2  FakeLLM 行为 .................... PASS
V3  LiteLLM 模型列表 ................ PASS
V4  端到端调用与计费 ................ PASS
汇总：20 项检查，20 通过 / 0 失败
```

## 7. 与设计文档 M0 验证项的对应

当前验收只覆盖 V1–V4。设计第 10 节的 M0 验证项大多尚未验证，需通过 POC 完成，本环境是 POC 的运行场地：

| M0 项（设计第 10 节） | 状态 |
|---|---|
| `spend` 记账延迟 | V4 记录（输出到报告，不作为失败条件） |
| 币种（预期 USD） | 单价为固定美元数，V4 验证入账一致；真实模型单价的币种仍需对真实部署核实 |
| 预算超限拒绝、`>=` 边界、恢复后立即生效 | 待 POC |
| 用户级预算对多 key；用户级并发限制对多 key | 待 POC |
| `/user/update` 不影响 `spend`、不设 `budget_duration` 时 `spend` 只增 | 待 POC |
| `daily/activity` 结构与 `timezone` 语义 | 待 POC |
| `/model_group/info` 与 `safety_reserve` 估算 | 待 POC |
| `internal_user_viewer` 权限；`/key/list` 过滤 | 待 POC |
| 多实例预算变更传播延迟 | 本项目不存在多实例，无需验证（POC-12 不执行） |
| `allowed_routes` 取值、受限管理 key 替代 master key | 待 POC，结论回写设计文档 |

## 8. 日常使用约定

- AIMeter 后端的集成测试**只连本环境**，LiteLLM 地址与 master key 通过环境变量传入，不写死。
- 契约测试（设计 2.1）以本环境为目标，每次升级 LiteLLM 版本前必须全绿。
- 需要制造异常（对账、超支、`spend` 回退）时，用 master key 直接调 `/user/update` 改预算或花费，不改 LiteLLM 数据库。
- 新增模型或改单价：修改 `dev/litellm/config.yaml`，同步更新 3.1 表和 `dev-env-check.sh` 中的期望值。

## 9. 常见问题

| 现象 | 排查 |
|---|---|
| `up --wait` 超时 | `docker compose logs litellm`；常见原因是数据库未就绪或配置文件语法错误 |
| 调模型报 `model not found` | 模型名须与 `config.yaml` 的 `model_name` 一致；`/v1/models` 核对 |
| `spend` 长时间为 0 | LiteLLM 异步批量写库，等待数秒；超过 30 秒检查 litellm 日志 |
| 端口被占用 | 在 `.env` 覆盖端口后重新 `up` |
| 想要干净环境 | `docker compose down -v` |
