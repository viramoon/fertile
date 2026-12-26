# 重新编译和替换 NautilusTrader

与二进制同时提供的独立源码包包含上游库、Cargo 工作区和 Python/Cython 构建输入、许可证、补丁登记和锁。排除行情捕获与测试夹具。NOTICE 按随包的 `finance/.gitmodules` 标明 NautilusTrader 的官方仓库或维护镜像，确切提交见 NOTICE 和 finance/toolchain.env。Fertile 不限制为调试修改而进行的逆向工程。替换库可单独安装到自管环境，与正式签名和验收记录分开。

二进制包的 `notices/third-party.json` 按来源分别列出 Finance 与 NautilusTrader 使用的 ibapi。即使版本相同，也需按各项的 `source`、`used_by` 和相对 `notices/` 的 `notice_path` 核对许可证。打包时通过锁定的 Cargo 元数据定位 Finance 的固定 Git 提交或旧版仓内源码，校验 MIT 许可证摘要。

在 Debian 12 x86_64 上以普通用户解压经校验的 nautilus-source.tar.zst，在解压目录执行。预留 40 GiB，可提前由管理员安装 `--dry-run` 所列软件包。bootstrap 及首次构建需要访问工具链、PyPI 和 crates.io。

```sh
bash finance/scripts/bootstrap-research.sh --dry-run
bash finance/scripts/bootstrap-research.sh
source "$HOME/.local/share/finance-research/env.sh"
bash scripts/rebuild-nautilus.sh --check
bash scripts/rebuild-nautilus.sh
```

`--check` 核对锁定的工具链、独立源码树和 Python 构建环境。最后一条命令实际编译，输出本地 Wheel 目录及摘要。源码包允许修改 vendor 下的库，包括自定义兼容实现。重建器只在临时副本中为当前内容创建 Git 树，保留锁定依赖、高精度与 release 配置。在与生产隔离的 Python 3.12 测试环境中，可通过 `uv pip install --python "$VIRTUAL_ENV/bin/python" --no-index --no-deps --reinstall "$WHEEL"` 替换同 ABI 的库，WHEEL 指向新文件。依赖变更时需相应更新独立源码包内的锁。不要覆盖正在运行的签名环境。
