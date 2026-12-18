# 在构建节点部署

每个私有固件仓库使用一个专属 Runner。由同一 Linux 用户的 systemd 用户管理器运行，两个实例使用不同的工作区、归档和缓存。代码合并不会自动升级节点的构建器。

## 前提

- Linux x86-64、支持 `PrivatePIDs` 的 systemd 257+、用户命名空间、FUSE、Apptainer、Git 和 Python 3.12+。
- 节点可以通过 HTTPS 连接 GitHub、Actions 服务和产物存储。编译容器通过 `--net --network none` 禁用外网。
- SIF 由管理员放在 [用户单元](omnibci-fw@.service) 中允许的路径。升级工具链时同步检查该单元和 [targets.toml](../firmware/targets.toml)。
- 安装 [Runner 依赖](https://github.com/actions/runner) 并核对发行包校验值。若 openSUSE 主机没有 ICU，可用 `zypper download` 获取发行版的 `libicu77` 和 `libicu77-ledata`，用 `rpm -K` 验签，提取匹配的 `libicu*.so*` 和 `icudt77l.dat` 到 `$HOME/.local/share/omnibci-fw-builder/lib`。无需安装系统包。

只允许受信任的协作者修改工作流。仓库级 Runner 使用唯一标签，启动钩子检查私有仓库身份和事件来源，拒绝跨仓库 PR。服务隐藏用户主目录、宿主机进程、Docker 套接字和设备，仅重新挂载该实例、只读工具、只读 SIF 和 FUSE。编译时只传入必要的环境变量，源码只读。常驻 Runner 仍信任仓库中的工作流及可写缓存。不要处理不受信任的提交、接入生产密钥或开放给公共仓库。参阅 [GitHub 自托管 Runner 安全说明](https://docs.github.com/en/actions/reference/security/secure-use)。

## 首次部署

从审查过的 Git 提交安装。以下命令在构建节点的 Builder 仓库根目录执行。服务使用标准路径 `$HOME/.local/share/omnibci-fw-builder`。

```bash
bash deploy/install.sh
loginctl enable-linger "$USER"
```

按仓库分别从 GitHub 的 **Settings → Actions → Runners → New self-hosted runner** 获取 Linux x64 发行包、SHA-256 和短期注册令牌。下载后执行以下命令，输入对应仓库的注册令牌并回车。脚本以静默方式读取一行。不要使用个人访问令牌代替注册令牌。

```bash
bash deploy/register.sh esp32 "$archive" "$sha256"
bash deploy/register.sh esp32-v2 "$archive" "$sha256"
systemctl --user enable --now omnibci-fw@esp32.service omnibci-fw@esp32-v2.service
```

| 实例 | 仓库 | 唯一标签 |
| --- | --- | --- |
| `esp32` | `Omni-Intel/omnibci-fw-esp32` | `omnibci-fw-esp32` |
| `esp32-v2` | `Omni-Intel/omnibci-fw-esp32-v2` | `omnibci-fw-esp32-v2` |

## 可选的 Actions 只读缓存

网络较慢时，管理员可以预先下载固件工作流固定的官方 Action。Runner 按完整提交 SHA 查找归档，未命中时仍从 GitHub 下载。缓存只存放受信任的依赖，与编译作业的读写目录分开。格式参见 [Runner 的 ActionManager](https://github.com/actions/runner/blob/v2.338.2/src/Runner.Worker/ActionManager.cs#L1148-L1218)。

以下命令在 Bash 中运行。将 `sha` 设为工作流中 `actions/checkout@` 之后的完整提交 ID。对 `upload-artifact` 使用它自己的提交 ID 重复操作。创建缓存目录后重启空闲的 Runner，使只读挂载生效。

```bash
set -eu
action=checkout
[[ "$sha" =~ ^[0-9a-f]{40}$ ]]
dest="$HOME/.local/share/omnibci-fw-builder/actions/actions_$action"
mkdir -p "$dest"
tmp=$(mktemp "$dest/.download-XXXXXXXX")
trap 'rm -f -- "$tmp"' EXIT
curl --fail --location --proto '=https' "https://codeload.github.com/actions/$action/tar.gz/$sha" -o "$tmp"
gzip -t "$tmp"
test "$(gzip -dc "$tmp" | git get-tar-commit-id)" = "$sha"
chmod 400 "$tmp"
mv "$tmp" "$dest/$sha.tar.gz"
```

## 归档清理

[清理程序](retention.py)读取标准安装目录内的归档。它用 `manifest.json` 的 `created_utc` 计算经过的完整天数，用构建时的 `ref` 选择保留期限。GitHub Actions 的保留期仍为 7 天。

| CI 构建来源 | 节点保留期 |
| --- | --- |
| PR 和其他分支 | 30 天 |
| `main`、`master` | 180 天 |
| 标签 | 永久 |

每个板型单独保护最近 10 次通过校验的 CI 构建，期限到了也保留。按构建时间从新到旧排列，同一运行的不同尝试分别计数。标签构建参与排序且始终保留。过期时只清理相应运行目录内的 `dist/` 和 `build.log`。构建器可能正在为同一提交准备新任务，因此保留提交目录。`local-` 构建、未知来源、异常归档、失败日志和缓存不参与清理。

[用户定时器](omnibci-fw-retention.timer)每天按节点本地时间 03:15 调用[清理服务](omnibci-fw-retention.service)。关机期间错过的执行会在定时器重新启动后补跑。该服务只挂载两个项目的归档和只读程序文件，无需 GitHub 凭据。安装时使用服务账户，在干净且已审查的 Builder 提交上执行以下命令。

```bash
base="$HOME/.local/share/omnibci-fw-builder"
units="$HOME/.config/systemd/user"
install -d -m 700 "$base/maintenance" "$base"/esp32{,-v2}/archive
install -m 600 deploy/retention.py "$base/maintenance/"
git rev-parse HEAD > "$base/maintenance/REVISION"
install -m 600 deploy/omnibci-fw-retention.{service,timer} "$units/"
systemctl --user daemon-reload
python3 -IB "$base/maintenance/retention.py"
```

默认只预览。核对各板型的保护数量和 `Would remove` 列表后再启用。手动启动服务或传入 `--apply` 会实际删除符合条件的归档。

```bash
systemctl --user enable --now omnibci-fw-retention.timer
systemctl --user list-timers --all omnibci-fw-retention.timer
journalctl --user -u omnibci-fw-retention.service -n 40
```

暂停后续清理用 `systemctl --user disable --now omnibci-fw-retention.timer`。更新构建器或清理程序前先暂停定时器，确认清理服务已退出。更新后重新预览并恢复定时器。清理程序独立安装，更新 `app` 时保持 `maintenance` 不变。

## 运维

```bash
systemctl --user status omnibci-fw@esp32{,-v2}.service
journalctl --user -u omnibci-fw@esp32.service -n 40
loginctl show-user "$USER" -p Linger
base="$HOME/.local/share/omnibci-fw-builder"
"$base/app/fw" history esp32
"$base/app/fw" history esp32-v2
du -sh "$base"/*/archive "$base"/*/cache
```

如需在终端直接调用 `fw`，确认 `~/.local/bin` 已在 PATH 中且没有同名命令，再执行 `ln -s "$base/app/fw" "$HOME/.local/bin/fw"`。

GitHub 的仓库 Runner 页面应显示在线，日志应显示 `Listening for Jobs`。排队时先检查仓库标签、网络和服务状态。构建失败时查看 Actions 日志尾部和节点 `failed/` 目录。若上传失败，先在节点核对 `archive/` 中的已验证文件。修复网络后可从 Actions 重跑失败的任务。

更新时先确认两个 Runner 都空闲，停止服务，保留原始 `app` 和单元文件。检出已审查的提交，运行测试，再执行 `bash deploy/install.sh` 和 `systemctl --user start omnibci-fw@esp32{,-v2}.service`。核对 `app/REVISION`、两个 Runner 的在线状态和实际构建结果。回退时停服务、还原原始 `app` 和单元、执行 `systemctl --user daemon-reload` 后重新启动。无需重新注册。

停用节点时先停用归档清理定时器，再用 `systemctl --user disable --now omnibci-fw@esp32{,-v2}.service` 停服务，并在各仓库 Runner 设置中注销。保留需要的产物。仅当同一账户没有其他常驻任务依赖 linger 时，才关闭该账户的 linger。
