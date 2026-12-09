# agent-loop

可設定的通用多 Agent **Review ↔ Fix** 工作流工具。
讓一個 Agent 獨立審查（Read-Only），另一個 Agent 負責修正，中間夾帶**自動化測試驗證閘門**與**熔斷上限**，適用於任何 Git 專案。

```text
[1. Review (獨立上下文 / 唯讀)]
       │  輸出結構化 JSON + Markdown 報告
       ├── APPROVE ───────────────────────▶ 完成
       ▼ CHANGES_REQUESTED
[2. Fix (延續 Session / 可寫入)]
       │  只修 Blocker / Major（或人挑的編號）
       ▼
[3. Verify Gate (直接跑測試 / typecheck)]
       ├── FAIL ──▶ 直接退回 Fix（不浪費 Reviewer Token）
       ▼ PASS
[4. Re-review] ──▶ 達上限自動熔斷 (BLOCKED) 交人裁決
```

---

## 1. 一次安裝（全機共用）

本工具為**純 Python 3.10+ 零外部依賴**，裝一次就能在任何專案直接使用：

```sh
# 1. 全域可編輯安裝（修改引擎後所有專案立即生效）
uv tool install -e /Users/cheng/personal/work/project/agent-loop

# 2. 建立全域預設設定（~/.config/agent-loop/config.yaml）
agent-loop config --init-global

# 3. （選用）安裝 Antigravity 全域 Skill，任何專案對話都能直接呼叫
agent-loop install-skill

# 4. 檢查本機 CLI 是否就緒
agent-loop check
```

---

## 2. 其他專案／新專案怎麼採用？

| 採用方式 | 做法 | 適用情境 |
| :--- | :--- | :--- |
| **零設定直接跑** | 不加任何檔案，直接 `agent-loop run` | 剛開的新專案、臨時想審舊專案（自動偵測主分支與測試指令，紀錄存本機不弄髒 repo） |
| **專案專屬設定** | 跑一次 `agent-loop init` 產生 `.agent-loop.yaml` | 需要自訂測試指令、風險校準、模型或專屬 Rubric 的專案 |
| **私人隱形設定** | 跑 `agent-loop init --local` | 公開 repo 或團隊專案，設定存 `~/.config/agent-loop/projects/<repo>.yaml`，不進版控 |
| **完整規格流** | 跑 `agent-loop init --preset full-spec` | 大型新專案，自動建立 `docs/tasks/` 規格流程 |

---

## 3. 常用指令

```sh
# 全自動跑 Review -> Fix -> Verify -> Re-review（預設審 git diff）
agent-loop run

# 兩段式（先審 → 你挑編號 → 只修核准項目並複審）
agent-loop review
agent-loop fix --only 1,2,4
agent-loop fix --skip 3 --no-rereview

# 指定審查範圍或內建 Rubric（code-review / security / pdm-ux / spec-review）
agent-loop run --mode scope --paths src/ui --rubric pdm-ux

# 臨時切換 Reviewer / Fixer 組合或先看會跑什麼指令
agent-loop run --reviewer claude-cli --fixer codex-cli --dry-run

# 查看目前專案「4 層合併後的最終設定」與來源
agent-loop config --show
```

---

## 4. 每個專案的設定檔長什麼樣？

設定採 **4 層由低到高覆寫**：`內建預設` → `全域 config.yaml` → `專案 .agent-loop.yaml`（＋私人覆寫）→ `CLI 參數`。
專案裡**只需寫跟全域不一樣的地方**：

```yaml
# <repo>/.agent-loop.yaml
project:
  base_branch: main
  context_files: [CLAUDE.md, docs/HANDOFF.md]
  risk_profile: "單人開源靜態網站，不對高併發情境開 Blocker"

verify_commands:
  - npm run typecheck
  - npm test

roles:
  reviewer:
    adapter: codex-cli          # 支援: codex-cli | claude-cli | gemini-cli | antigravity-conv
    model: gpt-6.2-sol
    rubric: code-review         # 內建名稱，或填專案自訂 .md 路徑
  fixer:
    adapter: claude-cli
    model: sonnet
    allowed_tools: [Read, Write, Edit, MultiEdit, Glob, Grep, "Bash(npm *)", "Bash(node *)"]

loop:
  max_review_rounds: 2
  max_verify_retries: 2
```

---

## 5. 內建能力一覽

- **Adapter**：`codex-cli`、`claude-cli`、`gemini-cli`、`antigravity-conv`（同時支援 429 額度滿載自動切換 Fallback）。
- **內建 Rubric**：`code-review`、`security`、`pdm-ux`、`spec-review`，也支援指向任意自訂 `.md`。
- **歷史不覆寫**：每輪產出獨立保存於 `runs/<run-id>/round-01-review.md`、`round-01-verify-attempt-1.log`、`round-02-review.md`。
- **測試本專案**：`PYTHONPATH=src python3 -m unittest discover -s tests`
