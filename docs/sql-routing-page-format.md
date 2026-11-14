# SQL 分页路由读取模型 v1

该模型用于固定区域版本的分页 Dijkstra / A*。原始区域归档、编辑器图块与 POI 读取模型继续保留；`region_routing_*` 是从同一不可变归档派生的计算读取模型。在线计算不读取完整原图，也不读取包含全部图块条目的旧目录。

## 身份与发布

每次请求固定 `(region_id, version_id, model_version=1)`。`version_id` 是现有区域归档内容的 SHA-256；不能用旧固定图接口的 `graph_id` 代替。所有页查询及缓存键都包括三个身份字段。

`backend/app/routing_read_model.py` 通过临时 SQLite 保存节点、边、邻接与页归属，完成分配后再写带有最终跨页引用的页。原生区域包逐源图块读取，重复的原始边按源 ID、原始序号及规范化内容核对。单文件格式仍须解析一个源文件。临时索引在上下文退出时清理。

写入顺序为模型 `ready=false` → 全部拓扑/几何/空间页及索引 → 设施索引 → `ready=true`，由调用方事务统一提交。计算实例只接受 ready 模型。重复构建只允许同一版本及相同 metadata 摘要；不覆盖既有不可变模型。未来改变格式或发布规则时应提高 `model_version`。

管理员先显式安装 `backend/sql/004_routing_pages.sql`。CLI 的 `init` 会同时执行 001–004；该命令不由服务启动自动调用。

```bash
# 在项目根目录、已配置目标数据库的环境中执行；这些命令会写数据库。
PYTHONPATH=backend python -m app.region_store_cli init

# 已归档并具有旧图块/POI读取模型的版本，补建分页模型，不修改发布指针。
PYTHONPATH=backend python -m app.region_store_cli routing-backfill REGION_ID VERSION_SHA256

# 新导入：旧模型及分页模型与归档在同一次提交内完成，可选择同时发布。
PYTHONPATH=backend python -m app.region_store_cli import /path/to/region --routing --publish
```

`routing-backfill` 从 SQL 每次提取一个归档文件，不使用返回整包字节字典的 `load_version`。发布属于离线管理工作；源清单、单文件 POI、旧兼容模型构建仍有自身的内存成本，不能把该实现表述为整个导入过程恒定内存。

## 表与完整性

| 表 | 用途 |
| --- | --- |
| `region_routing_models` | 最多 65,535 字节的小 metadata、SHA-256、ready |
| `region_routing_pages` | 拓扑、几何、空间三类页，带实际字节数及 SHA-256 |
| `region_routing_cell_headers` | 每个覆盖网格声明空间页数；零页明确表示已知空网格 |
| `region_routing_cells` | `(cell_x,cell_y,page_no)` 到空间页编号；序号从零连续 |
| `region_routing_edges` | 原边 ID 的 SHA-256 索引、原 ID 字节、内部边编号与几何页编号 |
| `region_routing_facilities` | 显式绑定设施按 ID 查询；不放入小 metadata |

逻辑网格仍为 1,000 米。物理页同时受到 256 KiB、128 条记录和 16,384 个 JSON 值的限制；JSON 容器也计一个值，对象键不计。单条记录无法放进一页时发布失败，不截断邻接或折线。共享通道的空间索引包围盒按半宽扩张，避免漏掉按路面距离合法的吸附候选。

页编号及内部节点/边编号是正整数，最大 `2^53-1`。完整节点只归属一个拓扑页；原始道路只归属一个几何页。边可以被多个空间网格引用，但不会因为网格边界而拆分逻辑道路或重复收取过街等待。

空间覆盖矩形内的每个网格都有 cell header。缺 header、缺声明的页、序号不连续、页摘要不一致、引用指向不存在的记录都属于存储错误。只有完整读取后才能得出空候选或不可达，不能把缺页当作地图没有道路。

## 页格式

所有页都有 `formatVersion=1`、`kind` 和 `pageId`。拓扑页的 `nodes` 条目示意如下，数字只用于说明字段关系：

```json
{"id":1,"sourceId":"node-a","x":10,"y":20,"arcs":[
  {"to":2,"toPage":3,"x":30,"y":20,"edge":9,"edgePage":4,
   "length":20,"kind":"walkway","wait":null}
]}
```

每个节点的 arcs 包含全部出边。目标拓扑页、边几何页及目标坐标随引用保存，搜索不需要先加载全局 `node → page` 数组。这里的道路是原模型的双向道路，发布器为两端各建一条 arc。过街显式等待为 `wait`，未指定时为 null，由查询的 `crossingWaitSeconds` 决定；长度和通行速度在请求中组合成代价。

几何页 `edges` 条目保存原始规范化 engine record：

```json
{"id":9,"from":1,"fromPage":1,"to":2,"toPage":3,
 "record":{"id":"road-9","from":"node-a","to":"node-b","kind":"walkway",
           "accessMode":"shared","widthMeters":4,"pathMeters":[[10,20],[30,20]]}}
```

空间页 `edges` 仅保存 `{"id":9,"page":4}` 引用。吸附及 POI 接入读取局部空间页后，再读取关联几何页。长道路按包围盒进入相关网格，即使两端不在当前格中也可成为候选。

metadata 包括版本、节点/边数、各类页数、空间覆盖范围、真实图范围、坐标原点、最大共享通道宽度、小业务 header、紧凑资产清单与 POI 摘要。`heuristicRatio` 为发布时计算的全图 `min(length / endpointChord)` 向零保守舍入值，供 A* 进一步结合临时拆边及查询速度使用；不能用已读取局部页的最小值代替全图下界。

## Python 局部读取边界

`backend/app/mysql_routing.py` 的 `open_routing_snapshot` 只读取小 metadata。`local_edges` 默认最多 64 个物理页、8 MiB 原始页字节、20,000 个候选边；这些是请求预算，不是数据库总图规模上限。默认设施集合、周边 POI 查询最多 2,000 条和 8 MiB 原始字节；视口 POI 继续采用显式分页，最多 1,000 条。校准与底图单资产读取默认上限 4 MiB。预算超出明确拒绝，不悄悄截断后声称完整。

SQL 使用 `CASE WHEN OCTET_LENGTH(...) <= budget THEN payload END` 或校验 `payload_bytes` 的等价条件，在驱动接收大字段前实施限制，收到内容后继续核对字节数与摘要。Python JSON 对象、驱动缓冲和结果容器仍有额外开销，因此原始字节预算不等于进程 RSS 上限。C++ 共享页缓存和单次搜索工作区另有独立预算。

`graph()` 在分页快照中明确拒绝整图读取。编辑、局部实验等依赖完整图的旧入口应使用独立文件实例；不能在分页模式失败时自动回退为整图传输。

## 当前验证范围

新增 `backend/tests/test_routing_read_model.py` 覆盖跨拓扑页完整邻接、原生重复图块去重、长边局部候选、已知空格与缺目录区分、缺几何页、读取预算和禁止整图回退；另覆盖 shared/separated 字段、同街区模式、左右侧共节点及 turn 跨街等既有图语义。与 `test_native_mysql_read_model.py` 一起运行，当前 24 项通过，记录为 `build/publisher-semantics-20261114.txt`。使用临时 SQLite 发布与内存 SQL 替身，未由这组测试证明真实 MySQL 驱动、C++ 解码、RPC 或资源容量；这些由集成验收另行记录。
