# AI PR Review

**把 PR diff 变成可证伪、省 Token、能落地 CI 的审查结论。**

大多数“会读 diff 的 AI 审阅工具”有三个硬伤：**误报靠模型嘴硬、大 PR 反复喂全量 diff 烧 Token、代码改了文档却悄悄漂移**。本项目用一套确定性工程层解决这三件事——**发现候选 → 局部取证 → 机械核验 → 判定 → 发布**，AI 辅助人工 Review，不替代人。

```bash
ai-pr-review local                                  # push 前本地自检（无需 GitHub PR/token）
ai-pr-review pr https://github.com/OWNER/REPO/pull/123
ai-pr-review install OWNER/REPO                     # 一键把 pinned reusable workflow 装进任意仓库
```

---

## 核心亮点与实测数据

| 核心矛盾 | 做法 | 实测结果（离线确定性证据） |
|---|---|---|
| **模型误报、等价改写也喊 bug** | `witness_eval` 机械核验链（AST 白名单、无 `exec`）：**能在契约域内算出 base vs head 反例见证才允许 `confirmed`** | 离线门禁 `criteria_gate.py` 必过；等价改写（如 `0<=i<n` ↔ `i<0 or i>=n`）机械上无法误报；错误识别基线 `0.50 → 1.00`（[报告](https://github.com/HelicasECoode42/ai-pr-review/blob/df397d5/docs/evaluation/identification-baseline.md)） |
| **大 PR 反复喂全量 diff 极耗 Token** | `two_stage.py` 按 hotspot 局部切片（#49）+ 超大 PR 按 `ReviewUnit` 分片独立预算 + 发送前累计 UTF-8 字节硬上界 | 不再每轮重复塞入整份 diff；报告精确列出每个 hunk 的 `complete / partial / omitted` 与缓存命中率 |
| **代码改了、文档路径/契约悄悄断链** | `src/doc_drift/` 仓库主 Agent + PR 拆解子 Agent（#50）：增量维护 `repo_map` & `doc_index`，无漂移 **0 LLM 调用退出**，确定性重命名直接生成 0-LLM 最小补丁并过 `git apply --check` | **20-PR 回放**：`sgl-project/sglang-omni` 1.08M → **0.0** tok/PR（20/20 0-LLM 退出，并在 `HEAD` 捕获 `docs/cookbook/fun_asr.md:64` 真实断链）；`TechDebtMCP` 72.9k → **0.0**；本仓 286k → **115**（**-99.96%**）（[详情](docs/evaluation/doc-drift-issue-50-2026-12-23.md)） |
| **难接入、难审计** | 单条 `ai-pr-review install OWNER/REPO` 自动锁 SHA、写 Secret、开 PR 接入 reusable workflow；默认影子模式只发 1 条可更新 summary | 每条结论留 `filter_verdicts` + `criteria_version` + `evidence` 原文引文；PR 作者可用 `/ai-review dismiss` 驳回 |

> 注：以上 doc-drift 回放为离线确定性实测（`cl100k_base` tokenizer + Git 快照 + 只读 `git apply --check`），未发起在线 LLM 调用或自动提上游 PR。

---

## 系统架构

```mermaid
flowchart TD
    A["GitHub PR / 本地 git diff"] --> B["冻结输入<br/>base SHA · head SHA · diff · inventory"]
    B --> C{"预算内?"}
    C -- 是 --> D["单阶段 / Hotspot 切片<br/>two_stage.py"]
    C -- 否 --> E["ReviewUnit 分片<br/>独立预算 · 受限并发"]
    D --> F["Discovery 发现候选"]
    E --> F
    F --> G["Retrieval 取证<br/>定义 · 调用方 · 契约"]
    G --> H["机械核验链<br/>chain_completeness → source_provenance → witness_eval"]
    H --> I["判定 & 发布<br/>summary + 可选行内评论"]
    B --> J["Doc-Drift 旁路 (#50)<br/>repo_map + doc_index 机械交叉校验"]
    J --> K["无漂移 0-LLM 退出<br/>有漂移生成最小 verified patch"]
```

### 为什么不是“套壳 Prompt”？

- **证据与引文校验（`source_provenance`）**：模型引用的原文必须逐字出现在本次实际发送的快照里，杜绝幻觉引用。
- **契约域见证（`witness_eval`）**：找不到合法输入反例的候选自动降级为 `needs_context`（保留可见，不静默丢弃，也不冒充 `confirmed`）。
- **无漂移零成本退出（`src/doc_drift/`）**：`repo_map.json` 紧凑视图控制在 ~1.1–1.8k tokens；只有确定性匹配命中真实断链才切出最小 Markdown 章节窗口。

---

## 快速开始

### 1. 安装与本地自检

```bash
git clone https://github.com/HelicasECoode42/ai-pr-review.git && cd ai-pr-review
uv sync --extra dev

cat > .env <<'ENV'
OPENAI_API_KEY=sk-...
OPENAI_BASE_URL=https://api.deepseek.com/v1
REVIEW_MODEL=deepseek-v4-flash
GITHUB_TOKEN=ghp_...
ENV

ai-pr-review local --ai --output reports/local.md      # 审本地 diff
ai-pr-review pr https://github.com/OWNER/REPO/pull/123  # 贴 PR 链接直接审（token 失效自动回退 gh auth token）
uv run python -m src.cli.main OWNER/REPO 123 --no-ai    # 纯规则模式（无 API key 自动降级）
```

### 2. 一键接入 GitHub Actions

```bash
ai-pr-review install OWNER/REPO --dry-run   # 预览生成的 workflow
ai-pr-review install OWNER/REPO             # 自动锁最新 SHA、写 Secret、开 PR
```

也支持手动粘贴 reusable workflow：

```yaml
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
      reviewer_ref: "<tag 或 40 位 SHA>"
      language: auto
      post_inline: false
      max_input_token_upper_bound: 200000
      strategy_policy_store_dir: ""
    secrets:
      OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
```

---

## 常用配置

| 变量 | 默认 | 说明 |
|---|---|---|
| `REVIEW_MODEL` / `CRITIC_MODEL` | — | 主审 / 对抗模型 |
| `ENABLE_CRITIC` | `true` | 对抗复核（第二个模型复检） |
| `PUBLISH_MIN_CONFIDENCE` | `0.80` | 行内评论阈值 |
| `REPOSITORY_EVIDENCE_TOKENS` | `6000` | 证据包预算 |
| `MAX_INPUT_TOKEN_UPPER_BOUND` | `200000` | 所有模型阶段累计输入的 UTF-8 字节硬上界 |
| `MAX_REVIEW_HTTP_ATTEMPTS` / `MAX_REVIEW_TIMEOUT_SECONDS` | `16` / `300` | 单次审查跨 provider 的 HTTP 重试与总时限上限 |
| `UNIT_REVIEW_MAX_UNITS` / `UNIT_REVIEW_WORKERS` | `12` / `4` | 大 PR 分片上限（`0`=关闭）与并发（硬上限 `8`） |

---

## 质量门禁与已知边界

- **已进 CI 的门禁**：`pytest` 全量单测、`scripts/criteria_gate.py`（离线无模型判据回归）、`interface audit`、`criteria holdout`、`ruff --select E9,F63,F7,F82`。
- **安全边界**：`reviewer_ref` 决定在调用方 CI 中执行哪个远端版本，建议固定 tag/SHA；被审仓库内容一律视为不可信数据；`strategy_policy_store_dir` 默认留空且仅校验完整性哈希与模板白名单。
- **诚实边界（不藏）**：
  - 暂无 `run_tests` 动态沙箱（`witness_eval` 仅覆盖纯表达式）
  - 真实在线评测集仍小（gold 集 4 例；历史 25 PR 已接触过，不作未见测试集）
  - VS Code 插件已冻结，非当前受支持入口；Web Console 仅作离线 Demo

---

## 文档索引

| 文档 | 内容 |
|---|---|
| [docs/HARNESS.md](docs/HARNESS.md) | 审查规则与安全边界（规范唯一来源） |
| [docs/STATE.md](docs/STATE.md) | 带日期的状态与实测边界 |
| [docs/evaluation/doc-drift-issue-50-2026-12-23.md](docs/evaluation/doc-drift-issue-50-2026-12-23.md) | 文档漂移核验与 20-PR 回放报告（#50） |
| [docs/evaluation/identification-baseline.md](https://github.com/HelicasECoode42/ai-pr-review/blob/df397d5/docs/evaluation/identification-baseline.md) | 错误识别基线：`0.50 → 1.00` |
| [docs/failure-recovery-matrix.md](docs/failure-recovery-matrix.md) | 端到端故障与恢复矩阵 |
| [docs/ADVANTAGES.md](docs/ADVANTAGES.md) | 差异化设计与取舍 |
| [docs/review-v2-development.md](docs/review-v2-development.md) | 当前执行顺序与验收协议 |
