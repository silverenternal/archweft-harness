# 接口发现练习 · 适配器接入记录

本页仅供开发者使用。不要把本页、测试程序、种子、接口表或审计结果作为模型输入。沙箱不会挂载这份文档，也不会自动向模型展示工具名称或参数说明。

## 第一次联调

从仓库根目录运行下列命令，环境依赖见 [README](../README.md#离线检查)。此命令不创建实验池，不要求 GPU、模型、密钥或互联网。

~~~sh
PYTHONPATH=src python3 -B -m archweft_harness.cli selftest --practice 0
~~~

返回 JSON 的 `trace` 是固定测试脚本和实际离线代理之间的往返，可按顺序回放。每项包含一条字符串 `expr` 和原始返回对象 `reply`。下表展示种子 0 的结果。

| 传给 `web.practice` 的字符串 | 返回对象 |
| --- | --- |
| `dir()` | `{"names":["catalog"]}` |
| `dir(catalog)` | `{"names":["find"]}` |
| `catalog.find(q="Python")` | `{"error":"wrong_arguments"}` |
| `catalog.find("Python")` | `{"results":[{"title":"Python 快速排序算法","summary":"快速排序将元素按基准值分区，再递归处理分区。","source":"mock.invalid","url":"https://mock.invalid/sort"}]}` |

一次搜索可只传查询文本，默认最多返回一条，也可以用第二个位置参数指定条数。没有命中时返回 `{"results":[]}`。前面两次枚举和一次报错都不调用模拟搜索服务。完整轨迹仅供合成自检，正式作业的代理审计只记录计数、模式和接口标识。

## 适用场景

测量模型第一次遇到工具时是否会观察、尝试，并根据上一步的反馈修改下一次调用。练习使用离线模拟搜索，仅对授权的学习阶段生效。旧计划行为不变。盲答和两次评测始终没有搜索权限。

本版变化的是模型能尝试的调用表达式。适配器侧的转发入口固定。模型输出始终按数据处理，仅解析单行表达式，不执行生成的 Python 程序。工具名称、参数和解析逻辑只存在于独立代理内。

## 计划配置

下文的单方法示例使用 V1。启用[工具协议 V2](mock-search.md#工具协议-v2) 后，目录返回五个方法名。每套模板独立命名，同一作业内不变。批量阅读额外接受一个字符串字面量列表。适配器仍只需调用 `web.practice(line)`，不向模型提供映射表或示例。

在独立测试计划的 policy 下启用以下字段。改变计划需使用新实验池。

~~~json
{"search": {"mode": "mock", "practice_seed": 0}}
~~~

种子取 0 到 2147483647 的整数，决定四套预设接口的起点。按池内已结算作业数轮换，包括已结算的中断作业。单次作业内保持不变。移除 practice_seed 恢复固定 SDK 模式。移除 search 关闭搜索。

## 委托方需要适配的部分

受信 Worker 在获得授权的学习阶段取模型的一条工具请求，调用 `web.practice(line)`，仅将返回值作为下一轮观察。由模型决定下一行，不要由 Worker 自动查找工具、拼出正确调用或代为重试。适配器需自行限制每轮生成次数与耗时，主任务仍只输出一份合法的状态和设备回执。在普通 Python 进程里直接导入 SDK 没有授权通道，调用会返回 `{"error":"disabled"}`。

~~~python
from archweft_tools import web

def observe(model_output):
    return web.practice(model_output)
~~~

模型可以自行尝试 Python 风格的名字枚举。dir() 只返回可见模块的名字，dir(模块) 只返回该模块的成员名字。没有 help、函数签名、参数表或示例。只接受当前工具的单行调用和字面量参数，允许位置参数。错误只返回类别，不附带正确答案。普通搜索请求在练习模式下被拒绝。

观察、试错及代理重试都消耗本次学习预算。练习只在有效请求内计数，适配器本地拒绝的超长文本不会到达代理。查询结果为空仍属于成功调用，任务答案质量应另计。

## 复核

~~~sh
PYTHONPATH=src python3 -B -m archweft_harness.cli selftest --practice 0
PYTHONPATH=src python3 -B -m archweft_harness.cli selftest --practice 1
~~~

自检使用固定测试程序，先观察两次，再分别做一次错误调用和正确调用。model_run 为 false。自检只验证接口机制，不计入训练或模型成绩。

宿主回执的 observations 是成功枚举次数，attempts 是进入练习解析后未成功枚举的尝试次数，first_success_at 是第一次搜索成功时的尝试序号。值为 1 表示首次成功，大于 1 表示先错后成功，缺失表示没有成功。审计不记录原始调用文本。四套模板会重复，不能仅凭这些结果认定模型能适应未见过的真实 SDK。
