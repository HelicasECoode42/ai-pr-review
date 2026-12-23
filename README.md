# AI PR Review

把 PR diff 变成**可追溯**的审查结论：发现候选 → 取证 → **机械核验** → 判定 → 发布。
本地优先，CI 用影子模式。**AI 辅助人工 Review，不替代人。**

- **规范约束**（唯一来源）：[docs/HARNESS.md](docs/HARNESS.md)
- **当前执行与验收**：[docs/review-v2-development.md](docs/review-v2-development.md)
- **带日期的状态与实测边界**：[docs/STATE.md](docs/STATE.md)
- **端到端故障与恢复矩阵**：[docs/failure-recovery-matrix.md](docs/failure-recovery-matrix.md)
- **我们强在哪、为什么**：[docs/ADVANTAGES.md](docs/ADVANTAGES.md)
- **开发过程记录**：[HANDOFF.md](HANDOFF.md)（非规范）

---

## 它怎么工作

```mermaid
flowchart TD
    A[GitHub PR / 本地 range] --> B[冻结输入<br/>base SHA + head SHA + diff + inventory]
    B --> C{预算能否装下 diff?}
    C -- 能 --> D[一次审查<br/>patch 上下文 + 证据包]
    C -- 不能 --> E[按语义单元分片<br/>ReviewUnit 至上限<br/>受限并发 · 顺序确定]
    D --> F[发现 discovery<br/>候选 + 触发/预期/实际]
    E --> F
    F --> G[取证 retrieval<br/>定义 · 调用方 · 契约]
    G --> H[核验过滤器链]
    H --> I[判定与路由]
    I --> J[发布<br/>summary + 可选行内评论]
    H -.-> K[(判定记录<br/>filter_verdicts + criteria_version)]
```

### 核验过滤器链 —— 与"会读 diff 的模型"的根本差别

```mermaid
flowchart LR
    A[候选 confirmed] --> B{chain_completeness<br/>行为链字段齐全?}
    B -- 否 --> X[needs_context]
    B -- 是 --> C{source_provenance<br/>引文来自已发送文本<br/>且与快照逐字一致?}
    C -- 否 --> X
    C -- 是 --> D{witness_eval<br/>求值 base vs head}
    D -- 找到见证 --> E{契约域检查<br/>见证输入合法?}
    D -- 域内无差异 --> X
    E -- 越界 --> X
    E -- 合法 --> F[发布<br/>带见证]
```

- `witness_eval` **实际求值**（AST 白名单、无 exec、域与步数预算）：**能证伪才发布**。
- 等价改写（`0<=i<n` ↔ `i<0 or i>=n`）在 32 个赋值上找不到见证 → **机械上无法 confirmed**。
- 见证若越出声明的契约域（如 `count:int` 却用 `None`）→ **不算见证**。
- 每条候选留下 `filter_verdicts`（过滤器名 + 通过与否 + 理由），报告带 `criteria_version`。

### 大 diff 怎么处理

```mermaid
flowchart LR
    A[13 万 tokens 窗口] --> B[原始 diff 可能 59 万 tokens]
    B --> C[默认: 按 hunk 记账<br/>complete/partial/omitted]
    B --> D[超大: ReviewUnit 分片<br/>每单元独立预算]
    C --> E[报告: 这次到底看了多少]
    D --> E
```

### 省 Token 与文档漂移核验

- **Hotspot 局部切片（#49）**：`src/reviewer/two_stage.py` + `src/analyzer/context_builder.py` 在精审阶段只送对应热点切片，不再每轮重复塞入整份 diff。
- **文档漂移核验与最小补丁（#50）**：`src/doc_drift/` 提供 repo/doc 索引（`repo_agent.py`）、PR 子 Agent 拆解（`pr_subagent.py`）、机械匹配（`matcher.py`）和最小 patch 生成（`patcher.py`），并附离线回放脚本 `scripts/doc_drift_replay.py`。
- **本地优先 & 一键部署**：支持 `ai-pr-review local`（免 PR 自检）、`ai-pr-review pr <url>` 和 `ai-pr-review install OWNER/REPO`（自动锁 SHA、写 Secret、开 PR 接入 reusable workflow）。

---

## 快速开始（本地）

```bash
git clone https://github.com/HelicasECoode42/ai-pr-review.git && cd ai-pr-review
uv sync --extra dev

cat > .env <<'ENV'
OPENAI_API_KEY=sk-...
OPENAI_BASE_URL=https://api.deepseek.com/v1
REVIEW_MODEL=deepseek-v4-flash
GITHUB_TOKEN=ghp_...
ENV

uv run python -m src.cli.main OWNER/REPO 123 --output reports/pr-review.md
uv run python -m src.cli.main OWNER/REPO 123 --no-ai      # 只跑规则，不调模型
```

没有 API key 时**自动降级为规则模式**并在报告里说明，不会静默失败。

### 本地日常审查 & 一键部署（无需手动写 YAML）

```bash
# 1. 本地审当前仓库 diff（staged 或相对 main 分支，无需 GitHub PR/token）
ai-pr-review local
ai-pr-review local --ai --output reports/local.md

# 2. 直接贴 GitHub PR 链接审查（token 失效时自动回退到 gh auth token）
ai-pr-review pr https://github.com/OWNER/REPO/pull/123

# 3. 一键把 reusable workflow + Secrets 装进任意有写权限的仓库（默认开 PR，不直推 main）
ai-pr-review install OWNER/REPO --dry-run   # 先预览生成的工作流
ai-pr-review install OWNER/REPO             # 自动锁最新 SHA、写 Secret、开 PR
ai-pr-review install OWNER/REPO --direct    # 直接提交到目标仓默认分支
```

## 放进别人的 CI（reusable workflow）

```yaml
# .github/workflows/ai-review.yml —— 放在你的仓库
name: AI PR Review
on:
  pull_request:
    types: [opened, synchronize, reopened]
jobs:
  review:
    permissions:
      contents: read
      pull-requests: write
    uses: HelicasECoode42/ai-pr-review/.github/workflows/ai-pr-review-reusable.yml@main
    with:
      reviewer_ref: "<tag 或 40 位 SHA>"   # 建议固定版本
      language: auto
      post_inline: false                    # 默认只发一条可更新的 summary
      max_input_token_upper_bound: 200000 # UTF-8 bytes, cumulative across model calls
      strategy_policy_store_dir: ""        # 可选：调用方工作区内已持久化的策略目录；留空使用 baseline
    secrets:
      OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}   # 用你自己的 key
```

```mermaid
sequenceDiagram
    participant PR as Pull Request
    participant CI as Caller CI（你的仓库）
    participant RW as ai-pr-review@ref
    participant LLM as OpenAI 兼容 API
    PR->>CI: PR 事件 + 你自己的 secrets
    CI->>RW: 安装并运行（不跑你的源码）
    RW->>PR: 读取 diff（你的 GITHUB_TOKEN）
    RW->>LLM: 发现 → 取证 → 核验
    RW-->>CI: pr-review.json（usage/cache/预算/判据版本）
    RW->>PR: 一条可更新的 summary（可选行内评论）
```

---

## 输出

| 字段 | 含义 |
|---|---|
| `symbol` / `symbol_status` / `symbol_reason` | 属于哪个函数/类；取不到时**给理由**（`documentation`、`hunk_header_has_no_context`…） |
| `confidence` / `source` | 自报置信度与来源（`ai_behavior_verified` = 通过核验） |
| `evidence` | 原文引用（必须来自已发送文本） |
| `pending_suggestions` | 证据不足的候选（**保留可见，不静默丢弃**） |
| `metrics` | `usage_*`、`cache_hit_rate`、`witness_blocked_count`、`units_*`、`criteria_version`、`experience_ids` |
| `budget_report` / `omissions` | 每个切片的下场与原因 |

## 配置（常用）

| 变量 | 默认 | 说明 |
|---|---|---|
| `REVIEW_MODEL` / `CRITIC_MODEL` | — | 主审 / 对抗模型 |
| `ENABLE_CRITIC` | `true` | 对抗复核（第二个模型再跑一遍） |
| `PUBLISH_MIN_CONFIDENCE` | `0.80` | 行内评论阈值（盖章进报告，workflow 读取） |
| `REPOSITORY_EVIDENCE_TOKENS` | `6000` | 证据包预算 |
| `MAX_INPUT_TOKEN_UPPER_BOUND` | `200000` | 所有模型阶段累计完整输入的 UTF-8 字节保守上界；发送前硬拦截，不是分词器结果或账单 token |
| `MAX_REVIEW_INPUT_TOKENS` | 空 | 旧版渲染上下文诊断上限，不限制网络请求 |
| `MAX_REVIEW_HTTP_ATTEMPTS` | `16` | 单次 PR 审查所有 provider 共用的 HTTP 尝试上限 |
| `MAX_REVIEW_TIMEOUT_SECONDS` | `300` | 单次 PR 审查所有 provider 共用的总时限 |
| `UNIT_REVIEW_MAX_UNITS` | `12` | 大 PR 分片上限（0 = 关闭） |
| `UNIT_REVIEW_WORKERS` | `4` | 单元并发（硬上限 8） |
| `PLAYBOOK_PATH` | `knowledge/playbook.md` | 知识层 |
| `PLAYBOOK_RECALL_K` | `5` | 每次召回条目数 |

---

## 部署方式

| 方式 | 命令 | 定位 |
|---|---|---|
| **本地 CLI**（主推） | `ai-pr-review local` / `ai-pr-review pr <url>` | push 前自检；成本可控 |
| **一键接入 CI**（推荐） | `ai-pr-review install OWNER/REPO` | 自动生成 pinned workflow、写 Secret、开 PR |
| **CI 影子**（手动） | 上面的 reusable workflow，`post_inline: false` | 团队：一条 summary，不刷屏、不阻塞合并 |
| **一次性试用** | `uvx --from git+https://github.com/HelicasECoode42/ai-pr-review ai-pr-review OWNER/REPO PR` | 不安装 |
| **Web Console**（演示） | `uv run uvicorn src.service.app:app --port 8000` | 离线 Demo，**非对外承诺** |
| **容器** | `docker build -t ai-pr-review . && docker run --env-file .env ai-pr-review OWNER/REPO PR` | 隔离环境（Dockerfile 待补） |
| **VS Code 插件** | **已冻结，非受支持入口** | 源码与扩展安全审计保留；不列入当前交付 |

**安全**：`reviewer_ref` 决定在**你的 CI 里、用你的 secrets** 执行哪个远端版本 → **固定 tag 或 SHA**。diff 与证据摘录会发往 `OPENAI_BASE_URL`；用 `MAX_INPUT_TOKEN_UPPER_BOUND` 设置累计请求输入上界。该上界按 UTF-8 字节计算，不是精确 token 数或账单值。`strategy_policy_store_dir` 默认留空且不会搜索当前目录；只有传入目录中的已接受、哈希匹配且符合固定模板白名单的策略才会生效。reusable runner 不会跨运行保存该目录，调用方必须自行提供可信持久化存储；哈希用于完整性校验，不是数字签名。被审仓库内容一律视为**不可信数据**。

---

## 质量保障

```mermaid
flowchart LR
    A[单测] --> B[criteria_gate.py<br/>离线·无模型·无网络]
    B --> C{等价被拒?<br/>真缺陷出见证?<br/>契约外见证被阻断?}
    C -- 否 --> D[CI 变红]
    C -- 是 --> E[CI 通过]
```

- 测试、门禁与离线实测结果及适用边界见 [docs/STATE.md](docs/STATE.md)
- `scripts/criteria_gate.py` — **判据回归门禁**，已进 CI，零成本
- `ruff --select E9,F63,F7,F82` — CI 门禁
- 真实评测：`scripts/gold_identification.py`、`scripts/agent_flow_identification.py`

## 已知边界（不藏）

- 没有 `run_tests` 沙箱（`witness_eval` 只覆盖纯表达式）
- 行内评论通过可信 bot 标记按当前 head 与判据版本去重；PR 作者可用 `/ai-review dismiss` 驳回本版本候选，API 状态未知会留在发布账本中
- 没有采纳回路（不知道评论是否被处理）
- 真实评测集缺失（gold 集 4 例；历史 25 个 PR 已被接触过，不能当"未见测试"）
- RSI 循环未实现（机械门禁已就绪）
- `auto` 是 CLI/API/Web 默认路由；显式 `off` 保留旧路径兼容与对照用途，不是默认入口

## 文档

| 文档 | 作用 |
|---|---|
| [docs/HARNESS.md](docs/HARNESS.md) | 审查规则与安全边界（规范；不作为项目排期） |
| [docs/PRD-review-capability-v2.md](docs/PRD-review-capability-v2.md) | V2 能力目标与非目标 |
| [docs/review-v2-development.md](docs/review-v2-development.md) | 当前执行顺序、验收条件与实验协议 |
| [docs/STATE.md](docs/STATE.md) | 带日期、版本和边界说明的当前状态与测量结果 |
| [docs/ADVANTAGES.md](docs/ADVANTAGES.md) | 我们强在哪、为什么 |
| [docs/evaluation/doc-drift-issue-50-2026-12-23.md](docs/evaluation/doc-drift-issue-50-2026-12-23.md) | 文档漂移核验与最小补丁（#50）回放记录 |
| [docs/evaluation/identification-baseline.md](https://github.com/HelicasECoode42/ai-pr-review/blob/df397d5/docs/evaluation/identification-baseline.md) | 错误识别基线：0.50 → 1.00 |
| [docs/graph-planning-dataflow.md](docs/graph-planning-dataflow.md) | 预算/覆盖/缓存实测 |
| [docs/error-handling-policy.md](docs/error-handling-policy.md) | 降级政策 |
| [docs/review-guide.md](docs/review-guide.md) | 使用与判据 |
| [docs/archive/](docs/archive/) | 历史文档（不维护） |
