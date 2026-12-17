# 兩階段實驗前置環境操作手冊

## 預設精簡輸出與 debug

目前實驗使用 `radio`、`prepare`、`calibrate`、`trial`、`batch` 參數入口；完整操作見 `QUICKSTART.zh-TW.md`。
正式輸出包含兩切片逐包 RTT、各背景流的 iperf 接收端表格，以及平均報告。檔案結構見 [快速開始](QUICKSTART.zh-TW.md)。
測量的探測原始資料僅供當輪計算統計，完成／中斷後清除；Radio 的暫存設定在 `radio-stop` 後清除。舊檔案不自動刪除。
`radio A --debug` 與 `batch A ul --debug` 分別控制 Radio 與量測診斷。Server 需要紀錄時使用 `serve --debug`，Core/User 需要觀測時使用 `observe --debug`。
診斷用的 `summary.json` 或既有封存檔可透過 `report --archive` 再分析；以下手動低階診斷流程與既有封存檔格式仍可使用。

## 範圍與目前狀態（2026-11-23）

| VM | Repository | 建立內容 |
|---|---|---|
| User `.113` | `~/rmf_ws/src/rmf_demos` | benchmark、應用來源／HTTP／relay 追蹤、既有分流操作 |
| Server `.112` / Camera DN `.115` | `~/rmf_ws/src/rmf_demos` | 相同 benchmark、echo、HTTP probe、實際應用追蹤 |
| RAN `.120` | `~/srsran-config` | portable benchmark；`benchmark/policies/{A,B,C,D}/du_zmq.yml` |
| Core `.111` | `~/thesis-free5gc-helm` | portable benchmark；直接擴充既有 UPF1 Camera DN 設定 |

Core Kubernetes 六個節點均 Ready，但盤點時沒有 free5GC release／NF pods。
RAN 沒有 CU／DU／UE／GNU Radio 程序，只有保留的 `ue1`、`ue2` namespace。
未使用 sudo 查看 TUN／PDU，不能據此宣稱 session 有效。
User 有既存 `iperf3` 服務占 TCP 5201，本次不停止它；實驗 iperf server 位於 Server `.115`。
各 VM 使用 timesyncd 顯示已同步，但尚未安裝 chrony；Server、RAN 尚缺 iperf3。

所有 sudo 命令由操作者在對應 VM 手動執行。工具不執行路由／防火牆／時鐘修改，
不新增網路管理腳本。既有分流 helper 繼續由原 Office 流程管理。

## 1. 安裝依賴及管理網路時間來源

四台 VM 各自執行：

```bash
sudo apt-get update
sudo apt-get install --no-install-recommends python3 python3-yaml chrony iproute2 nftables iptables tcpdump sysstat
```

Server、RAN 另安裝 `sudo apt-get install --no-install-recommends iperf3`。
若安裝詢問是否啟動常駐 iperf3 service，選否；由每輪 benchmark 擁有測試程序。
不要停止 User 原有 iperf3 service。

先記錄原服務與來源。以下從各自 repository 根目錄執行；備份存在時請保留原檔，
不要將已修改配置再次覆蓋成「原始備份」。

```bash
systemctl is-active systemd-timesyncd chrony
timedatectl timesync-status
sudo cp -an /etc/chrony/chrony.conf /etc/chrony/chrony.conf.before-slice-benchmark
```

Server 手動套用 `tools/slice_benchmark/configs/chrony-server.conf`，其餘三台套用 client：

```bash
# Server：
sudo install -m 644 tools/slice_benchmark/configs/chrony-server.conf /etc/chrony/chrony.conf
# RAN、User、Core：
sudo install -m 644 tools/slice_benchmark/configs/chrony-client.conf /etc/chrony/chrony.conf
# 每台只執行對應的一個 install，再執行：
sudo systemctl enable --now chrony
sudo systemctl restart chrony
chronyc tracking
chronyc sources -v
chronyc sourcestats -v
```

Server 使用 `ntp.ubuntu.com`，clients 僅經管理網路連 `.112`，不經 UE。
Server 沒有 local-stratum 假同步 fallback。若外部時間源不可達，保留 RTT，停用單向結論。
`makestep` 只允許啟動初期三次更新；量測期間不要手動 step 或重啟 chrony。
單向資料需配對兩端每秒 tracking，合計誤差估計 ≤1ms，沒有跳時、失同步或負延遲；
timesyncd 的「已同步」不能代替此條件。誤差估計依
[chrony tracking 說明](https://chrony-project.org/doc/4.4/chronyc.html)。

## 2. Core：直接使用已修正 Chart

本次修改既有 `charts/free5gc/charts/free5gc-upf/values.yaml` 的
`upf1.cameraDn.benchmark`，以及既有 UPF1 ConfigMap。開啟 UDP 22100、UDP/TCP 5201，
沿用 `.99 → .115` N6 attachment、既有 table 1200 路由及 SNAT；放行位於原 n6cam DROP 前。
保留 TCP 5600 與其他路由。關閉 benchmark 時設 `enabled: false` 並依原部署流程套用。

```bash
cd ~/thesis-free5gc-helm/charts
microk8s helm lint free5gc/charts/free5gc-upf
microk8s helm template free5gc-helm ./free5gc -n free5gc > /tmp/free5gc-benchmark-rendered.yaml
microk8s helm list -A
# 本次盤點沒有 release，確認後依既有部署流程執行：
make install
microk8s kubectl -n free5gc get pods -o wide
```

不執行 uninstall-all，也不刪 MongoDB PVC。依既有 `charts/README-rmf-ulcl2.md`
在 WebConsole 檢查兩個 subscriber 及 Slice 層級 Offline policy，再啟動 UE。
操作者需確認所有 NF Ready 與四個 PFCP associations。

取得實際 UPF1 pod，將名稱填入四份 `tools/slice_benchmark/configs/experiment.json`
的 `upf1_pod`；`upf1_n6_interface` 填 `n6cam`。不要使用歷史 pod 名稱。

```bash
microk8s kubectl -n free5gc get pods -o wide
microk8s kubectl -n free5gc exec <本輪UPF1-pod> -- ip -s link show n6cam
microk8s kubectl -n free5gc exec <本輪UPF1-pod> -- iptables-save -c
```

Core chart 尚未部署前，這些規則只存在 Git 設定檔，不宣稱已生效。

## 3. RAN：A/B/C/D 四份獨立配置

`benchmark/policies/original-du_zmq.yml` 保存原始 D 配置；`policies.json` 保存基準與各檔 SHA256。
原 `multi-ue/du_zmq.yml` 不覆寫。四份 DU 配置只改 slice min/max/priority，
並一致啟用相同觀測。無線、QoS、頻寬、CPU 及 UE 檔案沿用原配置。

| 政策 | eMBB | URLLC |
|---|---|---|
| A | 0 / 100 / 10 | 0 / 100 / 10 |
| B | 0 / 100 / 10 | 0 / 100 / 200 |
| C | 0 / 50 / 10 | 0 / 100 / 10 |
| D | 0 / 50 / 10 | 0 / 100 / 200 |

在 `~/srsran-config/multi-ue` 六個終端依序啟動：

```bash
make cp
make up
make du CONFIG_DIR=/home/ubuntu/srsran-config/benchmark/policies/A
make gnu
make ue
make ue2
```

以上分別占一個終端；不要等待 UE1 註冊完成才啟動 UE2。切換政策先完整停止六元件，
再全部啟動並只更換 DU 的 CONFIG_DIR。GNU graph 與其他設定沿用 multi-ue 預設。
將六個終端輸出及 `.local/multi-ue/logs`、pcaps 一起保存。DU 的 stdout metrics
與 `METRICS` 日誌用來確認 PRB、MCS、buffer／重傳；實際可用欄位以本輪輸出為準。
沒有 RAN 資源競爭證據時，不宣稱高負載已成立。

```bash
sudo ip -n ue1 -4 addr show dev tun_srsue
sudo ip -n ue2 -4 addr show dev tun_srsue
sudo ip -n ue1 -4 route
sudo ip -n ue2 -4 route
```

UE1 應在 `10.60.0.0/17`，UE2 在 `10.60.128.0/17`，皆 direct default dev tun_srsue。
保存實際 PDU IP；本文範例 `.1` 不代表本輪固定配址。

## 4. Server：由操作者直接套用必要路由

先檢查原狀。已有相同路由就保留；不同路由先查用途，不執行 replace／flush。

```bash
ip -4 route show exact 10.60.128.0/17
ip -4 route show exact 192.168.56.99/32
sudo nft list ruleset
sudo iptables-save
# 僅在該目標路由不存在時手動執行，並保存實際新增紀錄：
sudo ip -4 route add 10.60.128.0/17 via 192.168.56.114 dev enp0s8 src 192.168.56.112
sudo ip -4 route add 192.168.56.99/32 dev enp0s9 src 192.168.56.115
```

本次既有 Server INPUT firewall 尚無 sudo 盤點。若現有 firewall 封鎖測試埠，
先按原有管理方式在正確鏈中手動允許：enp0s9 上 `.99 → .115` 的 UDP 22100、
TCP/UDP 5201，及 enp0s8 上 `10.60.128.0/17 → .112` 的 UDP 22100。
不得用額外 base chain 的 ACCEPT 假定能繞過既有 DROP；保持既有 firewall 管理方式。
證據必須同時包含來源、介面、TUN／N6 計數與 capture，不能只看 ping 或 source bind。

## 5. 各 VM 的手動生命週期

以下在各 repository 根目錄執行；同輪四台用相同 RUN，例如 `sb-lowload-001`。
ROLE 分別填 server、ran、user、core，STAGE 填 1 或 2。
先備妥與同步四份 experiment.json；勿在 setup 後變更其內容。

```bash
python3 tools/slice-benchmark --config tools/slice_benchmark/configs/experiment.json doctor --role server --stage 1
python3 tools/slice-benchmark --config tools/slice_benchmark/configs/experiment.json setup --role server --stage 1 --run sb-lowload-001
python3 tools/slice-benchmark --config tools/slice_benchmark/configs/experiment.json start --role server --stage 1 --run sb-lowload-001
python3 tools/slice-benchmark status --role server --run sb-lowload-001
```

RAN 的 doctor/setup/start/run 需要操作者加 `sudo` 才能進入 namespace。
同一角色一輪的所有命令必須由相同使用者執行；root 建立的 run 用 sudo stop/collect/cleanup。
Server start 啟動兩個 echo、綁 `.115` 的 iperf server，以及 monitor/pidstat。
其餘 start 只啟動本地 monitor/pidstat，不隱藏啟動應用。
資料預設在 `/home/ubuntu/slice-benchmark/RUN/ROLE`，每端先寫本地。

低負載演練在 A、無背景流量，從 RAN 執行：

```bash
sudo python3 tools/slice-benchmark --config tools/slice_benchmark/configs/experiment.json run --role ran --stage 1 --policy A --run sb-lowload-001 --du-config benchmark/policies/A/du_zmq.yml
```

正式預設無暖機、正式60、只接收的cooldown30秒，25Hz、150 Bytes UDP payload、UDP無等待回覆上限、每筆5秒期限；正式區間每台UE預期1500筆。
cooldown 中不發送新探測或背景流量，Receiver只接收主測回覆；資源觀測僅debug啟用。run 不切換政策、不修改路由。
第一階段不要啟動 Gazebo／RMF。至少用受限 pcap 驗證 TUN 與兩條 N6 的去回程：

```bash
# RAN：兩個終端，各最多120包；以本輪資料目錄儲存。
sudo ip netns exec ue1 tcpdump -ni tun_srsue -c 120 -w /tmp/sb-ue1.pcap 'udp port 22100'
sudo ip netns exec ue2 tcpdump -ni tun_srsue -c 120 -w /tmp/sb-ue2.pcap 'udp port 22100'
# Server：同時記錄 .99/.115 與 URLLC pool/.112，檢查正確介面與方向。
sudo tcpdump -ni enp0s9 -c 120 -w /tmp/sb-camera-n6.pcap 'udp port 22100 and host 192.168.56.99'
sudo tcpdump -ni enp0s8 -c 120 -w /tmp/sb-mec-n6.pcap 'udp port 22100 and net 10.60.128.0/17'
```

UE1/N6 及 UE2/MEC 對應須分別成立。另用有限 iperf capture 驗證 TCP 控制與 UDP 流量。
保存 UPF1 n6cam 和 ULCL2 n6 的計數／pcap；沒有證據時 manifest 的 path_validated 保持 false。
不以管理網路 echo 測試當成切片驗證。

## 6. 容量與矩陣準備

Server 的 iperf server 必須在運作中。A 政策下，RAN 在 UE1 分別做 UL/DL 各三次60秒：

```bash
sudo ip netns exec ue1 iperf3 -c 192.168.56.115 -p 5201 -t 60 -J --get-server-output
sudo ip netns exec ue1 iperf3 -c 192.168.56.115 -p 5201 -t 60 -R -J --get-server-output
```

每次輸出另存新檔，取接收端穩定區間 bitrate 的中位數，明確記錄穩定區間。
填入 configuration 的 capacity_ul_mbps / capacity_dl_mbps，四政策共用同組容量。
`batch` 依 `batch_factors` 執行。底層的 `run` 若需指定絕對速率，在設定檔填入 `manual_run_bitrate_mbps`。若要演練短測，調整 `duration_s`。

```bash
python3 tools/slice-benchmark --config tools/slice_benchmark/configs/experiment.json matrix --stage 1 --seed 20261123 --output matrix-stage1.json
```

矩陣為區組隨機清單，預設5輪；不自動 SSH、不自動套用政策或重啟。

## 7. 第二階段：既有應用與預設關閉的追蹤

先在 User、Server 建置更新的 ROS 套件（一般使用者，不需要 sudo）：

```bash
cd ~/rmf_ws
source /opt/ros/kilted/setup.bash
colcon build --base-paths src/rmf_demos --packages-select rmf_demos rmf_demos_fleet_adapter
```

完成 RAN 雙 UE 註冊後，沿用現有分流：

```bash
# RAN，由操作者執行，既有 helper 不由 benchmark 接管：
sudo python3 ~/srsran-config/.local/rmf-ran-link.py ran up
sudo python3 ~/srsran-config/.local/rmf-ran-link.py ran status
```

User／Server 的既有 `make up-ue`／`make up-mec` 會要求 sudo，皆由操作者執行。
每次新 SESSION。兩台分別先設定本地追蹤資料夾；未設定環境變數即維持追蹤關閉。

```bash
export RMF_BENCHMARK_RUN=sb-stage2-001
export RMF_BENCHMARK_TRACE_DIR=/home/ubuntu/rmf_ws/runs/sb-stage2-001/app-trace
cd ~/rmf_ws
# User，PDU_IP 換成本輪UE2，Camera關閉組用CAMERA=0：
make up-ue RAN_SPLIT=1 SESSION=sb-stage2-001 PDU_IP=10.60.128.1 GUI=1 CAMERA=1
# Server，另兩個終端：
make up-mec SESSION=sb-stage2-001 PDU_IP=10.60.128.1 GUI=1
make camera-dn-up SESSION=sb-stage2-001
```

HTTP 真實呼叫依 navigate／stop／status 分類，量測 requests 完整回覆。
relay 保存 ws_source/ws_sent/ws_received；不新增 wire 欄位。來源與接收更新分開，
重複 payload 不算新狀態；靜止且相同內容無法證明 freshness，原始事件仍保留。
robot_state_source 在既有 Fleet Manager 接受有效狀態後才記錄。
相同配送需從同一初始位置以相同時點執行既有 make deliver；本工具不新增移動命令。

Server 使用本輪 UE2 IP 的 `/open-rmf/rmf_demos_fm/status?robot_name=tinyRobot1`：

```bash
python3 tools/slice-benchmark --config tools/slice_benchmark/configs/experiment.json run --role server --stage 2 --policy A --run sb-stage2-001 --camera-profile off --status-url 'http://10.60.128.1:22011/open-rmf/rmf_demos_fm/status?robot_name=tinyRobot1'
```

需先在 Server setup/start stage2。`--policy` 是輪次標籤；Server 無法直接驗證 RAN live policy，
請額外收集 RAN 的 DU 命令列、配置和 hash，不憑標籤判定政策已套用。
HTTP probe 使用新 TCP 連線／次，與實際 Fleet Adapter 呼叫分開分析。

Camera 先用既有 `make camera-profile` 校準並鎖定三個非零 width/height/FPS 組合，
填入 camera_profiles；未校準前維持空清單，不虛構低中高負載。
相同四政策使用相同目標。收集 `runs/SESSION/camera-sender`、`camera-dn`、
backlog／FIFO／背壓紀錄和 Gazebo 執行速度；TCP 背壓導致實際負載下降必須呈現。

## 8. 停止、收集與復原

每台停止本輪觀測後 collect，archive 路徑放在 run 資料夾外：

```bash
python3 tools/slice-benchmark stop --role server --run sb-lowload-001
python3 tools/slice-benchmark collect --role server --run sb-lowload-001 --output /tmp/sb-lowload-001-server.tar.gz
python3 tools/slice-benchmark cleanup --role server --run sb-lowload-001
python3 tools/slice-benchmark cleanup --role server --run sb-lowload-001
```

依角色換 role，RAN/root run 用 sudo。`collect --include /absolute/path` 可重複，
收集應用 run 目錄、radio logs/pcap、configuration、政策 hash 和原始時鐘。
事後複製 archive 至 Server 控制端；量測期間不持續跨 VM 搬資料。
`status` 顯示每個已記錄程序的 PID/start time；cleanup 不使用廣泛 pkill，
不 flush firewall、不刪無關路由、不刪原始結果。若程序停止失敗，state.json 保留 PID/argv。

第二階段的 Office、Camera 及既有分流由操作者依原 README 正常停止及復原。
benchmark cleanup 不撤回既有應用網路。只在確定是自己於第4節新增且仍相同時，
才手動刪除對應完整路由，例如：

```bash
sudo ip -4 route del 192.168.56.99/32 dev enp0s9 src 192.168.56.115
sudo ip -4 route del 10.60.128.0/17 via 192.168.56.114 dev enp0s8 src 192.168.56.112
```

若路由原本已存在、或由 Office 擁有，不執行上述刪除。保留 Core benchmark 設定供後續實驗；
需關閉時設定 benchmark.enabled=false 後依原 Helm 升級流程，不在有 PDU session 時重啟 UPF。
時間設定復原由操作者手動將原 chrony.conf 備份還原並恢復原服務狀態。
本次未變更 /etc、live firewall、live route 或 Core 部署，因此現在不需執行系統層復原。

## 9. 驗證與後續工作界線

`python3 -m unittest discover -s tools/slice_benchmark/tests -v` 驗證工具行為。
需另由操作者完成低負載端到端 setup→start→run→stop→collect→cleanup，
包括兩條 TUN/N6 的實際去回程、時鐘品質及清理後狀態比對。
管理網路／loopback 測試只驗證工具，不代表雙切片路徑或第二階段配送已成功。
完整 ECDF、門檻曲線、各輪政策差與95%CI將於正式實驗資料收集後進行；
本次不以成功回覆延遲掩蓋 timeout/error/unsent，不產生虛構正式結果。

## 正式探測：獨立收發與事後對帳

兩條探測是獨立的UDP echo流：UE1 → 192.168.56.115:22100、UE2 → 192.168.56.112:22100；eMBB背景另用UE1 → 192.168.56.115:5201的iperf3 UDP。各有獨立socket／程序，探測不使用iperf server；eMBB兩流仍共享無線及核心路徑。0C只關閉背景，兩條探測仍各為每方向30kbps的UDP payload。

每個UE的UDP工具管理獨立TX與RX程序，共用該流socket並各寫自己的固定容量記憶體紀錄。兩個UE都回報ready後，協調程序派發共同的單調時鐘起點。Sender只在主測期間每40ms排一包，不等待回覆，不使用`max_pending`；該設定與`--max-pending`僅留給HTTP。錯過至少40ms的時槽記為未送出，不集中補發。RX只接收並記錄時間；所有配對、逾時及重複／亂序分類均在接收結束後進行。

背景iperf加入起訖保護時間，並以實際iperf起點與intervals保守查核完整主測覆蓋；完成後兩UE共同進入完整30秒安靜冷卻。保護／過渡時間另計。冷卻30秒已涵蓋每包5秒期限，不再額外等待5秒。完整RTT使用RAN同一台主機的單調時鐘；reflector處理時間與扣除後RTT另列於summary.json，不視為純網路RTT或單向延遲。

主測60秒每UE預期1500包，暖機已取消；冷卻30秒不排程新探測。整輪完成後，漏送、記錄不完整、共同起點不符或背景未覆蓋主測均標為無效；保存已取得的資料後停止 batch。網路逾時／丟包仍是有效結果。無效輪次排除政策比較；不同探測設計、頻率、封包大小或量測時長不混合比較。`summary.json`含`valid_for_comparison`、`quality`、`transport`、排程偏移及輔助時間分布。

使用 `trial B ul 0.15` 或 `batch B ul`，輪數在 `configs/experiment.json` 的 `batch_rounds` 設定。需要原始 tx/rx、合併紀錄與 tar 時加 `--debug`。

## 探測收發熱路徑與失敗保留

目前採用 `decoupled-v2 / fixed-memory-v1`：Sender／Receiver 在開始前預配置、觸碰匿名共享記憶體頁，收發期間只填入固定長度二進位紀錄，不逐包JSON序列化、不開檔、不flush，也不做fsync。Linux協調程序使用fork啟動四個獨立worker，共享已載入的程式頁，降低同時重新載入Python的記憶體與major-page-fault壓力；沒有新增CPU綁定或即時優先權。

預設每流容量是排程包數+16個TX紀錄、兩倍排程包數+64個RX紀錄。25Hz、0/60/60秒約需兩UE合計1.0MiB資料buffer。每流配置上限32MiB，超過即於開始前拒絕。紀錄容量用盡只計overflow，不等待或放慢Sender；該輪標記無效。這些是有界的記錄空間，並非等待回覆的發送上限。

收發停止、worker回收後才對帳與輸出；`--debug`另存獨立tx/rx JSONL，預設只暫存合併資料供報告使用。取消／逾時也嘗試保存部分紀錄，尚未等滿5秒的請求標為unfinished，不當作網路逾時；不完整輪次仍排除正式比較。summary.json保存卡住的子程序、worker狀態與階段通知，避免只留下「找不到探測紀錄」。

summary.json另含 `send_call_ns`、`recv_call_ns`、`tx_record_write_ns`、`rx_record_write_ns` 的分布；record_write在此指記憶體記錄耗時，不是磁碟寫入時間。配合原有schedule_lag判斷socket呼叫與排程延遲。buffer寫法不同的舊資料不與新版混合比較。修正無法保證資源嚴重不足的VM仍可維持25Hz，實際是否有效仍以主測排程1500包及實際發送數判定。

## 最新時序：取消暖機、冷卻只接收

預設warmup_s=0、duration_s=60、cooldown_s=30。每UE只排程主測1500包，Sender完成主測後即停止發送。兩個Receiver在冷卻期間只接收先前主測封包的回覆；回覆仍歸屬原主測封包，不會成為冷卻樣本。暖機及冷卻的scheduled/sent均為0。UDP非零warmup設定會明確拒絕。

有背景時，保留iperf的啟動／結束保護與收尾過渡，確保完整主測覆蓋；背景程序結束後才開始安靜冷卻，此時不再產生新探測或新背景資料。既有封包回覆及連線收尾控制封包仍可返回。冷卻30秒涵蓋5秒請求期限，沒有第二段額外5秒等待；內部短測若接收窗口小於請求期限，至少保留完整請求期限。TCP容量校準方法不變。

新版探測標記為decoupled-v3、cooldown_mode=receive-only，與舊時序分開作政策比較。已有報告保留，下一次trial/batch自動採用新預設，無須重啟Core/RAN。

## 25 Hz 與 30 秒只接收冷卻

目前預設：無暖機、150 Bytes UDP payload、25 Hz（每40ms一個時槽）、主測60秒每UE排程1500包；背景停止後，冷卻30秒只接收，不再發探測或背景資料。每次名義90秒，另加起訖保護及結果處理；每輪五個倍率約7.5分鐘，五輪約37.5分鐘以上。

request_timeout_s仍為5秒，冷卻時間不會把5秒後返回的封包改算成功回覆；它們仍計為late。30秒冷卻用於等待既有封包及降低相鄰測試的積壓影響，是否能消除後續輪次RTT上升需由新批次確認。batch背景倍率0.05～0.25C、step=0.05；原容量基準保持不變；新頻率／冷卻參數會記錄在probe_profile，與舊100Hz或10秒冷卻資料分開比較。
