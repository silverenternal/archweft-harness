# 离线模拟搜索

本版用四条合成资料演示搜索流程。没有接入搜索引擎，不需要密钥，不启动监听端口，也不访问返回的链接。已有计划默认关闭搜索。

## 直接试用

在支持 Bubblewrap 的 Linux 上，从仓库根目录运行下列命令。与无设备自检使用同样的系统依赖。

~~~sh
PYTHONPATH=src python3 -B -m archweft_harness.cli selftest --search
~~~

安装后也可运行 `archweft-harness selftest --search`。固定脚本连续两次查询 Python，返回快速排序和稳定排序两条示例。预期 model_run 为 false，requests 为 2，provider_calls 为 1，cache_hits 为 1。mock.invalid 是展示用的占位来源。此命令不创建实验池、不加载模型。

## 为测试计划显式授权

在现有计划的 policy 对象内添加以下 search 字段。最小配置只需指定 mode 为 mock。下列数值是本版默认值和上限，计划只可调低。去掉整个 search 字段即可关闭。配置纳入计划摘要，改变配置需使用新池。

~~~json
{
  "search": {
    "mode": "mock",
    "requests_per_job": 50,
    "requests_per_minute": 10,
    "max_results": 5,
    "max_query_length": 256,
    "max_response_bytes": 65536,
    "timeout_ms": 10000,
    "max_retries": 2,
    "cache_ttl_seconds": 3600
  }
}
~~~

除上述字段外，可设置 [practice_seed](practice.md) 开启替代固定搜索接口的发现练习。响应字节数最小为 128，缓存期限和重试次数可设为零，其余限额最小为 1。计划不能传入网址、服务商、密钥或自定义授权阶段。

## Worker 怎么调用

在已经审核的 Worker 里仅于学习阶段按需导入 SDK。以下是集成片段，实际主任务的标准输入输出及设备回执协议保持原样。

~~~python
import os

def learning_material(request):
    if request["phase"] != "learn" or "ARCHWEFT_SEARCH_FD" not in os.environ:
        return []
    from archweft_tools import web

    try:
        matches = web.search("Python 快速排序算法")
    except web.SearchError as error:
        if error.code in {"rate_limited", "budget_exhausted", "timeout"}:
            return []
        raise
    return [item.summary for item in matches]
~~~

结果含 title、summary、url、source。未命中返回空列表。示例对限流、额度耗尽和超时选择不使用资料。任务也可以选择中止。不得将调试文本写到标准输出。按主任务协议返回状态及回执。多个线程的 SDK 请求会串行处理，仅在 Worker 主进程使用，不要让子进程共享查询通道。

## 边界和失败处理

- **权限**　宿主根据计划和当前阶段决定是否创建通道。盲答、两次评测以及默认关闭的学习阶段均不挂载 SDK，也不传递通道。Worker 不能在查询中声明自己的阶段。
- **隔离**　每次学习调用有独立的代理进程、匿名 Unix 数据包通道、计数和缓存。代理运行在另一个 Bubblewrap 环境，只读挂载必要代码与系统 Python。它不持有实验池、GPU 或真实网络连接。固定预检另开一次测试会话，不占作业预算。
- **预算**　每次到达代理的请求消耗一次额度，包括缓存命中、无效请求和被限流的请求。每次重试也消耗额度。按本次调用内的滚动 60 秒窗口限流。缓存只存在于代理内存，过期或退出即失效。每个作业只有一次学习调用。
- **超时**　所有尝试共享一份查询时限。只有临时连接错误和超时在有剩余时间及额度时重试。SDK 单次收发等待上限为 12 秒，作业总时限仍由宿主执行。代理异常退出或缺少有效审计时，宿主拒绝本次结果，不会开放直接联网。
- **数据**　请求只接受操作名、关键词和结果条数。拒绝异常字段、控制字符和部分明显的密钥、邮箱、地址模式。此检查不能保证识别全部敏感文本。不要传入真实秘密。结果只允许固定来源的结构化文本，不能打开网页、执行指令或下载文件。
- **记录**　成功作业的 step 输出及学习回执含模式、扣减数量和分类计数，status 标明 mock。搜索审计不保存关键词、原文或查询哈希。若 Worker 主动把资料写入模型状态，仍会按原快照规则保存。模拟资料参与的实验需单独标识，不能作为真实联网效果证据。

## 测试与扩展

在仓库根目录运行 tools/check。搜索测试覆盖默认关闭、授权阶段、预算、缓存、拒绝非法及敏感输入、异常响应、超时重试、独立进程通信与故障退出。网络错误由本地测试对象模拟。未运行真实模型、GPU 或第三方 API。

实现入口为 [策略](../src/archweft_harness/network/policy.py)、[通道](../src/archweft_harness/network/channel.py)、[代理](../src/archweft_harness/network/broker.py)、[模拟服务](../src/archweft_harness/network/provider.py) 和 [Worker SDK](../src/archweft_tools/web.py)。后续选定引擎后，先明确允许外发的数据、出站规则、凭据保管和计费方式，再单独实现真实服务。目前不存在可切换到公网的配置项。
