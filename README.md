# zwrt-uboot_G7615（G7615 V1 / ZX279132，带“原厂恢复门”）

本仓库不再只做“拉上游 + 编译”，而是以**补丁方式**维护 G7615 V1 的 ZWRT U-Boot：
在钉定的上游提交上打一个很小的补丁，新增一个**临时、SHA-256 绑定**的 mtd1 写入通道，
使得不接 TTL、不进 OpenWrt，只在 U-Boot Failsafe 里上传文件就能把机器刷回中兴原厂系统。

- 上游基线：`fxfall/zwrt-uboot` @ `a3b37edca0d39a1e44f00d9d1cd4ee3e632f719c`（即设备当前运行的 `2026.10-ga3b37edca0d3`，补丁只针对这个提交）
- 补丁：`patches/0001-g7615-oem-stock-restore-gate.patch`
- PC 端恢复脚本：`restore_oem.py`（仅标准库，Python 3.7+）
- CI：`.github/workflows/build.yml`（push 到 `main` 或手动触发，自动编译、校验 256 KiB 槽位上限、发布 Release）

## 补丁做了什么

原版 ZWRT U-Boot 在软件与硬件两层把 `0x00000000..0x00d00000`（前 13 MiB）锁死：
`/flash-write`、`/flash/erase-range`、`zx_spifc_range_is_writable()`、`zx_nand_page_is_fenced_writable()`
（`sfc_xfer` 中 PROG/ERASE 的最后一道门）都会拒绝。要回原厂必须能写 **mtd1 = 0x0..0x300000（3 MiB）**。

补丁只增加以下内容：

1. `POST /oem-unlock`，参数 `confirm=RESTORE-OEM&sha256=<64位小写hex>`
   - 打开一个**仅在本次上电有效（RAM 变量，重启即失效）**的门；
   - 门只覆盖 `0x00000000..BOARD_MTD1_SIZE`（G7615 为 `0x300000`）；
   - 门与传入的 `sha256` 绑定，`/status` 中可见 `oem_restore: {unlocked, sha256}`。
2. `POST /oem-lock`：立即关门（重启也会自动关门）。
3. `POST /flash-write`（`off=&max=` 自定义区间路径）新增校验：
   - 目标落在 `0xd00000` 以下时，必须已 `/oem-unlock`；
   - 只允许 `off=0` 且 `max=0x300000`（整块 mtd1），不允许任意小范围；
   - 已上传镜像必须 `size == 0x300000` 且 `sha256` 与 `/oem-unlock` 绑定值一致，否则 `403 OEM_SHA_MISMATCH`。
4. 其余分区（kernel `0x7700000`、framework `0x1700000`、usercfg `0xd00000`）**不需要解锁**，走原有 `/upload` + `/flash-write` 即可；坏块跳过/回读校验沿用原有 `raw ctx` 逻辑。

不修改：启动流程、槽位布局、Web UI、分区表生成器、原厂 U-Boot 数据、其它板型配置。
固件体积只增加约 2 KiB 级代码；CI 会硬性检查 uimg 不超过 256 KiB 槽位上限（原为 247,208 B）。

## Release 产物

- `g7615-zx279132-uboot*.uimg`：新的 U-Boot 镜像
- `zwrt-uboot-install-g7615`：静态 ARM64 安装器（`--check / --flash / --uninstall / --rollback`）
- `zwrt-bootctl-linux-arm64`：bootctl 辅助工具
- `restore_oem.py`：PC 端回原厂脚本
- `SHA256SUMS.txt`

## 一、把新 U-Boot 刷进设备

**方式 A：当前还在 OpenWrt/ZWRT 系统里**
```sh
# 把 release 里的 zwrt-uboot-install-g7615 和 .uimg 传到设备（例如 /tmp）
chmod +x /tmp/zwrt-uboot-install-g7615
/tmp/zwrt-uboot-install-g7615 --check
/tmp/zwrt-uboot-install-g7615 --flash /tmp/g7615-zx279132-uboot-xxx.uimg
reboot
```
（也可以直接沿用你之前装 U-Boot 的流程；安装器会保留原厂 Stage1/Stage2 与回退信息。）

**方式 B：已经停在当前 U-Boot Failsafe（`G7615-UBoot>` / 网页恢复中心）**
1. 上传 uimg：
   ```sh
   curl -F "firmware=@g7615-zx279132-uboot-xxx.uimg" http://192.168.1.1/upload
   ```
   记下返回的 `sha256`，取前 8 位。
2. 写入两个槽位：
   ```sh
   curl -X POST -d "confirm=<sha8>&slot=both" http://192.168.1.1/uboot-update
   ```
3. `curl -X POST http://192.168.1.1/reboot`。重启后 `/status` 应能看到 `oem_restore` 字段。

## 二、免 TTL 刷回原厂（推荐：脚本一键）

在 Windows / Linux PC 上（网线接 G7615 的 LAN 口，PC 配 `192.168.1.x`）：

```sh
# 1) 按住 WPS 键上电（或在系统里重启）进入 ZWRT U-Boot Failsafe，网页 http://192.168.1.1/
# 2) 先空跑校验文件（不写设备）
python restore_oem.py ^
  --package "H:/新建文件夹/G7615&G7610_V2.0.0P1N51_FlashV5_UPGRADE_BOOTLDR_ALL.bin" ^
  --uboot   "H:/新建文件夹/G7615全量备份_cur_ai/mtd1-uboot.bin" ^
  --usercfg "H:/新建文件夹/G7615全量备份_cur_ai/mtd5-usercfg.bin" ^
  --dry-run

# 3) 真刷（按提示输入 RESTORE）
python restore_oem.py ^
  --package "H:/新建文件夹/G7615&G7610_V2.0.0P1N51_FlashV5_UPGRADE_BOOTLDR_ALL.bin" ^
  --uboot   "H:/新建文件夹/G7615全量备份_cur_ai/mtd1-uboot.bin" ^
  --usercfg "H:/新建文件夹/G7615全量备份_cur_ai/mtd5-usercfg.bin"
```

脚本执行顺序与 2026-12-23 实测成功的原厂 `downver version` + `usercfg` 恢复完全一致：

| 顺序 | 名称 | 写入内容 | 目标偏移 | 擦除窗口 | 来源 |
|---|---|---|---|---|---|
| 1 | kernel | 0x67F284 B（6.5 MB） | `0x07700000` | `0x01000000` | 整包 `[0x22E004C..0x295F2D0)` |
| 2 | framework | 0x22E0000 B（36.6 MB） | `0x01700000` | `0x03000000` | 整包 `[0x0..0x22E0000)` |
| 3 | usercfg | 0x800000 B（8 MB） | `0x00D00000` | `0x00800000` | `mtd5-usercfg.bin` |
| 4 | **mtd1-uboot（最后）** | 0x300000 B（3 MB） | `0x00000000` | `0x00300000` | `mtd1-uboot.bin`（含原厂 Stage1/2、原厂 env，清掉 ZWRT hook 与槽位） |

每一步脚本都会：
- `/upload` 后核对设备返回的 `size`/`sha256` 与本地一致；
- `/flash-write ... async=1` 并轮询 `/flash-status` 到 `done`；
- 默认用 `/dump` 回读整段并按“跳过坏块后的连续数据 + 0xFF 尾部”逐字节比对（`--no-verify` 可关）。

本地文件校验：
- 官方整包必须是 45,216,464 B，MD5 `efce3af5672b9f46df2bca3123dc3a3f`（不匹配直接拒绝）；
- `mtd1-uboot.bin` 必须正好 3 MiB，`mtd5-usercfg.bin` 必须正好 8 MiB；
- 当前这套文件的 SHA-256：
  - `mtd1-uboot.bin`：`2a0f1882359c29aa73d9259181315642d03c5395e24ae0830ccb3d63374efb59`
  - `mtd5-usercfg.bin`：`850a4f632e11f9c7bfab077f9a88713638a7bf59ff78d77b3760f9379696e620`

### 手动等价步骤（不用脚本时）

```sh
# 以 kernel 为例：
curl -F "firmware=@kernel.bin" http://192.168.1.1/upload
# 记下 sha256 前 8 位 sha8，然后：
curl -X POST -d "confirm=<sha8>&off=0x7700000&max=0x1000000&async=1" http://192.168.1.1/flash-write
curl http://192.168.1.1/flash-status

# 最后写 mtd1：
curl -X POST -d "confirm=RESTORE-OEM&sha256=2a0f1882359c29aa73d9259181315642d03c5395e24ae0830ccb3d63374efb59" http://192.168.1.1/oem-unlock
curl -F "firmware=@mtd1-uboot.bin" http://192.168.1.1/upload
curl -X POST -d "confirm=<该文件sha256前8位>&off=0&max=0x300000&async=1" http://192.168.1.1/flash-write
curl http://192.168.1.1/flash-status
curl -X POST http://192.168.1.1/reboot
```

## 三、风险与注意

- **mtd1 永远是最后一步**：写入前任何失败都可以按 WPS 重新进 Failsafe；写 mtd1 时不要断电（约数秒），
  否则 ZWRT Failsafe 也会消失，只能 TTL + Stage1 xmodem 救砖。
- 解锁是**临时的**：重启自动复位；同一上电周期内可用 `/oem-lock` 手动恢复锁定。
- 绑定 SHA-256 是防误刷：即使门开着，`/flash-write off=0` 也只会接受与 `/oem-unlock` 同一 SHA-256 的 3 MiB 镜像。
- 写完 mtd1 重启后进入原厂 `U-Boot 2016.01-rc3` 与原厂系统；原厂登录凭据以写回的 `usercfg` 为准
  （`--skip-usercfg` 时以出厂默认凭据为准）。
- 本仓库只构建 `g7615`；不要把该补丁直接用于未验证的其它 ZX27913x 板型。

## 四、重建 / CI

push 到 `main`（改动 `patches/`、`restore_oem.py` 或 workflow）或手动 `workflow_dispatch`：
CI 会 checkout 上游钉定提交 → 依次 `git apply patches/*.patch` → 校验板级 profile 生成器可复现 →
`BOARDS_FILTER=g7615` 编译 → 运行 `test_zwrt_uboot_host.py` → 生成安装器 →
检查 uimg ≤ 262144 B → 打 artifact 并发布 Release。
