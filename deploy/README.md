# 部署与运维指南

本节点通过 GitHub Release 纯文本部署包安装和升级 `fw-builder`，无需克隆 Git 仓库。工具链 SIF 镜像由 [container-images](https://github.com/Omni-Intel/container-images/tree/main/apptainer) 构建，Runner 安装包按 [dependencies.toml](../config/dependencies.toml) 从官方 Release 下载或通过 `--runner-package` 离线导入。

## 目录结构与隔离

```text
/opt/omnibci-fw-builder/                 root 管理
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
└── keys/development/                   开发签名私钥（root:github-runner 0440）

/var/lib/github-runner/                 运行状态，升级保留
├── runners/<slot>/                     work、diag、home、jobs 与挂载点
├── cache/<slot>/<project>/<env>/       编译缓存
└── projects/<project>/                 archive、failed

/run/fw-builder.sock                    归档服务 Unix socket
```

- 每个 Runner 实例以锁定密码的系统账户 `github-runner` 运行。systemd 为每个实例屏蔽 `runner/instances/` 父目录，只把本实例映射到服务内的 `/var/lib/github-runner/runners/%i/runner`，并分别绑定 `work/` 和 `diag/`，同时将 `.path` 以只读方式覆盖，确保同 UID 兄弟实例之间无法互访凭据和工作区。
- 归档服务（`omnibci-fw-archive@.service`）与清理服务（`omnibci-fw-retention.service`）均通过 `InaccessiblePaths` 屏蔽 `/opt/omnibci-fw-builder/keys` 和 `/opt/omnibci-fw-builder/runner`。
- 节点授权策略默认使用包内 `config/access.toml`；若节点存在受 root 保护的 `/opt/omnibci-fw-builder/access.toml`，则优先使用该本机策略且升级时保留。

## 环境要求

Linux x86-64 或 ARM64、systemd 257+、用户命名空间、FUSE、Apptainer、Python 3.12+、OpenSSL 3、Bash、GNU coreutils、tar 和 gzip。节点需访问 GitHub API、`codeload.github.com`、Actions 与 Release 下载域。构建容器禁用外网。

## 新节点首装

下载目标版本的 `omnibci-fw-builder-vX.Y.Z.tar.gz` 和 `SHA256SUMS`，验证后解压：

```bash
sha256sum -c SHA256SUMS
tar -xzf omnibci-fw-builder-vX.Y.Z.tar.gz
cd omnibci-fw-builder-vX.Y.Z
```

准备四个 SIF 目录（`esp-idf_v6.1.1.sif`、`ncs_v3.4.1.sif`、`arm-gnu_v14.2.1.sif`、`wch-riscv-gcc_v12.2.0.sif`）、开发密钥目录（`stm32-signing.pem`、`e73-signing.pem`、`dongle-signing.pem`）及外部依赖目录（`lib/`、`actions/`）：

```bash
sudo ./deploy/apply.sh \
    --images /data/firmware-images \
    --keys /data/development-keys \
    --deps /data/runner-deps \
    --prefix tr-fw \
    --slots 2
```

- 离线节点可追加 `--runner-package /data/actions-runner-linux-x64-2.338.2.tar.gz`。
- 若首装缺少任何必需输入，脚本会一次性列出全部缺项并中止。
- 需要注册新 Runner 时，短期组织级注册令牌通过交互提示或标准输入传入，不写入参数、日志或配置。解包后若注册失败，可用新令牌重试原命令。若仅有部分注册文件，先核实实例身份，脚本会拒绝覆盖。

## 常规升级与镜像替换

从新版本解压目录执行：

```bash
sudo ./deploy/apply.sh
```

或使用已安装的管理员入口直接从 GitHub Release 下载校验升级：

```bash
sudo fw-builder-admin upgrade
sudo fw-builder-admin upgrade --version v1.0.1
```

替换同名 SIF 镜像（无需修改 Git 或重新发布 Builder）：

```bash
sudo ./deploy/apply.sh --images /data/firmware-images
```

- 安装器获取互斥锁，在空闲窗口原子替换 `app/` 或镜像并刷新 `images/.metadata.json`。
- 程序、配置、单元和镜像均无变化时，检查目标实例状态。补启意外停止的实例，保持正常运行的实例不变。等待空闲超时会恢复本次操作已经停止的服务。
- 升级保留 `pool.toml` 中的目标数量（包括 `0`）、已有注册凭据、编译缓存、私钥和历史归档。

## Runner 数量管理

`--slots N` 和 `fw-builder-admin scale N` 接受 `0` 至 `99` 的整数：

```bash
sudo fw-builder-admin status    # 查看目标数、已配置数、启用数、运行数、忙闲与版本
sudo fw-builder-admin scale 4   # 扩容至 4，保留 01/02，补齐 03/04
sudo fw-builder-admin scale 1   # 按 04/03/02 顺序优雅缩容
sudo fw-builder-admin scale 0   # 等待任务结束后暂停全部 Runner（归档与清理独立运行）
sudo fw-builder-admin scale 2   # 恢复 01/02
```

缩容时先确认目标实例无 `Runner.Worker`、自更新或任务目录残留，再通过信号冻结 `Runner.Listener` 并二次确认空闲后停止禁用。超时或无法确认状态时保留运行实例并报错，禁止强杀任务。缩容不注销、不删除实例目录。

## 检查与回退

```bash
sudo fw-builder-admin check
sudo -u github-runner /opt/omnibci-fw-builder/app/fw-builder doctor
sudo -u github-runner /opt/omnibci-fw-builder/app/fw-builder history --limit 20
sudo -u github-runner env FW_BUILDER_ARCHIVES=/var/lib/github-runner/projects \
    python3 -EBs -m fw_builder.retention
```

若升级检查失败，`apply.sh` / `upgrade` 会自动回退上一版本。也可人工回退：

```bash
sudo fw-builder-admin rollback
```

安装器在 `.previous/` 中保留上一版 `app/`、配套 systemd 单元和本轮通过 `--images` 替换的旧镜像。请给镜像备份和临时副本预留磁盘空间。回退时按还原后的文件重新生成镜像元数据，`doctor` 通过后再恢复服务。回退保留当前 `pool.toml`、私钥、注册凭据、缓存和新产生的归档。

## 保留策略

`omnibci-fw-retention.timer` 每日 03:15 运行。标签构建永久保留，`main`/`master` 保留 180 天，其他分支和 PR 保留 30 天，每个仓库和归档名称至少保留最近 10 次验证成功的记录。
