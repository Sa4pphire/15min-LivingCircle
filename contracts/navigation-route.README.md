# 独立点到点路线契约

本接口使用 `requestType: "route"`，与默认的 v2 生活圈分析分开。外层保持
`schemaVersion: 2` 和 `success/result/error` 信封，内部使用独立 `RouteRequest`、
`RouteResult` 和 `compute_route`。旧 `routeOnly` 恢复 Dijkstra 和全部设施耗时语义。

## 请求

```json
{
  "schemaVersion": 2,
  "requestType": "route",
  "originMeters": {"xMeters": 25, "yMeters": 0},
  "originEdgeId": "walkway-a",
  "walkingSpeedMetersPerSecond": 1.3,
  "crossingWaitSeconds": 20,
  "maxOriginSnapMeters": 100,
  "allowOffNetworkOrigin": true,
  "destination": {
    "id": "destination",
    "entrances": [
      {
        "id": "entrance-a",
        "accessEdgeId": "walkway-b",
        "streetAccessPointMeters": [100, 20],
        "accessPathMeters": [[100, 20], [100, 30]]
      }
    ]
  },
  "nodes": [],
  "edges": []
}
```

示例中的空图仅表示放置位置，完整输入必须提供有效节点和边。坐标是当前区域版本的
局部米制坐标，不能传入百度经纬度。入口沿用设施入口结构及几何校验；最多 100 个入口，
单条接入路径最多 1,000 点。目的地不携带生活圈 `category`。

`originEdgeId` 可省略；起点的吸附距离和歧义判断沿用原规则。`maxOriginSnapMeters`
是接入限制，不是路线距离或总步行耗时上限。路外接入保持未验证状态。

不接收 `thresholdSeconds`、`facilities`、`serviceCategories`、`localExperiment`、
`routeFacilityId`、`routeOnly`、`facilitiesOnly` 和 `display*` 分析参数；即使值为空也拒绝，
避免调用方误认为这些参数生效。没有默认 900 秒导航时长限制。

## 计算与结果

完整图经静态和请求校验后，复用起点吸附、按入口拆边及有序路线回溯。A* 同时比较
所有目的地入口的路网费用加末段接入费用；过街等待参与代价。启发式按实际弧代价
校准直线时间下界；首次到达某个入口不立即停止。同位置情况在校验、吸附和构图后
显式返回零秒路线，不再用空目标列表暗示 A* 跳过计算。

成功回包为：

```text
schemaVersion: 2
success: true
result:
  resultType: route
  snappedOriginMeters: [x, y]
  snapDistanceMeters: number
  originAccessSeconds: number
  route:
    facilityId, algorithm: astar, entranceId, connected
    travelTimeSeconds, lengthMeters, crossingWaitSeconds
    pathMeters, segments
  diagnostics:
    searchScope: route
    warnings, timingsMs, buildMode
```

不返回 `withinThreshold`、设施批量耗时、可达节点计数或生活圈几何。
不连通时 `connected: false`、`travelTimeSeconds: null`、路径和段数组为空；它只表示
当前完整输入图内不连通，不证明现实世界没有路线。同位置的路径含两个相同点，段数组为空。

阶段包括 `graphValidation`、`originSnap`、`graphBuild`、`astar`、`routeRestore`；CLI/RPC
另加 `inputParse`。A* 阶段包含同位置短路处理，阶段名称本身不是性能收益证据。

## 传输和生命周期

- CLI 和 RPC `Compute` 使用完整图请求；RPC `ComputeOnGraph` 使用相同字段但省略 `nodes/edges`。
- `ComputeOnGraph` 的 Protobuf 字段仍名为 `analysis_request_json`，内部按 `requestType` 分派；无需新 RPC 方法。
- 两种 RPC 路径继续共用原有计算 Gate、取消检查和错误信封。
- 固定图只读借用，临时拆边图、A* 数组、队列及回溯结果属于单次请求，不写回快照。
- `--health` 和 RPC Health 增加 `route: true` 能力标识。旧二进制不能执行本契约，需重新构建后使用。

2026-11-12 获用户明确授权后，在项目外临时目录使用 Windows MinGW g++ 8.1
（`-std=c++2a -O0 -g`，未定义 `NDEBUG`）构建全部核心／JSON 对象及 CLI。
`test_facility_route` 与 `test_input_reader` 运行通过；另有 8 组 CLI 请求验证连通、
零路线、断连、超过 900 秒的起点接入、多入口总费用选择、旧多设施契约和两类错误拒绝。
原始请求、响应、构建日志及汇总位于
`F:/OSChina/tmp/navigation-acceptance-20261112/cpp/cli-acceptance-summary.json` 所在目录。
`test_engine.cpp` 在该旧编译器的实验性 `c++2a` 模式触发内部编译器错误；仅把该测试
翻译单元切至 `-std=c++17 -O0 -g`、链接同一组核心对象后，编译及运行通过。
未修改测试源码或关闭断言；这不等于该 Windows 旧编译器已通过完整 CMake C++20 构建。
Linux GNU 15.2 的 Debug C++20 构建已运行通过 `test_engine`、`test_input_reader`、
`test_facility_route`；因 WSL 中断而分项补齐，未将中断的整批 CTest 命令计作成功。
同日 Linux 新构建的 RPC 服务另完成 18 次小图功能调用：Health、四类独立路线的
`Compute`／`ComputeOnGraph` 等价、旧路线双入口兼容、错误图版本、未知／混合请求、
轻请求夹带图拒绝和拒绝后恢复均通过。证据位于
`F:/OSChina/tmp/navigation-acceptance-20261112/rpc/rpc-acceptance-summary.json`；
本轮独立服务经 SIGTERM 正常退出，临时端口关闭。跨语言完整链路、真实区域数据和环境限制见
[本轮验收报告](../docs/navigation-acceptance-2026-11-12.md)；
未替换原服务，未调用真实百度接口，未压测，不推导性能收益。
