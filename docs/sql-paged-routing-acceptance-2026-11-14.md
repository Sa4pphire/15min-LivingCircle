# SQL 分页路由功能验收（2026-11-14）

本报告记录功能证据，不是压测报告。实现阶段已完成，显示几何差异已核对，发布校验已补齐；最终完整复测因原生进程崩溃未完成，不能写成全部验收通过。没有迁移现有数据库、修改运行配置或部署分页服务。

## 范围与环境

- 用户明确授权 Python 回归、C++ 构建/跨页测试，以及独立临时数据库和 RPC 验收；另外明确允许重启 Ubuntu 恢复验收。
- Windows Python 3.13.2；MSVC 19.44 Debug 核心/CLI。Linux GNU 15.2、MariaDB Connector/C 3.4.9、OpenSSL 3.5.5、Protobuf 3.21.12。数据库仅用临时目录中的 MariaDB 实例，端口33316。
- Linux RPC 使用本轮工作区源码构建，临时端口最终为33317。Windows到WSL的RPC端口访问失败，因此综合验收采用官方grpcurl v1.9.4在Linux内真实调用当前Proto。Python负责SQL发布、复用业务JSON编解码及结果对照；不声称Windows `GrpcTransport` 网络调用已通过。
- 临时数据库连接关闭TLS，仅用于本机隔离的功能验收。生产连接策略没有改动。

## 已有证据

| 检查 | 结果 |
|---|---|
| Python 分页/导航衔接 | 审阅修复后29项通过 |
| Python POI/区域POI | 隔离旧夹具和缓存后18项通过 |
| Python 发布/SQL快照及空间请求 | 已纳入先前44项合并回归通过；与上述计数重叠，不相加 |
| 发布道路语义 | 补齐跨源块街区模式/左右侧别/turn约束后，发布与原生SQL读取两个模块24项通过 |
| Python HTTP导航配本轮CLI | 4项通过 |
| Windows C++ | paged_engine、paged_codec、graph_engine、facility_route 共4目标通过 |
| Linux编解码 | paged_codec 1目标通过 |
| SQL查询预算 | 真实SqlTileSource在max_sql_queries=0时、连接前返回ROUTING_BUDGET_EXCEEDED |
| 实际SQL发布 | 两版本各270节点/269边，均3拓扑页+3几何页；固定版本、局部候选、按ID找边、资产读取通过 |
| 跨页A* | 两版本均与旧Compute的长度、时间、路径点、路段序列一致；269段路线分别5360m与5897m |
| 小图Dijkstra | 15分钟可达60边、1180m，显示几何与旧Compute一致 |
| 版本隔离 | 第二版发布后重复第一版仍得到第一版结果 |
| 重复取页 | 首次加载10页；同版本重复加载0页，仍有11次元数据/索引等小型SQL查询 |
| 缓存淘汰 | 32MiB缓存/解码预留仅剩64KiB的测试配置使重复请求重新加载12页，路线结果一致；剩512KiB配置未观察到重载，原样记录 |
| 错误语义 | 缺版本、缺几何页、坏SHA及借用空间不足分别返回MODEL_NOT_READY、PAGE_MISSING、DATA_INVALID、STORAGE_BUSY对应错误，未伪装成无路 |

270节点夹具的业务请求JSON从62,657字节降至338字节。此数不包含Protobuf/HTTP2开销和SQL取页流量，不能当作整体网络流量或QPS提升。冷请求仍须读入SQL页面。

## 真实项目图对照

数据为仓库现有 `data/networks/synthetic-preview.json`，源SHA256为 `3f8edf9f9cd6c53ddd49f1f9dd9e5d7a7ed9acedb2fd858c94bf901e426c697e`，6576节点/7345边，起点为本地坐标(0,0)。

run7得到632条可达边，总长度20163.908200188467m。可达边ID、每段长度及设施时间对照通过；`displayGeometryMeters`直接JSON相等检查未通过。后续量化确认结构/环顺序/点数完全一致，仅25个坐标存在末位差异，最大绝对差1.0231815394945443e-12米，主环面积差约2.33e-10平方米。两链路共用显示函数，但长度预计算与浮点加法次序存在区别；没有插桩，不能唯一归因。后续验收严格保留结构检查，坐标采用相对0、绝对1e-9米容差，并同时记录`exactEqual=false`及实测最大差。run7原始`completed=false`报告保留，未覆盖。

run8在发布语义修正后重跑，小图/缓存阶段成功，但旧Windows Python3.13.2在真实图JSON编码中原生access violation，未走到finally。其自有schema随后单独清理，查询确认没有残留acceptance库。失败控制台记录保留；未改变业务JSON算法绕过崩溃，改用独立官方Python运行时复核。

run9使用临时解压的官方Python3.13.9，保留既有依赖ABI、独立pycache和阶段checkpoint。同样通过最新发布器的两版本小图SQL发布/读取、A*和Dijkstra对照、缓存命中/淘汰/拒绝，但在真实图`_record`阶段原生access violation，退出码-1073741819。报告`completed=false`、`isolatedPython=true`保留。两次退出位置不同，不据此推断唯一原因，也不声称更换运行时已解决问题。新版发布器的真实图完整重跑仍未通过；run7证据与新发布校验的单元/小图证据必须分开理解。

已停止追加重试，清理了异常中断留下的本次schema。`cleanup-databases.json`确认临时实例没有acceptance库，`cleanup-processes.json`确认Linux回环33316/33317均不再监听；只按自有PID及datadir归属停止临时数据库，未操作其他数据库。

## 环境故障与边界

WSL构建两次遇到链接器D状态，等待`__vma_start_write`，只读ps也曾阻塞。恢复后使用仅在临时构建中的`--no-keep-memory`成功链接服务；后续备用C++客户端再次卡住，已改用grpcurl。构建父进程已回收，最后观察仍有ld PID902等待内核处理终止信号。不能宣称WSL根因已修复。

本轮还记录Linux Python原生SIGSEGV、Windows Python access violation及PowerShell原生异常。后续隔离检查通过不代表这些故障已解决；当前证据不足以归因到算法或主机硬件。

缓存和查询工作区预算不等于进程RSS硬上限。超远路线、很大的显示面和大量默认设施仍可能触发明确预算拒绝。没有本轮QPS、P99、峰值RSS或整个浦东容量的测量结论。

## 证据位置

- Windows/Linux综合记录：`F:/OSChina/tmp/paged-sql-acceptance-20261114/`。`acceptance-windows-run7.json`与`geometry-difference-report.json`组成实际完整功能执行及显示几何复核证据；最后一次重跑为`acceptance-windows-run9.json`，并未完成全部阶段。
- 补齐道路语义后的回归：项目`build/publisher-semantics-20261114.txt`（24项）。隔离运行时退出记录：`acceptance-windows-run9-console.log`；临时库/服务清理记录：`cleanup-databases.json`、`cleanup-processes.json`。
- 构建、源文件摘要、编解码和预算驱动：同目录`linux-build-evidence.md`、`linux-built-source-sha256.txt`、`linux-paged-codec-LastTest.log`、`budget-driver-result.txt`。
- Python审阅回归：项目`build/paged-audit-targeted.txt`、`build/paged-poi-audit-isolated.txt`。失败日志同时保留。

所有数据均来自上述功能验收。临时实例的成功不代表现有应用服务已切换到分页模式。
