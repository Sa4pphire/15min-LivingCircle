# 分析任务 HTTP 基准

最新实测为 [2026-11-05 Linux 固定图 RPC 压测报告](analysis-load-test-report-2026-11-05.md)：WSL2 已能启动，用户授权后完成 Release 构建、完整图/固定图 RPC 与 Linux 子进程对照、不同并发及起点和突发场景。实际正式3000次，包含2次业务失败、92次忙拒绝；另有1次预热失败导致固定图少一轮，不能声称计划全部通过或稳定容量验收完成。[2026-11-04 Windows 报告](analysis-load-test-report-2026-11-04.md)作为历史保留，平台和依赖不同，不直接用跨平台差值归因优化。下文保留旧工具及2026-10-23口径，新一轮工具位置、统计方法、失败证据与限制以最新报告为准。

压测工具、可选依赖和原始产物自2026-10-23起迁到项目外的临时工作目录；项目中保留
测量口径说明，实际运行后交付技术报告。当前临时路径记录在课程计划，系统清理后
由AI按记录重建工具，不要求用户维护仓库内的测试脚本。迁移时未运行；随后用户明确
授权实际开测，结果与失败证据见[2026-10-23实测报告](analysis-load-test-report-2026-10-23.md)。

仅在用户明确要求时执行本页命令；阅读或修改脚本不代表授权运行基准。
容量学习的指标、拟定负载和当前采集缺口见 [测量方案](analysis-capacity-plan.md)。
可选资源采样的范围、CPU／RSS口径和漏采边界见 [资源观测说明](analysis-resource-observation.md)。

临时目录中的 `benchmark_analysis_http.py` 用于发送真实 HTTP 请求，执行完整的
`POST → 取得任务 ID → GET 轮询 → completed/failed`。已有的
`benchmark_refined_network.py` 测的是本地 Python/C++ 调用，两者口径不同。

## 串行基线

实际获准运行时，由AI使用项目已有Python环境调用临时入口，设置串行并发1、
样本数和预热数。原始输出默认进入临时工作目录的artifacts，入口禁止把原始
输出指向该目录外；只将最终技术报告持久保存。此处不再提供仓库内压测脚本入口。

脚本在指定空闲端口启动一个独立、单 worker 的后端，使用
`cpp-engine/build/walkway/Release/isochrone_engine.exe` 和
`data/networks/synthetic-preview.json`，先检查引擎的 `walkway` 能力。
可通过 `--engine`、`--network` 指定其他文件。已有端口被占用时直接报错。
运行结束或脚本异常退出时，通过独立控制文件让自己启动的后端正常关闭，等待其退出；
不会停止已有服务。超出关闭期限时才终止自己拥有的进程树。
Windows 下使用无窗口子进程。

默认请求固定为：

```json
{"center":{"lng":121.501132,"lat":31.333337,"coordType":"wgs84ll"},"minutes":15,"includePois":false}
```

每个并发位置都等到任务进入终态才提交下一个任务。因此并发数为 1 时，
同一时刻最多有一个测试任务在途。10 次预热不进入统计。默认每次GET返回后等待
250ms再查询，完成时读取完整结果，不用 `afterRevision` 隐藏结果。
客户端、服务端和 C++ 在同一台机器上，测量包括客户端轮询与解析成本。

## 指标

| 指标 | 口径 |
|---|---|
| `completedJobsPerSecond` | 成功完成任务数 / 测量窗口秒数，包含轮询等待；业务吞吐量 |
| `acceptedJobsPerSecond` | 获得 HTTP 202 的任务数 / 同一测量窗口秒数 |
| `httpRequestAttemptsPerSecond` | POST 和 GET 请求尝试总数 / 同一测量窗口秒数；不能当作成功分析任务吞吐量 |
| `post202Response` | 从发起 POST 到收到完整 202 响应，不等于计算完成耗时 |
| `firstResultObserved` | 从 POST 前到首次有效GET中出现result对象；包括最终失败或随后观察超时的样本 |
| `successfulJobCompletionObserved` | 从 POST 前到 GET 解析出 completed 和完整结果的客户端观察耗时 |
| `failedJobTerminalObserved` | 从 POST 前到有效GET解析出failed；单独统计失败耗时 |
| `rejectedPostResponse` | 收到503/ANALYSIS_BUSY的耗时；不混入成功耗时 |
| `successfulBackendFirstResult` | 成功任务的服务端timingsMs.firstResult，不含输入准备、排队和客户端观察等待 |
| `successfulBackendTotal` | 后台任务 `timingsMs.total`，不含提交阶段准备输入及 HTTP 开销 |
| `successfulEngineCall` | `timingsMs.cpp`，包括编码、进程启动、通信、算法和解析 |

各耗时统计样本数、均值、最小值、P50、P95、P99 和最大值。
分位数采用 nearest rank：排序后取第 `ceil(p × n)` 个值。
例如，1000 个成功样本的 P99 是从小到大第 990 个值。
这是本次样本的经验分位数，不是稳定的服务承诺；串行吞吐量不是系统最大 QPS。

状态 failed、HTTP 拒绝、协议错误、网络异常、客户端超时单独计数，保留原始记录，
不混入成功任务的完成延迟分位数。首次结果观察不要求任务最终成功；样本包含
firstResultStatus，说明首次看到结果时任务处于running、completed或failed等状态。
这测的是“首次观察到结果对象”，并非浏览器完成渲染，也不能证明结果内容完全正确。

只有POST明确返回503且detail.code为ANALYSIS_BUSY才记录rejected；429、其他503
或非202响应记录post_http_error并停止后续提交。POST错误码在postErrorCode，
GET错误码在pollErrorCode，任务状态错误码在errorCode；不通过文本反推代码。
pollStatus表示最近收到的GET响应状态，不能据此断言后来超时的请求也成功。
不重试 POST。客户端停止等待不会取消后端任务。
发生客户端、POST／轮询HTTP或协议错误时停止提交新任务，等待当前其他观察者
结束，避免忽略仍可能执行的任务后继续加压。
单次 HTTP 默认超时 10 秒，每个任务从提交起默认等待上限 60 秒。
预热失败会停止正式测量，写出失败预热和空的正式统计，并返回非零退出码。
原始样本每完成一条就写入并刷新 JSONL，保留中断前的数据。

## 分母、错误分类与降级

汇总保留原successRate（completed/正式POST尝试数），增加ratios表，每项同时
保存numerator、denominator、value。分母为0时value是null，不虚构0%或100%。

| 比率 | 分母 |
|---|---|
| acceptedOfAttempts / rejectedOfAttempts / completedOfAttempts | 正式POST尝试数 |
| completedOfAccepted / failedOfAccepted / acceptedWithoutTerminalOfAccepted | 看到202响应的样本数，含202封套损坏或缺任务ID的情况 |
| poiDegradedOfCompleted | 有效观测到completed的样本数 |

acceptedWithoutTerminal保留“已看到202但未有效观察到终态”的数量，含客户端超时、
GET失败或协议错误，不能直接当作服务端failed。failedByErrorCode只统计有效观测
到failed的样本，缺少有效码时归为UNCLASSIFIED。所有outcomes仍保留，未知受理结果
也不会混进确认拒绝数量。

completed仍包含有可用结果但POI降级的任务，兼容既有完成语义；completedPoi
另列stateStatuses、resultStatuses、degraded和degradedByErrorCode。样本保留
poiStatus、poiResultStatus、poiResultSource、poiErrorCode、poiDegraded：普通／
局部报告读取metadata.poi，采样报告读取poiInfo，任一已观测状态为error／partial／
unavailable即判降级，防止顶层not_requested掩盖报告里的真实状态。
若这两个报告位置同时存在，优先metadata.poi。缺状态归UNREPORTED，缺错误码
归UNCLASSIFIED；不把not_requested或缺失字段计为已确认降级。

## 排队与计算许可等待

每次有效GET更新样本中的timingsMs，后续超时也保留最后一次观测。
observedWaitTimingsMs对所有结果中已有有限数值的queueWait和各*.permitWait
分别统计分布，覆盖失败和未观察到终态但已有该字段的样本，而非只取completed。
各阶段独立展示，不把cpp、facilityCpp、coverageCpp的等待相加当成同一次等待。
CSV动态增加原始阶段名列（如cpp.permitWait），单位均为毫秒；缺失留空。

缺失字段不填0。当前获取计算许可失败时可能没有permitWait记录，因此该分布
不是所有许可申请尝试的分布；必须结合样本数和ENGINE_BUSY失败数量解释。

轮询会使观察到的完成时间晚于实际完成时间，还包含 HTTP/JSON 和调度开销；
250ms等待不表示观察误差严格小于250ms；实际周期还包括GET与解析时间。
与旧默认20ms的基线比较时需统一配置。后端目前对受管终态记录实施600秒／
合计100条清理；在途引用、单条结果大小和脚本自身样本仍会影响内存。脚本不主动
清理服务端任务，也不改变服务实现；超长任务或高频流量下的404需另行记录。

## 输出及复跑

指定 `--output xxx.json` 后，同时生成：

- `xxx.json`：配置、环境、引擎和路网 SHA256、预热、汇总、全部逐任务样本，
  以及resources的启用状态、资源配置／快照／汇总。
- `xxx.csv`：逐任务首次／最终结果耗时、HTTP及任务错误码、POI状态／来源／降级，
  排队、后台首算与各阶段许可等待，方便用表格分析。
- `xxx.jsonl`：逐条落盘的预热和正式样本，含 phase；意外中断时可用于恢复分析。
- `xxx.md`：成功／失败／拒绝耗时、首结果、显式分母的比率、错误／POI分类和等待分布。
- `xxx.server.log`：仅 `--start-server` 时生成的服务端业务日志。
- `xxx.resources.jsonl`：仅启用采样且线程启动时尝试逐条写入，保留资源快照；写入错误见报告。
- `xxx.resources.csv`：启用资源观测时输出的快照表，缺失读数留空，毫秒／CPU百分比／RSS字节各自标名。

资源观测默认关闭，开启配置是`--start-server --resource-sampling`，默认间隔1秒，
可用`--resource-interval-seconds`调整。可选依赖清单requirements-benchmark.txt
同样位于临时工作目录，未来只安装到其dependencies子目录，不修改项目环境。
本轮未安装。只采集脚本拥有的根PID及后代；外部服务模式不自动推断进程。
预热后启动，业务结束／取消时先标记停止并等待线程结束，之后才关闭拥有的服务。
业务CSV的startedAtMeasurementMs／finishedAtMeasurementMs与资源elapsedMs同起点，
预热偏移为null。只开启采样才加载psutil，未开启时resources.status为disabled。

资源摘要区分整机CPU（所有逻辑核合计100%）、已观察可比进程的CPU之和
（单核100%，可超过100%）、服务树RSS之和及进程／引擎数量，提供覆盖计数和错误。
CPU首读为null，缺测不填0；RSS可能重复计共享页，进程快照也可能漏掉短命引擎，
观察到的最大值不能当作真实峰值或适配器并发上限证明。

测试已有服务时去掉 `--start-server`，并设置实际 `--base-url`。
更换请求可传入 `--request-json request.json`；更换接口时同时指定 `--endpoint`
和 `--status-path '/api/v1/analyses/{analysis_id}'`。已有服务的引擎、路网和其他
流量由调用者确认，脚本不会将本地文件配置误记成已有服务配置。

之后比较并发运行时，可在相同条件下修改 `--concurrency`。这属于固定在途任务数的
闭环负载，不能代替按固定到达率逐步增压的容量测试。

2026-10-23先补业务观测字段，随后新增可选资源采样与同起点时间偏移，均只做源码
审阅，没有安装依赖、运行测试、导入、构建、服务或压测，也没有生成本轮基准结果。
这些是实际开测前的审阅记录。随后已在临时duration_benchmark.py补充按秒预热/投放/收尾，
采用Windows原生资源适配器执行短窗实验；固定到达率仍未实现。持续矩阵因异常未完成，
条件明确的实测数字见上方报告，不能作稳定容量承诺。
