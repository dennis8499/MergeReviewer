# MergeReviewer 使用指南

## 安裝

需要 Python 3.10 以上、Git 和 Codex。v6 線上查核會額外使用已登入並支援 `codex --search exec --json` 的 CLI 和模型用量。查詢失敗會列待確認。合併預覽使用支援 `git merge-tree --write-tree` 的 Git。下載 [GitHub Releases](https://github.com/dennis8499/MergeReviewer/releases) 的完整 ZIP，或在原始碼根目錄封裝：

~~~powershell
$version = (Get-Content -Raw skills/merge-reviewer/VERSION).Trim()
python scripts/package_release.py --tag ("v" + $version)
~~~

將 ZIP 的 `merge-reviewer` 目錄安裝到 `$CODEX_HOME/skills`，未設定時使用 `~/.codex/skills`。GitlabWorkSpace 使用工作台安裝的完整套件與啟動綁定。

## 指定 Repo 與分支

在 GitlabWorkSpace 選取 Repo、基礎分支和比較分支，使用它產生的命令。直接在 Codex 使用：

~~~text
$merge-reviewer 審查 C:/team/OrderService 的 main 與 feature/payment
~~~

直接審查單 Repo 時，以該 Git 根目錄作為工作區。多 Repo 使用已宣告的共同資料夾或已儲存的 `.code-workspace`；候選一律從這些根目錄辨識。同名 Repo 使用完整路徑。短分支名查本機 refs，遠端分支寫作 `origin/main` 等明確名稱。比較分支可留在本機。

本次比較採共同祖先到比較分支的已提交差異，必要時另核對合併預覽與合併父版本。工作區有其他 Repo 時，以固定的本機 HEAD 查證消費端。[契約邊界](contract-boundaries.md)

## 完成與續作

報告寫到選取 Repo 的 `review-reports/`。範圍、缺口、引用與合併建議均適用於報告所列 SHA。指定 `--no-fetch` 將 Git 與套件查核維持在本機；上游證據必要而無法取得時，報告會列出待確認項。[套件版本查核](dependency-review.md)

使用 request ID 查詢、接續、重試或取消。讀取、診斷、發布與恢復的完整命令見[固定證據審查操作](session-workflow.md)。權限診斷見[確切 Repo 的 ownership 修復](review-rules.md#確切-repo-的-ownership-修復)。

## 升級

使用完整套件更換安裝內容。在途請求使用已綁定的套件與固定證據，依工作台提供的恢復入口接續。工作台的安裝清單會驗證套件版本和內容雜湊。

## 手動輔助程式

手動使用者可用 `git_review_context.py` 擷取固定 context、`review_workspace.py` 讀取證據，以及 `review_report.py` 驗證草稿與發布。各命令用 `--help` 取得參數。固定資料與結果格式見[證據契約](workspace-review.md)，配額、重試與舊請求格式見[操作與負載](runtime-controls.md)。
