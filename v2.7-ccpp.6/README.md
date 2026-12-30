# v2.7-ccpp.6

主智能体在单题内保留 Bash 会话。复核长补丁时优先显示实现代码，修改已有测试时提供提醒，并核实 CTest 实际运行的程序。独立审查与补丁验证继续隔离。

## 源码

- [运行入口](harness_v27/runner.py)、[提示词](harness_v27/protocol.py)、[主循环](harness_v27/agent.py)和[验证器](harness_v27/verify.py)
- [依赖与命令配置](pyproject.toml)，安装包版本为 0.2.7.post6
- 封存来源为原项目的 `runs/ccpp-v27p6-3/frozen/harness/`，运行包名称为 `harness_v27`。保留该版本的测试、[工具来源说明](harness_v27/swe_assets/NOTICE.md)及[许可证](harness_v27/swe_assets/LICENSE)。

## 安装与检查

在本目录用 Python 3.11 或更新版本创建独立环境。以下命令显示帮助并运行测试，不会启动付费作答。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
coding-harness-v27-ccpp --help
python -m unittest discover -s tests
```

## 任务预检

在 macOS 或 Linux 上准备 Docker 和本地 Linux 任务镜像，仓库位于容器的 `/testbed`。容器需提供 /usr/bin/python3 供编辑工具使用。

任务文件采用 JSONL 格式。每行只包含 `instance_id`、`problem_statement`、`docker_image` 三个字段。将路径替换为实际文件，输出使用单独的目录。

```bash
python -m harness_v27 --tasks /path/to/tasks.jsonl --out runs/v2.7-ccpp.6 --workers 1
```

默认只预检。实际作答需在宿主机设置 `DEEPSEEK_API_KEY`，并显式追加 `--execute`。默认模型为 `deepseek-flash`，每题限时 60 分钟，费用上限 3 元。已有 `attempt.lock` 的任务会跳过。
