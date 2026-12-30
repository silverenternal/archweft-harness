# 按能力与潜力分配运行时间

本文描述当前可运行的加权调度。关于周期性额度分配、出生与退役，见[下一版 Credit 策略草案](credit-policy.md)。两版配置不可混用。

想让进步快的分支多跑几轮，可以调高潜力系数。想让当前能力强的分支多跑几轮，可以调高能力系数。调度器每次挑选一个作业，运行完再排下一轮。权重只影响谁先运行，不扩大总预算、分支配额或单次时间上限。

## 先看一遍排队过程

给 A 和 B 各准备五个作业。假设每个作业都用满 4 分钟，总共只有 24 分钟，可以跑六轮。A 当前成绩更高，B 的潜力评分更高。

| 谱系 | 当前能力 | 潜力 | 能力占四成、潜力占六成时的权重 |
| --- | ---: | ---: | ---: |
| A | 0.85 | 0.10 | 0.40 |
| B | 0.65 | 0.90 | 0.80 |

调度器记两笔账。**预算账**按实际计费时间扣减，A、B 跑 4 分钟都扣 4 分钟。**排队账**记录虚拟运行时间，谁的数字小就先选谁。每跑完一次，排队账增加「本次计费时间 ÷ 本次权重」。所以运行同样的 4 分钟，A 增加 10，B 只增加 5。

| 轮次 | 选中作业 | 本轮开始前的排队账 A / B | 选择理由 | 剩余总预算 |
| ---: | --- | --- | --- | ---: |
| 1 | A1 | 0 / 0 | 同时入队、数值相同，按任务 ID 排序 | 20 分钟 |
| 2 | B1 | 10 / 0 | B 还没跑过 | 16 分钟 |
| 3 | B2 | 10 / 5 | B 的数值仍较小 | 12 分钟 |
| 4 | A2 | 10 / 10 | 再次打平，A2 排在 B3 前面 | 8 分钟 |
| 5 | B3 | 20 / 10 | B 较小 | 4 分钟 |
| 6 | B4 | 20 / 15 | B 仍较小 | 0 分钟 |

这轮 A 用了 8 分钟，B 用了 16 分钟。实际作业时长可能不同。若 B 一次用 8 分钟，A 一次用 4 分钟，两者每次的排队账增量相同。因此两倍权重并不保证两倍的运行次数。

## 在本地复现

在 Linux 仓库根目录运行。无需模型、GPU、网络连接或实验池。示例的设备与 Worker 摘要是占位值，不能用于正式训练。

```sh
export PYTHONPATH=src
python3 -B -m archweft_harness.cli validate examples/allocation-plan.json --allocation config/allocation.json
python3 -B -m archweft_harness.cli simulate examples/allocation-plan.json
python3 -B -m archweft_harness.cli simulate examples/allocation-plan.json --allocation config/allocation.json
```

第一条命令显示计算出的 `weights` 和配置摘要。后两条的 `order` 分别为 `A1 B1 A2 B2 A3 B3` 和 `A1 B1 B2 A2 B3 B4`。两次都剩四个作业，因为总预算已经不足。加上 `--steps 3` 可以只看前三次选择。加上 `--pause-lineage B` 可模拟暂时跳过 B。

`simulate` 使用正式的选取和结算逻辑，每次从新队列开始，假定每个作业用满 `limit_ms`。默认最多预演 20 个作业，可通过 `--steps` 指定 1 至 100。结果只说明给定假设下的次序，不读取正在运行的实验池，也不产生模型成绩。

## 配置文件

复制 [config/allocation.json](../config/allocation.json)，将副本保存在宿主可控的位置。分数由模型方的受信评测流程提供。调度器不会从 Worker 回包、模型自评或训练答案中推断潜力。两个分数应采用一致的评分尺度和可比较的评测条件。

```json
{
  "allocation": {
    "ability_weight": 0.4,
    "potential_weight": 0.6,
    "minimum_weight": 0.1,
    "maximum_weight": 1.0
  },
  "scores": {
    "A": {"ability": 0.85, "potential": 0.10},
    "B": {"ability": 0.65, "potential": 0.90}
  }
}
```

| 字段 | 调整方式 |
| --- | --- |
| `ability_weight`、`potential_weight` | 两个非负系数，不能同时为零。建议总和取 1，程序不自动归一化。例如只看当前成绩可填 1 和 0 |
| `minimum_weight`、`maximum_weight` | 权重下限和上限。下限至少 0.000001，上限不得低于下限。四个配置值均不得超过 1000000 |
| `scores` | 键名须与计划的 `policy.caps` 完全一致，区分大小写。只有 `seed` 一个谱系的计划只填 `seed`。缺项、多项和未知字段均拒绝 |
| `ability`、`potential` | 当前能力和潜力估计，均为 0 至 1 的数字。85 分按百分制填 0.85。不接受字符串、布尔值或空值 |

先计算 `ability_weight × ability + potential_weight × potential`，再限制到上下限之间，最终权重保留六位小数。如果两个谱系都达到上限，它们按相同权重累计时间。下限只能防止权重为零，无法保证有限预算内所有谱系都有运行机会。每个谱系独立评分，子代不会自动继承权重。

## 接入正式作业

1. 确认具备[正式运行环境](isolation.md)。用实际计划和分数文件执行 `archweft-harness validate PLAN.json --allocation SCORES.json`，核对各谱系的权重。
2. 在新池执行 `archweft-harness step POOL PLAN.json WORKER.py --allocation SCORES.json`。首次租约决定是否加权。默认池仍按配额使用比例选取任务。切换两种模式需新建池。
3. 加权池的每次 `step` 都要提供分数文件。允许在两轮之间更新系数和分数。每次启动只读取一次，已结算的虚拟时间不重算。若要修改计划中的总预算、配额或任务队列，仍需新建池。
4. 成功输出含 `lineage`、`weight` 和 `allocation_sha256`。账本按租约保留所选权重和配置摘要。需要重现实验时，由宿主另行保留对应的配置版本。配置文件不会挂载给 Worker。
5. `archweft-harness status POOL` 中的 `report.spent_ms` 是各谱系实际扣减的毫秒数，`report.virtual_ns` 是用于下次排队的虚拟时间，每笔向上取整到纳秒。中断时照常运行 `archweft-harness recover POOL PLAN.json`，按该作业上限和租约中记录的权重结算一次，无需分数文件。

总余额和谱系余额都要足以覆盖作业上限。余额不足时即使权重最高也无法启动。查看[单池调度说明](scheduling.md)了解进程顺序、冷却及实际计费范围。
