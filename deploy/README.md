# 部署组织级固件 Runner 池

GitHub 按工具链分配任务。两个常驻实例都能编译六个仓库的固件矩阵。每个实例同时执行一个任务，分别限制为 12 核 CPU 时间、16 GiB 内存和 768 个任务。节点使用锁定密码的系统账户 `github-runner`，不需要登录、SSH 密钥、Docker、sudo 或 linger。

## 访问策略

在组织的 **Settings → Actions → Runner groups** 中创建 `omnibci-firmware`。选择 **Selected repositories**，只授权 config/access.toml 中的六个私有仓库，禁止公共仓库。保留原有默认组策略。管理端的细粒度 Token 需要组织级 Self-hosted runners 读写权限。注册时只向节点传入短期注册令牌。

两个 ESP32 仓库的 gate 和 build 使用以下配置。STM32 使用同一组，将 labels 改为 `ncs-3-4-1`。原仓库级标签已停用，旧分支应同步工作流。

```yaml
runs-on:
  group: omnibci-firmware
  labels: esp-idf-6-1-1
```

[访问策略](../config/access.toml) 记录仓库全名、不可变 ID、工具链与挂载资源。启动钩子和命令行复查任务身份。仓库重建或更名后须重新审查授权和清单。

常驻 Runner 共用一个 Linux 账户。工作流能执行代码，仅允许同一信任范围内的项目使用这个组。保护工作流文件，禁止传入生产签名密钥。实例之间通过 systemd 隔离，任务前后清空项目工作区、临时结果和专用 HOME。工具链与编译缓存会复用。清理不能替代每次任务重建虚拟机。参阅 [GitHub 安全指南](https://docs.github.com/en/actions/reference/security/secure-use#hardening-for-self-hosted-runners)。

## 准备与安装

在 Linux x86-64 上准备 systemd 257+、用户命名空间、FUSE、Apptainer、Git、Python 3.12+、OpenSSL 3、Bash、GNU coreutils、tar、gzip、rsync 和 runuser。节点需要通过 HTTPS 访问 GitHub API、codeload.github.com、Actions 和产物存储。只读任务令牌仅供 API 读取仓库，签名下载地址不会携带 API 认证头，编译容器不接收令牌。编译容器禁用外网。

- 准备 `esp-idf_v6.1.1.sif` 和独立核对的 SHA-256。升级版本时同步调整环境配置和安装脚本和工作流标签。
- 准备管理员控制的依赖目录 `$deps`，其中 `lib/` 和 `actions/` 可为空。openSUSE 缺少 ICU 时，使用 `zypper download` 获取匹配的 libicu77 和 libicu77-ledata，用 `rpm -K` 验签后将真实库文件和 icudt77l.dat 提取至 lib/。可将固定版本的官方 Action 包存放到 `actions/actions_checkout/<提交>.tar.gz` 和 `actions/actions_upload-artifact/<提交>.tar.gz`。
- 从 GitHub 的组织 Runner 页面核对 Linux x64 安装包和 SHA-256。以下命令使用 Bash，变量分别指定可信的绝对路径和校验值。

WCH RISC-V GCC 12.2.0 镜像内置 CH585 EVT v1.9。新版 CH585F 和 BCIBand 直接使用镜像里的 SDK。为支持旧版 BCIBand，首次安装时将 `$ch585f` 指向 [CH585F 的历史快照](https://github.com/Omni-Intel/omnibci-fw-CH585F/tree/2a21bc75a05844f17aaac622169d326435254974)，其中包含旧版链接库。

执行 `sudo bash deploy/prepare-cross.sh "$sif_dir" "$ch585f/ch585"` 安装 Arm GNU 14.2.1、WCH 镜像和兼容旧版固件的两个静态库。只接受配置中固定的 SHA-256。已安装的节点用 `sudo bash deploy/prepare-cross.sh --check` 复查。已有实例需追加 `arm-gnu-14-2-1` 和 `wch-riscv-gcc-12-2-0` 标签。先检查池和归档服务，再将三个新仓库加入所选仓库列表。

准备 NCS。管理员用普通账户执行 [prepare-ncs.sh](prepare-ncs.sh)，通过 sudo 安装已核对 SHA-256 的独立只读 SIF 和固定提交的 HAL Git 副本。参数依次为 `ncs_v3.4.1.sif`、可信 SHA-256、可信的本地 HAL 仓库目录。脚本不覆盖已有副本。HAL 锁定提交须与固件仓库的 `NCS_REVISIONS.json` 一致。仅使用开发密钥。六个仓库共用同一 UID，任一工作流都可能读取宿主机密钥。只读挂载仅防止改写。授权新成员、引入第三方工作流或变更信任范围前需重新评估。

先执行 `account.sh` 建立系统组。第四个参数 `$dev_keys` 指向管理员持有的源目录，包含 `stm32-signing.pem`、`e73-signing.pem` 和 `dongle-signing.pem`。已有 SIF 与 HAL 的节点可以单独运行 `sudo bash "$stage/deploy/development-keys.sh" "$dev_keys"`。脚本按 [固定公钥指纹](../config/development.toml) 校验后一次安装，不覆盖已有副本。用 `--check` 代替路径可复查。指纹为 DER SubjectPublicKeyInfo 的 SHA-256，替换密钥前需评估已部署 MCUboot 的信任关系及历史包验签。

从审查过的 Git 提交导出。安装会拒绝覆盖正在工作的池。升级时先执行下方的归档迁移。

```bash
set -euo pipefail
python3 -B -m unittest discover -s tests
stage=$(mktemp -d)
git archive HEAD fw-builder fw_builder config deploy | tar -xC "$stage"
git rev-parse HEAD > "$stage/REVISION"
sudo bash "$stage/deploy/account.sh"
bash "$stage/deploy/prepare-ncs.sh" "$ncs_image" "$ncs_sha256" "$hal_repo" "$dev_keys"
sudo bash "$stage/deploy/install.sh" "$image" "$image_sha256" "$deps"
sudo systemctl enable --now omnibci-fw-archive.socket
```

[注册脚本](register.sh)在普通账户下校验并解包。每个实例使用一个新的组织级短期令牌。通过标准输入传入，避免写入历史和命令参数。

```bash
sudo -v
app=/opt/omnibci-fw-builder/pool/app
for slot in tr-fw-01 tr-fw-02; do
    read -rsp "Registration token for $slot: " token
    printf '\n'
    printf '%s\n' "$token" | sudo -n bash "$app/deploy/register.sh" "$slot" "$archive" "$runner_sha256"
    unset token
    sudo systemctl enable --now "omnibci-fw-pool@$slot.service"
done
```

扩容时先执行 `sudo bash "$stage/deploy/account.sh" tr-fw-03`，再单独注册和启动新实例。脚本拒绝覆盖已存在的 Runner 目录。仅在确认同名实例已经离线且应当替换时追加 `--replace`。

更新现有节点时，先按文末升级流程更新 Builder 和服务，确认每个实例都能读取两份 SIF 及 HAL，再在 GitHub 中为这两个实例追加 `ncs-3-4-1` 标签并授权 STM32 仓库。保留原有 ESP-IDF 标签。先部署 Builder 再启用固件工作流上传。Actions 保留开发包 7 天。

## 目录与归档

| 路径 | 用途 |
| --- | --- |
| `/opt/omnibci-fw-builder/pool/{app,lib,actions}` | root 维护的构建程序、依赖和 Action 缓存 |
| `/opt/omnibci-ci/images` | root 维护的镜像，服务只读使用四个 SIF |
| `/opt/omnibci-ci/keys/development` | root:github-runner，目录 0750、文件 0440，仅 NCS 容器挂载为 `/keys:ro` |
| `/opt/omnibci-ci/hal_stm32` | 固定提交的只读 HAL，保留独立 Git 元数据 |
| `/var/lib/github-runner/runners/<实例>` | Runner 凭据、检出目录、临时 HOME 和 jobs |
| `/var/lib/github-runner/cache/<实例>/<项目>/<环境>` | 并发任务独立使用的编译缓存 |
| `/var/lib/github-runner/projects/<项目>/{archive,failed}` | 归档服务和定时清理服务使用的持久数据 |

服务只读挂载受管的 `runner.path`，覆盖注册时缓存的 `.path`。Runner 的 PATH 包含 `/var/lib/github-runner/app`。每个 Job 的来源、构建树、产物和验证记录位于实例专用 jobs 目录。缓存按实例、仓库和环境分开。部署时 `doctor` 核对镜像摘要、挂载资源和运行时。镜像与配置由管理员只读维护，替换镜像时须更新固定摘要并重新检查。

## 归档迁移与切换

初装可跳过导入。升级时先检查新环境和候选仓库源码，等待所有实例空闲。停止旧清理定时器、两个池实例与旧归档 socket，等所有归档与清理进程退出。保留旧程序、依赖、单元、归档和对应工作流版本。

```bash
root=/var/lib/github-runner
sudo install -d -o github-runner -g github-runner -m 0700 "$root/projects-next"
sudo -u github-runner python3 -IB "$stage/deploy/import-archives.py" "$root/projects" "$root/projects-next"
sudo -u github-runner env FW_BUILDER_ARCHIVES="$root/projects-next" python3 -IB "$stage/deploy/retention.py"
```

脚本仅导入成功的开发包，验证旧校验文件和项目身份，复制并复查每份文件，新增 `build-info.json`。可在停机前预拷贝，停机后再次运行，已有条目必须逐字节一致。源目录和旧日志保留在备份中。确认计数与预览后，将原 projects 目录改名留存，将候选目录改名为 projects，按安装流程部署并恢复归档 socket、实例与定时器。迁移脚本位于源码包，执行时需确保服务账户可读取脚本及配置。

验证失败时停池，保存新数据，恢复原目录名和单元、程序、配套工作流并重载 systemd。不要用旧归档服务接收新协议。更新 Builder 后须同步所有活动分支的工作流。

## 验收与清理

```bash
app=/opt/omnibci-fw-builder/pool/app
sudo -u github-runner "$app/fw-builder" doctor
sudo -u github-runner "$app/fw-builder" history
sudo -u github-runner env FW_BUILDER_ARCHIVES=/var/lib/github-runner/projects python3 -IB "$app/deploy/retention.py"
sudo bash "$stage/deploy/activate-retention.sh"
systemctl is-active omnibci-fw-archive.socket omnibci-fw-pool@tr-fw-{01,02}.service omnibci-fw-retention.timer
```

先检查预览，再启用定时器。每日 03:15 检查。标签永久保留，main 和 master 保留 180 天，其他分支和 PR 保留 30 天，各仓库每个归档名称至少保留最近 10 次验证成功的记录。异常目录跳过并报告。
