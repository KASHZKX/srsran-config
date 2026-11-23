# 兩階段 Slice benchmark 設置

**一般操作請先看 [QUICKSTART.zh-TW.md](QUICKSTART.zh-TW.md)。**
Server 的 `serve` 與 RAN 的 `console` 提供服務、手動啟動 RAN、iperf 準備、容量校準、單輪、矩陣清單、結果判讀與清理。
Core 由操作者重啟；RAN 僅在操作者選 1 時啟動六元件，順序 cp → up → du → ue → ue2 → gnu。
選 2 準備不產生流量；選 3／4 才開始量測，且不會自動啟動 RAN 或切換政策。
原本 `setup/start/run/stop/collect/cleanup` 保留為進階逐步介面。
TCP 校準容量後，第一階段負載倍率採 **0、0.25、0.5C**，四政策共用相同絕對速率。

入口：`python3 tools/slice-benchmark --help`。完整逐 VM 操作見
[RUNBOOK.zh-TW.md](RUNBOOK.zh-TW.md)。

此版本交付實驗前置環境、獨立 A/B/C/D DU 配置、128-byte UDP 探測、
固定頻率唯讀 HTTP 探測、每秒本機資源／chrony 觀測、程序生命週期、
單一條件與區組隨機矩陣清單。它不修改路由、防火牆或系統時鐘；
不隱藏啟動 Core、重啟 radio、派送配送或校準負載的動作。

`setup` 保存原狀並驗證；`start` 啟動本角色服務與觀測；`run` 在 RAN
執行第一階段、在 Server 執行第二階段 status probe；`stop` 停本輪程序；
`collect` 封存本機原始檔；`cleanup` 冪等停止本輪程序並保留結果。
四政策切換、Camera 負載及相同配送由操作者依手冊操作。

單向延遲欄位為 **uncorrected、未認證**。目前不自動輸出有效單向結論，
需配對兩端完整時鐘紀錄、檢查跳時及 1ms 誤差門檻。報告可分析既有封存檔；
輪次信賴區間需足夠且相容的獨立輪次。正式全矩陣實驗仍由操作者逐筆執行。
