# agent-loop

可設定的通用多 Agent 工作流工具（v0.2）。
支援最簡 **2 角色 Review ↔ Fix**，也支援在設定檔自由定義 **任意 N 個角色**、**多視角平行並審**、**確定性測試驗證閘門**與**人工確認閘門（Human Gate）**，適用於任何 Git 專案。

```text
[Review（單人或多人平行並審 / 唯讀）]
       │  合併成統一編號 JSON + Markdown 報告
       ├── APPROVE ───────────────────────▶ 下一階段 / 完成
       ▼ CHANGES_REQUESTED
[Fix（延續 Session / 可寫入）]
       │  只修 Blocker / Major（或人挑的編號）
       ▼
[Verify Gate（直接跑測試 / typecheck）]
       ├── FAIL ──▶ 直接退回 Fix（不浪費 Reviewer Token）
       ▼ PASS
[Re-review] ──▶ 達上限自動熔斷 (BLOCKED) 交人裁決
```

---

## 1. 一次安裝（全機共用）

純 Python 3.10+ 零外部依賴，裝一次就能在任何專案直接使用：

```sh
# 1. 全域可編輯安裝（引擎更新後所有專案立即同步生效）
uv tool install -e /Users/cheng/personal/work/project/agent-loop

# 2. 建立全域預設設定（~/.config/agent-loop/config.yaml）
agent-loop config --init-global

# 3. （選用）安裝 Antigravity 全域 Skill，任何專案對話都能直接呼叫
agent-loop install-skill

# 4. 檢查本機 CLI 與設定是否就緒
agent-loop check
```

---

## 2. 其他專案／新專案怎麼採用？

| 採用方式 | 做法 | 適用情境 |
| :--- | :--- | :--- |
| **零設定直接跑** | 不加任何檔案，直接 `agent-loop run` | 剛開的新專案、臨時想審舊專案（自動偵測主分支與測試指令，紀錄存本機不弄髒 repo） |
| **標準 2 角色設定** | `agent-loop init` 產生 `.agent-loop.yaml` | 需要自訂測試指令、風險校準、模型或專屬 Rubric 的專案 |
| **多視角平行並審** | `agent-loop init --preset multi-review` | 一鍵建立「程式＋資安＋UX」3 Reviewer 平行並審 → Fixer 修正 |
| **私人隱形設定** | `agent-loop init --local` | 公開 repo 或團隊專案，設定存 `~/.config/agent-loop/projects/<repo>.yaml`，不進版控 |
| **完整規格流** | `agent-loop init --preset full-spec` | 大型新專案，自動建立 `docs/tasks/` 規格流程 |

---

## 3. 常用指令

```sh
# 執行設定好的流程（沒寫 pipeline 時預設跑 2 角色 Review <-> Fix）
agent-loop run

# 兩段式（先審 → 你挑編號 → 只修核准項目並複審；同樣支援多 Reviewer 並審）
agent-loop review
agent-loop fix --only 1,2,4
agent-loop fix --skip 3 --no-rereview

# 在多階段 pipeline 遇到 Human Gate 暫停後繼續執行
agent-loop resume

# 指定審查範圍或內建 Rubric（code-review / security / pdm-ux / spec-review）
agent-loop run --mode scope --paths src/ui --rubric pdm-ux

# 查看目前專案「4 層合併後的最終設定」、角色與 pipeline
agent-loop config --show
```

---

## 4. 專案設定檔範例（`.agent-loop.yaml`）

設定採 **4 層覆寫**：`內建預設` → `全域 config.yaml` → `專案 .agent-loop.yaml`（＋私人覆寫）→ `CLI 參數`。

### 範例 A：最簡 2 角色（向下相容 v0.1）
```yaml
project:
  base_branch: main
  risk_profile: "單人開源靜態網站，不對高併發情境開 Blocker"
verify_commands:
  - npm run typecheck
  - npm test
roles:
  reviewer:
    rubric: code-review
```

### 範例 B：任意 N 角色 ＋ 平行並審 ＋ 人工閘門（v0.2）
```yaml
verify_commands: [npm run typecheck, npm test]

roles:
  architect:
    adapter: claude-cli
    model: opus
    prompt_file: agents/roles/architect.md
  code_reviewer:
    adapter: codex-cli
    model: gpt-6.2-sol
    read_only: true
    rubric: code-review
  security_reviewer:
    adapter: claude-cli
    model: sonnet
    read_only: true
    rubric: security
  ux_reviewer:
    adapter: codex-cli
    model: gpt-6.2-sol
    effort: low
    read_only: true
    rubric: pdm-ux
  fixer:
    adapter: claude-cli
    model: sonnet
    resume_session: true

pipeline:
  - run: architect                                              # 單角色階段
  - gate: "確認規格無誤後執行 agent-loop resume 繼續"              # 人工確認閘門
  - name: multi-review
    type: review_loop
    reviewers: [code_reviewer, security_reviewer, ux_reviewer]  # 平行並審，合併 findings
    fixer: fixer
    verify: true
    max_rounds: 2
```

---

## 5. 內建能力一覽

- **Adapter**：`codex-cli`、`claude-cli`、`gemini-cli`、`antigravity-conv`（支援 429 額度自動切換 Fallback）。
- **內建 Rubric**：`code-review`、`security`、`pdm-ux`、`spec-review`，也支援指向任意自訂 `.md`。
- **Stage 類型**：`run`（單角色執行）、`review_loop`（單人或多人平行並審＋修正＋驗證＋熔斷）、`verify`（獨立驗證）、`gate`（人工暫停，以 `agent-loop resume` 續跑）。
- **測試本專案**：`PYTHONPATH=src python3 -m unittest discover -s tests`
