# v2.7 原版 C/C++ 适配

保留原版的 Bash 单工具流程，使用当时的 C/C++ 提示词及 CTest 验证逻辑。48 题与新增 26 题两批的求解代码校验值一致。

## 源码

- [运行入口](harness/runner.py)、[提示词](harness/protocol.py)、[主循环](harness/agent.py)和[验证器](harness/verify.py)
- [依赖与命令配置](pyproject.toml)，安装包版本为 0.2.7
- 封存来源为原项目的 `runs/ccpp-v2.7/frozen/harness/`，运行包名称为 `harness`。自带原评测的提示词与 CTest 测试，已调整测试导入路径以匹配此目录。

## 安装与检查

在本目录用 Python 3.11 或更新版本创建独立环境。以下命令显示帮助并运行测试，不会启动付费作答。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
coding-harness --help
python -m unittest discover -s tests
```

## 任务预检

在 macOS 或 Linux 上准备 Docker 和本地 Linux 任务镜像，仓库位于容器的 `/testbed`。原版保留了旧项目的默认相对路径。移到其他位置时请显式传入任务文件，并通过宿主机环境变量设置密钥。

任务文件采用 JSONL 格式。每行只包含 `instance_id`、`problem_statement`、`docker_image` 三个字段。将路径替换为实际文件，输出使用单独的目录。

```bash
python -m harness --tasks /path/to/tasks.jsonl --out runs/v2.7-ccpp --workers 1
```

默认只预检。实际作答需在宿主机设置 `DEEPSEEK_API_KEY`，并显式追加 `--execute`。默认模型为 `deepseek-flash`，每题限时 60 分钟，费用上限 3 元。已有 `attempt.lock` 的任务会跳过。
