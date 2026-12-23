# Change log

## 0.30.1 - 2026-12-23

- 修正公開 PyPI 來源驗收案例的固定需求檔斷言，將明確的 index URL 納入檢查。本版不改變審查行為。

## 0.30.0

- 新請求採用 review-agent/v6，首批 step 查詢固定公開套件版本，支援檔案與新用法補查。離線、私有、本機與來源不明套件不對外查詢。
- 網路查核要求本次原生搜尋事件與官方原文，報告、收據和狀態摘要保留證據。缺少搜尋或還原版本依據時保留待確認。v1–v5 續作沿用原規則。

## 0.29.1 - 2026-12-19

- 擴充隔離式審查品質案例與 acceptance matrix，補上品質評分、CI lint 及 release provenance 契約的自動檢查。
- 清理 helper 的 Ruff 診斷，保留動態模組載入方式與既有執行行為。
- 移除已退役的本機驗收紀錄，並忽略測試暫存目錄。本版不改變已發布 Skill 的審查行為。

詳見[版本說明](docs/releases/v0.29.1.md)。

## 0.29.0 - 2026-12-17

- 將 Git pack 串流到快照所在目錄，在目標庫建立索引並核對校驗值。支援冷快取的跨磁碟擷取，保留既有快取與獨立快照格式。
- 新工作階段的 `check` 以預存差異範圍核對問題引用。混合編碼搜尋區分可靠命中、可排除的檔案數與已知解碼缺口。
- NuGet 查核列出固定 CI、來源與鎖定檔，合併重複的版本查核及報告說明，保留每項候選的判斷與連結。
- 區分 Git ownership、檢視參數與工作階段終止。批次頁面明示下一個操作，並補充分級及反證範例。

詳見[版本說明](docs/releases/v0.29.0.md)。

## 0.28.0 - 2026-12-15

- 補齊純編碼變更、混合鎖定檔差異及 Go 生效版本查核。修正 v4 搜尋重播、重複引用、跨 Repo 行段與歷次比較識別。按大小分批擷取，修正中文含空格檔名的區段讀取。
- 新請求採 v5，依固定差異行檢查讀取範圍，補足 UTF-16、刪除與中文或空白路徑。重用單輪文字顯示結果，保留發布重驗。
- 支援業務行為對照、跨 Repo 影響、更多鎖定檔、發布摘要與 `--compare-with`。一般改稿及整批替換都會檢查套件引用，`check` 提早提示重複問題。

- 修正補丁文字遭誤省略、批次搜尋重驗、二進位誤判與 CR 行號偏移。乾淨合併改依目標分支到預覽的實際變更驗證問題，分開處理複製來源與目的檔。
- 本機套件行為證據須能無失真讀取。v2 收據允許清空人工核對內容並保留標記。
- 支援 `--no-fetch` 本機審查。新增 v4 變更證據、重現紀錄與離線套件行為檢查。
- 統一搜尋與來源的文字解碼和敏感資料遮蔽，修正 UTF-16 證據行號及未知編碼的指示讀取。
- 發布收據改用 v2 固定人工區界線，保留舊版讀取。CI 核對正式 ZIP 內容與 Git 追蹤清單。
- 新增原子替換問題清單、Windows 路徑長度提示及多 Repo 診斷索引。詳見[版本說明](docs/releases/v0.28.0.md)。

## 0.27.4 - 2026-12-12

- 修正 Windows 深層路徑下的固定 pack 證據驗證、審查暫存與擁有快取清理，保留原有竄改偵測、目錄所有權與越界檢查。
- 隔離繼承的 Git 儲存庫、暫存區、物件目錄及歷史覆寫設定，確保審查與固定快照使用選定 Repo 的歷史。
- 更新舊版報告回歸：未知的快照格式保留給原 helper，已識別但損毀的證據仍視為致命錯誤並清理。

## 0.26.1 - 2026-11-25

- 修正 Windows 取得 Git 共用鎖時的檔案共用衝突。審查診斷會保存失敗階段、鎖路徑與底層錯碼。

## 0.26.0 - 2026-11-25

- 首輪審查可讀取已驗證的差異區段與上下文，並可沿固定來源繼續查證。
- 新增 `paging-apply`，可確認分頁回應並儲存後續請求和 checkpoint 進度。
- 改善同一審查請求的中斷恢復，涵蓋啟動、證據寫入、報告發布與取消清理。
- `check` 顯示發布就緒狀態及欠缺的證據。分頁回應保留接續指引，待人工確認項保留在報告與收據。

## 0.24.1 - 2026-11-19

- 移除 Git 審查上下文與報告產生器中沒有呼叫者的輔助程式。

## 0.24.0 - 2026-11-18

- 報告新增完整性／適用版本／摘要與檢查紀錄，問題編號導航、兩筆核心證據及其餘收合，保留完整工程事實與人工核對區。
- 大型 step 回傳可直接使用的 paging_requests_file；投影共用正文並按檔索引 patch，原 artifact 與舊續讀相容。
- author schema 提供巢狀欄位型別及陣列序列化範例；審查指引補上反證與業務金額來源核對。
- 單 Repo 草稿誤填跨 Repo 影響鏈時，check／author 提前回傳可修正診斷；finish 保留同一 request 修稿，來源損毀仍終止。
- 遮罩保留正常連線參數／讀取呼叫，修正 Bearer、Basic、認證建構式與 setter 的漏遮，並保留跨行認證的完整分類資訊。
- 安裝包新增可由 binding 認證的 capabilities.json；啟動收據另保存能力描述 hash。
- 重播新增顯式 presentation 比較模式，保留 strict 預設與歷史基準。


## 0.23.0 - 2026-11-15

- 新增明確確認的分頁狀態與批次去重、blocked 修復項、checkpoint revision／中斷恢復、完整分頁 artifact 引用、純讀 operation schema 與子命令幫助。保留舊陣列 view、固定來源及首次發布完整驗證。
- 修正 runtime 所有權建立中的啟動預檢競態，新增驗證活動累積計時。分頁與恢復回歸、五組 helper 配對及選定模型品質情境的證據見[驗證紀錄](https://github.com/dennis8499/MergeReviewer/blob/c4f961ee608e97fc725f7eda2dc66ae2fe960759/docs/validation/review-efficiency-20261115.md)；量測不代表整體模型審查加速。

- Output Style 改為使用者明確要求或選取時才載入；一般審查沿用原報告風格，保留報告結構、固定證據與人工核對契約。

## 0.22.0

修正跨 Repo 搜尋預抓範圍，新增原子 compact 保存與原生 checkpoint、便宜狀態摘要及相同 blob 回應共用。首次發布保留完整證據驗證。

## 0.20.6 — 2026-11-04

- Prune managed reviewer/network runtime directories during Repo discovery while preserving declared roots, sibling Repos and actionable scope errors.
- Anchor deleted/replaced symbols in surviving files to actual comparison-left removed lines without weakening final-content coverage.
- Share contract and coverage impact-root location rules between zero-Git diagnostics and final validation.
- Expose throttled Repo/contract/search validation counters, prefetch activity and update times through existing status responses, including integrity rechecks and published retries.
- Add breaking-deletion and compatible-deletion controls to the existing three-model acceptance matrix; model/provider runs and independent semantic audits remain separate from helper tests.

## 0.20.5 — 2026-11-03

- Use output-directory sibling files for report staging, and exercise the same atomic publication path during preflight. Retain frozen session evidence for recoverable output failures so finish can retry without recapture; preserve low-level CLI cleanup defaults.
- Share Repo disposition and line-interval rules between cheap diagnostics and publication. Report independent compact authoring errors with exact pointers and completed-read guidance.
- Keep omitted strings, nested collections and dictionary fields incomplete with reachable continuations. Add bounded, read-only batched artifact views and actionable summary status.
- Identify installed helper content, skill version and Python version in capabilities and captured session records. Add sanitized workflow regressions derived from actual execution failures.
- Paired helper interaction replay reduces 24 tool round trips to 7 while preserving fixed evidence, findings, gaps and one full validation. This limited replay does not establish model-review performance or semantic quality; see [release notes](docs/releases/v0.20.5.md).

## 0.20.4 — 2026-11-01

- Preflight review operations before evidence reads; cache verified line counts against fixed blob identities and avoid expensive snapshot rechecks for deterministic authoring errors. Full publication validation remains mandatory.
- Add scoped, read-only artifact continuation, compact draft negotiation, consistent parent final-source diagnostics, and comparison-left anchors for deleted symbols.
- Decode CP950/UTF-16 text, report binary metadata, mask sensitive values in displayed evidence, and continue reading around binary files.
- Reduce local Git subprocesses for merge history and capture only necessary, change-overlapping parent views; add per-phase Git, retry, paging, lock-wait, and finish-attempt metrics.
- Keep Git Server fetch and reuse policy unchanged; current logs do not justify increasing network concurrency or sync TTL.
- Paired performance thresholds, complete model-review timing, and Git transport request counts remain unverified; see [release notes](docs/releases/v0.20.4.md).

## 0.20.3 — 2026-10-30

- Synchronize current installation guidance, release ZIP and version examples, report-layout compatibility notes, and snapshot preflight documentation with the implementation. Preserve dated release and acceptance records as historical snapshots.

## 0.20.2 — 2026-10-29

- Reduce repeated Git work during fixed-source review with batched reads and reusable verified search results; finish still independently validates its evidence.
- Keep selected Repo ancestor no-op coverage independent from unavailable peer Repos while leaving the overall review incomplete when workspace evidence is missing.
- Validate discovered Repo roots and supported Git object formats (`sha1` or `sha256`) before branch fetch and snapshot capture, then initialize each evidence snapshot with the validated format.
- Run release validation and build the canonical package on Windows with Python 3.10 and 3.14; remove obsolete Megin receipt references.
- Synthetic helper measurements do not establish full model review speed or semantic quality; see [release notes](docs/releases/v0.20.2.md) for the remaining acceptance limits.

## 0.19.0 — 2026-10-23

- Publish the cumulative 0.18.0/0.19.0 changes with the explicitly accepted model-quality and performance limitations documented in [release notes](docs/releases/v0.19.0.md). The original acceptance result remains failed; release CI is a separate required gate.

- Add optional v3 `boundary-contracts/v1`: review repo-local use/output paths explicitly and search exported child contracts across peers. Legacy contexts retain their original matrix obligations.
- Require local exact-symbol searches, fixed boundary evidence, registered workspace descendants and connected impact anchors. Unresolved boundary judgments remain incomplete.
- Reuse immutable searches across ordered steps with context/source/tree/options keys and checksum-checked transport files; finish independently replays the ledger from frozen Git objects.
- Add zero-Git `check` and status diagnostics with stable error codes, JSON pointers, boundary/search gaps and `evidence_verified=false`.
- Diagnose reviewed impact nodes without valid evidence for their own fixed Repo/source/path before publication; additional cross-source evidence remains allowed.
- Keep missing, unreadable or malformed editable operations/draft files recoverable with exit 3 while independently rejecting damaged owned capture evidence as terminal.
- Verify publication receipts against the fixed report body on status/retry while permitting only marked human-confirmation edits. Keep publication recoverable after cleanup or completion-callback failure.
- Persist the same validation's redacted semantic review outcome before linking the report; published status/check retain incomplete coverage and pending confirmations after cleanup. Older publications without an outcome remain unknown rather than reporting a false complete review.
- Disclose detailed contract examples and result fields when needed. Automated tests do not constitute model-quality or performance acceptance.

## 0.18.0 — 2026-10-22 (local candidate)

- Add request-ID start/step/finish/status/cancel orchestration over the existing helpers, with owned evidence outside source Repos and permission preflight before transport.
- Share in-flight precise fetches and completed receipts for 300 seconds without sliding expiry; keep 30-second failure cooldown, explicit refresh, private refs and credential/remote invalidation.
- Reuse verified immutable peer packs with two local packing slots and a 2-GiB LRU; copy independent evidence into every session.
- Capture coordinated peers directly at their pinned commits without redundant worktree/index scans; later local HEAD changes affect only new requests.
- Batch ordered reads, contract registration and searches with one manifest commit, durable prefix checkpoints, operation-ID replay and bounded 24-KiB output with complete artifacts.
- Prepare honest unreviewed drafts, retain repairable JSON/field errors, and save publication before cleanup. Retry returns the existing report.
- Render the workbench's five H2 sections directly for engineering-review drafts; preserve legacy CLI, v3 and exit 0/2/3 compatibility.
- Record helper phase durations separately. Local helper validation and model-quality acceptance are documented independently.

## 0.17.0 — 2026-10-21

- Unify the Traditional Chinese merge review report layout while preserving validated findings, evidence and editable confirmations.
- Record Git fetch attempt/success and requested/synced branch counts separately; branch entries do not represent HTTP request counts.
- Keep one capture owner per review request, share frozen evidence with delegates, and repair drafts in the retained context without automatic recapture after terminal failures.
- Treat a complete ancestor no-op merge as empty required coverage while retaining snapshots, raw patches and peer gaps.
- Seal one fixed base-to-head commit path without historical trees, and independently verify raw commit hashes and parent edges before granting ancestor exemptions in publication and retained-draft validation.
- Synchronize executable file mode in ancestor fixtures so Linux checkout observes the same committed state as Windows.
- Add inclusive line ranges for fixed reads and search-ID filtering for artifact views; preserve full-content hashes, original line numbers and the search ledger.
- Document complete contract JSON, inventory keys and raw artifact versus stdout wrapper shapes. Validation covers helper regressions; no new model-quality benchmark is claimed.

## 0.16.0 — 2026-10-20 (local candidate)

- Share a fail-closed Git network process-tree lease with GitLabWorkspace; fetch only explicit branches without submodule recursion or automatic maintenance.
- Add opt-in v2 summaries, raw batched blob reads, shared-content output and checksum-addressed search views while keeping complete fixed evidence on disk.
- Serialize manifest writers and reject stale generations; require final-version judgments for necessary merge-parent views without reviving net-zero or repaired historical changes.
- Preserve file symlink boundaries, accept UTF-8 BOM drafts/requests and canonicalize packaged text to LF while retaining binary bytes.
- Add isolated source-only quality canaries and latest-HEAD helper comparison preparation; model acceptance and performance claims require separate recorded runs.

## 0.15.0 — 2026-10-20

- Keep one Repo/base/head request and unified agent review using Codex Code Review criteria, without a runtime model preset.
- Pin all Repo SHAs before snapshot sealing; group explicit remote branch fetches once per remote and keep post-capture operations local.
- Publish one Traditional Chinese report with five common sections, additive engineering details, validated technical records and sensitive evidence omission.
- Preserve v3 drafts, all priorities, fixed citations, editable confirmations and historical reports.
- Use the GitHub JSON media type for Actions artifact downloads while preserving binary media negotiation for Release assets.

## 0.14.0 — 2026-10-16

- Seal starting versions, merge previews and applicable instructions in independent evidence repositories; later ref changes and source garbage collection do not change the captured review.
- Add optional, validated pending confirmations and editable human confirmation records while retaining confirmed findings and preventing an unconditional pass.
- Prefer an installed Output Style Skill for presentation and retain the original standalone style when absent.

## 0.13.0 — 2026-10-16

- Add compact capture summaries, ordered batch reads/searches and operation-scoped verification caches while retaining complete fixed evidence and v3 validation.
- Render each finding as problem, trigger, expected result, actual result, fixed line evidence and recommended change. Preserve complete refs in citations and omit the technical appendix.
- Require explicit line ranges for non-empty finding evidence; retain empty-file evidence and incomplete-review behavior.
- Package the native Skill for GitlabWorkSpace 0.24.4; retain the three branch-review inputs.

## 0.12.2 — 2026-10-15

- Apply the shared Concise style from the start of each task to progress messages, answers and newly created or updated documents; preserve full evidence, errors and requested explanations.

- Streamline the Skill entrypoint, load workflow references on demand and add a focused style reference; retain the v3 review/report contract.

## 0.12.1 — 2026-10-15

- Use the first 8 characters of the captured base/head branch tip commits in report filenames; retain UTC microsecond timestamps and collision protection.
- Show the selected Repo/path, input branches, resolved refs, short commits, merge direction and merge-base-to-head diff range after the conclusion; retain full SHAs in the technical appendix.
- Update report examples and verify the format through local/remote branch, divergent checkout, installed-package and BDD coverage.

## 0.12.0 — 2026-10-15

- Use native Codex Code Review criteria; separate evidence rules and concise Merge Report style.
- Require one Repo plus explicit base/head branches. Remove quick, local-change, tag/SHA, direct, multi-seed, MR and receipt entry points.
- Publish workspace context/result v3. Enable impact extension only for at least two declared Git roots; retain one selected Repo and captured candidate HEADs.
- Publish one Markdown Merge Report named `merge-review-{UTC timestamp}-{base commit}-{head commit}.md` directly in the selected Repo report directory; remove JSON report export while preserving supported findings and evidence gaps.
- Ship the Traditional Chinese usage guide, examples, troubleshooting and breaking-change migration instructions.
- Integrate with GitlabWorkSpace 0.24.0 through the native branch-review interface. Older Workspace packages pinned to MergeReviewer 0.11.0 require a full VSIX/workflow-kit upgrade rather than replacing the Skill in place.

## 0.11.0 - 2026-10-13

- Route new Group branch, quick and MR reviews through fixed-source workspace context/result v2.
- Anchor changed and propagated contracts, bind every search to relevant evidence and require alternate queries before excluding candidates.
- Keep separate index and saved-file quick coverage, source freshness, graph cycles and unresolved consumer gaps.
- Revalidate MR bindings before publication, including portable reports.
- Retain historical context/receipt verification without promoting old evidence to new cross-Repo completion.
- Bundle the MIT-licensed Tomli parser for Python 3.10 receipt/scanner compatibility and verify its source hashes before isolated receipt validation.

## 0.10.0 - 2026-10-12

- Add portable Repo/Group review with explicit auto/repo/group boundaries and independent branch/staged/uncommitted targets.
- Freeze related Repos at their own workspace versions, retain exact index/working content and support unborn Repos without a remote.
- Add fixed-source inventory/read/search helpers, auditable impact graphs, candidate dispositions and source-specific change coverage.
- Validate reachable impact gaps, evidence versions, reviewed-change anchors and live version drift before publishing Group summaries and Repo details.
- Include legacy dual-source Group quick in standalone archives; retain schema-4 quick/ref and MR contracts.

## 0.9.0 - 2026-10-12

- Retain standalone explicit-ref, local modification and native v1 receipt review.
- Use fixed ZIP metadata without compressor dependencies so release hashes are reproducible across checkout times and platforms.

## 0.8.0

- Preserve native single-Repo scope and compatibility for existing reports.

## 0.7.0

- Standalone release contains only the single-repository reviewer. Group review and GitLab MR support now arrive as a separately installed Workspace extension.
- Add an optional `workspace_extension.py` adapter hook; native argument parsing and report publishing remain unchanged when no extension is installed.

## 0.6.0

- All review modes keep evidence contexts in marked system-temporary directories. Report generation cleans the current owned context on success and failure; interrupted reviews have a verified cleanup command.
- Fixed MR Markdown keeps portable version metadata while JSON becomes optional by default.
- GitLab Workspace can pass fixed MR tasks inline as base64 JSON instead of saving a task file in the Group.
- Python helper entrypoints suppress runtime bytecode in installed Skill directories.

## 0.5.0

- Group quick review captures direct-child Repos, including worktrees and unborn repositories,
  with independent fixed index and working-tree evidence. It uses local HEAD without fetching,
  continues after individual failures, and writes atomic Group/per-Repo reports.
- Findings shared by both snapshots retain both version sources. Capture or later content drift,
  binary coverage and failed repositories remain explicit review limitations.
- `MergeReviewTask/v1` binds the actual Repo, GitLab/fork identities and exact source/current target
  SHAs. Missing commits are fetched by exact SHA without branch fallback. MR Markdown and JSON
  reports contain `MergeReviewReport/v1` metadata and a normalized body SHA-256.
- Existing single-Repo, ref and MR context/report semantics remain available.
