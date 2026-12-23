# Issue #50 实测报告：仓库主 Agent + PR 拆解子 Agent 与文档漂移维护（Phase 1–3）

> **证据边界声明（遵循 `docs/HARNESS.md`）**：本文所有回放与补丁校验均为**离线确定性实测**（基于 `cl100k_base` tokenizer、本地 Git 快照回放与 `git apply --check` 只读校验），未发起任何在线 LLM API 调用，亦未向上游仓库自动推送或开 PR。

## 1. 架构实现清单（`src/doc_drift/`）

| 阶段 | 模块 | 核心能力 |
|---|---|---|
| **Phase 1：仓库主 Agent** | `src/doc_drift/repo_agent.py` | 按 commit SHA / 内容哈希增量维护 `.ai-review/repo_map.json`（Python AST + TS/JS 导出、MCP tool、CLI flag、环境变量、API 路由；紧凑视图固定在 ~1–1.8k tokens）与 `.ai-review/doc_index.json`（精确记录文档行号与 Markdown 章节）。 |
| **Phase 2：PR 拆解子 Agent & 机械核验** | `src/doc_drift/pr_subagent.py`<br>`src/doc_drift/matcher.py` | 确定性抽取 `ContractDelta`（0 LLM token，支持跨文件迁移去误报与重命名配对；可选有界 LLM 切片补充）；与 `doc_index` 机械交叉比对锁定行号，过滤已同步更新/迁移说明/子串嵌套路径；无漂移时 **0 LLM 调用退出**；有漂移时按 Markdown 章节边界裁切最小段落窗口。 |
| **Phase 3：最小补丁生成、校验与上游 PR 打包** | `src/doc_drift/patcher.py`<br>`scripts/doc_drift_replay.py` | `trace_live_drift_origin` 追溯 HEAD 悬空路径的改名/删除提交；`generate_mechanical_patch` 为 100% 确定的路径/符号重命名生成 0-LLM 最小 unified diff（支持相对 Markdown 链接重写，并规避通用文件名与历史警告行误改）；`generate_verified_patches` 混合路由（机械优先 + 有界 LLM 兜底）并逐项执行 hunk 范围校验与只读 `git apply --check`；`write_upstream_pr_bundle` 输出 `doc-drift-fix.patch` + 带证据表的 `PR_BODY.md`。 |

---

## 2. 外部真实开源仓 20-PR 离线回放对比

复现命令：
```bash
.venv/bin/python scripts/doc_drift_replay.py <repo_path> --limit 20 --trace-live --emit-pr-bundle <out_dir>
```

| 仓库 | 规模（源码 / 文档） | `repo_map` 紧凑 tokens | `doc_index` 引用数 | 0-LLM 退出率（近 20 PR） | 基线均耗 tokens/PR（全量 diff + 全量文档） | 新架构均耗 tokens/PR | Token 降幅 | 回放命中与误报表现 |
|---|---|---:|---:|---:|---:|---:|---:|---|
| **`sgl-project/sglang-omni`**（`6c3023bf7e09`） | 2,958 源码 / 252 文档（1.07M doc tokens） | **1,799**（2,769 模块） | 11,751 | **20/20 (100%)** | 1,079,642.2 | **0.0** | **-100%** | 0 误报；HEAD 实时扫描捕获 **1 处可直接提上游 PR 的真实断链**（见 §3） |
| **`PierreJanineh/TechDebtMCP`**（`33a96690bd16`） | 100 源码 / 38 文档（68.5k doc tokens） | **1,105**（50 模块） | 517 | **20/20 (100%)**（扩测 40 commits 同为 0 误报） | 72,883.2 | **0.0** | **-100%** | 0 误报（准确识别 #234 工具重命名与 #243 插件目录迁移均已同步更新文档） |
| **`ai-pr-review`**（本仓 `de3d2dfe`） | 210 源码 / 52 文档（204k doc tokens） | **1,800**（184 模块） | 2,076 | **19/20 (95%)** | 286,477.5 | **115.0** | **-99.96%** | 命中 `ea66e38d` 遗留的 **6 处真实断链**（`HARNESS.md:61`、`evaluation-protocol.md:78,82` 等）；两次大重构 `2ff1d08d`/`6fd48fe2` 均为 **0 误报** |

---

## 3. 真实开源仓上游 PR 级文档漂移捕获验证（`sgl-project/sglang-omni` @ `6c3023bf7e09`）

在 `sgl-project/sglang-omni` 的 `HEAD` 上，引擎自动锁定并生成了 **1 处 100% 确定、可直接提交上游的最小文档补丁**（且已通过 `git apply --check`）：

- **受影响文档位置**：`docs/cookbook/fun_asr.md:64`（章节 `### Ascend NPU`）
- **漂移事实**：全仓其余 22 份 cookbook 与 `scripts/docs_review/memory.md` 均已将 Ascend NPU 安装指南路径更新为 `docs/other_platforms/installation_npu.md`，唯独 `docs/cookbook/fun_asr.md:64` 仍指向不存在的 `../get_started/installation_npu.md`。
- **生成的最小补丁（0 LLM token，`git apply --check` 通过）**：

```diff
--- a/docs/cookbook/fun_asr.md
+++ b/docs/cookbook/fun_asr.md
@@ -61,7 +61,7 @@
 
 ### Ascend NPU
 
-Prepare the runtime using the [NPU installation guide](../get_started/installation_npu.md). The NPU example uses a pipeline configuration to collect the recommended NPU settings in one reusable launch command.
+Prepare the runtime using the [NPU installation guide](../other_platforms/installation_npu.md). The NPU example uses a pipeline configuration to collect the recommended NPU settings in one reusable launch command.
 
 ```bash
 # Recommended: use the model path from the config file
```

同时，针对历史警告行（`scripts/docs_review/memory.md:41` 明确写明 old paths are broken）与通用文件名（`sglang_omni/vendor/nemotron3_5_asr/UPSTREAM.md:56` 的 `cache.py`），Phase 3 安全门禁正确跳过自动替换，确保自动生成的上游补丁集保持 **1/1 = 100% 精确率**。

---

## 4. 自动化测试验证

- `tests/test_doc_drift.py`：**9 passed**（覆盖增量 `repo_map`/`doc_index`、持久化、机械漂移定位、0-LLM 退出、迁移说明与重导出防误报、Phase 3 机械补丁 + `git apply --check` + PR 包导出、相对链接重写、通用文件名与历史警告行防误改、混合 LLM 兜底校验）。
- 仓库门禁：`pytest (full suite)`、`criteria gate`、`interface audit`、`criteria holdout` 全绿。
