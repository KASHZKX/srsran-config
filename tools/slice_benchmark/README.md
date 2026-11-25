# 參數操作，不使用互動選單

Core 由你按既有流程手動啟動。Server 執行 `python3 tools/slice-benchmark serve`；Core/User 執行 `python3 tools/slice-benchmark observe`，保持終端開啟。

RAN：
```bash
cd ~/srsran-config
sudo python3 tools/slice-benchmark radio A
sudo python3 tools/slice-benchmark prepare
sudo python3 tools/slice-benchmark calibrate
sudo python3 tools/slice-benchmark batch A ul 3
sudo python3 tools/slice-benchmark radio-stop
```

`radio A` 在背景管理六元件，雙UE就緒後返回終端；不用另開選單，也不需要為執行batch停止RAN。
`prepare` 只檢查工具、UE IP及路徑，不產生負載；`calibrate` 才執行A容量校準。
`batch A ul 3`：政策A、UL、3輪；每輪依序0→0.25→0.5C，共9次。直接 `batch` 預設也是A/UL/3輪。
單輪：`sudo python3 tools/slice-benchmark trial A ul 0.25`；演練可加 `--seconds 10 --warmup 2`。
查看狀態：`sudo python3 tools/slice-benchmark radio-status`。
換政策：由你執行 `radio-stop`，完成你需要的Core操作後，再 `radio B`、`prepare`。校準簽章相容時四政策共用容量。
radio-start/stop只處理自己記錄的PID與start-time，不廣泛pkill、不重啟Core，也不修改網路規則。
批次不啟動或停止radio；錯誤、Ctrl+C或SIGTERM停止後續量測並保存結果，輸出「實驗中斷，錯誤」。
停止整個RAN請用radio-stop；只按batch的Ctrl+C會保留RAN。

新資料存於 `/home/ubuntu/slice-benchmark/`：`exports/`為TXT與tar，`radio/`為radio日誌與PCAP，`<run>/<role>/`為原始資料。
每輪TXT只列正式區間的五行摘要，不產生HTML；summary.json保留完整統計。超標率四捨五入到小數一位；5秒逾時納入10–1000ms門檻的超標分子，RTT分位數只計成功回覆。
舊資料保留原位；更換root後請在新位置重新prepare與calibrate。已開啟的舊console需先結束，其管理的RAN會隨之停止。
