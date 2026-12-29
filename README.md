# ArchWeft Harness

面向单任务递归自改实验的 Linux 宿主和评测工具。一个实验池锁定一个目标域、一个工作程序摘要和一份有限队列。宿主负责隔离、计费、盲答顺序、评分与状态发布。

本项目从 ArchWeft 的沙箱和调度逻辑拆出，独立安装。公开包不含模型、训练数据、实验历史或生产适配器。当前支持协议自检和受控单步编排。真实 GPU、模型对接与长期稳定性尚未验证。开发计划见 [todo.json](todo.json)。

## 首轮联调

按照[交接说明](docs/model-sandbox.md)第一节，在满足下方系统依赖的 Linux 上，从仓库根目录执行以下命令。无需安装项目、模型、GPU 或网络。

```sh
PYTHONPATH=src python3 -B -m archweft_harness.cli selftest --practice 0 | python3 -m json.tool --no-ensure-ascii
```

输出的 `trace` 包含四条合成往返，依次展示发现模块、发现方法、参数报错和改用位置参数后的搜索结果。可供适配器离线回放。固定脚本演示了调用流程，模型自主发现和修复能力仍待联调。参见[逐条接入示例](docs/practice.md)及[答题与工具通道](docs/ai-interaction.md)。

## 离线检查

在支持非特权用户命名空间的 Linux 使用 Python 3.11+、Bubblewrap、util-linux、ldd 和 /usr/bin/python3。无设备自检按系统解释器实际依赖挂载动态库，支持 Ubuntu 的 /lib64 布局。运行时只依赖 Python 标准库。

```sh
python3 -m pip install .
archweft-harness selftest
archweft-harness selftest --search
archweft-harness validate examples/plan.json
```

自检使用内置固定脚本，在无 GPU 设备的命名空间中检查输入、凭据与目录可见性。示例只有合成的协议样本和占位配置，不能启动真实任务。validate 检查队列格式、分区和预算，不探测硬件。开发者可用 Ruff 0.14.10 运行 tools/check。

正式 step 要求独立的已审核运行时目录和已委派的 cgroup v2。首次运行请先读 [D07 配置与验收记录](docs/isolation.md)。旧实验池没有固定运行时摘要，可以查询和恢复中断，但不能直接继续领取新任务。原池保留，复测请使用新目录。

## 离线模拟搜索

搜索默认关闭。加上 --search 的自检会启动一个固定的测试程序和独立的模拟搜索代理。两者分别在离线沙箱中运行，仅通过匿名本地通道通信。代理只查内置合成资料，无需密钥、模型或 GPU。查看[搜索配置、Worker 示例和测试记录](docs/mock-search.md)。

可选的接口发现练习使用 `archweft-harness selftest --practice 0` 自检。练习不向模型提供接口文档、参数提示或正确调用示例。详见[仅供适配器开发者阅读的接入说明](docs/practice.md)。

## 一步实验

仅在已准备受信工作程序、独占 AMD GPU 和正式计划时使用。不要在系统运行时挂载目录内放置计划、密钥、评测数据或实验池。为每个计划提供新的空目录。命令参数顺序如下。

```text
archweft-harness step POOL PLAN.json WORKER.py
archweft-harness status POOL
archweft-harness recover POOL PLAN.json
```

- step 按总预算与谱系余量领取至多一个作业。租约先落盘。每次调用均为新的隔离进程。标准输入输出承载主任务 JSON。显式启用模拟搜索时，只有学习阶段额外获得查询通道。每个阶段都要求 GPU 监护和张量环回执。
- 宿主依次运行训练盲答、带答案的学习、父本评测、候选评测。只有开发分严格改善才接纳候选。拒绝也计费。开发题用于选拔，不能用于独立确认。
- status 校验账本和所有保留的状态块，不调用模型。若进程在持有租约时终止，recover 将该作业按上限计费并标为中断。它不重新执行任务，不会自动启动下一步。账本、配置或引用损坏时停止。
- 每个池内按谱系保留最近 keep 份状态。分块压缩并按内容去重。默认示例为 256 MiB 池、8 MiB 单状态上限和 16 GiB 主机空闲下限。写前检查只覆盖这个池。多个池尚无统一总额。
- 计费口径为本步开始至新状态块写回的墙钟时间，含调用间冷却，暂时统一计入 learn。最终账本提交和回收未纳入此值。当前策略不自动执行长期循环。

## 适配器契约

以 [examples/plan.json](examples/plan.json) 为输入结构参考。worker_sha256 是经人工审阅的单文件 Python 入口的 SHA-256。将 pci、render 改为相互匹配的设备标识。每次使用相同计划内容，initial 为模型适配器可读取的 JSON 状态。各谱系从同一初始状态分叉。

| 阶段 | 请求字段 | payload 唯一字段 |
|---|---|---|
| blind | phase, domain, state, prompts | answers |
| learn | 同上，另有 blind 和 targets | state |
| probe | phase, domain, state, prompts | answers |

每次回复必须是仅有 payload 和 receipt 的对象。receipt 包含 hip、device、backend、device_total、peak、dense_masters 和 ring。ring 包含 matrices、bonds、bytes、fp16 和 correction_bytes。bonds 是键到矩阵计数的映射。具体判据见 [sandbox.py](src/archweft_harness/sandbox.py)。工作程序必须在推理和更新前自行强制张量环、设备和分配上限。宿主的进程计量与回执一致性校验无法单独证明内部计算路径。

每行有 family、prompt、target。相同 family 或去除首尾空白后相同的 prompt 不可横跨训练区和开发区。code 对 UTF-8 编码后恰好 16 字节的输出计算完整命中和前缀存活。qa 用去除首尾空白并忽略大小写的精确匹配。tensor 目前只支持标量，得分为 1/(1+绝对误差)。三种结果分别报告，与完整模型基准不可直接互换。

## 隔离范围

只运行经过审阅的本地适配器。模型提案只能作为数据传入。宿主与评分代码不接受模型改写。GPU 工作进程只读挂载审核后的运行时、/sys 和受信脚本，可访问指定设备及临时文件系统。不要用于执行任意生成的 Python 或多租户不可信代码。运行时文件和设备驱动仍属于信任边界。正式调用按组设置内存及进程数限制，尚待目标机核验。

宿主沿用保守的单卡保护配置，要求 AMD 温度传感器、KFD、PCIe x16 和 fuser。设备使用量空闲上限 3600 MiB，运行上限 5500 MiB，框架峰值不超过设备总量的 12%。不满足条件时停止。严禁以 CPU 回退产生模型成绩。

## 开发流程

从 [todo.json](todo.json) 的 start 开始。每项任务的 depends_on 描述集成依赖。修改现有职责模块，补齐隔离测试，记录可公开的验证证据和未测条件。提交前运行 tools/check 和 git diff --check，改动打包配置时在干净目录验证安装。禁止提交真实样本、模型参数、运行池、主机配置、令牌或私有日志。
