# MySQL 区域包、按需读取与共享请求缓存

2026-11-12 补充：导入兼容 [原生分块区域包 v2](native-region-package-v2.md)，从 graphCatalog／graphChunk_* 建立查询模型，不完整合成 network.json。目录导入的原始资产按文件读取，native 图记录逐块写入同一事务；旧 v1 模型字节与表结构不变。在线读块和显式完整补图新增累计预算，超限拒绝；v2 元数据／导航只读图目录。管理用 load_version/backfill/export 仍可能整体读取归档字节。新模型和查询语义已通过内存替身回归，见 [功能验收](native-region-package-validation-2026-11-12.md)；没有执行真实数据库导入发布或性能测量。

更新日期：2026-11-10。在原完整区域包归档之上增加图块／POI 查询模型，以及在线服务响应和请求协调的 MySQL 缓存。本文描述源码约定，命令仅作后续操作说明；本轮没有连接数据库、建表、回填、导入、启动、构建、测试或性能测量。

## 存储方式与使用边界

MySQL 保存区域清单及清单引用的 JSON 文件，包括路网、POI、坐标标定、底图上下文和编辑源数据；包内可选的 `README.md` 也随版本保存。导入入口只读取显式选择的区域目录和清单指定文件，不扫描整个工作区或自动导入临时区域。

| 数据 | 存储职责 |
| --- | --- |
| 区域记录 | 标识区域及其当前发布版本 |
| 区域包版本 | 保存清单原始字节，以内容摘要区分不可变版本 |
| 包内文件 | 保存相对路径、内容摘要和原始字节 |
| 区域读取模型 | 保存版本绑定的图头、空间目录、POI 元信息、模型版本及 ready 状态 |
| 路网图块 | 按 1 公里网格保存完整边、折线和端点；按源序号去重恢复 |
| 区域 POI | 按版本、网格、本地坐标、rank 和分类位掩码查询，保留每条原记录及摘要 |
| 共享服务缓存 | 保存成功响应、原观察时间及短期租约／冷却／请求时隙 |

原归档仍用 `LONGBLOB` 保存文件原字节，避免重新编码改变数值表达、数组顺序或 SHA-256 校验和，继续用于完整导出与重建。`002_region_read_models.sql` 新增 `region_read_models`、`region_graph_chunks`、`region_pois`，作为可从归档重建的查询数据。路网采用图块载荷，不是逐节点 SQL 寻路；POI 把查询字段提出来，同时保留记录载荷。此版仍不提供逐节点数据库编辑。二进制列语义参见 [MySQL BLOB 文档](https://dev.mysql.com/doc/refman/8.4/en/blob.html)。

清单中的 `version` 是包的展示版本号，数据库的内容版本 ID 由完整内容计算。同样内容重复导入应复用同一版本；即使清单版本号相同，只要内容变化，也会生成新的内容版本。发布操作只切换区域的发布指针，旧版本继续保留。不同版本之间仍完整保存所有文件，首版没有增量存储、跨版本文件去重或历史清理命令。

区域版本与在线请求缓存有不同生命周期：已发布版本不按 POI 请求 TTL 删除或原地刷新；在线缓存则按观察时间判断新鲜、过期和可用旧值。分析任务、计算历史、已组装路线上下文与 Agent 会话没有因此变成数据库持久数据。共享 BaiduClient 的原始 POI／路线／坐标转换响应可进入 MySQL 缓存；不能因此宣称完整分析结果已经持久化。C++ 继续使用现有调用协议，在内存中计算，不在 Dijkstra 遍历过程中逐边查询 MySQL。

## 服务如何读取 MySQL

`REGION_STORAGE_BACKEND` 默认为 `file`，保持当前文件区域包模式。设为 `mysql` 后，后端启动时执行以下流程：

1. 从数据库取得已发布区域及其内容版本映射。
2. 打开各版本的清单和读取模型头信息，核对摘要、模型版本和 ready 状态。
3. 保存轻量版本句柄，不下载全部 `network.json` 或创建临时区域包目录。
4. 请求到达后按该版本读取需要的图块、POI 行或资产；实际读取时继续校验摘要与完整性。

每个区域的默认发布映射仍在后端启动时固定，不会随数据库发布指针变化自动切图；发布后需要重启后端，才能让不带版本的请求采用新版本。页面和分析也可以显式携带一个仍然存在且读取模型 ready 的历史版本，后续资产、POI 和路线继续使用该版本。关闭服务只释放进程内句柄，不删除数据库版本。

MySQL 是该模式的数据来源。数据库不可用、默认区域未发布、任一已发布版本没有当前读取模型或模型头无效时，启动明确失败，不静默退回仓库旧文件。启动完成后，读取图块、POI 或资产仍需要数据库；数据库故障按请求返回存储不可用，不再承诺依靠启动时全量副本继续服务。已有计算拿到的请求内数据可以继续计算，但不能据此认为数据库已恢复。

健康检查不替代每次数据库读取，也不证明 MySQL 持续可连接；需要判断当前数据库可用性时，仍应查看数据库状态和实际存储错误。

普通 15 分钟首算复用已有空间范围选图：默认 `R=1.3×900=1170` 米，分类覆盖按原规则考虑更大的候选范围。SQL 一次读取选中格子的载荷，组装内存请求后交给引擎。整条道路按折线包围盒登记，保留原端点和顺序，避免格子边界截断道路。带精确设施耗时的源图、动态 POI 入口绑定／精确耗时、完整路线，以及现有局部实验和 Agent 全图流程仍可能读取完整图；迁入 MySQL 没有改变这些计算契约。

同步 PyMySQL 读取由异步接口通过工作线程执行，连接／事务结束后才做 HTTP 请求或等待；没有在事件循环中直接执行远程 SQL。普通读图不再需要全量本地物化，但单次引擎输入的 3 万节点、5 万边、约 20 MB 限制仍在，归档导入的单文件 32 MiB 限制也保留。启动耗时、SQL 往返、读块大小、内存与端到端性能均未实测。

显式配置的固定图模式仍可使用已有 `CPP_ENGINE_GRAPH_ARTIFACT`／`CPP_ENGINE_GRAPH_CONTEXT`／`CPP_ENGINE_GRAPH_ID` 快照。它仍按原方式加载固定图，不能当作数据库图块懒读；带包版本的请求只有在来源版本相符时才选它。旧固定图缺少来源版本或与请求版本不同，转入该请求版本的普通空间图读取，再经 `Compute` 计算，不给未知来源固定图补贴当前版本标签。

`export_graph_snapshot.py --region-dir` 默认带文件包的 `data_version`（清单摘要）。若目录由 SQL 归档导出，需额外传 `--source-package-version-id <原 SQL version_id>`，文件清单摘要不能替代数据库的完整内容版本 ID。固定图导出仍为显式管理操作，本轮没有运行。

MySQL 模式关闭网页编辑器。制作流程继续使用文件模式编辑器：保存本地区域包 → 导入 MySQL 新版本 → 显式发布 → 重启读取该版本的后端。首版没有增加在线数据库编辑或运行中版本热切换。

文件模式编辑器现已提供“发布到数据库”：先保存本地区域包，再从“区域与发布”发布完整版本。按钮复用同一个 MySQL 导入与发布事务，继续保留 CLI；它不会切换本地编辑器的数据源，也不会自动重启展示后端。接口和界面目前仅完成静态审阅，尚未执行实际发布。

普通 C++ 分析和局部实验结果的 `metadata.packageVersionId` 记录其数据库内容版本；区域元数据还包含 `storageBackend`。

`demo_preflight.py` 已按存储模式分支：文件模式检查本地区域与既有样例输入；MySQL 模式只取得已发布区域的轻量元数据与版本，不依赖本地 `root`／`file` 路径。`precache_demo_pois.py` 仍用于文件模式准备区域 POI，完成本地准备后再导入、发布；MySQL 展示服务不提供可供脚本修改的临时区域目录。

## 版本化资产与 POI 视口接口

区域元数据返回 `packageVersionId` 和版本绑定的资产 URL。`GET /api/v1/regions/{id}/versions/{version}/assets/{asset}` 按摘要返回 `ETag` 和 immutable 缓存策略；`asset` 继续限定为 context、alignment、pois，网络图不作为这个展示资产接口暴露。旧的无版本资产地址保留兼容行为。

`GET /api/v1/regions/{id}/versions/{version}/pois` 提供本地米制视口查询；无版本的 `/api/v1/regions/{id}/pois` 使用当前实例固定的默认版本。参数为：

- `bbox=minX,minY,maxX,maxY`，`coordType=localMeters`。当前不接受经纬度 bbox。
- `maxRank=1..3`，仅过滤地图展示层；分析、服务覆盖与路线候选不使用这个显示限制。
- `categories` 为逗号分隔的现有分类 ID，空值表示不限定。
- `limit` 默认 500、最多 1000；使用响应的 `nextCursor` 继续翻页，保持版本和过滤条件一致。

视口返回的是该版本的展示候选，不证明清单完整或道路可达。`POST /api/v1/pois/search` 保留原中心／半径／分类输入，增加版本绑定；它不因此成为关键词导航搜索接口。分析请求通过 `packageVersionId` 固定数据，后续按分析 ID 查询路线继续使用该版本。不存在或不匹配的版本明确报错，不悄悄换成最新图。

地图首次需要地点时，若区域元数据给出的 `poiCount` 不超过 1,000，就优先读取该版本的完整 POI 资产。地图保留这份数据，平移和缩放时在本地筛选。带版本的资产也可由浏览器 HTTP 缓存复用。小包缺少版本化资产地址时，地图通过 `poiQueryUrl` 查询整个区域。

点数超过 1,000 或点数未知时，地图按视口和显示等级查询，并沿视口四边各预取半个视口。最近使用的 8 批数据留在当前地图的内存里。完整批次可以覆盖更小视口和更低显示等级，分页截断的批次只用于完全相同的视口和等级。退出地图会释放内存缓存。没有 `poiQueryUrl` 的旧区域继续使用原 POI 资产。

## 配置与依赖

### Windows 一键入口

`start-demo.bat` 现在统一提供数据库与应用的启动入口。区域存储或解析后的在线响应缓存使用 MySQL 时，普通 `start`／`restart` 先启动或复用数据库，等待应用账号能够查询并检查所需表和发布模型，再启动后端及主站。MySQL 区域模式不启动编辑器；文件模式按后端编辑能力决定是否启动编辑器。日常启动不执行 DDL、回填或数据导入。

根 `.env` 的 `DEMO_MYSQL_MODE` 支持 `external`（默认，复用已有实例）、`docker`（既有 MySQL Compose，默认项目 `vct-mysql`）和 `service`（配合 `DEMO_MYSQL_SERVICE` 指定 Windows 服务）。Docker 使用 `.env.mysql` 初始化容器，Windows 后端仍读取根 `.env`，两处账号、密码、库名和本机端口需要匹配。`-MySqlMode` 等参数可以仅覆盖本次调用。`stop`、`restart`、Ctrl+C 与应用启动失败只清理本启动器登记的应用进程，保留 MySQL 和数据卷。

同一 BAT 也提供显式准备命令：

```bat
start-demo.bat db-start
start-demo.bat db-status
start-demo.bat db-init
start-demo.bat db-backfill
start-demo.bat db-import -RegionDirectory data/regions/shanghai-new-jiangwan
start-demo.bat db-cache-import -CacheJsonDirectory data/cache -LegacySqlitePath data/cache/baidu-pois.sqlite3
```

`db-init` 创建缺失业务表；已有归档升级用 `db-backfill` 补建全部已发布版本的查询模型；新区域用 `db-import` 显式导入并发布。缓存导入前先停止旧写者。以上是不同管理动作，不要求每次顺序执行；它们复用本文后续介绍的仓储／迁移实现。详细配置、Windows 服务模式与完整命令约定见 [Windows 演示服务启停](windows-demo-launcher.md#数据库联动与准备)。本轮未执行这些命令。

### 本地编辑器发布

本地编辑服务保持 `APP_ENV=development`、`REGION_STORAGE_BACKEND=file`。在根 `.env` 中填写 `MYSQL_HOST`、`MYSQL_PORT`、`MYSQL_DATABASE`、`MYSQL_USER` 和 `MYSQL_PASSWORD`；空白样例见 `.env.windows.example`。这些配置仅供后端使用，网页不接收密码。文件模式仍可使用数据库写入仓储，`REGION_STORAGE_BACKEND` 控制的是服务从哪里读取区域数据。

首次使用需要安装可选驱动，并在已经存在的数据库中显式建表。以下 PowerShell 命令只作说明，本轮未执行：

```powershell
.\.venv\Scripts\python.exe -m pip install -r backend/requirements-mysql.txt
Push-Location backend
try {
    ..\.venv\Scripts\python.exe -m app.region_store_cli init
} finally {
    Pop-Location
}
```

修改根 `.env` 后重启本地后端，编辑器再读取发布配置状态。页面显示“已配置”只表示参数与驱动存在，不代表数据库可连接、权限足够或表已初始化；这些问题会在实际发布时返回明确错误。发布失败不回滚已经保存的本地编辑，也不会自动重试。

如果使用本文的 Docker MySQL，默认内部服务名 `mysql` 无法由 Windows 进程直接连接。可选的 `deploy/mysql.local.compose.yml` 只在本机回环地址开放数据库端口：

```powershell
docker compose --env-file .env.mysql -p vct-mysql -f deploy/mysql.compose.yml -f deploy/mysql.local.compose.yml up -d
```

Windows 编辑器的根 `.env` 使用 `MYSQL_HOST=127.0.0.1`，端口默认3306，账号、密码、数据库与容器一致。需要其他本机端口时，在 Compose 的 `.env.mysql` 中设置 `MYSQL_LOCAL_PORT`，同时调整编辑器 `.env` 中的 `MYSQL_PORT`。正常生产 MySQL 配置仍不映射主机端口；无需为编辑器把数据库开放到公网。以上命令仍需已有共享 Docker 网络、已填写的数据库初始化配置及首次初始化完成。

`POST /api/v1/network-editor/publication?regionId=<id>` 只接受当前已保存文件的 `revision`。同进程保存与发布复用编辑器锁，发布前核对版本，导入全部清单文件并更新该区域发布指针。成功后返回内容版本 `versionId`，使用 MySQL 的展示后端仍须重启后才加载新版本；当前文件模式编辑服务继续读本地包。

### MySQL 展示服务

本地 Python 环境的可选依赖位于 `backend/requirements-mysql.txt`。默认文件模式不要求安装 MySQL 驱动。后端 Docker 镜像通过 `WITH_MYSQL=true` 构建参数安装可选依赖，前端镜像不受影响。

| 配置 | 用途 |
| --- | --- |
| `REGION_STORAGE_BACKEND` | `file` 或 `mysql` |
| `PROVIDER_CACHE_BACKEND` | `auto`（默认跟随区域存储）、`file` 或 `mysql`；控制共享服务响应及协调数据 |
| `REGION_ID` | 默认展示和分析的区域，MySQL 模式下须有已发布版本 |
| `MYSQL_HOST` / `MYSQL_PORT` | MySQL 地址；同一 Docker 网络下使用服务名 `mysql` 和 3306 |
| `MYSQL_DATABASE` | 区域包数据库，样例为 `livingcircle` |
| `MYSQL_USER` / `MYSQL_PASSWORD` | 后端与管理命令使用的数据库账号 |
| `MYSQL_ROOT_PASSWORD` | MySQL 容器首次初始化所需的管理员密码；后端 Compose 将其覆盖为空，应用使用普通账号 |
| `BACKEND_ENV_FILE` | 独立后端容器的配置文件，相对路径以 `deploy/` 为基准 |
| `BACKEND_IMAGE` | 包含 MySQL 可选依赖的后端镜像 |

在仓库根目录创建独立配置，已有文件不覆盖：

```powershell
if (-not (Test-Path -LiteralPath .env.mysql)) {
    Copy-Item .env.mysql.example .env.mysql
}
```

填写样例中的数据库密码，并按需要加入已有服务端地图与 Agent 配置。后端若使用这份配置运行，不会自动继承另一份 `.env` 中的全部容器环境。真实密码只保存在本机或部署环境，不提交到仓库。

`--env-file .env.mysql` 用于 Compose 解析变量；`BACKEND_ENV_FILE=../.env.mysql` 则选择注入后端容器的环境文件。两者承担不同职责，均已体现在样例配置中。

## 准备数据库与后端镜像

以下示例在仓库根目录的 PowerShell 中执行，只是使用说明。若上一阶段已创建 `vct` 网络，直接复用，不必重复创建：

```powershell
docker network create vct
docker compose --env-file .env.mysql -p vct-mysql -f deploy/mysql.compose.yml up -d
docker build --build-arg WITH_MYSQL=true -t vct-backend:mysql .
```

数据库配置使用 MySQL 8.4、持久数据卷和共享的内部 Docker 网络，默认不发布主机 3306 端口。数据库容器完成初始化并可用后，再执行下节管理命令。初始密码或数据库设置通常仅在空数据卷初始化时生效；修改环境文件不等同于修改已有数据库账号。

当前导入器对单文件设置 32 MiB 上限，MySQL Compose 将 `max_allowed_packet` 配为 128 MiB，为客户端传输时的编码开销留出空间。这些输入与部署限制仍然保留，`LONGBLOB` 类型本身的理论容量不代表本项目可接受同样大的文件。需要超过限制的数据时，应先审阅实际包大小与加载成本，再调整实现和配置。

## 建表、导入与发布

管理命令使用 `python -m app.region_store_cli`，不会启动 FastAPI 或计算引擎。首次使用显式初始化表结构：

```powershell
docker compose --env-file .env.mysql -p vct-backend -f deploy/backend.compose.yml run --rm --no-deps backend python -m app.region_store_cli init
```

`init` 显式依次执行 `001_region_packages.sql`、`002_region_read_models.sql`、`003_provider_cache.sql`，返回 `schema: 3`。它创建缺失的表，不导入区域、不回填查询模型，也不证明既有所有数据已升级。MySQL DDL 不按一个可整体回滚的事务执行；启动 HTTP 服务不会自动运行这些建表语句。

已有数据库从旧版升级时，必须先为**每一个已发布版本**补建读取模型；仅给默认 `REGION_ID` 回填不够，因为服务启动会检查全部已发布区域。先用 `list` 获取 `region_id/version_id`，然后逐一执行：

```powershell
$regionVersion = '替换为list输出中的version_id'
docker compose --env-file .env.mysql -p vct-backend -f deploy/backend.compose.yml run --rm --no-deps backend python -m app.region_store_cli backfill shanghai-new-jiangwan $regionVersion
```

`backfill` 从该不可变版本归档构建图块和 POI 行，不切换发布指针、不改原始文件。它与新 `import` 使用同一查询模型生成逻辑；已存在且内容一致的模型复用。没有 ready 查询模型的版本不可通过新的 `publish`，旧库已发布但尚未回填的版本也会阻止新服务启动。需要被旧页面继续引用的历史版本同样应在使用前回填。

选定一个已有的完整有效区域包，导入并发布：

```powershell
docker compose --env-file .env.mysql -p vct-backend -f deploy/backend.compose.yml run --rm --no-deps backend python -m app.region_store_cli import /app/data/regions/shanghai-new-jiangwan --publish
```

这里的 `/app/data/...` 是后端容器内挂载的数据路径。导入结果包含 `region_id`、`version_id`、`package_version`、`created` 和 `published`；保存其中的 `version_id`，供后续发布、回退和导出使用。`package_version` 是清单中的展示版本号，不能代替内容版本 ID。导入会核对清单、文件校验和及区域数据，并构建查询模型；归档、查询数据和可选的发布指针一起提交，避免发布半份模型。草稿或不完整区域不作为正式发布数据。原始本地区域包保留，不由导入命令改写。

也可以先导入但不发布，审阅记录后再明确切换：

```powershell
docker compose --env-file .env.mysql -p vct-backend -f deploy/backend.compose.yml run --rm --no-deps backend python -m app.region_store_cli import /app/data/regions/shanghai-new-jiangwan

$regionVersion = '替换为导入输出中的 version_id'
docker compose --env-file .env.mysql -p vct-backend -f deploy/backend.compose.yml run --rm --no-deps backend python -m app.region_store_cli publish shanghai-new-jiangwan $regionVersion
```

发布命令输出 `region_id` 和 `version_id`。查看发布列表只读取区域与版本记录，不扫描或返回全部大文件内容：

```powershell
docker compose --env-file .env.mysql -p vct-backend -f deploy/backend.compose.yml run --rm --no-deps backend python -m app.region_store_cli list
```

发布记录准备好后再启动后端，前端仍通过原来的 API 使用区域：

```powershell
docker compose --env-file .env.mysql -p vct-backend -f deploy/backend.compose.yml up -d
```

若后端已经运行，数据库中的新发布指针不会触发容器重建。需要显式重启后端，使其重新固定发布映射；重启会结束原进程中的任务与会话：

```powershell
docker compose --env-file .env.mysql -p vct-backend -f deploy/backend.compose.yml restart backend
```

## 导出与回退

将指定内容版本恢复成完整区域目录：

```powershell
$regionVersion = '替换为需要导出的内容版本ID'
docker compose --env-file .env.mysql -p vct-backend -f deploy/backend.compose.yml run --rm --no-deps backend python -m app.region_store_cli export shanghai-new-jiangwan $regionVersion /app/data/region-exports/shanghai-new-jiangwan
```

导出目标目录必须尚不存在；已存在但为空的目录也不接受。导出结果包含原始 `manifest.json`、全部清单文件及已保存的可选 README；原字节与摘要用于核对数据是否完整。

继续采用 MySQL 时，可将区域发布指针切回读取模型已 ready 的旧内容版本，再重启后端；旧归档缺少模型时先执行 `backfill`。切换到文件模式时，先导出需要保留的数据库版本，放入文件模式所用区域目录并确认 `REGION_ID`，然后改用 `REGION_STORAGE_BACKEND=file` 重建后端容器。仅修改配置不会自动把数据库的新数据同步回仓库旧文件。`PROVIDER_CACHE_BACKEND=auto` 会随之改用文件请求缓存；若显式固定为 `mysql`，还需单独决定是否调整这个配置。

按版本导出便于移交和回退，但不替代完整数据库备份。本轮未删除旧版本、执行恢复或验证备份。

## 在线服务响应与协调缓存迁移

`PROVIDER_CACHE_BACKEND=auto` 时，MySQL 区域模式使用 MySQL 共享请求缓存，文件区域模式保留 JSON 响应文件和 SQLite 协调。也可显式指定 `mysql` 或 `file`；这是部署选择，不是发生数据库错误后的自动降级。MySQL 配置或读取失败会报告 `STORAGE_UNAVAILABLE`，不能当成缓存 miss 转而请求供应商。

`003_provider_cache.sql` 包含 `provider_response_cache`、`provider_cache_leases`、`provider_cache_failures`、`provider_request_slots`。响应表用 `response` 和 `legacy` 命名空间区分当前原始响应与导入的旧版规范化记录；不保存 AK。缓存键沿用现有服务地址、接口路径与规范化公开参数的摘要，同一客户端的 POI、路线和坐标转换请求复用这一存储。SQL 由工作线程执行，短事务只覆盖读写或时隙预留，不持有行锁等待外部 HTTP 或 sleep。

现有新鲜度策略保持：普通缓存受 `CACHE_TTL_HOURS` 控制，POI 正结果受 `POI_CACHE_TTL_HOURS` 控制（默认 168 小时），旧值回退受 `POI_CACHE_STALE_HOURS` 控制（默认 720 小时）；成功空结果受 `POI_EMPTY_CACHE_TTL_HOURS` 控制（默认 24 小时）。失败不能写成空结果。认证／额度失败按供应商冷却 60 秒，请求合并租约及等待沿用 30 秒，QPS 时隙由 MySQL 行事务协调。没有新增租约自动续期，因此不承诺任意长耗时请求都严格只调用一次。

已有缓存可以选择导入；不导入时，新后端只从空的数据库请求缓存开始，区域发布快照仍按自身版本可用。先停止旧文件缓存写者并完成表结构初始化，再执行下面的管理命令说明：

```powershell
docker compose --env-file .env.mysql -p vct-backend -f deploy/backend.compose.yml run --rm --no-deps backend python -m app.provider_cache_cli --json-dir /app/data/cache --legacy-sqlite /app/data/cache/baidu-pois.sqlite3
```

两个参数可按现有数据选择其一。命令不请求外部服务、不修改或删除源文件，保留 key 和原 `fetchedAt`；较旧导入不覆盖较新缓存。无效、未来、超出旧值期限或非成功 JSON 响应被跳过，输出导入／跳过数量。旧 SQLite 的 `entries` 哈希无法还原请求参数，因此先存入 legacy 命名空间，客户端遇到匹配请求时再转换为现行响应，仍保留原时间。

切换时不复制瞬态租约、失败冷却和请求时隙；停止旧写者是为了避免两套缓存各自限流、同时发请求。`refreshPois` 或在线补查只刷新在线观察缓存，不原地覆写已发布区域的 POI；需要采纳为正式数据时重新制作并发布区域版本。当前未新增自动删除过期数据库缓存记录或旧区域版本的任务，读取过期数据会按 TTL 判为不可用，磁盘容量仍需另行管理。

## 当前交付状态

本轮交付包含版本归档上的查询模型、SQL 图块／POI 读取、版本化接口、共享请求缓存工厂与迁移 CLI。默认发布映射在启动时固定，实际数据按请求读取；完整归档、导出、发布、固定图配置与原计算口径保留。本文中的命令均未在本轮执行，未连接数据库、建表、回填、导入导出、构建、启动、测试或压测，未读写真实密码配置。静态源码审阅不等于运行验收，功能兼容、启动成本、SQL 往返、内存、QPS 和端到端耗时均没有本轮实测结论。
