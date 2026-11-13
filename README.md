# Vision China Terminal（VCT）

<img width="1393" height="220" alt="Vision China Terminal 项目横幅" src="https://github.com/user-attachments/assets/b22a5c45-8fc3-4965-83aa-dd90fc563a1d" />

**面向社区的 15 分钟步行可达性分析平台。** 选择区域和起点，查看步行范围、生活设施、参考路线与服务覆盖提示；通过独立编辑器制作路网，并将区域数据打包、迁移或发布。

项目采用 **Vue 3 + FastAPI + C++20**，包含生活圈展示页、路网编辑器、异步分析服务和 C++ 图计算引擎。内置上海新江湾城演示区域包，支持本地文件运行、可选 MySQL 区域版本存储，以及 Linux 常驻 gRPC 与固定路网复用。

## 项目能力

| 模块 | 当前功能 |
| --- | --- |
| 生活圈分析 | 地图选点、15 分钟步行范围、设施分类、按需路线查询与覆盖提示 |
| 独立搜索导航 | 百度 V3 显式搜索、候选选择、区域版本与坐标校准、入口匹配及独立 A* 路线；不要求先生成生活圈 |
| C++ 图计算 | Dijkstra 生活圈分析、A* 点到点路线、非节点起点投影、临时拆边、多入口选优、路线回溯与展示几何生成 |
| 步行路网建模 | 分侧通道、共享步行道路、同侧转弯、显式过街与等待成本 |
| 服务与资源管理 | 异步任务、分层准入、排队与计算预算、超时取消、关联日志与分阶段计时 |
| Linux RPC | 常驻 gRPC 服务、启动预加载、只读基础图跨请求复用、轻请求与图版本校验 |
| 路网编辑器 | 绘制与属性编辑、连通检查、局部精化、已有道路源图的路口生成、子区域打包 |
| 区域数据 | v1 制作包、v2 原生分块发布包、按范围组图、可选 MySQL 内容版本与显式发布 |

### 两种分析模式

| 模式 | 计算来源 | 使用条件 |
| --- | --- | --- |
| 在线计算 | 百度步行路线采样，Python 插值并提取近似等时圈 | 需要网络、服务端地图 AK 和可用配额 |
| C++ 路网模式（合成模拟） | 基于区域包中的节点、路段、转弯与过街关系计算 | 范围计算可使用本地模型；在线底图、地点刷新等另需网络 |

区域路网包含地理道路来源和人工编辑，仍属于未经完整实地核实的模型。设施候选不等于已核实入口，展示面也不等于地块通行证明。两种模式的覆盖估算口径不同，不应直接比较盲区面积；算法细节见[在线计算](backend/README.md)和[C++ 路网计算](cpp-engine/README.md)。

搜索框的独立导航始终使用当前区域的 C++ 路网，和上表的生活圈分析模式分别管理。百度只提供地点资料；搜索到全市地点不代表当前区域图已覆盖它。新增协议需要重新构建 C++ 引擎并重启相应服务，旧二进制不会自动获得 A* 导航能力。配置、接口与授权边界见[百度搜索与独立导航](docs/baidu-navigation.md)。

## 系统架构

```mermaid
flowchart LR
    Main[生活圈展示页] -->|HTTP /api| API[FastAPI 业务服务]
    Editor[独立路网编辑器] -->|HTTP /api| API
    API --> Queue[准入与任务调度]
    Queue --> Runtime[统一引擎调用层]
    Runtime -->|默认：完整输入| CLI[C++ 子进程]
    Runtime -->|可选：gRPC| RPC[Linux 常驻 C++ 服务]
    RPC --> Store[FixedGraphStore 只读图快照]
    API -->|文件模式读取与编辑| Files[本地区域包]
    API -->|可选版本存储| DB[(MySQL)]
```

默认 Windows 启动器和 Docker 后端使用子进程。Linux RPC 需要单独构建和启动，不能只修改传输变量就让默认镜像自动具备 RPC 服务。

固定图模式下，Python 与 C++ 从同一图产物加载各自需要的上下文，并核对图 ID。匹配区域的请求调用 `ComputeOnGraph`，不再逐请求发送和解析完整节点、边；起点接入、临时拆边、寻路和展示几何仍按请求计算。旧 `Compute` 与新方法共用计算 Gate，以 RAII 管理许可的持有和归还。

图更新采用**重新导出并重启两端**的方式，不做运行中热切换。固定图服务实例关闭编辑能力，路网制作使用独立的文件模式编辑实例。

## 性能实测

2026-11-05，在同一 WSL2/Linux、Release 构建下，对 **6,668 节点 / 7,463 边**的演示路网执行 HTTP 全链路压测：主起点、4 并发、关闭 POI，客户端每 50 ms 轮询完整结果。

| 实现 | 正式成功 / 尝试 | 成功业务 QPS | 成功完成 P99 |
| --- | ---: | ---: | ---: |
| 升级前：逐请求 C++ 子进程 | 400 / 400 | 4.72 | 1322 ms |
| 升级后：常驻 RPC + 固定图复用 | 800 / 800 | 12.50 | 410 ms |

QPS 按成功任务数除以包含收尾的总测量时间计算；P99 从提交前计时，直到客户端取得完整成功结果，包含准备、排队、计算、报告生成和轮询开销。上述差异对应常驻服务与固定图复用的组合改造，不是单独更换通信协议的收益。

固定图另有一轮预热失败，未进入正式测量；本轮还记录了报告生成异常和一次预检进程崩溃，根因未明。因此这些是有条件的短窗实测，不能表述为零故障或长期稳定容量。100 请求突发中，8 次受理并完成，92 次返回 `503/ANALYSIS_BUSY`。完整环境、原始记录位置、阶段耗时及异常边界见[Linux 压测报告](docs/analysis-load-test-report-2026-11-05.md)。

## 仓库结构

```text
frontend/           Vue 主站与独立编辑器
backend/app/        HTTP API、任务调度、引擎适配、区域与设施服务
backend/scripts/    固定图导出、RPC 绑定生成、区域数据工具
backend/sql/        MySQL 区域版本表结构
cpp-engine/        C++20 计算核心、CLI、gRPC 服务与图快照
data/regions/      区域包及编辑源文件
contracts/         Python 与 C++ 的输入输出契约
deploy/            前端、后端与 MySQL 独立部署配置
docs/              设计说明、操作手册与实测报告
start-demo.bat     Windows 本地启停入口
```

<a id="部署与运行"></a>

## Windows 快速开始

以下命令在仓库根目录的 PowerShell 中执行。准备 **Python 3.12+、Node.js 22.12+ 的 22.x 版本、支持 C++20 的编译器**；使用 CMake 时需 3.20+ 和匹配的工具链。首次安装依赖需要联网。

### 1. 安装依赖

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt
npm.cmd --prefix frontend ci
```

### 2. 准备本地配置

仅在文件不存在时复制样例，保留已有配置：

```powershell
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item .env.windows.example .env
}
if (-not (Test-Path -LiteralPath frontend/.env.local)) {
    Copy-Item frontend/.env.example frontend/.env.local
}
```

| 文件 | 配置 | 用途 |
| --- | --- | --- |
| 根 `.env` | `REGION_ID=shanghai-new-jiangwan` | 默认区域 |
| 根 `.env` | `REGION_STORAGE_BACKEND=file` | 本地文件读取与编辑 |
| 根 `.env` | `BAIDU_SERVER_AK` | 服务端在线步行路线与地点查询 |
| `frontend/.env.local` | `VITE_BAIDU_BROWSER_AK` | 百度底图与编辑器地点定位 |

地图 AK 留空时，可以使用包内地图、路网与地点快照体验合成模拟；在线计算需要自行配置 AK。浏览器 AK 需允许实际访问来源，服务端 AK 和数据库密码仅放在后端，不写入 `VITE_` 变量。

### 3. 启动、查看状态与停止

双击 `start-demo.bat`，或执行：

```powershell
.\start-demo.bat start
.\start-demo.bat status
```

| 服务 | 默认地址 |
| --- | --- |
| 生活圈主站 | [http://127.0.0.1:5173/](http://127.0.0.1:5173/) |
| 独立路网编辑器 | [http://127.0.0.1:5174/](http://127.0.0.1:5174/) |
| 后端 API 文档 | [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs) |

启动器按需构建 C++ 引擎，启动一个后端和两个前端进程，并执行既有计算链路检查。双击只自动打开主站，编辑器通过独立地址访问；旧 `?mode=editor` 地址不再打开编辑器。

```powershell
.\start-demo.bat restart
.\start-demo.bat stop
# 可选：修改编辑器端口
.\start-demo.bat restart -EditorPort 5274
```

`stop` 只停止本启动器登记的进程；修改后端配置后使用 `restart`。工具链选择、端口冲突与日志位置见[Windows 启动说明](docs/windows-demo-launcher.md)。

## Linux 固定图 RPC

Python 后端与 C++ RPC 服务应运行在**同一 Linux / WSL2 实例**；当前 RPC 使用本机回环地址。先准备 Linux Python 虚拟环境、C++20 编译器、CMake，以及匹配的 C++ gRPC/Protobuf 库与代码生成器；图快照加载还需要 OpenSSL 3。构建不会自动下载这些原生依赖。

从仓库根目录，在已激活的 Linux Python 环境中执行：

```bash
python -m pip install -r backend/requirements.txt -r backend/requirements-rpc.txt
python backend/scripts/generate_engine_rpc.py

cmake -S cpp-engine -B cpp-engine/build/rpc \
  -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_TESTING=OFF \
  -DBUILD_RPC_SERVER=ON \
  -DBUILD_GRAPH_SNAPSHOT_LOADER=ON
cmake --build cpp-engine/build/rpc --parallel

python backend/scripts/export_graph_snapshot.py \
  --region-dir data/regions/shanghai-new-jiangwan \
  --output output/fixed-graph/v1/graph.json
```

导出生成 `graph.json`、`graph.context.json`，并打印 `graphId`。输出路径必须是新路径；更新图时使用新版本目录，不覆盖正在使用的产物。

在实际加载的后端环境中成套配置以下参数，将路径和 ID 替换为这次导出的值：

```dotenv
CPP_ENGINE_TRANSPORT=grpc
CPP_ENGINE_RPC_PORT=50051
CPP_ENGINE_RPC_CAPACITY=2
CPP_ENGINE_GRAPH_ARTIFACT=/absolute/path/graph.json
CPP_ENGINE_GRAPH_CONTEXT=/absolute/path/graph.context.json
CPP_ENGINE_GRAPH_ID=sha256:<导出器给出的64位摘要>
```

可以将这些值写入仓库根 `.env`，或在启动后端的 shell 中使用 `export` 设置。已有 Windows/Docker 配置时，需核对路径和数据源适用于当前 Linux 环境，不直接沿用 Windows 可执行文件路径。

先在一个终端启动 C++ 服务，使用相同图文件和 ID：

```bash
./cpp-engine/build/rpc/isochrone_rpc_server \
  --port 50051 --compute-capacity 2 \
  --graph-artifact /absolute/path/graph.json \
  --graph-id 'sha256:<导出器给出的64位摘要>'
```

再在另一个终端激活同一 Python 环境，从仓库根目录启动后端：

```bash
python -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

后端启动时会通过 Health 核对图身份；缺失或版本不一致时明确报错。前端可在自己的 Node.js 环境通过 `npm --prefix frontend run dev` 启动，默认代理后端 `127.0.0.1:8000`，地址不同时配置 `API_UPSTREAM`。固定图与编辑器应使用不同后端实例；Windows 启动器不负责管理这组 Linux RPC 服务。

完整选路、生成依赖和错误边界见[Python 固定图衔接](docs/fixed-graph-python.md)、[服务与图版本契约](cpp-engine/docs/fixed-graph-rpc.md)和[C++ 引擎说明](cpp-engine/README.md)。

## 路网制作与区域发布

编辑器提供选择与属性、绘制道路、调整结构、检查与优化、自动建图、区域与发布等工具。已有 OSM 道路源图可生成路口草案，再审阅和采纳；空白区域尚不支持一键下载 OSM 并生成完整步行路网。

推荐工作流程：

1. 在文件模式编辑器中选择或创建区域，绘制和修正路网。
2. 检查连通关系、过街和入口，处理未采纳的生成预览。
3. **保存本地**，校验并更新区域包，保留修改前备份。
4. 按需打包迁移，或通过“区域与发布”将已保存版本发布到 MySQL。

保存本地与发布数据库是两个动作。发布失败保留本地保存；已运行的数据库展示服务需要重启才能加载新版本。迁移时保留完整 `data/regions/<id>/`，ZIP 包先解压后使用，不只复制 `network.json`。旧 `5173` 端口的浏览器草稿不会自动迁移到 `5174`，应先恢复并保存或导出。

详见[编辑器操作](docs/network-editor.md)、[区域包格式与打包](docs/region-packages.md)、[原生分块包与容量边界](docs/native-region-package-v2.md)和[路口生成设计](docs/junction-structure-generation-design.md)。原生分块包用于只读发布，编辑后从 v1 制作包重新导出；本次已完成限定范围的[功能验收](docs/native-region-package-validation-2026-11-12.md)，包含真实图转换及新引擎计算一致性核对。

## 可选 MySQL 区域版本存储

默认文件模式无需数据库。MySQL 保留完整区域包的内容版本，并在导入时生成图块、逐条 POI 索引和轻量元数据。路网按 1 km 网格保存完整边与端点，计算前按范围读取；POI 展示按视口与 rank 查询。

| 场景 | 配置与行为 |
| --- | --- |
| 本地制作 | `APP_ENV=development`、`REGION_STORAGE_BACKEND=file`；编辑本地包，也可发布已保存版本 |
| 数据库展示 | `REGION_STORAGE_BACKEND=mysql`；启动只固定发布版本和轻量头信息，图块/资源按需读 SQL，关闭编辑 API |

使用前先创建数据库和业务账号，填写后端的 `MYSQL_HOST`、`MYSQL_PORT`、`MYSQL_DATABASE`、`MYSQL_USER`、`MYSQL_PASSWORD`，安装 `backend/requirements-mysql.txt`。然后在已激活的 Python 环境中，从 `backend/` 执行：

```text
python -m app.region_store_cli init
python -m app.region_store_cli import ../data/regions/shanghai-new-jiangwan --publish
python -m app.region_store_cli list
```

`init` 执行 001–003 建表脚本，不创建数据库或用户；相同内容导入复用版本，内容改变生成新版本。已有数据库版本须先执行 `backfill <region_id> <version_id>` 生成读取模型，新导入则自动生成。服务不再启动物化临时区域包；读取查询块后仍在内存中计算，不在最短路循环中逐边查 SQL。发布不会自动热切换，数据库故障不回退到旧文件。分析任务仍在进程内存中，重启后需重新提交。

`PROVIDER_CACHE_BACKEND=auto` 默认跟随区域存储，MySQL 模式将在线响应、请求合并租约、失败冷却与 QPS 协调一起存入数据库。旧 JSON/SQLite 缓存可用 `app.provider_cache_cli` 显式迁入并保留原获取时间。版本化视口 POI 接口已接前端；本轮没有运行数据库迁移或运行验收，精确 POI 时间及部分路线仍可能补读全图，迁库本身不代表扩区容量已解决。

项目提供 `.env.mysql.example` 和 MySQL 8.4 Compose 配置；容器、建表、发布、导出与回退步骤统一见[MySQL 区域包存储](docs/mysql-region-storage.md)。Windows 连接数据库时使用可达的主机地址，不能直接使用 Docker 内部服务名 `mysql`。

## Docker 前后端部署

默认 Compose 将主站和后端分别构建。前端镜像只包含生活圈主站，后端镜像包含 FastAPI 和 C++ CLI；当前没有独立 RPC 或编辑器 Compose 服务。MySQL 驱动通过后端构建参数 `WITH_MYSQL=true` 选择安装。

在仓库根目录的 PowerShell 中准备 Docker 配置；已有 `.env` 时按 [.env.example](.env.example) 补充所需变量：

```powershell
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item .env.example .env
}
docker compose up --build -d
docker compose logs -f frontend backend
```

默认访问 [http://localhost:8000/](http://localhost:8000/)，`docker compose down` 停止本组容器，绑定的 `./data` 仍保留。该端口与 Windows 后端默认端口相同，二者同时运行时需调整 `LOCAL_PORT`。

Docker 前端浏览器 AK 使用根配置中的 `VITE_BAIDU_BROWSER_AK` 注入构建；后端在线查询使用 `BAIDU_SERVER_AK`。只改后端地址可调整 `API_UPSTREAM` 并重建前端容器，修改浏览器 AK 则需重新构建前端制品。

需要分别发布前端、后端或连接 MySQL 时，使用 `deploy/` 下的独立配置，详见[前后端独立部署](docs/frontend-backend-deployment.md)。默认入口绑定本机回环，容器启动不等于已经发布到公网。

## 文档索引与当前边界

| 主题 | 文档 |
| --- | --- |
| 使用与部署 | [Windows 启动](docs/windows-demo-launcher.md) · [前后端部署](docs/frontend-backend-deployment.md) |
| 数据与编辑 | [区域包](docs/region-packages.md) · [编辑器](docs/network-editor.md) · [MySQL 存储](docs/mysql-region-storage.md) |
| 算法与协议 | [在线计算](backend/README.md) · [C++ 引擎](cpp-engine/README.md) · [v2 契约](contracts/engine-v2.README.md) |
| RPC 与资源 | [固定图 Python 衔接](docs/fixed-graph-python.md) · [固定图 RPC](cpp-engine/docs/fixed-graph-rpc.md) · [分析调度](docs/analysis-scheduling.md) |
| 性能证据 | [2026-11-05 Linux 对照](docs/analysis-load-test-report-2026-11-05.md) · [2026-11-04 Windows 记录](docs/analysis-load-test-report-2026-11-04.md) |

Linux 固定图的构建、主点 HTTP 联调和上述负载压测已有运行记录。错误版本、设施与路线的同版调用、取消、在途关闭及资源峰值等专项场景，不因本轮压测完成而视为全部验收通过。MySQL 发布和 Docker 部署也不在该压测的验证范围内。

各设计文档保留阶段性记录，较早的“尚未运行”描述对应当时交付状态；当前运行证据以注明日期的报告为准。压测工具、可选依赖和原始记录保存在项目外临时目录，仓库保留方法、结果和限制。

## 许可与数据来源

项目代码采用 [MIT License](LICENSE)。OSM 衍生资源保留 OpenStreetMap contributors 署名及 ODbL 来源说明；百度地图服务与数据遵循其使用条件。迁移项目时重新安装依赖并配置自己的密钥，不复制旧虚拟环境或前端依赖目录。
