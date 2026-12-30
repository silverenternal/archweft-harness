# Playwright 浏览器沙箱与蓝绿发布

绿线已通过本地 Chromium 和真实 HTTPS 的固定程序自检。每次学习阶段首次调用时启动一个独立浏览器沙箱，同一阶段的多次调用共享 Python 和页面状态。蓝线保留模拟搜索。尚未在训练设备上切换流量。

## 1. 选择路径

| 路径 | 计划中的 policy 字段 | 学习阶段可用接口 |
| --- | --- | --- |
| 关闭 | 两项均不填 | 无额外工具 |
| 蓝线 | `"search": {"mode": "mock", "api_version": 2}` | 旧版固定搜索或接口发现练习 |
| 绿线离线 | `"browser": {"mode": "offline", "max_runs": 4, "timeout_ms": 20000}` | `browser.run(source)` 提交 Playwright 程序 |
| 绿线联网 | `"browser": {"mode": "https", "allowed_hosts": ["www.python.org"], "max_runs": 4, "timeout_ms": 40000}` | 同一接口，经宿主出口读取指定网站 |

两项同时出现时拒绝计划。蓝绿以实验池为单位切换，避免同一训练记录混用两套工具。绿线启动失败时记录错误，禁止静默回退。示例计划的 GPU 与 Worker 摘要是占位符。

## 2. 适配器和模型的分工

由受信 Worker 在 learn 阶段把模型明确提交的工具动作转发给浏览器。盲答和两次评测没有工具通道。别把答案、状态、训练数据和凭据自动拼接进程序。

~~~python
from archweft_tools import browser

def run_browser_action(model_program):
    return browser.run(model_program)
~~~

模型提交 Python 源码，适配器将返回的字典交给模型作为观察。下面用两次调用说明模型如何沿用同一标签。示例只加载网页正文，适用于无需脚本渲染的页面。需要 JS 时可去掉 `page.route` 这一行，并在计划中加入相关静态资源站点。

~~~python
first = browser.run("""
page = new_page()
page.route("**/*", lambda r: r.fallback() if r.request.resource_type == "document" else r.abort())
page.goto("https://www.python.org/search/?q=asyncio", wait_until="domcontentloaded")
links = page.locator('ul.list-recent-events h3 a[href^="/downloads/release/"]')
print(links.count())
""")
if "error" not in first and int(first["output"]) > 0:
    second = browser.run("""
links.first.click()
page.wait_for_url("https://www.python.org/downloads/release/**")
print(page.title())
""")
~~~

`new_page()` 在沙箱中按需启动无头 Chromium，并在同一浏览器上下文中创建标签。也可自行创建 Playwright 同步上下文，设置 `service_workers="block"` 后用 `attach_web(context)` 挂载联网路由。自行启动的裸浏览器没有网卡出口。绿线不检查模型 Python 的 AST，也不轮换搜索函数名。模型方仍须提供工具动作的转发和观察回填。

- 成功返回 `{"output":"19\n"}` 等文本。Python 异常返回 `script_failed` 和诊断，已发生的状态变更仍保留。程序可控制输出，评测和资源记账不可依赖这段文本。原生进程的 stdout 不会自动转发。
- 同一轮共享变量、DOM、页面存储和临时文件。学习结束、Worker 退出或超时后整组回收。超时返回 `timeout`，本轮后续调用无法重启会话。新一轮重新建环境。不要在同一个 learn 请求中混用不同训练主体。
- 上行源码和下行 JSON 各限 64 KiB。默认每轮最多提交 4 次，允许 1 至 16 次。每次默认 20 秒，最高 60 秒，同时受作业期限限制。其他错误包括 `output_too_large`、`invalid_script`、`budget_exhausted`、`disabled`、`unavailable`。浏览器等待计入学习耗时，GPU 调度不变。

## 3. 准备独立运行时

以下命令适用于 Ubuntu 24.04 x86-64 下的普通用户。构建阶段下载 Playwright 和官方 Chromium Headless Shell，运行阶段只挂载准备好的目录。依赖系统 Python、pip、binutils、Bubblewrap、DejaVu 字体和 Chromium 所需动态库。构建失败时按缺失项准备依赖，在新的专用目录重试。勿把个人浏览器配置、实验池、密钥或仓库放入运行时。

~~~sh
export PYTHONPATH=src
export PYTHONDONTWRITEBYTECODE=1
export ARCHWEFT_BROWSER_RUNTIME="$(mktemp -d "$HOME/.cache/archweft-pw.XXXXXXXX")"
mkdir -p "$ARCHWEFT_BROWSER_RUNTIME/opt"
python3 -m pip install --only-binary=:all: --target "$ARCHWEFT_BROWSER_RUNTIME/opt/python" playwright==1.66.1 greenlet==3.5.6
PYTHONPATH="$ARCHWEFT_BROWSER_RUNTIME/opt/python" PLAYWRIGHT_BROWSERS_PATH="$ARCHWEFT_BROWSER_RUNTIME/opt/browsers" python3 -m playwright install chromium --only-shell
python3 tools/stage_browser.py "$ARCHWEFT_BROWSER_RUNTIME"
python3 -m archweft_harness.cli inventory "$ARCHWEFT_BROWSER_RUNTIME"
~~~

审核清单后，将得到的 sha256 固定为 `ARCHWEFT_BROWSER_RUNTIME_SHA256`，运行时由部署方维护，禁止实验进程改写。不要每次启动都自动接受新的摘要。宿主核对运行时摘要后才挂载，实验池还会保存首次使用的版本。

~~~sh
python3 -m archweft_harness.cli validate examples/browser-plan.json
python3 -m archweft_harness.cli validate examples/browser-https-plan.json
python3 -m archweft_harness.cli selftest --browser
# 主动选择联网自检。该命令会向 Python 官网发送固定查询 asyncio。
python3 -m archweft_harness.cli selftest --browser --online
python3 -m archweft_harness.cli selftest --web --practice 0
python3 -m unittest discover -s tests
~~~

无设备自检只运行固定程序。离线版先在页面输入文本，第二次提交再点击并验证 JavaScript 更新的 DOM。联网版用 Python 官网的站内搜索，第二次提交点击首条版本发布链接。结果受网站内容、可用性和选择器变化影响。二者均故意多提交一次，期望 `started=1`、`completed=2`、`requests=3`、`errors=1`。联网出口另有独立计数。常规单元测试和正式作业预检不访问公网。未配置独立运行时时，Chromium 集成测试会跳过。

## 4. 公网出口与隔离

~~~text
Worker → browser.run → 宿主会话管理 → 浏览器沙箱中的 Python 和 Chromium
                                               ↓ URL
                                      匿名 Unix 套接字
                                               ↓
                               宿主 HTTPS 出口 → 指定网站
~~~

配置见 [HTTPS 计划](../examples/browser-https-plan.json)。每个计划指定 1 至 32 个不重复的小写完整域名。域名逐一精确匹配，子域需单列。更改计划要新建实验池。站内搜索由目标站点提供，项目未绑定通用搜索引擎。

1. 浏览器内的 [Playwright 路由](https://playwright.dev/python/docs/api/class-browsercontext#browser-context-route) 把请求交给宿主。模型程序也能自行向这个套接字写入数据，所以宿主对每个 URL 独立校验。训练进程和 Chromium 均无宿主网卡访问权。
2. [出口进程](../src/archweft_harness/egress.py) 只读取最长 4096 字节的 ASCII URL，固定使用 HTTPS GET 和端口 443。拒绝凭据、IP 字面量、未列域名和非公网解析结果。直连时固定已检查的 IP，按原域名验证 TLS。若宿主设置 `HTTPS_PROXY` 或 `https_proxy`，只支持无需认证的 HTTP CONNECT 代理。上游会重新解析目标域名，部署方必须确保代理可信且也禁止内网目的地。代理不可用时不会自动改为直连。
3. 只转交响应正文和选定的响应头。出口不转发 Cookie、认证信息和模型指定的请求头，不跟随重定向，不支持登录、表单 POST、WebSocket 或压缩响应。依赖这些能力的网站可能无法使用。网页内容不做语义过滤。**URL 路径和查询参数会外发**，允许的站点和代理也可能记录它们。仅在允许数据外发的学习任务启用。
4. 每轮最多 96 条出口请求，每条最多等待 12 秒，单个响应正文最多 2 MiB，累计转交正文最多 16 MiB。页面子资源也消耗额度。宿主记录请求、响应、字节、失败次数及运行时摘要。强制中断时可能只留下 `interrupted` 标记。审计不保存 URL、源码或正文。自检输出单独显示公开样例地址。

## 5. 运行边界

- 两条路径均使用匿名 Unix 套接字。绿线的宿主管理会话、转交源码并监督期限、输出和网络请求，调用方不能传入宿主命令、挂载点或运行时位置。浏览器环境拿不到 Worker 的控制连接、GPU、实验目录、个人配置或宿主网络。无监听端口。
- 每轮学习首次调用启动独立 Bubblewrap 环境。只读运行时、空临时目录、独立 PID 和网络命名空间、无继承的宿主环境变量。浏览器路径允许 Chromium 所需的嵌套用户命名空间。模型 Worker 的限制保持原样。
- 自检显式启用 Chromium 自带沙箱。完整 Python 程序能决定自己如何启动浏览器，宿主不能依赖程序一定启用这项保护。隔离依赖外层 Bubblewrap 和资源组。网页和模型程序在同一浏览器环境内，不应向其中提供秘密或共享登录态。
- 正式运行同时需要[现有 Worker 环境及委派的 cgroup v2](isolation.md)。另配正整数 `ARCHWEFT_BROWSER_MEMORY_MIB` 和 `ARCHWEFT_BROWSER_PIDS`。浏览器进程树在独立叶子组中执行，超时或退出后回收。未满足资源控制条件时拒绝模型程序，不降级为宿主执行。

## 6. 本地验收记录

WSL Ubuntu 下使用 Chromium 161.0.8219.4 和已固定摘要的运行时。测试程序使用合成输入，无真实模型和训练数据。

| 场景 | 结果 |
| --- | --- |
| 隔离网络下的回归测试 | 98 项通过，含 Chromium 实测、阶段限制、蓝线兼容、错误恢复、超时、跨回合清理 |
| 真实站内搜索 | Python 官网搜索 asyncio，识别 19 个版本发布链接，下一次调用打开 Python 3.8.16 发布页 |
| 联网审计 | 同一沙箱启动 1 次，2 个页面均返回 HTTP 200，正文合计 82,903 字节，出口失败 0 次 |
| 未授权域名 | 计划只允许 docs.python.org 时，访问 www.python.org 被拒绝，交付正文 0 字节 |
| 进程回收 | 联网自检结束时及两秒后均未发现残留 Chromium 进程 |

本机缺少 /dev/kfd 和统一的 cgroup v2，未完成真机资源上限、模型适配及 GPU 联调。上述网页条数和字节数只代表本次观测。

## 7. 切换和回退

1. 保持蓝池和原计划不变。另建绿池，先验证离线自检、超时回收、摘要不匹配、阶段互斥和模型适配器传输。
2. 在正式设备上验证浏览器资源上限、断点恢复后的作业状态、GPU 监护和账目。用代表性公开页面验证搜索、加载、跳转和数据返回。记录成功率、启动和响应 P95、超时与资源峰值。模型自主执行要与固定脚本分开统计。
3. 通过验收后，将新实验改用绿线计划。停止给蓝线发新作业，等在途作业结清后再标记旧搜索接口弃用。未完成前保留旧实现。
4. 回退时停止绿池接单，结算或按原流程恢复在途任务，再用原蓝池及匹配的原计划继续。禁止直接篡改原池计划摘要、账本或让两个池同时占用同一张卡。
