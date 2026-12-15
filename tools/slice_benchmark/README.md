# Slice Benchmark

量測 eMBB 與 URLLC 的 UDP RTT。預設每切片每秒送 25 個 150 Bytes 探測封包，正式量測 60 秒，之後冷卻 30 秒，只接收回覆。

## 啟動

手動啟動 Core。在 Server 擇一執行，並保持終端開啟：

```bash
cd ~/rmf_ws/src/rmf_demos
python3 tools/slice-benchmark serve no-urllc  # 兩切片探測 + eMBB 背景
# python3 tools/slice-benchmark serve urllc   # 兩切片探測 + 兩切片背景
```

`serve` 預設等同 `serve no-urllc`。切換模式時，在原 Server 終端按 Ctrl+C，再執行另一個指令。

在 RAN 啟動政策並檢查兩個 UE：

```bash
cd ~/srsran-config
sudo python3 tools/slice-benchmark radio A
sudo python3 tools/slice-benchmark prepare
```

首次校準或原校準失效時，使用政策 A 執行 `sudo python3 tools/slice-benchmark calibrate`。A～D 共用同一份有效校準。換政策時，先執行 `radio-stop`，再用新政策執行 `radio` 和 `prepare`。

## 調整參數

在 RAN 編輯 [configs/experiment.json](configs/experiment.json)。每次啟動命令時讀取一次，批次內沿用同一份設定。

| 要調整的項目 | 設定鍵 |
| --- | --- |
| 主測與冷卻 | `duration_s`、`cooldown_s` |
| 探測大小、頻率、等待期限 | `probe_payload_bytes`、`probe_hz`、`request_timeout_s` |
| 批次輪數與倍率 | `batch_rounds`、`batch_factors` |
| URLLC 背景速率、開始時間、持續時間 | `urllc_bitrate_kbps`、`urllc_start_s`、`urllc_duration_s` |
| 背景 UDP 封包與 iperf 週期 | `embb_iperf_payload_bytes`、`urllc_iperf_payload_bytes`、`iperf_interval_s` |
| 容量校準 | `calibration_duration_s`、`calibration_repetitions`、`calibration_trim_s` |
| PRB 與優先權 | `policies.A`～`policies.D` 內各切片的 `min_prb_policy_ratio`、`max_prb_policy_ratio`、`priority` |

修改政策後，手動執行 `radio-stop`、`radio`、`prepare`。`radio` 把 JSON 的切片政策套用到本次的 DU 設定副本。修改探測大小、端點、埠號或 iperf 週期時，讓 Server 使用相同設定，再重開 `serve`。其他量測設定在下一次 `trial` 或 `batch` 生效。

`capacity_ul_mbps`、`capacity_dl_mbps` 同時留為 `null` 時使用校準結果。若要鎖定指定基準，兩欄都填入 Mbps。

## 量測

```bash
# 僅 eMBB 背景
sudo python3 tools/slice-benchmark trial A ul 0.15
sudo python3 tools/slice-benchmark batch A ul

# 雙背景，Server 需使用 serve urllc
sudo python3 tools/slice-benchmark trial A ul 0.15 --urllc
sudo python3 tools/slice-benchmark batch A ul --urllc
```

`trial` 可選設定檔中的倍率或 0C。`batch` 依 `batch_factors` 列出的順序跑完 `batch_rounds` 輪。方向可選 `ul` 或 `dl`。`--urllc` 啟用第二條背景流。舊命令列若帶有不同的輪數、時間或 URLLC 速率，會指出要修改的設定鍵。

## 結果

結果位於 RAN 的 `/home/ubuntu/slice-benchmark/exports/`。

| 資料 | `trial` 的報告目錄 | `batch` 的批次目錄 |
| --- | --- | --- |
| 每包探測 | `rtt-embb.csv`、`rtt-urllc.csv` | 各 `round-<輪次>-<倍率>C/` 內 |
| iperf 接收端表格 | `iperf-embb.txt`、`iperf-urllc.txt`（有該流量才寫入） | 同一個 `round-<輪次>-<倍率>C/` 內 |
| 平均報告 | `summary.csv` | 每個倍率一份 TXT，每完整一輪追加一列 |

探測 CSV 欄位為 `seq,rtt_ms,urllc_overlap`。期限內無有效回覆填 `non`。兩個切片的序號各自從 0 開始，可用序號除以 `probe_hz` 畫排程秒數。

平均報告包含兩切片的 RTT p50／p95／p99 與 eMBB 背景接收吞吐及掉包率。eMBB 0C 的兩欄填 `NaN`。加 `--urllc` 才會多出 URLLC 背景接收的兩欄。吞吐與掉包取 iperf 的全區間接收端總計，UL 取 Server、DL 取 RAN。

`trial` 或 `batch` 加 `--debug` 保留診斷紀錄及 tar。舊封存檔可用 `report --rtt-csv --archive <封存檔> --output <目錄>` 匯出含時間戳的分析資料。

詳細設定與診斷見 [操作詳情](QUICKSTART.zh-TW.md)。
