# 在构建节点部署

在 Linux x86-64 物理机上部署两个仓库级 Runner。系统服务使用本机专用账户 `github-runner`，无需交互登录或 linger。构建器仓库合并后，管理员需要单独升级节点。

| 实例 | GitHub Runner 名称 | 私有仓库与调度标签 |
| --- | --- | --- |
| `esp32` | `tr-fw-esp32` | `Omni-Intel/omnibci-fw-esp32`，标签 `omnibci-fw-esp32` |
| `esp32-v2` | `tr-fw-esp32-v2` | `Omni-Intel/omnibci-fw-esp32-v2`，标签 `omnibci-fw-esp32-v2` |

## 准备

需要 Linux、systemd 257+、用户命名空间、FUSE、Apptainer、Git、Python 3.12+、Bash、GNU coreutils、tar、gzip 和 runuser。节点需要通过 HTTPS 访问 GitHub、Actions 和产物存储。编译容器通过 `--net --network none` 禁用外网。

- 在可信的干净检出中运行以下命令。用 `git archive` 导出已审查的提交，保留构建器的版本号。部署目录和依赖须由管理员控制。
- 准备 `esp-idf_v6.1.1.sif` 和独立核对过的 SHA-256。升级 SDK 时一并更新 [板型配置](../firmware/targets.toml)、[安装脚本](install.sh) 和 [服务模板](omnibci-fw@.service)。
- 从各仓库 **Settings → Actions → Runners** 核对 Linux x64 Runner 发行包和 SHA-256。准备依赖目录 `$deps`，包含 `lib/` 和 `actions/` 两个子目录。系统已有 ICU 且无需缓存时可留空。迁移时可复用已验证的旧部署依赖。
- openSUSE 缺少 ICU 时，可用 `zypper download` 获取发行版的 `libicu77` 和 `libicu77-ledata`，用 `rpm -K` 验签，再将真实的 `libicu*.so.77.1` 和 `icudt77l.dat` 提取到 `$deps/lib/`。安装脚本会重建库链接。
- 可选的只读缓存路径为 `$deps/actions/actions_checkout/<完整提交>.tar.gz` 和 `$deps/actions/actions_upload-artifact/<完整提交>.tar.gz`。只使用从官方仓库获取、与工作流固定版本对应的归档。脚本检查归档内的 Git 提交号。未命中时 Runner 从 GitHub 下载。

## 安装

以下示例在 Bash 中执行。先把 `image`、`image_sha256`、`deps`、`archive` 和 `runner_sha256` 设为绝对路径或相应校验值。首次安装时保持服务停止，直到注册完成。

```bash
set -euo pipefail
python3 -B -m unittest discover -s tests
stage=$(mktemp -d)
git archive HEAD fw firmware deploy | tar -xC "$stage"
git rev-parse HEAD > "$stage/REVISION"
sudo bash "$stage/deploy/install.sh" "$image" "$image_sha256" "$deps"
```

[账户脚本](account.sh)通过 `useradd --system --user-group` 自动分配 UID 和 GID，锁定密码并设置 `nologin`。遇到不匹配的既有身份时终止。不要分配 SSH 公钥、Docker、sudo 或额外用户组。管理账户通过 sudo 运维。

| 路径 | 权限和用途 |
| --- | --- |
| `/opt/omnibci-fw-builder/{app,lib,actions}` | root 维护程序、依赖、官方 Action 缓存 |
| `/opt/omnibci-ci/images` | root 维护已校验镜像，服务只读挂载到 `/home/container` 下对应文件 |
| `/var/lib/github-runner` | root 持有顶层目录，服务组可遍历。每个实例子目录由专用账户持有，权限 0700 |
| `/etc/systemd/system/omnibci-fw*` | root 维护 Runner 模板、归档服务和定时器 |

[服务模板](omnibci-fw@.service)隐藏用户主目录、Docker 套接字、其他实例及宿主机进程，仅开放构建需要的 FUSE 设备。服务内 `$OMNI_FW_ROOT/app` 只读绑定到构建器，以兼容现有工作流。每个实例最多使用 12 核 CPU 时间、16 GiB 内存和 768 个任务。

两个实例共享一个 UID，仅用于同一信任范围内的私有仓库。启动钩子检查仓库和事件，拒绝跨仓库 PR。限制可修改工作流的人员，避免处理不受信任的提交或接入生产密钥。参阅 [GitHub 自托管 Runner 安全说明](https://docs.github.com/en/actions/reference/security/secure-use#hardening-for-self-hosted-runners)。

## 从用户服务迁移

全新安装跳过本节。确认两个仓库均无运行中或排队的任务。以下命令使用原服务账户执行，先缓存 sudo 授权。原部署目录须保持不变，直到新服务验收完成。

```bash
sudo -v
systemctl --user stop omnibci-fw-retention.timer omnibci-fw@esp32{,-v2}.service
bash "$stage/deploy/migrate.sh" --copy
```

[迁移脚本](migrate.sh)只复制归档、失败日志和编译缓存，以新账户解包，逐文件比对归档和失败日志。它跳过已有文件，不迁移 Runner 凭据、工作目录和旧 HOME。若两个旧实例尚未被替换，可以重新启动旧用户服务回退。

## 注册与启动

每个仓库分别获取短期注册令牌，通过标准输入交给 [注册脚本](register.sh)。先执行 `sudo -v`，避免 sudo 消耗标准输入。不要把个人访问令牌、注册令牌或密钥写入参数、仓库、日志或服务单元。

```bash
sudo -v
register=/opt/omnibci-fw-builder/app/deploy/register.sh
for project in esp32 esp32-v2; do
    read -rsp "Registration token for $project: " token
    printf '\n'
    printf '%s\n' "$token" | sudo -n bash "$register" "$project" "$archive" "$runner_sha256"
    unset token
done
sudo systemctl enable --now omnibci-fw@esp32{,-v2}.service
```

迁移时逐仓库确认旧实例已离线且空闲，在上面的注册命令末尾加 `--replace`。它会替换 GitHub 上同名实例的凭据。已替换的旧实例如需回退，先停新服务，再使用新的短期令牌重新注册。若本地已有 `runner/`，脚本会拒绝覆盖。重试前核对 GitHub 状态并在停机后将未完成的目录移到安全位置。

## 验收与清理

```bash
systemctl status omnibci-fw@esp32{,-v2}.service
sudo journalctl -u omnibci-fw@esp32 -u omnibci-fw@esp32-v2 -n 30
root=/var/lib/github-runner
app=/opt/omnibci-fw-builder/app
sudo -u github-runner env OMNI_FW_ROOT="$root" "$app/fw" history esp32
sudo -u github-runner env OMNI_FW_ROOT="$root" "$app/fw" history esp32-v2
sudo -u github-runner env OMNI_FW_ROOT="$root" python3 -IB "$app/deploy/retention.py"
```

确认 GitHub 显示两个实例在线，使用两个仓库的手动工作流编译所有板型。核对分配的 Runner、测试、归档、上传和下载包的校验值。迁移时再次运行 `bash "$stage/deploy/migrate.sh" --verify`。确认旧归档完整后，禁用旧用户单元，移除原账户下对应的单元文件、旧 CLI 链接、定时器状态和旧部署目录。仅当 linger 专为这次部署启用且无其他常驻任务依赖它时才关闭。不要注销已替换的同名新实例。

[清理程序](retention.py)默认只预览。检查预览后运行 `sudo systemctl enable --now omnibci-fw-retention.timer`。定时器按节点本地时间每天 03:15 运行，错过时补跑。手动启动清理服务会立即实际清理。

GitHub 保留 7 天。节点按清单的 `created_utc` 计算完整天数，按 `ref` 区分普通分支和 PR（30 天）、主分支（180 天）、标签（永久）。每个板型保护最近 10 次校验成功的 CI 构建。每次尝试单独计数。只清理到期的运行目录及其中的 `dist/` 和 `build.log`，保留提交目录。跳过本地构建、未知来源、异常归档、失败日志和缓存。

## 更新和停用

更新前确认实例空闲，停止定时器和两个系统服务，等待清理服务退出。保留上一版源码包、依赖、镜像和服务单元。重新执行安装，复核 `app/REVISION` 后启动并验收。安装不修改已注册的 Runner。回退时用上一版重新安装。停用时禁用定时器和实例，在相应仓库注销 Runner，并保留必要归档。
