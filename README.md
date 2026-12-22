# OmniBCI Firmware Builder

在 Linux 上按 Git 提交编译 ESP32-C3 和 STM32 系列固件。构建器在无外网的 Apptainer 容器中运行。ESP32 和 STM32 开发包通过校验后归档并提供下载。

| 项目 | 固件仓库 | 板型 | 设备 |
| --- | --- | --- | --- |
| `esp32` | [omnibci-fw-esp32](https://github.com/Omni-Intel/omnibci-fw-esp32) | `legacy` | 旧版 OmniBCI-8CH |
| `esp32` | 同上 | `v1` | EEG-8-V1 |
| `esp32-v2` | [omnibci-fw-esp32-v2](https://github.com/Omni-Intel/omnibci-fw-esp32-v2) | `v2` | EEG-8-V2 |
| `stm32` | [omnibci-fw-stm32](https://github.com/Omni-Intel/omnibci-fw-stm32) | `release` | 两个 STM32 变体、E73、Dongle |

**先核对实物，再选固件。** 不同板型不能混刷。产物未做生产签名或实板验收，流水线不烧录、不访问串口、不创建 Release。

## 获取 ESP32 固件

打开对应固件仓库的 **Actions**，按提交找到成功的运行，在 **Artifacts** 下载带板型、完整 SHA 和运行次数的 ZIP。GitHub 保留 7 天。PR 测试使用 GitHub 的合并提交，分支推送使用分支提交。需要复现一个分支提交时，请核对 `manifest.json` 中的 `commit`。

| 文件 | 用途 |
| --- | --- |
| `*-factory.bin` | 从地址 0 开始的合并镜像，含引导程序、分区表、初始 OTA 数据和应用 |
| `*-ota.bin` | 同一板型、兼容分区布局的应用镜像 |
| `*.elf` | 调试符号 |
| `manifest.json` | 设备、版本、源码与 Builder 提交、SIF 摘要、运行编号和产物校验值 |
| `*-manifest.json` | Legacy 和 V1 的固件仓库原始清单 |
| `SHA256SUMS` | 对解压后的文件执行 `sha256sum -c SHA256SUMS` |

## STM32 开发固件

使用 [NCS v3.4.1 镜像和配套 HAL](deploy/README.md#准备与安装)。先按部署说明准备开发密钥，确保本地账户有读取权限。只编译可信提交，容器内的代码可以读取这三把密钥。

```bash
./fw build stm32 --repo ../omnibci-fw-stm32 --images ./images --hal /opt/omnibci-ci/hal_stm32
```

[验证程序](firmware/ncs.py)核对 STM32、E73、Dongle 的固定开发公钥指纹，运行 `build.py --target release`，保持 `PRODUCTION=OFF`。编译容器使用 MCUboot imgtool 验签。任务结束后清理 NCS 缓存、临时目录和原始日志。

从 Actions 下载 `omnibci-fw-stm32-development-*`（保留 7 天），解压 ZIP 后用 `./fw verify <目录>`（需要 OpenSSL）核对 SHA-256、归档成员、版本及四份 MCUboot 开发签名。外层 `manifest.json` 记录提交、运行编号与开发公钥。解开 `.tar.xz` 得到固件原始清单、两份构建元数据、四份出厂 HEX 和四份升级 BIN。两个 STM32 变体均启用电池采样，`battery-sense-status-log` 额外启用状态日志，共用 E73 和 Dongle。升级前确认设备信任对应开发公钥，板型与分区布局匹配。

## ESP32 本地构建

需要 Linux、Python 3.12+、Git、Apptainer 和 [ESP-IDF SIF](https://github.com/Omni-Intel/container-images/tree/main/apptainer)。当前配置见 [targets.toml](firmware/targets.toml)。将 `esp-idf_v6.1.1.sif` 放入 `/home/container` 或用 `--images` 指定目录。

```bash
./fw list
./fw build esp32 --repo ../omnibci-fw-esp32 --board legacy --ref HEAD
./fw build esp32 --repo ../omnibci-fw-esp32 --board v1 --ref origin/master
./fw build esp32-v2 --repo ../omnibci-fw-esp32-v2
./fw history esp32 --board v1
./fw history esp32-v2
./fw verify /path/to/unpacked-bundle
```

省略 `--board` 时编译所选仓库的所有板型。`--ref` 支持本地 Git 可解析的提交、分支和标签。先自行 fetch。构建器从指定提交导出源码，忽略未提交的改动，拒绝符号链接，不递归检出子模块。不要把密钥或设备数据提交进固件仓库。

```text
$OMNI_FW_ROOT/<project>/
├── archive/<board>/<full-sha>/<run-id>-<attempt>/
│   ├── build.log
│   └── dist/
├── failed/<board>/<full-sha>/<run-id>-<attempt>.log
└── cache/<board>/
```

节点归档位于 `/var/lib/github-runner/projects`，查询时按[运维说明](deploy/README.md#验收与清理)指定数据目录。本地命令的 `OMNI_FW_ROOT` 默认是 `~/.local/share/omnibci-fw-builder`，本地运行号以 `local-` 开头。成功后才将结果目录整体移入归档。仅 ESP32 失败时保留编译日志。启用[节点归档清理](deploy/README.md#验收与清理)后，PR 和普通分支保留 30 天，`main` 和 `master` 保留 180 天，标签永久保留。每个板型至少保留最近 10 次校验成功的 CI 构建。ESP32 CI 将缓存放在 `/var/lib/github-runner/cache/<实例>/<项目>/<板型>`，每份上限为 1 GiB。

## 自动编译

CI 通过 GitHub API 下载本次提交的源码包，核对归档头的完整提交 ID，并拒绝链接和目录穿越。分支去重查询精确标签并解析附注标签。

三个私有仓库共用组织组 `omnibci-firmware`。ESP32 使用 `esp-idf-6-1-1`，STM32 使用 `ncs-3-4-1`。STM32 去重按三份 VERSION 精确匹配 `stm32-v<版本>_e73-v<版本>_dongle-v<版本>` 标签。每个任务独立调度，Legacy 和 V1 可并行构建。工作流必须指定新组和工具链标签。旧分支须先同步工作流。

以下为 ESP32 流程。

```mermaid
flowchart LR
    E[推送或同仓库 PR] --> G[选择目标和检查标签]
    M[手动选择板型] --> G
    G --> B[按工具链选择空闲 Runner]
    B --> T[离线运行 CTest 和 Python 测试]
    T --> C[ESP-IDF 编译]
    C --> V[核对应用描述和分区]
    V --> D[归档服务复核并保存]
    D --> A[GitHub Actions 下载]
```

- 分支推送构建全部板型。若检查时同一提交已有精确版本标签，分支只运行检查任务，由 `v*` 标签工作流编译。晚到的标签可能再次触发编译。
- Legacy 和 V1 使用 `v` 加 `VERSION`。V2 要求 `VERSION` 与 `main/board_config.h` 中的版本一致，标签前缀使用小写 `v`，例如 `V2.00` 对应 `v2.00`。
- 同仓库 PR、标签推送和手动运行始终执行。手动运行需要工作流已进入默认分支。可选单个板型或全部。
- [编译脚本](firmware/compile.sh) 对 Legacy、V1 和 V2 统一调用各固件仓库根目录的 `build.py`。只有 Legacy 和 V1 在缺少根目录入口时会使用 `tools/build.py`。源码只读，构建目录和 HOME 每次独立创建。
- [校验逻辑](firmware/artifacts.py) 检查 ESP32-C3 应用内嵌的板型和版本、应用摘要、工厂镜像内的应用、双槽分区和初始 OTA 元数据。SHA-256 只能发现内容变化，发布时仍须独立核实来源和签名。

[部署与排障](deploy/README.md)介绍用户服务、Runner 隔离和更新流程。修改构建器后请运行 `python3 -B -m unittest discover -s tests -v`，再用实际固件和 SIF 做端到端验证。
