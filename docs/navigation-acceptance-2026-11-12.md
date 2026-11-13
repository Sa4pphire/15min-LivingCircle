# 百度地点搜索与独立 A* 导航功能验收

日期：2026-11-12。用户明确授权后完成离线功能验收。当前证据支持：百度 V3 适配、候选与区域版本约束、目的地入口解析、独立路线协议、Windows／Linux C++ 功能、Linux RPC 以及前端交互和构建已通过本轮针对性检查。Linux 测试存在中断后分项完成的过程，完整状态见下文，不将中断的 CTest 整批命令写成通过。

原始记录与隔离产物统一保存在 [验收证据目录](F:/OSChina/tmp/navigation-acceptance-20261112)，没有覆盖项目构建产物或替换正在使用的服务。本报告里的步行秒数和距离是引擎路线结果，不是请求响应耗时；测试运行时间也不是性能指标。

| 验收部分 | 实际结果 | 可复查证据 |
|---|---|---|
| Python 百度适配、导航准备与原客户端回归 | 45 passed，0 failures/errors/skipped | [日志](F:/OSChina/tmp/navigation-acceptance-20261112/python/navigation-tests-venv.log)、[JUnit 明细](F:/OSChina/tmp/navigation-acceptance-20261112/python/navigation-results.xml) |
| Python HTTP 到真实 Windows C++ 子进程 | 4 passed，0 failures/errors/skipped | [日志](F:/OSChina/tmp/navigation-acceptance-20261112/python/navigation-http-tests-r2.log)、[JUnit 明细](F:/OSChina/tmp/navigation-acceptance-20261112/python/navigation-http-results-r2.xml) |
| 现有新江湾城区域包，一次完整 HTTP 导航 | HTTP 200，`ready`，`astar`，区域文件未变化 | [结构化报告](F:/OSChina/tmp/navigation-acceptance-20261112/python/real-region/report.json)、[请求](F:/OSChina/tmp/navigation-acceptance-20261112/python/real-region/request.json)、[响应](F:/OSChina/tmp/navigation-acceptance-20261112/python/real-region/response.json) |
| Windows C++ 功能程序 | `test_facility_route`、`test_input_reader`、`test_engine_cpp17` 均返回 0 | [原执行返回码记录](F:/OSChina/tmp/navigation-acceptance-20261112/cpp/windows-test-exit-records.json)、[路线测试日志](F:/OSChina/tmp/navigation-acceptance-20261112/cpp/run-test_facility_route.log)、[输入测试日志](F:/OSChina/tmp/navigation-acceptance-20261112/cpp/run-test_input_reader.log)、[引擎测试日志](F:/OSChina/tmp/navigation-acceptance-20261112/cpp/run-test_engine-cpp17.log)；编译限制见下文 |
| Windows CLI 协议场景 | 8 个场景断言通过，其中 2 个按预期拒绝 | [退出码与响应摘要](F:/OSChina/tmp/navigation-acceptance-20261112/cpp/cli-acceptance-summary.json)，同目录保存各场景 request/response/stderr |
| 前端契约、坐标与 Vue 内存交互 | 28 tests，28 pass，0 fail/cancelled/skipped，退出码 0 | [最终日志](F:/OSChina/tmp/navigation-acceptance-20261112/frontend/node-tests-final.log)、[退出码](F:/OSChina/tmp/navigation-acceptance-20261112/frontend/node-tests-final.exit.txt) |
| Vue 主站构建 | Vite 7.3.6，46 modules transformed，退出码 0 | [构建日志](F:/OSChina/tmp/navigation-acceptance-20261112/frontend/vite-build.log)、[构建脚本](F:/OSChina/tmp/navigation-acceptance-20261112/frontend/build-offline.mjs)、[隔离产物](F:/OSChina/tmp/navigation-acceptance-20261112/frontend-dist) |
| Linux RPC 完整图／固定图协议 | 18 次调用全部通过断言；自有服务退出 0，端口关闭 | [结构化汇总](F:/OSChina/tmp/navigation-acceptance-20261112/rpc/rpc-acceptance-summary.json)、[服务日志](F:/OSChina/tmp/navigation-acceptance-20261112/rpc/server.log)、[隔离脚本](F:/OSChina/tmp/navigation-acceptance-20261112/rpc/accept_rpc.py) |
| Linux C++ 三项功能程序 | `graph_engine` 由 CTest 通过；另两项在 Linux `/tmp` 运行退出 0，保留 C++20 和断言 | [引擎测试记录](F:/OSChina/tmp/navigation-acceptance-20261112/linux-graph-engine-ctest.log)、[剩余两项结果](F:/OSChina/tmp/navigation-acceptance-20261112/linux-remaining-results.json)、[限时运行脚本](F:/OSChina/tmp/navigation-acceptance-20261112/run_linux_remaining.py) |

**Python 验收确认了哪些边界。**

45 项回归覆盖 V3 请求与坐标字段、搜索热词、详情 UID 一致性、无效成功响应、缺少 AK、配额错误不重试、临时错误的尝试预算，以及导航与旧客户端的共享请求节奏。导航准备检查显示点与导航参考点分离、入口接入距离上限、区域覆盖规则、固定图入口复用、图大小超限、过期候选／区域版本变化、旧引擎响应拒绝和起点接入错误分类。测试也检查区域图没有被临时入口修改；不据此宣称现实入口已经核实。

4 项 HTTP 检查从 FastAPI 路由经过导航服务，调用实际 Windows C++ 子进程，覆盖连通路线、同点零路线、不连通，以及过期／版本／配额失败的 HTTP 表达。百度响应使用替身；[离线测试启动器](F:/OSChina/tmp/navigation-acceptance-20261112/python/run_navigation_tests.py) 禁用真实 HTTP transport，并隔离服务配置、缓存路径和真实 `.env`。这些不是对百度线上账号的调用记录。

Python 最初选中的系统解释器没有 pytest，因此未执行测试；改用项目已有 `.venv`，没有安装新依赖。新增 HTTP fixture 最初遗漏必填 `streetBlockId`，引擎按既有规则拒绝；补齐测试数据后四项通过，没有放松生产输入校验。

**现有区域数据的单次链路证据。**

本次使用 `shanghai-new-jiangwan`，区域包清单版本 `0.1.0`、schema 1，内容版本为 `c7a624c65442f2385282d572a68d5a0b5377dcb62644a8bd722b5dcb5c13944c`，图修订为 `57aa7ad0a35104ee35607e1d42ff29b75a2280620294f6f757c1675fac95f555`。完整读取 **6,668 个节点、7,463 条边、36/36 个分块**，读取字节数 3,213,139；未用十五分钟局部图代替完整路线图。

在已有 642 个 POI 的区域快照中选取一个地点构造百度检索／详情替身，实际外部 HTTP 调用数为 0。该次导航返回 2 段路线，长度约 **56.90 米**，模型步行时间约 **43.77 秒**；其中约 **7.74 米**为估算接入，`accessVerified=false`。验收前后文件哈希比较记录为未变化，见 [区域哈希记录](F:/OSChina/tmp/navigation-acceptance-20261112/python/real-region/region-hashes.json)。这一次成功只证明该数据版本上的这条功能链路，不证明全区任意起终点、现实通行或容量上限。

**C++ 兼容性与编译限制。**

8 个 CLI 场景为连通、同点零路线、不连通、较长起点接入、按图上费用加接入费用选择最佳入口、旧 `routeOnly` 契约，以及拒绝在路线请求中混入分析字段、拒绝未知请求类型。最后两个场景预期进程退出 2、业务 `success=false`；摘要中的这两个 false 是正确拒绝，不是被忽略的验收失败。

Windows 使用现有 MinGW GCC 8.1.0。`test_engine.cpp` 在 `-std=c++2a` 下触发编译器内部错误，记录见 [初次编译日志](F:/OSChina/tmp/navigation-acceptance-20261112/cpp/link-test_engine.log)及[另一次编译尝试](F:/OSChina/tmp/navigation-acceptance-20261112/cpp/link-test_engine-O1.log)。最终只将这个**测试翻译单元**以 `-std=c++17 -O0 -g` 编译，链接原先按 `c++2a` 构建的核心对象，测试断言保留，未设置 `NDEBUG`，随后运行返回 0；不能将此写成 GCC 8.1 已完整通过项目 C++20 构建。另两项功能程序也返回 0。部分测试不输出文本，通过依据是本轮原执行记录的进程返回码，而不是空日志本身。

**前端验收与修正。**

Node v22.16.0 下的 28 项检查包括新导航客户端 7 项、目的地标记 3 项、Vue 内存交互 3 项、既有 C++ 分析客户端 7 项和地图校准 8 项。内存交互实际编译、挂载搜索组件，检查显式提交、中文输入法确认、候选可选状态、热词点击、过期响应丢弃、卸载取消、改变起点后保留查询，并确认导航不启动生活圈分析。它不等价于真实浏览器排版或地图 SDK 验收。

验收中补齐旧客户端测试缺失的当前区域 fixture，并更新陈旧错误名称断言，没有为测试修改生产客户端。Vue 交互测试最初的 data URL 动态导入方式导致 Node 在测试执行前退出，换用编译结果工厂绑定现有 Vue runtime 后通过，初始记录保留。构建关闭 `.env` 加载、隔离环境变量前缀并将浏览器 AK 设为空；输出在项目外，未覆盖原 `dist`。命令、初次失败及最终日志索引见 [前端详细记录](F:/OSChina/tmp/navigation-acceptance-20261112/frontend/ACCEPTANCE.md)。

**Linux/RPC 与环境中断记录。**

Linux 使用 Ubuntu 的 GNU 15.2、CMake 4.2、gRPC 1.51.1 和 Protobuf 3.21.12。配置为 Debug；测试目标实际编译参数为 `-g -std=c++20`，没有定义 `NDEBUG`。首次构建中 WSL 同时无法返回只读进程查询。用户明确允许重启 Ubuntu 后，旧构建已退出；保留[中断日志](F:/OSChina/tmp/navigation-acceptance-20261112/linux-build-interrupted.log)和[续建日志](F:/OSChina/tmp/navigation-acceptance-20261112/linux-build-resumed.log)。续建已生成新 RPC 服务端，但该包装命令最终退出 1、没有完整结束日志；确认无遗留编译进程后，单独完成 RPC 客户端构建，工具回包退出 0。没有将中断命令记录为成功。

新 RPC 服务在临时回环端口实际完成 18 次调用。Health 核对路线能力与快照 SHA；连通、同点零路线、断连、多入口选择分别通过 `Compute` 和 `ComputeOnGraph`，返回路线对象一致。旧 `routeOnly` 的两个入口保留 Dijkstra、两个设施结果及正确可达计数；错误图版本返回 gRPC 状态 9／`GRAPH_VERSION_MISMATCH`，未知／混合请求与轻请求夹带图返回 `INVALID_INPUT`，随后合法请求仍成功。这里确认小图请求兼容及顺序拒绝后的恢复，不据此宣称并发 Gate 容量或真实区域 RPC 性能。

脚本只管理自己启动的服务进程，禁用子进程代理继承；本轮 PID 482 收到 SIGTERM 后退出 0，日志含 `event=stopped`，端口 54769 已关闭。RPC 验收整体工具回包退出 0，原服务没有被替换。

Linux `graph_engine` 已由 CTest 运行通过，见[保留的单项日志](F:/OSChina/tmp/navigation-acceptance-20261112/linux-graph-engine-ctest.log)。随后 WSL 再次不能返回测试汇总和独立 `ps`，不能从这一现象认定输入测试自身死锁。沿用用户重启许可关闭未结束的验收进程后，将同一次构建的 `test_input_reader` 和 `test_facility_route` 复制到 Linux `/tmp/navigation-acceptance-20261112-7c08lh6v`，逐项设置 45 秒超时；两项均正常退出 0，完整运行器也退出 0，见[最终结果](F:/OSChina/tmp/navigation-acceptance-20261112/linux-remaining-results.json)。没有改源码、降低 C++ 标准或关闭断言。三项功能测试因此均有实际通过记录，但原整批 CTest 被中断、没有成功的整批 JUnit 报告；环境中断的根因尚未确认，不能仅由复制到 Linux 文件系统后通过断言问题已定位到挂载盘。

本轮未做压测，没有 QPS、P99、吞吐或峰值容量结论；没有核验真实百度权限、配额和数据使用授权，没有进行真实浏览器视觉检查或实地步行验证，也没有替换服务、修改真实区域数据或发布部署。
