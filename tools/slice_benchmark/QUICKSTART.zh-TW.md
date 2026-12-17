# 參數操作，不使用互動選單

Core 由你按既有流程手動啟動。Server 執行 `python3 tools/slice-benchmark serve no-urllc` 並保持終端開啟；省略 `no-urllc` 也可以。Core/User 不需要 observe。需要診斷時才執行 `observe --debug`。

RAN：
```bash
cd ~/srsran-config
sudo python3 tools/slice-benchmark radio A
sudo python3 tools/slice-benchmark prepare
sudo python3 tools/slice-benchmark calibrate
sudo python3 tools/slice-benchmark batch A ul
sudo python3 tools/slice-benchmark radio-stop
```

`radio A` 在背景管理六元件，雙UE就緒後返回終端；不用另開選單，也不需要為執行batch停止RAN。
`prepare` 只檢查工具、UE IP及路徑，不產生負載；`calibrate` 才執行A容量校準。
`batch A ul` 選政策 A 與 UL。輪數和倍率由 `configs/experiment.json` 的 `batch_rounds`、`batch_factors` 決定，預設為 3 輪及 0.05、0.10、0.15、0.20、0.25C。
每次預設無暖機、正式量測60秒＋只接收的冷卻30秒，合計90秒（另加程序啟停、結果計算時間）；每輪5次，約7.5分鐘。背景 iperf 覆蓋完整正式量測，包含起訖保護時間；其停止後才共同進入30秒冷卻；25Hz、150 Bytes UDP payload 探測在正式區間每台UE預期1500筆；UDP發送不受等待回覆數限制，逾時於結束後對帳判定。
四政策共用同一組 A 容量基準。校準的時間、次數和起訖裁切由 `calibration_*` 控制。
單輪用 `sudo python3 tools/slice-benchmark trial A ul 0.15`。要演練短測，先在設定檔調整 `duration_s`。
查看狀態：`sudo python3 tools/slice-benchmark radio-status`。
換政策：由你執行 `radio-stop`，完成你需要的Core操作後，再 `radio B`、`prepare`。校準簽章相容時四政策共用容量。
radio-start/stop只處理自己記錄的PID與start-time，不廣泛pkill、不重啟Core，也不修改網路規則。
批次不啟動或停止radio；錯誤、Ctrl+C或SIGTERM停止後續量測並保存結果，輸出「實驗中斷，錯誤」。
停止整個RAN請用radio-stop；只按batch的Ctrl+C會保留RAN。

## 兩個切片都加入背景流量

在 Server 將服務改為 `python3 tools/slice-benchmark serve urllc`。此模式同時啟動兩個 RTT 回音服務、eMBB 的 iperf 5201 與 URLLC 的 iperf 5202。更換模式時先在原本的 Server 終端按 Ctrl+C。

RAN 加入 `--urllc` 可啟用 UE2 的背景流。速率、開始秒數、持續時間由 `urllc_bitrate_kbps`、`urllc_start_s`、`urllc_duration_s` 決定。兩條背景流使用同一個 UL 或 DL 選擇。

```bash
sudo python3 tools/slice-benchmark trial B ul 0.15 --urllc
sudo python3 tools/slice-benchmark batch B ul --urllc
```

開始秒數從正式探測起點算起。請在主測結束前留出 iperf 建立控制連線的時間；URLLC 實際測試超出主測時，該輪會標記失敗。冷卻要等兩條 iperf 結束，期間只接收尚未返回的探測回覆。

## 正式結果

結果位於 RAN 的 `~/slice-benchmark/exports/`。每次量測會寫出 `rtt-embb.csv` 和 `rtt-urllc.csv`。三欄為 `seq,rtt_ms,urllc_overlap`，期限內無有效回覆時 RTT 填 `non`。背景流量各有一份 iperf 接收端 TXT，使用 iperf 原生欄位。

`trial` 的平均報告是 `summary.csv`。 `batch` 為每個倍率保留一份 TXT，每輪全部倍率及冷卻完成後追加一列。逐包探測和 iperf 表格放在批次目錄內各個 `round-<輪次>-<倍率>C/` 子目錄。中途失敗時保留已取得的資料，正式平均報告只寫入完整的輪次。

平均報告列兩切片的 RTT p50／p95／p99 和 eMBB 背景接收吞吐及丟包率。eMBB 0C 的背景欄填 `NaN`。加 `--urllc` 才會多出 URLLC 背景接收的兩欄。RTT 分位數只計期限內有有效回覆的封包。背景吞吐及掉包取 iperf 全流量區間的接收端總計。

不產生永久的 `radio-*`／`trial-*/ran` 目錄或tar；Radio的PCAP、日誌、逐秒metrics、pidstat及Server echo紀錄預設關閉。
少量設定與探測暫存使用 `.runtime/`、`.control-<uid>/work/`，完成或中斷後清除；容量基準、程序身分與批次進度保存在 `.control-<uid>/`。

加入 `--debug` 才保留原始資料：
```bash
sudo python3 tools/slice-benchmark radio A --debug
sudo python3 tools/slice-benchmark prepare
sudo python3 tools/slice-benchmark batch A ul --debug
# 單輪或校準也可加 --debug：trial A ul 0.25 --debug / calibrate --debug
# Server：python3 tools/slice-benchmark serve --debug
```
每個命令各自決定是否記錄：`radio --debug` 保留 Radio 日誌、PCAP 與 console；`trial`／`batch`／`calibrate --debug` 保留量測、資源與時鐘紀錄及 tar；`serve --debug` 保留 Server 日誌與 tar。只加 `batch --debug` 不會重啟 Radio 或補回先前未錄製的 PCAP。切換 Radio 記錄模式需由操作者 `radio-stop` 後重新啟動，再 `prepare`；已運行的舊程序不會自動改變。原始無線、UE、政策及網路設定不變，診斷模式不改變容量簽章。

診斷用的 `summary.json` 與既有 tar 仍可使用 `report --archive` 再分析。
```bash
python3 tools/slice-benchmark report --archive /path/to/trial-...-report/summary.json --output /path/to/analysis
```
需要完整時間戳與診斷紀錄時，執行量測前先加 `--debug`，再用 `report --rtt-csv` 分析封存。

探測封包大小與頻率分別由 `configs/experiment.json` 的 `probe_payload_bytes` 和 `probe_hz` 控制。大小是 UDP payload，請求與回覆相同。改大小後，Server 更新同一欄位並重開 `serve`，RAN 下一次量測會使用新設定。

## 正式探測：獨立收發與事後對帳

兩條探測是獨立的UDP echo流：UE1 → 192.168.56.115:22100、UE2 → 192.168.56.112:22100；eMBB背景另用UE1 → 192.168.56.115:5201的iperf3 UDP。各有獨立socket／程序，探測不使用iperf server；eMBB兩流仍共享無線及核心路徑。0C只關閉背景，兩條探測仍各為每方向30kbps的UDP payload。

每個UE的UDP工具管理獨立TX與RX程序，共用該流socket並各寫自己的固定容量記憶體紀錄。兩個UE都回報ready後，協調程序派發共同的單調時鐘起點。Sender只在主測期間每40ms排一包，不等待回覆，不使用`max_pending`；該設定與`--max-pending`僅留給HTTP。錯過至少40ms的時槽記為未送出，不集中補發。RX只接收並記錄時間；所有配對、逾時及重複／亂序分類均在接收結束後進行。

背景iperf加入起訖保護時間，並以實際iperf起點與intervals保守查核完整主測覆蓋；完成後兩UE共同進入完整30秒安靜冷卻。保護／過渡時間另計。冷卻30秒已涵蓋每包5秒期限，不再額外等待5秒。完整RTT使用RAN同一台主機的單調時鐘；reflector處理時間與扣除後RTT另列於summary.json，不視為純網路RTT或單向延遲。

主測60秒每UE預期1500包，暖機已取消；冷卻30秒不排程新探測。整輪完成後，漏送、記錄不完整、共同起點不符或背景未覆蓋主測均標為無效；保存失敗狀態後停止batch，不寫入未完成輪次的數字列。網路逾時／丟包仍是有效結果。無效輪次排除政策比較；不同探測設計、頻率、封包大小或量測時長不混合比較。`--debug` 產生的 `summary.json`含`valid_for_comparison`、`quality`、`transport`、排程偏移及輔助時間分布。

使用 `trial B ul 0.15` 或 `batch B ul`。需要原始 tx/rx、合併紀錄與 tar 時加 `--debug`。本工具使用自訂 UDP 探測格式。

## 探測收發熱路徑與失敗保留

目前採用 `decoupled-v2 / fixed-memory-v1`：Sender／Receiver 在開始前預配置、觸碰匿名共享記憶體頁，收發期間只填入固定長度二進位紀錄，不逐包JSON序列化、不開檔、不flush，也不做fsync。Linux協調程序使用fork啟動四個獨立worker，共享已載入的程式頁，降低同時重新載入Python的記憶體與major-page-fault壓力；沒有新增CPU綁定或即時優先權。

預設每流容量是排程包數+16個TX紀錄、兩倍排程包數+64個RX紀錄。25Hz、0/60/60秒約需兩UE合計1.0MiB資料buffer。每流配置上限32MiB，超過即於開始前拒絕。紀錄容量用盡只計overflow，不等待或放慢Sender；該輪標記無效。這些是有界的記錄空間，並非等待回覆的發送上限。

收發停止、worker回收後才對帳與輸出；`--debug`另存獨立tx/rx JSONL，預設只暫存合併資料供報告使用。取消／逾時也嘗試保存部分紀錄，尚未等滿5秒的請求標為unfinished，不當作網路逾時；不完整輪次仍排除正式比較。診斷摘要保存卡住的子程序、worker狀態與階段通知，避免只留下「找不到探測紀錄」。

summary.json另含 `send_call_ns`、`recv_call_ns`、`tx_record_write_ns`、`rx_record_write_ns` 的分布；record_write在此指記憶體記錄耗時，不是磁碟寫入時間。配合原有schedule_lag判斷socket呼叫與排程延遲。buffer寫法不同的舊資料不與新版混合比較。修正無法保證資源嚴重不足的VM仍可維持25Hz，實際是否有效仍以主測排程1500包及實際發送數判定。

## 最新時序：取消暖機、冷卻只接收

預設warmup_s=0、duration_s=60、cooldown_s=30。每UE只排程主測1500包，Sender完成主測後即停止發送。兩個Receiver在冷卻期間只接收先前主測封包的回覆；回覆仍歸屬原主測封包，不會成為冷卻樣本。暖機及冷卻的scheduled/sent均為0。UDP非零warmup設定會明確拒絕。

有背景時，保留iperf的啟動／結束保護與收尾過渡，確保完整主測覆蓋；背景程序結束後才開始安靜冷卻，此時不再產生新探測或新背景資料。既有封包回覆及連線收尾控制封包仍可返回。冷卻30秒涵蓋5秒請求期限，沒有第二段額外5秒等待；內部短測若接收窗口小於請求期限，至少保留完整請求期限。TCP容量校準方法不變。

新版探測標記為decoupled-v3、cooldown_mode=receive-only，與舊時序分開作政策比較。已有報告保留，下一次trial/batch自動採用新預設，無須重啟Core/RAN。

## 25 Hz 與 30 秒只接收冷卻

目前預設：無暖機、150 Bytes UDP payload、25 Hz（每40ms一個時槽）、主測60秒每UE排程1500包；背景停止後，冷卻30秒只接收，不再發探測或背景資料。每次名義90秒，另加起訖保護及結果處理；每輪五個倍率約7.5分鐘，五輪約37.5分鐘以上。

request_timeout_s仍為5秒，冷卻時間不會把5秒後返回的封包改算成功回覆；它們仍計為late。30秒冷卻用於等待既有封包及降低相鄰測試的積壓影響，是否能消除後續輪次RTT上升需由新批次確認。batch背景倍率0.05～0.25C、step=0.05；原容量基準保持不變；新頻率／冷卻參數會記錄在probe_profile，與舊100Hz或10秒冷卻資料分開比較。
