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

## 工具协议 V2

下面是适配器开发说明，不注入模型上下文。旧计划省略 `api_version` 时沿用 V1，搜索只返回四个字段。V2 需要新实验池，在 `policy` 中配置以下对象。保留 `practice_seed` 启用发现练习，删除该字段即可使用固定 SDK。两种模式互斥。

~~~json
{"search": {"mode": "mock", "api_version": 2, "practice_seed": 0, "max_batch_size": 5}}
~~~

固定 SDK 示例只用于合成回放。真实自主探索时，每一步由模型决定。

~~~python
from archweft_tools import web

hits = web.search("Python", 2)
page = web.open(hits[0].ref)
matches = web.find(page.ref, "基准")
related = web.click(page.ref, page.links[0].link_id)
pages = web.batch_open([hit.ref for hit in hits])
~~~

| 固定 SDK | 发现练习的返回字段 | 行为 |
| --- | --- | --- |
| search(query, max_results) | results | 返回标题、摘要、来源、展示网址及临时 ref。无命中返回空列表 |
| open(ref) | page | 返回 ref、title、url、source、纯文本 text 和 links。每个链接只有标题及页内 link_id |
| find(ref, text) | matches | 在正文中逐行做忽略大小写的字面子串匹配，返回从 1 开始的行号 line 和原文 text。无匹配返回空列表 |
| click(ref, link_id) | page | 只能跟随该引用之前展示过的链接。目标页获得新 ref，可继续跳转 |
| batch_open(refs) | pages | 按输入顺序逐页取回，同一批不接受重复引用。整批成功才返回正文与链接 |

**引用生命周期。** 引用由独立代理生成，只在一次学习调用内有效。相同搜索命中缓存时复用结果和引用。搜索缓存过期不会撤销已发引用。作业切换或代理退出后引用失效。不得用 URL 代替 ref。盲答、评测和其他模型没有当前会话的映射。审计只保存模式、版本、接口标识与计数。

**发现练习。** 模型仍然一次提交一条表达式，适配器使用 `web.practice(line)`。先枚举模块，再枚举五个名称。搜索沿用 V1 的参数别名，阅读方法使用位置参数或表中参数名。批量方法允许一层字符串字面量列表，禁止嵌套调用、变量、推导式和展开参数。工具调用经过 AST 解析，不执行模型代码。V2 自检脚本预知测试映射，仅用于验证通信，不能代表模型自行学会工具。

**计量。** 默认每批最多 5 页，可用 `max_batch_size` 调低。链接和命中行最多各返回 `max_results` 项。每批共享一次超时和整个 JSON 响应 64 KiB 的默认上限。分页操作不自动重试。成功受理 N 页计 N 次请求额度，含第一笔入口费用。批次开始前核对所有引用及 N 页额度，不够时不读任何页面，只计一次尝试。读取中失败也不重发或退回尝试次数。这里沿用搜索会话限额，尚未接入 Credit。

**错误处理。** 固定 SDK 抛出 `SearchError`，练习返回 `error`。跨会话或未知引用报 `stale_ref`，链接未展示或编号无效报 `invalid_link`。整批额度不足报 `batch_budget`，窗口不足报 `rate_limited`。过大的回包报 `response_too_large`。失败时不发布新链接或部分页面。

**断网复核。** 在 Linux 仓库根目录执行以下命令。第一次搜索 Python、打开快速排序、查找示例、跟随链接到稳定排序并批量读回两页。第二次多两步目录枚举。两次均使用本地合成资料，不访问占位链接。

~~~sh
PYTHONPATH=src python3 -B -m archweft_harness.cli selftest --web
PYTHONPATH=src python3 -B -m archweft_harness.cli selftest --web --practice 0
~~~

## 边界和失败处理

- **权限**　宿主根据计划和当前阶段决定是否创建通道。盲答、两次评测以及默认关闭的学习阶段均不挂载 SDK，也不传递通道。Worker 不能在查询中声明自己的阶段。
- **隔离**　每次学习调用有独立的代理进程、匿名 Unix 数据包通道、计数和缓存。代理运行在另一个 Bubblewrap 环境，只读挂载必要代码与系统 Python。它不持有实验池、GPU 或真实网络连接。固定预检另开一次测试会话，不占作业预算。
- **预算**　每次到达代理的请求消耗一次额度，包括缓存命中、无效请求和被限流的请求。每次重试也消耗额度。按本次调用内的滚动 60 秒窗口限流。缓存只存在于代理内存，过期或退出即失效。每个作业只有一次学习调用。
- **超时**　所有尝试共享一份查询时限。只有临时连接错误和超时在有剩余时间及额度时重试。SDK 单次收发等待上限为 12 秒，作业总时限仍由宿主执行。代理异常退出或缺少有效审计时，宿主拒绝本次结果，不会开放直接联网。
- **数据**　各操作只接受约定字段。查询按原文传给搜索服务，不改写空白或 Unicode 字符，不按地址、邮箱或密钥样式过滤。缓存按原文及条数区分。接口发现仍只解释约定的单行调用。返回结果只检查结构、字符串编码、条数和序列化字节上限，保留多行摘要。不按来源或内容取舍，不做真实性审核或投毒检测。
- **访问范围**　搜索框里的一段网址只是查询文本，响应的 url 和 source 也只是文本。它们都不能指定代理连接目标。当前只有本地模拟服务。未来接入外部服务时，查询原文会交给服务商，输入中可能包含敏感数据，代理不负责脱敏。返回结果未经内容审核，不代表已批准进入训练集。
- **记录**　成功作业的 step 输出及学习回执含模式、扣减数量和分类计数，status 标明 mock。搜索审计不保存关键词、原文或查询哈希。若 Worker 主动把资料写入模型状态，仍会按原快照规则保存。模拟资料参与的实验需单独标识，不能作为真实联网效果证据。

## 测试与扩展

在仓库根目录运行 tools/check。搜索测试覆盖默认关闭、授权阶段、预算、缓存、查询与结果原文传递、协议错误、超时重试、独立进程通信与故障退出。网络错误由本地测试对象模拟。未运行真实模型、GPU 或第三方 API。

实现入口为 [策略](../src/archweft_harness/network/policy.py)、[通道](../src/archweft_harness/network/channel.py)、[代理](../src/archweft_harness/network/broker.py)、[模拟服务](../src/archweft_harness/network/provider.py) 和 [Worker SDK](../src/archweft_tools/web.py)。后续选定引擎后，先明确允许外发的数据、出站规则、凭据保管和计费方式，再单独实现真实服务。模拟搜索本身不接公网。需要读取真实网页时可使用独立的[浏览器绿线](browser-rollout.md)。
