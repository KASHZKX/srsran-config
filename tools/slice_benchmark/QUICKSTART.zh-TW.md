# 第一階段：由你重啟 Core／RAN，準備後再決定開始測量

你繼續使用 CMD SSH。Core 的啟動／重啟依原本 free5GC 流程手動操作；工具不呼叫 Core 重啟。
RAN 只在你選 **1** 時啟動六元件；選 **2** 準備；選 **3／4** 才產生測試流量。
校準、單輪與矩陣不會自行啟動 RAN 或切換政策。所有 sudo 都由你執行。

## 現在的下一步

1. 若舊 RAN 還在執行，先結束舊入口（選 0／Ctrl+C）；原來六個手動終端則各自結束。
2. 由你手動重啟 Core，確認 free5GC 正常。
3. Server 保持下列服務；RAN 開選單，選 **1 → A**，等待雙 UE IP 顯示。
4. RAN 選 **2** 準備 iperf。到這一步仍未開始 iperf client 或探測流量。
5. 準備好才選 **3** 校準 A；若只先確認路徑，可選 **4 → A → ul → 0 → 1** 做10秒演練。

Server（一般使用者，不加 sudo）：

```bash
cd ~/rmf_ws/src/rmf_demos
python3 tools/slice-benchmark serve
```

保持此終端開啟。它啟動兩個 echo、JSON 格式 iperf3 server 與本機觀測，等待你從 RAN 開始測量。
iperf3 server 本身不主動產生負載。已有 serve 時沿用，不另開第二份。
整批結束後 Ctrl+C，會停止自有服務並保存封存檔。

Core（你完成 Core 啟動後，用一般使用者執行觀測）：

```bash
cd ~/thesis-free5gc-helm
python3 tools/slice-benchmark observe
```

若你重建 Core、UPF pod 已換新，先 Ctrl+C 保存舊觀測，再重跑 observe，選取新的 Ready UPF1。
observe 只觀測，不會重啟 free5GC。Core 的實際重啟命令沿用你原來的部署方式。

User（第一階段保持觀測，不啟動 Gazebo／RMF）：

```bash
cd ~/rmf_ws/src/rmf_demos
python3 tools/slice-benchmark observe
```

RAN（sudo 由你操作）：

```bash
cd ~/srsran-config
sudo python3 tools/slice-benchmark console
```

## 選單

| 選項 | 行為 |
|---|---|
| 1 | 由你選 A/B/C/D，啟動／重啟 RAN 六元件；順序 cp → up → du → ue → ue2 → gnu |
| 2 | 檢查本機工具、六元件、雙 UE PDU 與 TUN 路徑；記錄當次 UE IP，不啟動 iperf client、不探測 Server |
| 3 | 明確開始 A 容量校準；UL、DL 各3次60秒 TCP，約6分鐘 |
| 4 | 明確開始單輪；選政策、UL/DL、負載與10秒演練／300秒正式模式 |
| 5 | 只產生完整區組隨機矩陣清單，不自動執行；預設120條件 |
| 6 | 顯示最近一次中文分析或校準結果及檔案位置 |
| 0 | 結束，停止本入口建立的 RAN；保留日誌 |

每次重啟 RAN／UE IP 改變後，要重新選 2；選 3／4 會拒絕過期的準備紀錄。
選錯政策時，量測會提示你自行重啟 Core／RAN，不會代為切換。
若未改無線／UE／路徑配置，四政策沿用同一組 A 校準容量；單純換政策、UE IP 改變不會要求重新校準。

本入口呼叫既有 `multi-ue/Makefile` 與 UE launcher，未新增路由／防火牆規則腳本。
GNU Radio 仍以原本 ubuntu 身分執行，其餘元件使用你啟動選單時的權限。
停止順序為 ue2 → ue → gnu → du → up → cp，讓 UE 結束時 GNU Radio 仍在執行。
手動啟動而無本入口 PID/start-time 紀錄的程序，不會被本入口停止。

若 RAN 啟動失敗，保留各元件 console 與日誌，另存只含註冊／PDU 狀態的 `startup-diagnostics.json`。
本次曾觀察到 SMF 在刪除舊 PFCP session 時發生 nil pointer panic，造成 PDU 未建立。
這是另行處理的 free5GC 問題；本次流程修改不代表修復 SMF，也不會自動重試或重啟 Core。

## 校準與矩陣

校準取接收端每秒資料，排除前後各5秒，取5–55秒穩定區間中位數，再取三輪中位數。
UL 使用 Server receiver，DL 使用 RAN receiver；失敗不覆蓋上一份成功校準。
四政策共用 C_UL/C_DL，0／0.25／0.5C 轉成同組絕對 bitrate。
例如 C_UL=3.147799 Mbps，UL 三種負載約為 0、0.787、1.574 Mbps。
0.25C 與 0.5C 是相對 TCP 校準容量的倍率；每輪仍需檢查 UDP 實收速率與逾時。
本次只更新倍率，不需要因倍率變更而重新校準。已開啟的選單在下次啟動時讀取新版；選 0／Ctrl+C 會停止該入口管理的 RAN，請在本輪結束後操作。

選 5 建立清單後，主選單顯示下一筆條件。由你完成相應 Core／RAN 重啟、選 2 準備，
再選 **4 → 條件來源 2（矩陣下一筆）→ 1 開始**；一次只執行一筆，結束即回選單。
此模式記錄矩陣 ID、區組、條件編號，便於後續配對分析；中斷不會標記完成。
重新校準後需建立新清單，避免同一矩陣混用不同絕對負載。
舊的 0／0.5／0.9／1.2C 清單請選 5 重新產生；舊清單與實驗結果保留，不會改寫。
預設120條件（4政策×2方向×3負載×5區組），純暖機／量測／冷卻至少12小時，另加人工重啟與等待時間。

## 結果怎麼讀

每輪使用新 run ID，結束自動停止本輪觀測／負載、封存並顯示中文摘要，不重用舊 run 目錄。
先看回覆、5秒逾時、連線失敗及排程未送，再看 RTT 中位數、p95、最大值和超標比例。
p95 只描述有效回覆；失敗另列，不能忽略。超標比例分母含實際送出的失敗樣本。
再檢查 eMBB 實收速率、UDP loss/jitter，不能只憑 URLLC RTT 宣稱政策較好。
門檻是分析用途；單向延遲維持未認證，目前使用 RTT。

結果位置會列在終端，位於 `/var/tmp/slice-benchmark/exports/`，含：

- `report.txt`：中文摘要；選 6 可重新顯示。
- `report.html`：表格與中文說明。
- `summary.json`：統計資料。
- `.tar.gz`：原始探測資料、manifest、快照與日誌。

RAN 匯出報告與封存檔由原使用者讀取，無須手動 chown。Windows CMD 可取回 HTML：

```text
scp ran:/var/tmp/slice-benchmark/exports/實際輪次-report/report.html .
```

既有結果也能重新分析，例如：

```bash
python3 tools/slice-benchmark report --archive /var/tmp/sb-lowload-002-ran.tar.gz
```

合併比較用 `report --archive` 接多個 RAN 封存檔；同方向、同絕對負載、同配置的輪次才一起比較。
報告列 B−A、D−C、C−A、D−B 與交互作用。至少5個獨立輪次／完整配對區組才輸出輪次 bootstrap 95%區間。
配對包含配置 fingerprint 與 matrix ID；單輪與無配置識別的舊資料僅作描述。

Core/User/Server 各維持連續 observation session。RAN manifest 記錄獨立 run ID 與時間，
Server echo 含 run token；資源觀測依時間與時鐘品質對應。請保留各台整批封存檔。

這次修改以程式測試確認啟動順序與人工操作界線；實際 sudo RAN 啟動及雙 UE 註冊仍由你執行確認。
第二階段仍沿用現有 Office HTTP／Camera／配送流程；切換 UE 後，按既有流程確認應用分流。
