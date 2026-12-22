# 部署组织级固件 Runner 池

GitHub 按工具链分配任务。两个常驻实例都能编译 Legacy、V1、V2 和 STM32 完整矩阵。每个实例同时执行一个任务，分别限制为 12 核 CPU 时间、16 GiB 内存和 768 个任务。节点使用锁定密码的系统账户 `github-runner`，不需要登录、SSH 密钥、Docker、sudo 或 linger。

## 访问策略

在组织的 **Settings → Actions → Runner groups** 中创建 `omnibci-firmware`。选择 **Selected repositories**，只授权三个私有仓库 `Omni-Intel/omnibci-fw-esp32`、`Omni-Intel/omnibci-fw-esp32-v2` 和 `Omni-Intel/omnibci-fw-stm32`，禁止公共仓库。保留原有默认组策略。管理端的细粒度 Token 需要组织级 Self-hosted runners 读写权限。注册时只向节点传入短期注册令牌。

两个 ESP32 仓库的 gate 和 build 使用以下配置。STM32 使用同一组，将 labels 改为 `ncs-3-4-1`。原仓库级标签已停用，旧分支应同步工作流。

```yaml
runs-on:
  group: omnibci-firmware
  labels: esp-idf-6-1-1
```

[项目清单](../firmware/targets.toml)记录仓库全名、不可变 ID、板型及工具链版本。启动钩子比对 GitHub 事件及项目清单，拒绝来自其他仓库的 PR。gate 和 build 分别复查项目身份。仓库重建或更名后须重新审查授权和清单。

常驻 Runner 共用一个 Linux 账户。工作流能执行代码，仅允许同一信任范围内的项目使用这个组。保护工作流文件，禁止传入生产签名密钥。实例之间通过 systemd 隔离，任务前后清空项目工作区、临时结果和专用 HOME。工具链与编译缓存会复用。清理不能替代每次任务重建虚拟机。参阅 [GitHub 安全指南](https://docs.github.com/en/actions/reference/security/secure-use#hardening-for-self-hosted-runners)。

## 准备与安装

在 Linux x86-64 上准备 systemd 257+、用户命名空间、FUSE、Apptainer、Git、Python 3.12+、OpenSSL 3、Bash、GNU coreutils、tar、gzip、rsync 和 runuser。节点需要通过 HTTPS 访问 GitHub API、codeload.github.com、Actions 和产物存储。只读任务令牌仅供 API 读取仓库，签名下载地址不会携带 API 认证头，编译容器不接收令牌。编译容器禁用外网。

- 准备 `esp-idf_v6.1.1.sif` 和独立核对的 SHA-256。升级版本时同步调整项目清单、安装脚本、服务模板和工作流标签。
- 准备管理员控制的依赖目录 `$deps`，其中 `lib/` 和 `actions/` 可为空。openSUSE 缺少 ICU 时，使用 `zypper download` 获取匹配的 libicu77 和 libicu77-ledata，用 `rpm -K` 验签后将真实库文件和 icudt77l.dat 提取至 lib/。可将固定版本的官方 Action 包存放到 `actions/actions_checkout/<提交>.tar.gz` 和 `actions/actions_upload-artifact/<提交>.tar.gz`。
- 从 GitHub 的组织 Runner 页面核对 Linux x64 安装包和 SHA-256。以下命令使用 Bash，变量分别指定可信的绝对路径和校验值。

先准备 NCS。管理员用普通账户执行 [prepare-ncs.sh](prepare-ncs.sh)，通过 sudo 安装已核对 SHA-256 的独立只读 SIF 和固定提交的 HAL Git 副本。参数依次为 `ncs_v3.4.1.sif`、可信 SHA-256、可信的本地 HAL 仓库目录。脚本不覆盖已有副本。HAL 锁定提交须与固件仓库的 `NCS_REVISIONS.json` 一致。仅使用开发密钥。三个仓库共用同一 UID，任一工作流都可能读取宿主机密钥。只读挂载仅防止改写。授权新成员、引入第三方工作流或变更信任范围前需重新评估。

先执行 `account.sh` 建立系统组。第四个参数 `$dev_keys` 指向管理员持有的源目录，包含 `stm32-signing.pem`、`e73-signing.pem` 和 `dongle-signing.pem`。已有 SIF 与 HAL 的节点可以单独运行 `sudo bash "$stage/deploy/development-keys.sh" "$dev_keys"`。脚本按 [固定公钥指纹](../firmware/ncs.py) 校验后一次安装，不覆盖已有副本。用 `--check` 代替路径可复查。指纹为 DER SubjectPublicKeyInfo 的 SHA-256，替换密钥前需评估已部署 MCUboot 的信任关系及历史包验签。

从审查过的 Git 提交导出。安装会拒绝覆盖正在工作的池。原仓库级实例可以继续运行，迁移期间使用相同的 ESP-IDF 镜像。

```bash
set -euo pipefail
python3 -B -m unittest discover -s tests
stage=$(mktemp -d)
git archive HEAD fw firmware deploy | tar -xC "$stage"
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
| `/opt/omnibci-ci/images` | root 维护的镜像，服务只读挂载 ESP-IDF 和 NCS SIF |
| `/opt/omnibci-ci/keys/development` | root:github-runner，目录 0750、文件 0440，仅 NCS 容器挂载为 `/keys:ro` |
| `/opt/omnibci-ci/hal_stm32` | 固定提交的只读 HAL，保留独立 Git 元数据 |
| `/var/lib/github-runner/runners/<实例>` | Runner 凭据、检出目录、临时 HOME 和 jobs |
| `/var/lib/github-runner/cache/<实例>/<项目>/<板型>` | 并发任务独立使用的编译缓存 |
| `/var/lib/github-runner/projects/<项目>/{archive,failed}` | 归档服务和定时清理服务使用的持久数据 |

Runner 只能挂载自身实例与缓存。构建成功后，通过本机 Unix 套接字传送已校验文件。独立的[归档进程](../firmware/publish.py)限制文件大小和路径，复查清单、固件及校验值后在同一文件系统内原子发布，拒绝覆盖已有运行。收到成功确认后，工作流从实例内的临时副本上传 GitHub。ESP32 失败日志单独保存。NCS 成功时只保存固定验签摘要和三份文件（开发包、清单、校验值），失败时不保留原始日志。归档和留存服务无法读取私钥，使用固定指纹、公钥和 OpenSSL 复核四份升级签名。归档服务异常时查看 `journalctl -u 'omnibci-fw-archive@*'`。

## 切换与回退

全新安装直接启用清理服务。迁移时先在开发分支验证池的并行构建、单实例接管、下载包及隔离。两个 ESP32 仓库默认分支都已切换、原实例空闲后再执行以下命令。

```bash
sudo systemctl stop omnibci-fw-retention.timer omnibci-fw@esp32{,-v2}.service
sudo bash "$stage/deploy/migrate.sh" --copy
sudo bash "$stage/deploy/migrate.sh" --verify
```

脚本复制原仓库级系统服务的 archive 和 failed，跳过目标已存在的文件，逐文件核对 SHA-256。不复制凭据、工作目录或旧缓存。验收前保留旧目录和旧服务单元。若切换失败，暂停新任务、恢复旧工作流和旧单元并启动原实例。已注销的实例需要重新注册。验收通过后在各仓库注销旧实例，移除旧实例专用目录及单元。保留新池、历史数据以及共享的只读镜像。

## 验收与清理

```bash
systemctl status omnibci-fw-pool@tr-fw-{01,02}.service
sudo journalctl -u 'omnibci-fw-pool@*' -n 30
root=/var/lib/github-runner/projects
app=/opt/omnibci-fw-builder/pool/app
sudo -u github-runner env OMNI_FW_ROOT="$root" "$app/fw" history esp32
sudo -u github-runner env OMNI_FW_ROOT="$root" "$app/fw" history esp32-v2
sudo -u github-runner env OMNI_FW_ROOT="$root" "$app/fw" history stm32
sudo -u github-runner env OMNI_FW_ROOT="$root" python3 -IB "$app/deploy/retention.py"
sudo bash "$stage/deploy/activate-retention.sh"
systemctl list-timers omnibci-fw-retention.timer
```

先检查清理预览，再执行启用脚本。定时器按本地时间每天 03:15 运行，错过时补跑。手动启动清理服务会实际执行。普通分支和 PR 保留 30 天，主分支 180 天，标签永久保存，每个板型保护最近 10 次校验成功的 CI 构建。失败日志、本地构建、异常归档和缓存不参与清理。GitHub 的开发包保留 7 天。

升级前先确认所有实例空闲，停止定时器、池实例和归档 socket，等待正在执行的归档与清理完成，保留上一版源码包、依赖、镜像和单元。重新安装后依次恢复 socket、实例和清理定时器，无需重新注册。核对 `app/REVISION` 和实际运行。合并 Builder PR 不会自动更新节点。
