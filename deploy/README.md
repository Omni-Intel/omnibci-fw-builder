# 部署与运维指南

本节点通过 GitHub Release 纯文本部署包安装和升级 `fw-builder`，无需克隆 Git 仓库。工具链 SIF 镜像由 [container-images](https://github.com/Omni-Intel/container-images/tree/main/apptainer) 构建，Runner 安装包按 [dependencies.toml](../config/dependencies.toml) 从官方 Release 下载或通过 `--runner-package` 离线导入。

## 目录结构与隔离

```text
/opt/omnibci-fw-builder/                 root 管理
├── admin                               节点管理脚本（root:root 0755）
├── app/                                当前版本，原子切换
│   ├── fw-builder
│   ├── fw_builder/
│   ├── config/
│   ├── deploy/
│   ├── VERSION
│   └── REVISION
├── runner/
│   ├── pool.toml                       本机实例前缀与目标数量
│   ├── packages/                       经 SHA-256 校验的官方 Runner 安装包
│   └── instances/<slot>/               独立 Runner 程序与注册凭据（0700）
├── lib/                                ICU 等 Runner 依赖
├── actions/                            离线 Action 缓存
├── images/                             四个 SIF（root:root 0444）与 .metadata.json
├── keys/development/                   开发签名私钥（root:github-runner 0440）
├── .previous/                          上一次升级的回退快照（仅 root 可访问）
│   └── keys/                           本次替换前的完整开发密钥（如有）
├── runtime/<slot>/                     独立的 work、diag、home、jobs 与挂载点
├── cache/<project>/<environment>/      同项目、同工具链的 Worker 共享 ccache
└── projects/<project>/                 持久化归档与失败记录

/run/fw-builder.sock                    归档服务 Unix socket
```

- 每个 Runner 实例以锁定密码的系统账户 `github-runner` 运行。systemd 为每个实例屏蔽 `runner/instances/` 和 `runtime/` 父目录，只把本实例映射到服务内的 `/opt/omnibci-fw-builder/runtime/%i/runner`，并分别绑定 `work/` 和 `diag/`，同时将 `.path` 以只读方式覆盖，确保同 UID 兄弟实例之间无法互访凭据和工作区。
- 归档服务（`omnibci-fw-archive@.service`）与清理服务（`omnibci-fw-retention.service`）均通过 `InaccessiblePaths` 屏蔽 `/opt/omnibci-fw-builder/keys` 和 `/opt/omnibci-fw-builder/runner`。
- 节点授权策略默认使用包内 `config/access.toml`；若节点存在受 root 保护的 `/opt/omnibci-fw-builder/access.toml`，则优先使用该本机策略且升级时保留。独立 V2 仓库已停止构建，使用本机策略的节点也应移除 `[repositories.esp32-v2]`。保留 `projects/esp32-v2/archive/` 下的归档。包内 `archive_only` 只供 `history` 读取，不授予构建和写入权限，也不参与定时清理。

新建的 `github-runner` 系统账户使用 `/nonexistent` 作为登记主目录，禁止登录。注册和运行时显式使用 `runtime/<slot>/home`。每次任务前后只清空本实例的 HOME、jobs 和项目工作区。Runner 无法直接访问 `projects/`，通过归档 socket 提交结果。归档和定时清理服务也无法访问 `runtime/`、`cache/`。

## 管理入口

首次安装或离线升级时，在已校验的 Release 解压目录执行 `sudo ./deploy/apply.sh`。安装器会在部署根目录创建普通文件 `admin`。日常管理先进入部署根目录。

```bash
cd /opt/omnibci-fw-builder
sudo ./admin status
```

`admin` 检查 root 权限，按脚本自身的位置调用当前版本的 `app/deploy/admin.py`。升级或回退时保持在部署根目录，避免当前工作目录随 `app/` 一起被替换。固件工作流继续使用 `fw-builder`。

### 替换旧节点

采用全新安装。先在旧部署目录之外备齐发行包、四个镜像、开发密钥、Runner 包和依赖。停止调度，等任务、自更新和归档结束后停用并禁用旧实例、清理定时器和归档 socket，移除 GitHub 里的旧注册，再清理旧服务文件与目录。需要保留的历史归档须在清理前单独导出。旧缓存、工作区和注册无需迁移。清理后按下文重新安装，可复用已释放的实例名。

## 共享编译缓存

仅在 `config/environments.toml` 中设置 `cache = true` 的环境持久化缓存。默认四种工具链全部开启。每个项目与环境组合独立设置容量，NCS 为 `2G`，ESP-IDF、Arm GNU 和 WCH 各为 `1G`，默认 7 个目录共计 `9G`。ccache 按 `cache_max_size` 自动清理，可使用正整数加 K、M 或 G。硬链接模式关闭。增加实例不会增加缓存副本。更新配置后执行部署入口以准备新的目录。

升级前先准备带 ccache 的 Arm GNU 和 WCH 镜像。Arm 使用 CMake 的 C/C++ launcher，WCH 通过 `WCH_TOOLCHAIN_BIN` 调用包装后的 GCC。`doctor` 在独立临时目录检查启用缓存的镜像能否使用 ccache。使用旧镜像时需通过 `--images` 一同更新。

`doctor` 还会按节点实际授权策略检查每个已启用的共享缓存目录，核对所有者、组和权限，并检查服务账户能否读写和进入目录。

`fw-builder exec` 只将当前项目和环境的目录读写挂载到 `/ccache`。禁用缓存的环境使用任务私有目录，`--verify` 每次使用全新的临时目录。宿主工作流以同一账户运行，能访问共享缓存，项目分目录只隔离构建输入。只允许相互信任的仓库使用此 Runner 组。

```bash
cd /opt/omnibci-fw-builder
sudo ./admin cache status                  # 查看各目录的状态和空闲时的字节数
sudo ./admin cache clean --project esp32   # 仅清理 esp32
sudo ./admin cache clean                   # 清空所有空闲编译缓存
sudo ./admin cache prune                   # 清理已移除或已禁用的环境缓存
```

普通编译持有共享锁，多个 Worker 可以并行使用同一目录。清理需要独占锁，遇到 `busy` 时跳过并报告，任务结束后可重试。命令只处理编译缓存，保留 Runner 注册、Actions 缓存和固件归档。

## 环境要求

Linux x86-64 或 ARM64、支持 renameat2 目录交换的文件系统、systemd 257+、用户命名空间、FUSE、Apptainer、Python 3.12+、OpenSSL 3、Bash、GNU coreutils、tar 和 gzip。节点需访问 GitHub API、`codeload.github.com`、Actions 与 Release 下载域。构建容器禁用外网。

## 新节点首装

下载目标版本的 `omnibci-fw-builder-vX.Y.Z.tar.gz` 和 `SHA256SUMS`，验证后解压：

```bash
sha256sum -c SHA256SUMS
tar -xzf omnibci-fw-builder-vX.Y.Z.tar.gz
cd omnibci-fw-builder-vX.Y.Z
```

准备包含四个 SIF 的目录（`esp-idf_v6.1.1.sif`、`ncs_v3.4.1.sif`、`arm-gnu_v14.2.1.sif`、`wch-riscv-gcc_v12.2.0.sif`）、开发密钥目录（`stm32-signing.pem`、`e73-signing.pem`、`dongle-signing.pem`）及外部依赖目录（`lib/`、`actions/`）：

```bash
sudo ./deploy/apply.sh \
    --images /data/firmware-images \
    --keys /data/development-keys \
    --deps /data/runner-deps \
    --prefix tr-fw \
    --slots 2
```

- `lib/` 需包含同一版本的 ICU 动态库（含 libicuuc 和 libicui18n）及数据文件。安装器重建 soname 链接，验收时以服务账户加载。把各固件工作流锁定的 Action 包放到 `actions/actions_upload-artifact/<commit>.tar.gz` 等允许的目录，文件名与归档内 Git 提交须一致。
- 如需先验收节点，可指定 `--slots 0`。检查通过后进入部署根目录，执行 `sudo ./admin scale 1 --runner-package /data/actions-runner-linux-x64-2.338.2.tar.gz`。零实例也会启用归档和定时清理。仅首次需要注册时才导入 Runner 包。
- 离线节点可追加 `--runner-package /data/actions-runner-linux-x64-2.338.2.tar.gz`。
- 若首装缺少任何必需输入，脚本会一次性列出全部缺项并中止。
- 需要注册新 Runner 时，短期组织级注册令牌通过交互提示或标准输入传入，不写入参数、日志或配置。解包后若注册失败，可用新令牌重试原命令。若仅有部分注册文件，先核实实例身份，脚本会拒绝覆盖。

## 常规升级与镜像替换

日常升级从 GitHub Release 下载并校验部署包。可选择最新版本或指定版本。

```bash
cd /opt/omnibci-fw-builder
sudo ./admin upgrade                    # 最新版本
sudo ./admin upgrade --version v1.0.1   # 指定版本
```

离线升级时，在新版本解压目录执行 `sudo ./deploy/apply.sh`。如果管理脚本缺失、内容损坏或权限异常，在已校验的同版本解压目录重新执行该命令即可修复。若 `admin` 是软链接或其他特殊文件，须先核实并处理冲突。

仅更新外部资产时，直接使用已安装的版本。镜像目录须包含全部四个 SIF，依赖目录须包含完整的 `lib/` 和 `actions/`。

```bash
cd /opt/omnibci-fw-builder
sudo ./admin apply --images /data/firmware-images
sudo ./admin apply --deps /data/runner-deps
```

- 安装器获取互斥锁，在空闲窗口原子替换 `app/` 或镜像并刷新 `images/.metadata.json`。
- 程序、配置、单元和镜像均无变化时，检查目标实例状态。补启意外停止的实例，保持正常运行的实例不变。等待空闲超时会恢复本次操作已经停止的服务。
- 常规升级保留 `pool.toml` 中的目标数量（包括 `0`）、已有注册凭据、编译缓存、开发密钥和历史归档。

相同版本重新执行会检查管理入口、归档 socket、清理 timer 和实例状态，修复缺失的入口或意外停止的服务。确认首次注册及远端在线状态需到 GitHub 组织 Runner 页面查看。

## 开发签名密钥

安装器在停机前核对三把私钥与目标发行包 `config/development.toml` 中的公钥指纹。未传 `--keys` 时使用现有密钥。指纹匹配且文件集合完整时，安装器会自动修复目录和文件的所有者、组及权限。目录应为 `root:github-runner 0750`，私钥应为 `root:github-runner 0440`。密钥缺失、目录有额外条目或指纹不符时，先检查输入，服务保持运行。

重新导入与当前版本指纹匹配的三把开发私钥时，在部署根目录执行以下命令。

```bash
cd /opt/omnibci-fw-builder
sudo ./admin apply --keys /data/development-keys
```

轮换到新指纹时，在包含新指纹的发行包解压目录执行 `sudo ./deploy/apply.sh --keys /data/development-keys`，同时更新应用和密钥。

替换前，安装器先将完整的旧密钥集复制到仅 root 可访问的临时目录。复制失败会在停机前中止。成功升级后，旧密钥保存在 `.previous/keys/`，目录权限为 `0700`，文件权限为 `0600`。下次升级可能替换该快照，长期备份请单独保管。

## Runner 数量管理

`--slots N` 和 `./admin scale N` 接受 `0` 至 `99` 的整数。

```bash
cd /opt/omnibci-fw-builder
sudo ./admin status    # 只读查询本地注册文件、运行状态与版本
sudo ./admin scale 4   # 扩容至 4，保留 01/02，补齐 03/04
sudo ./admin scale 1   # 按 04/03/02 顺序优雅缩容
sudo ./admin scale 0   # 等待任务结束后暂停全部 Runner（归档与清理独立运行）
sudo ./admin scale 2   # 恢复 01/02
```

缩容时先确认目标实例无 `Runner.Worker`、自更新或任务目录残留，再通过信号冻结 `Runner.Listener` 并二次确认空闲后停止禁用。超时或无法确认状态时保留运行实例并报错，禁止强杀任务。缩容不注销、不删除实例目录。

## 检查与回退

```bash
cd /opt/omnibci-fw-builder
sudo ./admin check
sudo -u github-runner ./app/fw-builder doctor
sudo -u github-runner ./app/fw-builder history --limit 20
```

新版之间升级失败时，安装器会先排空已启动的实例，再恢复此前的应用、依赖、池配置和服务状态。若排空或恢复本身失败，会报告保留的 `.recovery-*` 目录，请先核实服务和快照再重试。全新安装没有上一版本，修复输入后可重新执行安装。

已有成功升级记录时可人工回退：

```bash
cd /opt/omnibci-fw-builder
sudo ./admin rollback
```

安装器在 `.previous/` 中保留上一版 `app/`、`lib/`、`actions/`、配套 systemd 单元和本轮通过 `--images` 替换的旧镜像。请给镜像备份和临时副本预留磁盘空间。

**如果快照包含 `keys/`，回退会同时恢复旧密钥，并按旧版指纹校验。** 没有密钥备份时沿用当前密钥。回退会按还原后的镜像刷新元数据，并按恢复后的配置和节点授权策略补建共享缓存目录。已清理的缓存内容需在后续编译时重新生成。`doctor` 通过后再恢复服务。人工回退保留当前 `pool.toml`、注册凭据、已有缓存内容和新产生的归档。

## 保留策略

`omnibci-fw-retention.timer` 每日 03:15 运行。标签构建永久保留，`main`/`master` 保留 180 天，其他分支和 PR 保留 30 天，每个仓库和归档名称至少保留最近 10 次验证成功的记录。

## 可选的 Runner HTTPS 路由

如果 GitHub Actions 在解析 Action 或上传产物时超时，先检查 TCP 重传，并用相同地址比较正常连接与较小 MSS 的连接。确认较小报文有效后，在使用 NetworkManager、systemd、iproute2 和单个 IPv4 默认网关的节点上，从解压的发布包根目录执行以下命令。选择两个 Runner 都空闲的时间操作。

```bash
sudo bash deploy/hooks/network.sh install
systemctl is-enabled omnibci-fw-network.service
systemctl is-active omnibci-fw-network.service
ip -4 rule show
ip -4 route show table 48468
ip -4 route get "$(getent ahostsv4 api.github.com | awk 'NR==1 {print $1}')" ipproto tcp dport 443 uid "$(id -u github-runner)"
```

仅匹配当前 `github-runner` UID 的 IPv4 TCP 443。优先级 30467 先查主表的非默认路由，30468 再查表 48468，沿用默认网关和设备，设置 MTU 1240、advmss 1200。TCP 选项可能使实际 MSS 更低。该账户访问其他外部 HTTPS 服务也适用。网卡、主表、IPv6、UDP 及其他账户不变。启用前确保这两个优先级和路由表空闲。

安装器单独部署 `/usr/local/libexec/omnibci-fw-network`、同名 systemd 服务、Runner 模板的排序配置及 NetworkManager 的 `90-omnibci-fw-network` 钩子。服务随系统启动，网络事件触发刷新。无可用网关时移除策略。用 `sudo systemctl reload omnibci-fw-network.service` 手动刷新。升级策略时从新版包再次执行安装命令，常规 Builder 更新不自动启用此策略。

回滚用 `sudo systemctl disable --now omnibci-fw-network.service`。确认两条规则和表中的默认路由均消失，禁用后的网络事件不会重新启用服务。用 `sudo systemctl enable --now omnibci-fw-network.service` 恢复。
