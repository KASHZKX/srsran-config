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

## 量測

```bash
# 僅 eMBB 背景
sudo python3 tools/slice-benchmark trial A ul 0.15
sudo python3 tools/slice-benchmark batch A ul 1

# 雙背景，Server 需使用 serve urllc
sudo python3 tools/slice-benchmark trial A ul 0.15 --urllc 100K
sudo python3 tools/slice-benchmark batch A ul 1 --urllc 100K
```

`trial` 指定 eMBB 容量倍率。`batch` 指定輪數，每輪掃過 0.05～0.25C，步進 0.05C。方向可選 `ul` 或 `dl`。

`--urllc 100K` 預設在正式量測第 15 秒啟動 UDP 背景流，持續 15 秒。用 `--urllc-start 20 --urllc-seconds 10` 可改成第 20 秒啟動、持續 10 秒。

## 結果

結果位於 RAN 的 `/home/ubuntu/slice-benchmark/exports/`。

| 命令 | 摘要 | 雙背景逐封包 RTT |
| --- | --- | --- |
| `trial` | `<trial>-report/report.txt`、`summary.json` | `<trial>-report/rtt.csv` |
| `batch` | 批次目錄內每個倍率一個 TXT | 批次目錄內 `rtt/round-1-0.15C.csv` 等檔案 |

RTT CSV 保留整段正式量測。畫圖時用 `scheduled_s` 或 `send_s` 作為 X 軸，依 `slice` 分線，Y 軸用 `rtt_ms`。逾時與漏送的 RTT 留空，原因記在 `outcome`。`urllc_overlap=1` 標記可確認的雙背景重疊時段。

需要 Radio 排程日誌與 PCAP 時，在啟動 `radio` 時加 `--debug`；需要量測原始檔和 tar 時，在 `trial` 或 `batch` 加 `--debug`。舊封存檔可用 `report --rtt-csv --archive <封存檔> --output <目錄>` 匯出逐封包 RTT。

詳細設定與診斷見 [操作詳情](QUICKSTART.zh-TW.md)。
