# 原生分块区域包 v2

2026-11-12 实现与功能验收交接。目标是把完整区域的数据容量与一次计算的输入容量分开：区域直接保存图目录和多个 JSON 图块，Python 按计算范围读取、合并，然后调用现有 C++ 协议。用户随后明确授权运行，已完成新江湾城独立 v2 包转换、Python 回归、新 C++ 构建、真实计算对照和 RPC 往返；详见 [功能验收报告](native-region-package-validation-2026-11-12.md)。原区域与实际配置没有切换，没有压测。

## 兼容边界

| 契约 | 本次处理 |
| --- | --- |
| HTTP `AnalysisRequest` | 保持起点、区域、包版本和分析选项；前端不传图块文件名 |
| 引擎 JSON `schemaVersion: 2` | 保持节点、边、道路成本与请求字段；发送本次组装的普通图 |
| RPC `Compute` / `ComputeOnGraph` | 不改 proto；分块请求走 Compute，显式固定图仍走 ComputeOnGraph |
| 区域包 `packageSchemaVersion: 1` | 继续读取 network.json；旧文件模式首次生成空间缓存仍需要整读源图 |
| 区域包 `packageSchemaVersion: 2` | 原生保存目录和图块，不需要 network.json，也不在线重建空间缓存 |
| 图目录／图块 `formatVersion: 1` | 复用既有空间缓存布局；新导出增加可选大小与计数字段，旧缓存仍可读取 |

区域包版本、引擎协议版本和图块格式版本分别管理。v2 发布包只读；编辑仍使用原始 v1 制作包，更新后重新导出到新目录。没有把旧编辑器改成分块编辑器。

## 文件与身份

```text
region/
  manifest.json
  graph/
    manifest.json
    0_0.json
    0_1.json
    ...
  context.json
  alignment.bd09.json
  pois.json
  README.md
```

外层 `manifest.json` 保留 `id/name/version/status`，设置 `packageSchemaVersion: 2`。`files.graphCatalog` 指向图目录，例如 `graph/manifest.json`；每个图块均以 `files.graphChunk_<cell>` 声明，例如 `graphChunk_0_1: graph/0_1.json`。`sha256` 与 `files` 一一对应；v2 不能同时声明完整 `network` 资产。归档和数据库原始文件表因此仍可按已有 files 清单枚举全部内容。

图目录包含：

- `formatVersion: 1`、`cellMeters: 1000`。
- `header`：原引擎图去掉 nodes/edges 后的公共信息，保留坐标原点、`supportedCenterBoundsMeters` 与原请求默认信息；目录的 sourceBoundsMeters 不替代这个必需字段。
- `sourceRevision`：源网络字节的 SHA256，用于核对各块来自同一源版本。
- `sourceBoundsMeters/nodeCount/edgeCount/maxSharedWidthMeters`：源图的范围与统计。
- `chunks`：以 `<x>_<y>` 为键，保存 `file/sha256`。新生成条目还保存 `bytes/nodeCount/edgeCount`；旧空间缓存可缺少这三个字段，实际读取仍校验容量。

图块包含 `formatVersion/sourceRevision/cell`，以及 `nodes/edges` 两个数组。数组元素为 `[源序号, 原记录]`。源序号用于恢复原排列顺序，避免因图块遍历顺序变化改变等距候选的顺序。

对外 `networkRevision`：v1 仍使用 network.json 的 SHA256；v2 使用图目录原始字节的 SHA256。目录包含所有块摘要，因此该标识绑定整套图数据，不等于单个块的摘要。块内部使用 `sourceRevision`；它和对外图版本分开，避免目录与块互相包含对方摘要形成循环。

文件包 `packageVersionId` 仍是外层清单摘要；SQL 包版本仍按既有完整资产归档身份规则生成。SQL 读取模型为 native 包增加 `graphRevision`，旧 v1 模型仍以 `sourceRevision` 作为对外版本，没有改写旧模型字节或要求 SQL 建表迁移。

## 图块边界与组装

所有块使用同一个坐标原点、坐标轴和节点／道路 ID。每条边按完整折线的包围盒登记到所有相交格；每个相关块保存完整边、完整折线和两端节点。孤立节点也有所属图块。

读取后按 ID 去重，重复记录必须具有相同源序号与内容；一个源序号不能对应不同 ID。随后按源序号排序，生成普通 nodes/edges。没有沿格子边界裁剪道路、增加边界节点或分摊等待时间。代价是边界数据重复、包围盒登记可能保守多读。

`SpatialGraphStore.load_bounds(bounds, limits=ENGINE_GRAPH_LIMITS)` 读取相交格；`load_all(limits=...)` 是明确的完整物化操作。目录对象只保留头信息和块索引，不跨请求持有全图数组。MySQLGraphStore 复用相同解码器和 GraphAssembler，查询选中 cell 的原始块载荷。

## 在线调用顺序

1. 选择区域和包版本。默认 REGION_ID、显式 regionId、已有默认 network.json 路径占位以及显式图目录路径都由源适配层处理。
2. v2 在线打开只校验图目录及运行资产 context/alignment/pois；不会读取图块或可选制作附件。包清单仍声明全部摘要；在线打开不表示全包已检查。
3. 普通无设施的生活圈首算按预算选择范围：当前统一正步速、非负等待与接入计入总预算的模型下，默认 `R=1.3×900=1170` 米。部分已核实类别服务计算按既有规则考虑 2R，起点吸附另计候选范围。
4. 对每个选中的块进行有界读取、摘要／结构／端点检查；组装时检查累计预算和重复记录一致性。
5. 继续经过 prepare_engine_request 和公共编码器，把普通 engine-v2 请求交给 Compute 或子进程。
6. 返回原业务结果，并保留 graphReadStages 中的块数、读取字节、加载节点／边数、源规模、查询范围和阶段原因。

v2 的区域列表、默认区域元数据、资产、导航范围和坐标投影只取图头及目录统计，避免为获取原点或范围完整物化路网。v1 的 graph_header/graph_description 仍需读取 network.json。文件 POI、context 和 alignment 仍是各自的资产；本次没有把所有地图辅助数据也分块。

## 容量与错误

| 位置 | 当前上限／行为 |
| --- | --- |
| 单个图目录 | 20,000,000 字节 |
| 单个图块 | 20,000,000 字节、30,000 节点、50,000 边 |
| 一次在线选图 | 原始块累计 20,000,000 字节；去重后 30,000 节点、50,000 边 |
| 最终引擎 JSON | 20,000,000 字节；子进程与 RPC 公共编码均检查 |
| C++ CLI 读入 | 分段读取，最多额外读一个探测字节即可发现超限，不先吞完整超大流 |
| C++ 解析 | 保留节点／边／输入字节限制，集中于 input_limits.hpp |

读取预算包含不同块中重复保存的边，可能在去重后的图还小于引擎上限时提前拒绝。这是当前保守策略；没有实测证明最合适的预算数值。拆成更小文件也不能绕过累计预算。

图块读取或合并预算超限使用 `GRAPH_INPUT_LIMIT`：首算准备阶段返回 HTTP 422，已开始的 POI 阶段写入该阶段错误，路线请求明确拒绝。最终编码超限保持既有 `INVALID_INPUT`。缺块、摘要不符、版本不符或记录冲突直接失败，不返回截断图，也不把未读取部分标为不可达。

这些值限制输入、文件读取和组装规模，不是 RSS 硬上限。JSON 对象、道路正规化、计算图、几何结果与并发请求仍需要额外内存。SQL 先按模型字节数预检，再 fetchall 已选块；本次没有改成数据库流式游标，也不声称异常数据库载荷的内存严格有界。

## 精确 POI、导航与固定图

源图已有精确设施、动态 POI 入口绑定及圈外精确耗时、点击圈外路线，仍按既有契约补读同版本完整图，在线补读明确传 ENGINE_GRAPH_LIMITS。超限就停止该阶段。动态 POI 在首算结果发布后失败时，首算生活圈保留，poiStatus 为 error；这不等于完整分析的全部阶段成功。

原生分块不自动提供任意距离导航；没有实现搜索过程中动态扩块、跨块 A*、分层路由或 C++ 图块缓存。

固定图快照导出支持 v1/v2，v2 先带预算完整组装，再输出既有 C++ 快照格式。无法容纳的区域不能通过分块导出绕过固定图上限。ComputeOnGraph 仍代表已在 C++ 启动时加载的整图；分块请求走 Compute，保留局部图传输、解析和建图成本。之前固定图的性能数字不能直接套用到本改动。

## 显式转换与检查

以下为操作示例；本轮实际使用独立临时目录转换，再将验证通过的包另存工作区 output，准确路径见验收报告。转换会读取旧 v1 的完整源图生成块；这是离线成本，不能把它描述为流式导入任意规模源图。已有 v2 的再转换按原块复制，不重新合成全图。

```powershell
python backend/scripts/convert_region_package.py --source data/regions/shanghai-new-jiangwan --output output/region-packages/shanghai-new-jiangwan-v2 --version 0.2.0
python backend/scripts/package_region.py --region-dir output/region-packages/shanghai-new-jiangwan-v2
```

输出目录必须不存在，且与源目录不能互相包含。默认不复制 sourceGraph/annotations；显式 `--include-authoring` 可以保留制作附件。转换保留区域 ID，不改变 REGION_ID、不替换现有目录、不自动导入或发布 MySQL。

`load_region(..., verify=True, verify_chunks=True)` 和包检查工具会逐块校验摘要、结构、端点引用与容量，不保留全图。其报告明确不等同于全图连通性审计或跨块全局记录一致性审计。在线合并检查本次选中块之间的一致性；SQL 导入还以身份指纹核对全部块的重复记录和全图计数。

MySQL 新导入可直接使用上述 v2 目录；原始归档文件与查询块都按既有事务写入，ready 完成后才可发布。目录导入按文件读取原始字节，native 读取模型逐块生成；管理操作 load_version/backfill/export 仍可能把归档字节整体读入内存。

Windows 启动器识别 file-v2，仅做目录与辅助资产预检，不要求旧 synthetic/local network 文件，不自动提交旧样例分析，不启动旧全图编辑器。启动提示区分目录预检与全图检查；选中块的完整性仍在实际请求读取时检查。

## 验收状态与覆盖清单

下面保留本阶段的验证范围。用户授权后已执行的具体用例、计数、实际图对照与限制见功能验收报告；真实 MySQL 导入／发布和完整 Windows 进程组启动仍未验证，不能以替身或配置测试声称已通过。原区域包、数据库及默认配置未切换。

1. 在临时目录转换新江湾城包，确认原包字节不变；v1/v2 同版本完整组装结果相同，局部读取只打开命中块。
2. 覆盖跨边界整边、孤立节点、重复 ID／序号冲突、缺块、篡改与目录映射不一致，检查不会静默返回残缺图。
3. 验证单块、累计字节、去重后计数与最终编码边界；C++ CLI 精确上限／超限、错误回收。
4. 验证 SQL native 读取模型、sourceRevision/graphRevision、旧 v1 模型兼容；真实 MySQL 导入／发布需要独立数据库环境。
5. 验证 file-v2 默认 REGION_ID 启动、HTTP 元数据／资产／capabilities 不读图块，保留 v1 启动行为；核对首算、POI 补图超限、路线失败码，以及 SQL 局部实验完整图超预算在准备阶段拒绝。
6. 构建 C++，比较同一小图在原完整输入与分块组装输入下的计算结果；执行分块 Compute 小图 RPC 往返，以及原固定图 ComputeOnGraph 的兼容调用，不开展性能测量。

现有本地测试源码在 backend/tests 与 cpp-engine/tests 中；这些目录被仓库原有 ignore 规则排除，本轮没有更改规则或强制暂存。相关测试的通过及旧 network_file 数据夹具失败均记录在验收报告中，没有宣称整仓测试全绿。性能、浦东数据容量和生产部署不在本次功能证据内。
