# SQL 分页路由接入

本功能将“固定数据版本”和“完整图常驻内存”分开。普通生活圈使用分页 Dijkstra，独立导航使用分页 A*；Python 传递版本和业务参数，C++ 在扩展节点时读取该节点的完整邻接页。旧的 `Compute`、`ComputeOnGraph` 保留。

## 一次请求的流程

```mermaid
flowchart LR
    A[Python 固定区域与内容版本] --> B[ComputeOnRegion 小请求]
    B --> C[共用计算准入 Gate]
    C --> D[GraphView / 稀疏查询状态]
    D --> E{所需页是否缓存}
    E -->|命中| F[短时借用不可变页]
    E -->|缺页| G[预留解码预算 / SQL 短连接借用]
    G --> H[大小与 SHA256 校验]
    H --> F
    F --> D
    D --> I[完整结果或明确预算错误]
```

全局道路数据不复制进每个请求。查询保存实际访问节点的距离、前驱和优先队列；缓存淘汰只影响下一次取页，不删除本次搜索状态。拓扑页保存跨页目标引用，地理网格的边界不截断道路，不额外增加过街等待。

POI 接入使用有大小限制的局部空间查询；已绑定入口按原始道路 ID 定位。生活圈后的设施时间计算和路线查询继续使用最初选定的 SQL 内容版本，不因发布指针变化而切换数据。

普通生活圈没有默认设施时，Dijkstra 完成 900 秒范围便停止。若区域头配置了默认设施，为保留原先“即使超过 15 分钟也返回精确到达时间”的契约，搜索还会继续到这些入口；远处设施可能使读取范围变大，最终受到查询预算约束。默认设施超过 2,000 条也会明确拒绝，不能把整座城市的 POI 全部放进每次分析的默认设施列表。改成只比较附近设施需要另行调整业务契约。

独立的 180 秒局部边界实验保留文件模式流程，SQL 分页实例会明确拒绝该入口；本次分页改造覆盖普通生活圈、精确设施时间和导航，不把局部实验的“边界未知”语义混入完整版本路由。

## 启用前的准备

以下为部署步骤，不代表已在当前机器执行。现有 `start-demo` 和默认 Docker 镜像仍走原有启动方式；不要只改一个环境变量就认为 Linux RPC 已部署。

1. 安装已有 Python/MySQL/RPC 依赖。Linux 构建还需要 CMake、C++20 编译器、Protobuf、gRPC、OpenSSL 和 MariaDB Connector/C 开发包。
2. 通过区域存储 CLI 的 `init` 迁移到包含 `004_routing_pages.sql` 的表结构。
3. 对本实例启动时发布集合中的每个区域内容版本执行 `routing-backfill`，生成路由模型。发布过程使用临时 SQLite 做外存关联，完成所有页与索引后才置 `ready`。不能在请求中临时生成模型；集合中任一区域缺模型会明确阻止分页实例启动。
4. 重新生成 Python RPC 绑定，构建启用 `BUILD_RPC_SERVER=ON`、`BUILD_SQL_ROUTING=ON` 的 Linux 服务。
5. C++ 服务通过 `--sql-routing` 启用取页源。Python 设置 `REGION_STORAGE_BACKEND=mysql`、`CPP_ENGINE_TRANSPORT=grpc`、`CPP_ENGINE_PAGED_SQL=true`；不设置旧固定快照的三个 `CPP_ENGINE_GRAPH_*` 变量。

从仓库根目录进行构建和代码生成的示例：

```sh
python backend/scripts/generate_engine_rpc.py
cmake -S cpp-engine -B build/sql-routing -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_RPC_SERVER=ON -DBUILD_SQL_ROUTING=ON -DBUILD_TESTING=OFF
cmake --build build/sql-routing --parallel
build/sql-routing/isochrone_rpc_server --port 50051 --compute-capacity 2 --sql-routing
```

C++ 从进程环境读取 `MYSQL_HOST`、`MYSQL_PORT`、`MYSQL_DATABASE`、`MYSQL_USER`、`MYSQL_PASSWORD`，不自动读取 `.env`。服务端应使用只读账号，发布器使用具有写入权限的账号。Python 与 C++ 必须指向同一数据库。当前 RPC 仍只监听回环地址，适用于同机部署。

## 资源预算

| 层次 | 预算入口 | 用途 |
|---|---|---|
| 计算并发 | `--compute-capacity` | 整图、固定图、分页请求共用 Gate |
| SQL 并发 | `ROUTING_SQL_POOL_SIZE` | 限制同时借出的连接 |
| SQL 等待 | `ROUTING_SQL_TIMEOUT_SECONDS` | 有界连接/读/写等待，不能当作抢占式 CPU 中断 |
| 页缓存 | `ROUTING_CACHE_BYTES` | 限制缓存页及取页预留预算 |
| 解码预留 | `ROUTING_DECODE_RESERVATION_BYTES` | 在读取和解码页之前取得预算 |
| 单次读取 | `PageReadLimits` | 限制 SQL 次数、页数、字节数、空间单元数 |
| 查询私有状态 | `PagedComputeLimits` | 限制稀疏状态、堆、扩展节点及结果/栅格规模 |

预算值是保护参数，不是已测得的稳定容量。进程 RSS 还包括 RPC 报文、分配器、线程栈、Python 和驱动等开销；数据库缓冲池也另占主机内存。缓存变小可能增加重复读 SQL，搜索仍需要保存访问状态；跨越整个区域的长路线可能触发预算错误。不能据此承诺任意大图、任意远路线都在固定资源内成功。

`QUERY_BUDGET_EXCEEDED` / `ROUTING_BUDGET_EXCEEDED` 表示未完成；缺页、校验失败或模型未就绪属于存储错误。只有完整搜索已证明无路时才返回不连通。SQL 同步调用在超时返回之后才能观察取消；连接要归还、页面借用和查询状态要销毁后才归还 Gate。

连接的结果集必须读取完或释放后再复用，不能让一次搜索一直占住 SQL 连接。这遵循 [MariaDB Connector/C 的结果读取约定](https://mariadb.com/docs/connectors/mariadb-connector-c/api-functions/mysql_use_result)。

## 验收边界

源码接入已完成。Windows核心、Python针对性回归，以及临时SQL/RPC的跨页路线、Dijkstra、版本隔离、缓存重读和故障返回已有运行证据。真实项目图也已与旧引擎对照；显示几何仅有约1e-12米末位差异，不能称JSON完全相同。

最后补齐了离线发布器的街区模式、左右侧别和turn约束，避免非法跨街连接进入新模型；相关24项回归及最新小图SQL/RPC联调通过。但新版发布器的真实图完整重跑先后被两个Windows Python运行时的原生崩溃中断，根因未明，未把最终报告标成全部通过。Windows到WSL的RPC访问也未验证，综合调用实际使用Linux内grpcurl。

具体版本、原始记录和限制见[功能验收报告](sql-paged-routing-acceptance-2026-11-14.md)。现有运行配置和数据库没有迁移，独立验收库与服务已清理。仍需在稳定运行环境补齐最终完整复测，之后再安排启用与部署；没有本轮吞吐、P99或整座浦东容量结论。
