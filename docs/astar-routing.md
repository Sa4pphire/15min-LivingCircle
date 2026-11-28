# 点到点路线使用 A*

2026-11-12：A* 已改为独立 `RouteRequest / RouteResult + compute_route`，并接入百度搜索导航。用户明确授权后，已完成本轮隔离构建及针对性功能检查；Windows CLI 和 Linux RPC 均有实际调用证据，详见[验收报告](navigation-acceptance-2026-11-12.md)。未做性能测试或替换运行中的服务；浦东数据导入不在本次范围内。

## 调用范围

- `requestType: "route"` 与 `destination`：独立多入口 A*，仅返回目标路线。
- 普通生活圈、`facilitiesOnly`、完整分析附带路线、旧 `routeOnly`：保留 Dijkstra 及原设施时间、计数契约。
- 新 HTTP `/api/navigation/routes` 不依赖分析 ID。旧 POI 路线继续走 `PoiRouteStore`，不暗中切换契约。CLI、RPC `Compute`、`ComputeOnGraph` 按明确的请求类型分派，共用原有计算 Gate，不新增 protobuf 方法。

`route.cpp::compute_route` 完成起点接入和请求计算图构造，调用 `shortest_route_times`，再通过共享的 `build_facility_route` 恢复前驱边的原始折线、接入段和过街等待。共享几何构图内部使用原参数结构适配，但独立路线不进行生活圈统计、栅格化或覆盖分析。

## 优先级为何这样算

原先 Dijkstra 的优先级仅为已花费时间 `g`。A* 使用 `f = g + h`，其中 `h` 是到目标剩余耗时的保守下界。所有数值都使用秒，实际弧代价仍为折线长度除以步速，加上过街等待。

一个 POI 可能有多个入口；每个入口还可能有一段接入路径。实现采用：

```text
alpha = min(1 / 步速, 所有非零节点间距离弧的 cost / distance)
h(n) = min_i(alpha * distance(n, 入口节点_i) + 入口接入秒数_i)
```

`alpha` 从本次计算图校准，并向零舍入一步。原因是旧输入允许折线端点与节点坐标有微小偏差，直接使用节点直线距离除以步速未必严格构成下界。对每条实际弧保证 `alpha * distance <= cost`，即可由三角不等式得到保守估计；等待费用仍进入真实代价，不会因启发式忽略等待而漏算。

入口示例（用于解释，不是实测）：入口 A 到达需 20 秒，随后接入需 100 秒；入口 B 到达需 60 秒，接入需 5 秒。应选择总共 65 秒的 B，不能在先遇到 A 时返回 120 秒。搜索维护目前最佳完整路线耗时，直到队列最小估计超过该值及既有数值容差才停止；同价入口继续按原输入顺序选取。等价最短路线的具体几何可能与 Dijkstra 不同。

起点与目标为同一位置的零秒规则单独保留，包括共享通道内侧向偏离中心线的起点。独立路线没有 900 秒阈值，也不输出 `withinThreshold`；起点接入由 `maxOriginSnapMeters` 控制，目标估算接入由 Python 明确限距，均与生活圈阈值分开。原分析入口的预算校验保留。

## 输出和兼容

- 新结果 `resultType: "route"`、`route.algorithm: "astar"`；原分析 `facilityRoute.algorithm` 为 `dijkstra`。
- `diagnostics.timingsMs.astar`：包含启发式准备和 A* 搜索；替代路线模式原来的 `dijkstra` 阶段。
- 新结果 `diagnostics.searchScope=route`，不包含 `facilityTravelTimes`、生活圈范围、计数或 `frontier`；不使用假 0 表示未计算。
- Python 新导航必须收到独立 A* 结果，否则报引擎协议错误；不会把旧引擎分析结果改名冒充路线。旧 POI 客户端的 Dijkstra 兼容仍保留。
- 前端新导航校验候选 ID、区域版本及坐标，和生活圈结果分别管理。完整 wire 契约见 [navigation-route.README.md](../contracts/navigation-route.README.md)。

## 适用边界与验收

A* 根据剩余费用的下界决定搜索顺序和停止时机。普通区域的点到点导航按需读取图块，为已探索的节点保留邻接关系，再将选中路径和接入道路交给 C++。C++ 在收到的子图上扫描实际弧以准备 `alpha`。固定图使用已加载的快照。延迟和吞吐量需要实测。文件和 MySQL 的读取规则见[分块导航](baidu-navigation.md)。

Python 路线查询仍会补齐原版本图。分块包、输入预算和固定图加载方式没有改变。A* 不会自动加载缺失图块，也不能保证仅用起终点附近截取的小图得到全域最短路径。

本轮针对性回归覆盖与 Dijkstra 总耗时对照、多入口接入费、等价入口、过街等待、圈外连通、断连、同点零秒、合法端点容差以及前后端算法兼容。8 组 CLI 场景和 18 次 Linux RPC 调用补充验证 wire 契约；四类路线在完整图和固定图模式下的路线对象一致，旧 `routeOnly` 仍返回原设施结果和 Dijkstra 标记。临时 RPC 进程已正常停止，原服务未替换。测试源码沿用仓库已有忽略目录，未修改 Git 忽略策略；Windows 旧编译器限制、环境中断及逐项运行证据见验收报告。
