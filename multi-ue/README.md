# ran VM：OCUDU 與雙 UE 切片註冊

CU-CP、CU-UP、DU、GNU Radio 與兩個 srsRAN UE 都在 `ran` 執行，
讓 radio IQ/ZMQ 留在同一台 VM 的 localhost。`user` 保留 ROS/Gazebo。
目前第一階段只驗證 N2/N3、雙 UE 註冊、PDU IP 與 namespace default route。

| VM | Host-only `enp0s8` | Internal `enp0s9` |
| --- | --- | --- |
| ran | 192.168.56.120/24 | 172.31.252.120/24 |
| user | 192.168.56.113/24 | 172.31.252.113/24 |

N2 使用 `192.168.56.120 -> 192.168.56.111:31412/SCTP`；
CU-UP 的 N3 bind/ext address 為 `192.168.56.120`。
Internal NIC 維持原位址；本階段不把它移入 UE namespace，也不新增 ROS 應用分流。

## 依賴與啟動

需要目前建置的 OCUDU、`thesis-srsRAN_4G` 及 GNU Radio：

```bash
sudo apt-get update
sudo apt-get install --no-install-recommends gnuradio
```

先確認 Core 的 AMF、SMF 與 UPF 已 Ready，並確認 SMF 的四個 PFCP associations。
Makefile 提供 `cp`、`up`、`du`、`ue`、`ue2`、`gnu` 啟動，以及 `ue-ping` 連通測試；
`make cp` 只啟動 CU-CP，不會 SSH 到 Core 或隱藏重啟 SMF/AMF。

在 `~/srsran-config/multi-ue` 的六個獨立終端依序啟動：

```bash
make cp
make up
make du
make gnu
make ue
make ue2
```

兩台 UE 要及時都啟動，不要等 UE1 註冊完成後才啟動 UE2。
重新註冊或任一 UE release 時，先用各終端 Ctrl+C 完整結束六個元件，再依序全部啟動，
避免沿用不一致的 GNU Radio/ZMQ 狀態。既有 Core session 故障應先從 Core 日誌處理；
namespace 與 default route 無法修復 SMF 崩潰或 NAS session rejection。

日誌、PCAP 與產生的 GNU Radio 程式預設存於 `~/srsran-config/.local/multi-ue/`，
避免改寫 Git 追蹤中的舊 PCAP。可用 `RUN_DIR=/absolute/path` 改成其他獨立目錄。
GNU Radio 可保持正常使用者執行，CU/DU 與 UE 由各 target 使用 sudo 啟動。

## 獨立 namespace 與路由

| target | IMSI 尾碼 | S-NSSAI | DNN | namespace | TUN | 預期 PDU pool |
| --- | --- | --- | --- | --- | --- | --- |
| make ue | 001 | 1:010203 | internet | ue1 | tun_srsue | 10.60.0.0/17 |
| make ue2 | 002 | 2:112233 | internet2 | ue2 | tun_srsue | 10.60.128.0/17 |

`run-ue.sh` 先建立該 UE 的 namespace 並啟用 loopback，然後啟動 UE。
srsUE 的 GW 執行緒依 `[gw] netns` 建立 TUN，RF/ZMQ 留在主 namespace。
不要把整個 srsUE 程序包進 `ip netns exec`，否則它無法連到 host localhost 的 GNU Radio。

拿到實際 PDU IPv4 後，啟動器自動設定：

```bash
# 位址僅為範例，以 Core 實際分配為準。
sudo ip -n ue1 -4 route replace default dev tun_srsue src 10.60.0.1
sudo ip -n ue2 -4 route replace default dev tun_srsue src 10.60.128.1
```

這會取代同一 main table 中舊的 `default via <自身 PDU IP> dev tun_srsue`。
PDU IP 是 UE 本身的位址，不能作為下一跳 gateway；只執行 `route del` 仍會缺少 default route。
兩個 namespace 各自有 default route，不再需要共用 namespace 的 table 1001/1002。
相同 TUN 名稱因 namespace 不同而互不衝突。

超過預設 90 秒仍無 PDU IP 或 route 設定失敗，啟動器會回報錯誤並停止對應 UE；
可用 `make ue UE_ROUTE_TIMEOUT=120` 調整。重複啟動同一個 UE／既存 TUN 會被拒絕。
結束時會停止該 launcher 的 UE 與監測程序，保留 namespace，不影響另一台 UE。

## 驗證

```bash
sudo ip -n ue1 -4 addr show dev tun_srsue
sudo ip -n ue2 -4 addr show dev tun_srsue
sudo ip -n ue1 -4 route
sudo ip -n ue2 -4 route
make ue-ping
# 可指定其他目的地：
make ue-ping PING_DEST=192.168.56.112
```

需同時看到兩個 UE 的 PDU session establishment accepted、各自 pool 的 IPv4、
兩個 direct TUN default route，以及 CU-CP 的 AMF 連線／NG Setup 成功。
只完成 OCUDU 到 AMF 的 NG Setup 並不代表已取得雙 UE PDU IP。

不需 sudo 的 launcher 生命週期測試：

```bash
python3 tests/test-network-lifecycle.py
```

原 `core-session.sh` 與 `../scripts/ue-session-route.sh` 保留歷史檔案，
本 Makefile 不會呼叫它們。後續若要將 `user` 的 ROS/Camera 導入這兩個獨立 UE，
必須另外設計 internal link、namespace 與 NAT／routing；舊 RMF 共用 `ue1` 的工具不能直接套用。

## 2026-11-19 實機驗證

台北時間 02:15（UTC 2026-11-18 18:15），於新 `ran` VM 驗證：

- CU-CP 已連線到 AMF，收到 `NGSetupResponse`。
- `ue1/tun_srsue` 取得 `10.60.0.1/32`，default 為 `dev tun_srsue src 10.60.0.1`。
- `ue2/tun_srsue` 取得 `10.60.128.1/32`，default 為 `dev tun_srsue src 10.60.128.1`。
- 兩台 UE 分別經 TUN Ping `8.8.8.8`，各 3/3 成功，0% 丟包。
- AMF、SMF 均為 Running、Ready 1/1，該次驗證後 restart count 仍為 0。
- 8 項免 sudo 的 launcher 測試、三個 OCUDU config dry-run、GNU graph 編譯與 `git diff --check` 通過。

sudo 安裝與實機啟動／namespace 檢查由使用者執行；此次未修改或重啟 Core。
實際 namespace 與 Ping 輸出存於 `~/srsran-config/.local/multi-ue/namespace-check.txt`。
本次範圍為雙切片註冊、配址與基本資料面連通，尚未驗證 ROS/Camera 應用及效能負載。

## Benchmark bandwidth: 20 MHz

Experiment DU bandwidth is 20 MHz (15 kHz SCS, 106 PRBs). DU/ZMQ, both UEs and GNU Radio use 23.04 Msps. All A/B/C/D policy files use the same bandwidth and retain their existing slice ratios/priorities. Restart the radio manually, prepare iperf again, and recalibrate TCP capacity before using 0/0.25/0.5C. Historical reference configurations are retained.

For the 20 MHz cell, explicitly set both UEs to dl_nr_arfcn=368500 and ssb_nr_arfcn=367450 (SSB center 1837.250 MHz), as derived by the DU with coreset0_index=6. The srsUE default 368410 belongs to the previous 10 MHz setup and cannot find this SSB.
