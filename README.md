# zwrt-uboot_G7615（G7615 V1 / ZX279132，带“原厂恢复门”与完整一键还原）

以**补丁方式**维护 G7615 V1 的 ZWRT U-Boot：在钉定的上游提交上打一个很小的补丁，
使设备不接 TTL、不进 OpenWrt，就能在 U-Boot Failsafe 里上传原厂备份并恢复整套原厂系统。

- 上游基线：`fxfall/zwrt-uboot` @ `a3b37edca0d39a1e44f00d9d1cd4ee3e632f719c`
- 补丁：`patches/0001-g7615-oem-stock-restore-gate.patch`
- PC 端一键还原脚本：`restore_oem.py`（仅标准库，Python 3.7+）
- CI：`.github/workflows/build.yml`（push 到 `main` 或手动触发，自动编译、校验槽位上限、发布 Release）

## 补丁做了什么

原版 ZWRT U-Boot 在软件与硬件两层把 `0x00000000..0x00d00000`（前 13 MiB）锁死，
而原厂系统除 kernel1/kernel2/framework/framework1/plugin_data 之外，还在这里放着
u-boot、others、parameter tags、wlan 四个分区。只写几段“启动必需分区”会留下 ZWRT 残留，
导致原厂服务异常（例如原厂 Web 界面起不来）。

补丁增加一个**临时、按启动周期生效**的“原厂恢复门”：

1. `POST /oem-unlock`，参数 `confirm=RESTORE-OEM&sha256=<64位小写hex>`（mtd1 镜像的 SHA-256）
   - 打开本次上电有效的门（RAM 变量，重启即失效）；
   - 门只允许写原厂低位四个分区窗口：
     - `u-boot` `0x00000000..0x00300000`（3 MiB，且上传镜像必须是绑定的 mtd1、SHA-256 必须一致）
     - `others` `0x00300000..0x00500000`（2 MiB）
     - `parameter tags` `0x00500000..0x00900000`（4 MiB）
     - `wlan` `0x00900000..0x00d00000`（4 MiB）
   - `/status` 中可见 `oem_restore:{unlocked,sha256}`。
2. `POST /oem-lock`：立即关门（重启也会自动关门）。
3. `POST /flash-write`（`off=&max=` 自定义区间路径）：
   - 目标 `< 0xd00000` 时必须已解锁，且 `off/max` 必须正好是上述 4 个原厂分区窗口之一；
   - 写 mtd1（`off=0&max=0x300000`）时，上传镜像必须 3 MiB 且 SHA-256 等于解锁时绑定的值，
     否则 `403 OEM_SHA_MISMATCH`；
4. 其余分区（`0xd00000` 以上）不需要解锁，走原有 `/upload` + `/flash-write`；坏块跳过/回读校验沿用原有逻辑。

不修改：启动流程、槽位布局、Web UI、分区表生成器、原厂 U-Boot 数据、其它板型配置。

## 原厂 Flash 布局（G7615 V1，256 MiB，除 128 KiB 块）

| 分区 | 物理偏移 | 大小 | 备份文件 |
|---|---|---|---|
| u-boot | `0x00000000` | 3 MiB | `mtd1-uboot.bin` |
| others | `0x00300000` | 2 MiB | `mtd2-others.bin` |
| parameter tags | `0x00500000` | 4 MiB | `mtd3-tags.bin` |
| wlan | `0x00900000` | 4 MiB | `mtd4-wlan.bin` |
| usercfg | `0x00d00000` | 8 MiB | `mtd5-usercfg.bin` |
| dbus | `0x01500000` | 2 MiB | `mtd8-dbus.bin` |
| kernel1（含 rootfs1） | `0x01700000` | 48 MiB | `mtd9-kernel1.bin` |
| kernel2（含 rootfs2） | `0x04700000` | 48 MiB | `mtd10-kernel2.bin` |
| framework | `0x07700000` | 16 MiB | `mtd6-framework.bin` |
| framework1 | `0x08700000` | 16 MiB | `mtd7-framework1.bin` |
| plugin_data | `0x09700000` | 104 MiB | `mtd11-plugin.bin` |

（`mtd12-rootfs1` / `mtd13-rootfs2` 是 kernel1/kernel2 的子分区，包含在 mtd9/mtd10 镜像内，无需单独写。）

## 一、把 U-Boot 刷进设备

**方式 A：当前在 OpenWrt/ZWRT 或原厂系统里（有 root shell）**

把 release 里的 `zwrt-uboot-install-g7615` 传到设备 `/tmp` 后：
```sh
chmod +x /tmp/zwrt-uboot-install-g7615
/tmp/zwrt-uboot-install-g7615 --check --force-board
/tmp/zwrt-uboot-install-g7615 --flash --force-board --reboot
```
（原厂系统的设备树 compatible 是 `zte,132s`，需要 `--force-board`。）

**方式 B：已经停在 ZWRT U-Boot Failsafe**
```sh
curl -F "firmware=@g7615-zx279132-uboot-xxx.uimg" http://192.168.1.1/upload
# 记下返回 sha256 前 8 位 sha8
curl -X POST -d "confirm=<sha8>&slot=both" http://192.168.1.1/uboot-update
curl -X POST http://192.168.1.1/reboot
```
重启后进入 Failsafe，`/status` 应出现 `oem_restore` 字段。

## 二、一键还原整套原厂（在 U-Boot Failsafe 里）

需要：ZTE 原厂备份目录（`mtd1-uboot.bin`、`mtd2-others.bin`、…、`mtd11-plugin.bin` 共 11 个文件，
脚本内置了每个文件应有的 MD5）。

```sh
# 设备停在 ZWRT U-Boot Failsafe（重上电时按 WPS 键，或系统内重启进入）
# 1) 先空跑校验备份完整性
python restore_oem.py --backup-dir "H:/新建文件夹/G7615全量备份_cur_ai" --dry-run

# 2) 正式还原（按提示输入 RESTORE）
python restore_oem.py --backup-dir "H:/新建文件夹/G7615全量备份_cur_ai"
```

脚本执行顺序（写完后最后 `/oem-lock` 并自动重启）：

| 顺序 | 分区 | 目标偏移 | 擦除窗口 | 来源 |
|---|---|---|---|---|
| 1 | plugin_data | `0x09700000` | `0x06800000` | `mtd11-plugin.bin` |
| 2 | framework1 | `0x08700000` | `0x01000000` | `mtd7-framework1.bin` |
| 3 | kernel2 | `0x04700000` | `0x03000000` | `mtd10-kernel2.bin` |
| 4 | kernel1 | `0x01700000` | `0x03000000` | `mtd9-kernel1.bin` |
| 5 | framework | `0x07700000` | `0x01000000` | `mtd6-framework.bin` |
| 6 | dbus | `0x01500000` | `0x00200000` | `mtd8-dbus.bin` |
| 7 | usercfg | `0x00d00000` | `0x00800000` | `mtd5-usercfg.bin` |
| — | `/oem-unlock` 绑定 mtd1 sha256 | | | |
| 8 | wlan | `0x00900000` | `0x00400000` | `mtd4-wlan.bin` |
| 9 | parameter tags | `0x00500000` | `0x00400000` | `mtd3-tags.bin` |
| 10 | others | `0x00300000` | `0x00200000` | `mtd2-others.bin` |
| 11 | **u-boot（最后）** | `0x00000000` | `0x00300000` | `mtd1-uboot.bin` |

每一步脚本都会：
- `/upload` 后核对设备返回的 `size`/`sha256` 与本地一致；
- `/flash-write ... async=1` 并轮询 `/flash-status` 到 `done`；
- 默认用 `/dump` 回读并按“跳过坏块后的连续数据”逐字节比对（`--no-verify` 可关）。

> 说明：旧版脚本只写了 kernel(官方包)/framework(官方包)/usercfg/mtd1 四段，
> 会留下 plugin_data、framework1、kernel2、dbus、wlan、parameter tags、others 的 ZWRT 残留，
> 原厂系统虽然能启动，但插件应用与 Web 界面等功能不完整。现在按上表 11 个分区一次写全。

## 三、风险与注意

- **mtd1 永远是最后一步**：写入前任何失败都可以按 WPS 重新进 Failsafe；写 mtd1 时不要断电，
  否则 ZWRT Failsafe 也会消失，只能 TTL + Stage1 救砖。
- 解锁是**临时的**：重启自动复位；同一上电周期内可用 `/oem-lock` 手动恢复锁定。
- 绑定 SHA-256 是防误刷：即使门开着，`/flash-write off=0` 也只接受与 `/oem-unlock` 同一 SHA-256 的 3 MiB 镜像。
- 脚本会对 11 个备份文件逐一做长度 + MD5 校验（`--dry-run` 可先空跑），任何不符直接拒绝。
- 本仓库只构建 `g7615`；不要把该补丁直接用于未验证的其它 ZX27913x 板型。

## 四、重建 / CI

push 到 `main`（改动 `patches/`、`restore_oem.py` 或 workflow）或手动 `workflow_dispatch`：
CI 会 checkout 上游钉定提交 → 依次 `git apply patches/*.patch` → 校验板级 profile 生成器可复现 →
`BOARDS_FILTER=g7615` 编译 → 运行 `test_zwrt_uboot_host.py` → 生成安装器 →
检查 uimg ≤ 262144 B → 打 artifact 并发布 Release。
