# OmniBCI Firmware Builder

`fw-builder` 在自托管 Runner 上提供离线 Apptainer 环境和校验归档。仓库自行定义事件去重、版本、矩阵、测试、编译、签名、固件检查和下载格式。调整仓库内命令无需升级节点。

## 接入工作流

选择授权的 Runner 组和工具链标签。以下步骤在同一个 Job 执行。环境名、命令及归档名称由工作流指定。

```yaml
steps:
  - id: checkout
    env:
      GH_TOKEN: ${{ github.token }}
    run: fw-builder checkout
  - run: fw-builder exec esp-idf-v6.1.1 -- python -B ci/test.py
  - run: fw-builder exec esp-idf-v6.1.1 -- python -B ci/build.py
  - run: fw-builder exec esp-idf-v6.1.1 --without-secrets --verify -- python -B ci/verify.py
  - id: archive
    run: fw-builder archive --name release
```

`checkout` 使用只读令牌从 GitHub API 获取事件的完整 SHA，核对归档头并拒绝链接、路径穿越及超限文件。输出 `source` 为本次快照，未包含 Git 数据和凭据。门控任务可单独下载快照并运行本仓库的版本检查。PR 验证 GitHub 合并提交。上传步骤使用 `steps.archive.outputs.dist`。

## 执行环境

- `fw-builder env list`、`fw-builder env inspect ncs-v3.4.1`、`fw-builder version`、`fw-builder doctor` 可在节点查询配置。执行及发布命令要求 Runner 任务身份。
- `exec <环境> [选项] -- <命令> [参数...]` 逐个传递参数。默认断网，不继承宿主凭据，在只读 `/src` 执行，转交退出状态。任务内多次调用共享 `/build`、`/out`。每次创建私有 HOME 和临时目录。启用持久缓存的环境按项目和工具链共享本机 ccache，容器路径为 `/ccache`。各实例的 HOME、工作区和产物相互独立。
- 环境变量前缀为 `FW_BUILDER_`。提供 `SOURCE_DIR`、`BUILD_DIR`、`OUTPUT_DIR`、`CACHE_DIR`、`JOBS`、`ENV`、`COMMIT`、`REPOSITORY`、`RUN_ID`、`RUN_ATTEMPT`、`RUNNER`、`REVISION`、`IMAGE_SHA256`。
- `FW_BUILDER_IMAGE_SHA256` 由节点依据实际使用的镜像计算并经本机元数据缓存校对，用于归档追溯。同一任务从执行、验证到归档若检测到镜像变化，会拒绝混用输入并要求重试。
- 默认不挂载秘密资源。仅构建步骤显式使用 `--with-secrets`，该步骤禁止输出原始编译日志。验证步骤用 `--verify`，无私钥、全新编译目录及缓存、只读产物。前后清单必须一致，再次执行会使旧验证失效。
- 共享账户的宿主工作流属于同一信任范围。验证命令由固件仓库维护，须审查工作流与验证代码。内容摘要绑定验证与传输，不证明仓库代码可信。禁止放置生产密钥。

## 归档

只将允许发布的普通文件直接写入 `/out`。每个文件限制 32 MiB，合计 128 MiB，最多 64 个。禁止链接、嵌套目录和特殊文件。归档服务复查授权、标识、文件大小和 SHA-256，拒绝覆盖。仓库负责检查文件内容及签名。归档格式为 `<仓库标识>/archive/<名称>/<提交>/<运行号>-<尝试次数>/{build-info.json,dist/}`。基础设施元数据与仓库清单分开存储。

使用 `fw-builder history --limit 20` 查看历史，`fw-builder verify <运行目录>` 复核节点副本。[访问策略](config/access.toml)中的 `archive_only` 仅用于查询历史。原 `esp32-v2` 的归档仍可列出和校验，新建 V2 任务请使用 [esp32](https://github.com/Omni-Intel/omnibci-fw-esp32) 仓库的 `v2` 目标。下载包由对应固件仓库说明校验。安装、扩容、镜像替换、升级和回退见[运维指南](deploy/README.md)。

## 开发

使用 Linux 和 Python 3.12+。Ruff 只用于开发和 CI。请在虚拟环境中从仓库根目录运行以下检查。

```bash
python3 -m pip install ruff==0.16.10
ruff check .
ruff format --check .
python3 -B -m unittest discover -s .github/scripts
python3 -B -m unittest discover -s tests
```

环境定义、访问策略、资源和依赖分别位于 [environments.toml](config/environments.toml)、[access.toml](config/access.toml)、[resources.toml](config/resources.toml) 和 [dependencies.toml](config/dependencies.toml)。生产节点从 GitHub Release 下载纯文本部署包并验签安装。

## 交叉编译

| 仓库 | 构建环境 | 额外挂载 |
|---|---|---|
| esp32（V0、V1、V2） | `esp-idf-v6.1.1` | 无 |
| stm32 | `ncs-v3.4.1` | `/trust/development.toml` 只读；仅 `--with-secrets` 时挂载 `/keys` 只读 |
| stm32-wifi | `arm-gnu-v14.2.1`、`esp-idf-v6.1.1` | 无 |
| CH585F | `wch-riscv-gcc-v12.2.0`、`ncs-v3.4.1` | 无 |
| bciband | `wch-riscv-gcc-v12.2.0` | 无（镜像内置 EVT v1.9 SDK） |

镜像由 [container-images](https://github.com/Omni-Intel/container-images/tree/main/apptainer) 构建。详见[运维指南](deploy/README.md)。
