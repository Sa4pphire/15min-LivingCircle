# 分析任务故障分类与重试边界

## 状态与错误的不同职责

`AnalysisState.status` 表示任务处于哪个阶段；`errorCode` 是可选的机器可读失败
原因，`error` 保留供人阅读的说明。分析任务失败仍可通过 GET 得到 HTTP 200，
因为状态查询成功；业务结果是 `status: failed`。之前的 POST 202 只表示受理，
不会随着后台失败变成另一种 HTTP 状态。

正常新建／完成任务的顶层 `error` 和 `errorCode` 默认是 null。现有 URL、POST
202、GET 轮询和 HTTP `detail.code/message` 保持原有结构；新增可选字段不要求
旧客户端识别它。前端继续展示 `error` 文本；分类可直接从 GET 和终态日志读取。
新客户端应为未知错误码提供通用失败处理，不能把未知码当成成功。

示例见 [引擎超时终态](../contracts/analysis-engine-timeout.response.example.json)
与 [排队超时终态](../contracts/analysis-queue-timeout.response.example.json)。
它们说明字段结构，不是本轮实测结果。Python schema 在
`backend/app/schemas.py::AnalysisState`，本轮不新增另一套 JSON Schema。

## 在错误发生的位置分类

`EngineError(message, code=...)` 保存文本与错误码；旧的
`EngineError(message)` 仍默认使用 `ENGINE_ERROR`。`EngineBusy` 的异常继承和
文本不变，显式携带 `ENGINE_BUSY`。不从中文说明、冒号前缀或 stderr 猜测代码。

| errorCode | 当前含义 |
|---|---|
| `QUEUE_TIMEOUT` | 已入队任务达到等待时限，业务尚未开始 |
| `SCHEDULER_SHUTDOWN` | 服务强制关闭时取消或丢弃任务 |
| `ANALYSIS_INCOMPLETE` | 业务函数返回，但未记录完成或失败 |
| `ENGINE_BUSY` | 计算许可繁忙、等待许可超时，或引擎正在关闭 |
| `ENGINE_UNAVAILABLE` | 子进程可执行文件缺失，或所选 RPC 服务不可用 |
| `ENGINE_START_FAILED` | 创建引擎子进程失败 |
| `ENGINE_TIMEOUT` | 引擎单次通信／计算等待达到25秒 |
| `ENGINE_COMMUNICATION_ERROR` | 子进程 OS／管道错误，或其它 RPC 传输故障 |
| `ENGINE_CANCELLED` | 远端 RPC 取消；调用方自身的 asyncio 取消仍直接传播 |
| `ENGINE_RESPONSE_TOO_LARGE` | C++ RPC 尾部元数据明确标记应用响应超限 |
| `ENGINE_RESOURCE_EXHAUSTED` | RPC 一般资源／消息限制，没有明确的繁忙或应用响应超限标记 |
| `ENGINE_CONFIGURATION_ERROR` | 选择 RPC 后可选依赖或生成模块无法加载，通常在应用启动时报告 |
| `INVALID_GRAPH_ID` | 固定图 ID 格式无效，或服务以匹配的状态与原因码拒绝该 ID |
| `GRAPH_NOT_LOADED` | 固定图 RPC 服务尚未加载所需资源；Health 也会检查此条件 |
| `GRAPH_VERSION_MISMATCH` | 请求、Python 配置、C++ 已加载图或回复的图 ID 不一致；不自动重试或退回完整图 |
| `ENGINE_EXIT_ERROR` | 非零退出且stdout无法解析，或有效成功标记与非零退出相矛盾 |
| `ENGINE_PROTOCOL_ERROR` | 已解析封套的版本／标记／对象无效，或零退出时UTF-8／JSON无效 |
| C++ 原生业务码 | 有效 v2 失败响应中的原始码，如 `INVALID_INPUT`、`ORIGIN_NOT_ON_WALKWAY`、`AMBIGUOUS_ORIGIN_SIDE`、`ENGINE_ERROR` |
| `UPSTREAM_ERROR` | 分析业务抛出的 `BaiduApiError`；具体原因继续见文本及原有元数据 |
| `DATA_ACCESS_ERROR` | 分析业务的文件／OS／SQLite访问失败 |
| `ANALYSIS_ERROR` | 未有更具体分类的其他任务异常 |

C++ 本身会以非零退出码报告输入错误。例如 `INVALID_INPUT` 返回退出码2，
起点接入错误返回3。因此有有效的 v2 `success:false` 错误对象时，优先保留
其 `code/message`，不能一看到非零退出就覆盖成进程崩溃。不能解析 stdout
且非零退出时按异常退出处理；零退出但输出不能解析时按协议错误处理。已经能
解析的 JSON 若封套版本或错误对象不合约，则按协议错误处理。

该层检查封套和当前需要消费的对象类型，并非完整业务结果的 JSON Schema
校验。后续报告转换中的 Key/Type/Value 错误仍可能来自内部实现，统一兜底为
`ANALYSIS_ERROR`，不据此断言用户输入无效。

适配器在原有终止／回收流程结束后传播超时或通信错误；本轮没有改动进程许可
和回收机制。调度器的终态日志增加 `errorCode`，三种状态存储使用同一个
分类函数，便于后续按原因统计失败。

可选 RPC 不使用子进程退出码；RPC OK 后依然校验同一 v2 JSON，保留合法业务
失败码。`RESOURCE_EXHAUSTED` 只有配套 `engine-error-code=ENGINE_BUSY` 才映射
现有 `EngineBusy`；`ENGINE_RESPONSE_TOO_LARGE` 单独分类，其它情况不从说明文本
猜测原因。deadline 映射 `ENGINE_TIMEOUT`，无效 JSON／封套等映射协议错误。
没有自动重试或传输回退，客户端超时／取消不确认远端已经停止。

## 已有首次结果后的 POI 失败

普通／合成分析已经发布地图结果后，POI 补充阶段抛出异常时仍保留原有降级
语义：任务可以是 `completed`，`poiStatus` 是 `error`，顶层 `errorCode` 仍为
null。新增分类位于 `result.metadata.poi.errorCode`，原说明仍在同处的 `error`。
这样保留已有结果，也能区分“整体失败”和“补充信息失败”。内部已自行处理并
返回 `partial/unavailable` 的 POI 情况继续使用其原有元数据。

服务关闭取消是另一条路径：调度器仍将任务标为
`failed / SCHEDULER_SHUTDOWN`，可同时保留已有部分结果。局部实验没有在 POI
之前发布首次结果，继续采用现有的整体失败语义。

## 重试由操作语义决定

错误码用于判断和统计，不是自动重试开关。
| 场景 | 处理原则 |
|---|---|
| GET查询遇到网络故障或临时5xx | 读取操作可以设计有限次数、带退避的重试；仍应设置总等待上限 |
| 分析POST明确收到本服务的 `503 / ANALYSIS_BUSY` | 该次没有成功入队，可参照 `Retry-After` 等待后重新提交；不承诺下次一定成功 |
| 分析POST超时、断线或响应丢失 | 可能已经受理。没有任务ID和幂等键时，自动重发可能创建重复任务 |
| 已收到202与任务ID | 继续查原任务；客户端停止轮询不会取消任务 |
| 任务进入failed | 当前不自动重跑；先看错误码。重新POST会创建新任务 |
| `INVALID_INPUT`、起点接入错误、协议／版本不匹配 | 先修正参数、路网或版本；盲目重试通常无效 |
| GET返回404或路线上下文已过期 | 继续查询原ID不能恢复记录；需要用户决定是否提交新分析 |


