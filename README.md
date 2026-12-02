# Vision China Terminal（VCT）

<img width="1393" height="220" alt="Vision China Terminal 项目横幅" src="https://github.com/user-attachments/assets/b22a5c45-8fc3-4965-83aa-dd90fc563a1d" />

**面向社区的 15 分钟步行可达性分析平台。** 在地图上选一个起点，查看 15 分钟步行范围、周边设施、参考路线和服务覆盖缺口；独立的路网编辑器用来制作、打包和发布区域路网。

**技术栈**：Vue 3 · FastAPI · C++20（CMake），可选 gRPC/Protobuf、MySQL，支持 Docker 部署。仓库内置上海新江湾城演示区域包。

## 功能

- **生活圈分析**：C++ 引擎在步行路网上用 Dijkstra 计算 15 分钟可达范围、设施到达时间和展示轮廓。
- **路网模型**：区分道路两侧的人行道和共享步行道，转弯和过街单独建模，过街计入等待时间。
- **搜索导航**：用百度地点搜索选择终点，后端按需读取路网图块，再由 C++ A* 计算点到点步行路线。
- **服务覆盖**：按学校、医院、商超、公共服务、餐饮五类地点，估算步行范围内直线 1 公里服务覆盖的缺口。
- **路网编辑器**：绘制和编辑步行路网、检查连通，从 OSM 道路源图生成路口草案，按区域打包或发布。
- **服务治理**：异步任务、有界排队、过载快速拒绝（503）、超时取消、优雅关闭和分阶段计时。

当前界面只开放「合成模拟」（基于区域包路网的 C++ 计算），「在线计算」（百度步行路线采样）暂未开放。区域路网含人工编辑，未经完整实地核实；服务覆盖是直线距离估算，不等于实际可达。

## 架构

```mermaid
flowchart LR
    Main[生活圈主站] -->|HTTP /api| API[FastAPI 业务服务]
    Editor[路网编辑器] -->|HTTP /api| API
    API --> Queue[准入与任务调度]
    Queue --> Runtime[统一引擎调用层]
    Runtime -->|默认| CLI[C++ 子进程]
    Runtime -->|可选| RPC[Linux 常驻 gRPC 服务]
    RPC --> Store[只读路网快照]
    API --> Files[本地区域包]
    API -->|可选| DB[(MySQL)]
```

- 默认以子进程调用 C++ 引擎，Windows 和 Docker 都可以直接运行。
- Linux 上可以改用常驻 gRPC 服务：启动时加载固定路网快照，Python 与 C++ 用 SHA-256 图 ID 核对版本；请求只传起点等参数，不再逐次传输和解析整张图。
- C++ 核心计算库不依赖 JSON、gRPC 或 OpenSSL，这些能力由 CMake 选项按需开启。

## 仓库结构

```text
frontend/          Vue 主站与路网编辑器
backend/app/       HTTP API、任务调度、引擎适配、区域与地点服务
backend/scripts/   路网导出、RPC 代码生成、区域与校准工具
cpp-engine/        C++20 计算核心、CLI、gRPC 服务与路网快照
data/regions/      区域包及编辑源文件
contracts/         Python 与 C++ 的输入输出契约
deploy/            前端、后端与 MySQL 的独立部署配置
docs/              设计说明、操作手册与实测报告
start-demo.bat     Windows 本地启停入口
```

<a id="部署与运行"></a>

## Windows 快速开始

准备 Python 3.12+、Node.js 22.12+（22.x）和支持 C++20 的编译器，启动器优先使用 Visual Studio 2026/2022 自带的 CMake。在仓库根目录的 PowerShell 中执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt
npm.cmd --prefix frontend ci
# 仅在配置文件不存在时复制样例，保留已有配置
if (-not (Test-Path .env)) { Copy-Item .env.windows.example .env }
if (-not (Test-Path frontend/.env.local)) { Copy-Item frontend/.env.example frontend/.env.local }
.\start-demo.bat start      # 也可以双击运行；另有 status、restart、stop
```

| 服务 | 默认地址 |
| --- | --- |
| 生活圈主站 | <http://127.0.0.1:5173/> |
| 路网编辑器 | <http://127.0.0.1:5174/> |
| 后端 API 文档 | <http://127.0.0.1:8000/docs> |

启动器会按需构建 C++ 引擎，再启动后端、主站和编辑器。地图 AK 可以留空，用包内的地图、路网和地点快照体验合成模拟。需要百度底图时，在 `frontend/.env.local` 填 `VITE_BAIDU_BROWSER_AK`；地点搜索使用根 `.env` 的 `BAIDU_SERVER_AK`。服务端 AK 不要写进 `VITE_` 变量。工具链、端口和日志见 [Windows 启动说明](docs/windows-demo-launcher.md)。

## Linux 固定图 RPC（可选）

C++ 服务须与后端在同一台 Linux/WSL2 上运行。需要 C++20 编译器、CMake、版本匹配的 gRPC/Protobuf 库与代码生成器，以及 OpenSSL 3；构建不会自动下载这些依赖。在已激活的 Python 虚拟环境中，从仓库根目录执行：

```bash
python -m pip install -r backend/requirements.txt -r backend/requirements-rpc.txt
python backend/scripts/generate_engine_rpc.py
cmake -S cpp-engine -B cpp-engine/build/rpc -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_RPC_SERVER=ON -DBUILD_GRAPH_SNAPSHOT_LOADER=ON
cmake --build cpp-engine/build/rpc --parallel
python backend/scripts/export_graph_snapshot.py \
  --region-dir data/regions/shanghai-new-jiangwan --output output/fixed-graph/v1/graph.json
```

导出器生成 `graph.json` 和 `graph.context.json`，并打印 `graphId`；输出路径须是新路径。在后端环境（根 `.env` 或 shell）中设置 `CPP_ENGINE_TRANSPORT=grpc`，再把 `CPP_ENGINE_GRAPH_ARTIFACT`、`CPP_ENGINE_GRAPH_CONTEXT`、`CPP_ENGINE_GRAPH_ID` 设为这两个文件的绝对路径和图 ID。端口默认 50051，计算容量默认 2。然后在两个终端中分别启动 C++ 服务和后端：

```bash
./cpp-engine/build/rpc/isochrone_rpc_server --port 50051 --compute-capacity 2 \
  --graph-artifact /absolute/path/graph.json --graph-id 'sha256:<导出的64位摘要>'
python -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

后端启动时会核对图 ID，缺失或不一致时直接报错。前端用 `npm --prefix frontend run dev` 启动，默认代理到 `127.0.0.1:8000`，可用 `API_UPSTREAM` 修改。更新路网时重新导出并重启两端；固定图实例不提供编辑功能。详见 [固定图 Python 衔接](docs/fixed-graph-python.md) 和 [固定图 RPC](cpp-engine/docs/fixed-graph-rpc.md)。

## 路网制作与发布

1. 在编辑器中选择或创建区域，绘制、修正路网。已有 OSM 道路源图的区域可以先生成路口草案，审阅后采纳。
2. 检查连通、过街和入口，点「保存本地」校验并更新区域包。
3. 按需打包迁移，或在「区域与发布」中发布到 MySQL。

保存和发布是两个动作，已运行的展示服务需要重启才会加载新版本。迁移时复制完整的 `data/regions/<id>/`。详见 [编辑器](docs/network-editor.md)、[区域包](docs/region-packages.md)、[原生分块包](docs/native-region-package-v2.md) 和 [路网校准 CLI](docs/road-network-calibration.md)。

## 可选：MySQL 区域存储

默认的文件模式不需要数据库。MySQL 模式按内容保存区域版本（内容相同的导入复用已有版本），按 1 km 图块读取路网、按视口查询地点，并关闭编辑 API。先创建数据库和账号，在后端配置 `MYSQL_*` 变量并安装 `backend/requirements-mysql.txt`，然后在 `backend/` 目录执行：

```text
python -m app.region_store_cli init
python -m app.region_store_cli import ../data/regions/shanghai-new-jiangwan --publish
python -m app.region_store_cli list
```

之后设置 `REGION_STORAGE_BACKEND=mysql` 启动后端。发布不会热切换，需要重启服务。容器配置、回填、导出与回退见 [MySQL 区域存储](docs/mysql-region-storage.md)。

## Docker

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose up --build -d
```

访问 <http://localhost:8000/>，用 `docker compose down` 停止。前端镜像只含生活圈主站；后端镜像含 FastAPI 和 C++ CLI，不含 RPC 服务。构建参数 `WITH_MYSQL=true` 时会安装 MySQL 驱动。与 Windows 后端同时运行时，需要修改 `LOCAL_PORT`。前后端分开部署见 [前后端部署](docs/frontend-backend-deployment.md)。

## 文档

| 主题 | 文档 |
| --- | --- |
| 算法 | [C++ 引擎与路网模型](cpp-engine/README.md) · [A* 导航](docs/astar-routing.md) · [在线计算与服务覆盖](backend/README.md) |
| 服务 | [分析调度](docs/analysis-scheduling.md) · [固定图 RPC](cpp-engine/docs/fixed-graph-rpc.md) · [v2 契约](contracts/engine-v2.README.md) |
| 数据 | [区域包](docs/region-packages.md) · [MySQL 存储](docs/mysql-region-storage.md) · [百度搜索与导航](docs/baidu-navigation.md) |
| 实测 | [2026-11-05 Linux 压测](docs/analysis-load-test-report-2026-11-05.md) · [2026-11-04 Windows 记录](docs/analysis-load-test-report-2026-11-04.md) |

设计文档按日期保留各阶段的记录，运行证据以注明日期的报告为准。

## 许可与数据来源

代码采用 [MIT License](LICENSE)。OSM 衍生数据保留 © OpenStreetMap contributors 署名并遵循 ODbL；百度地图服务与数据遵循其使用条件。


<img width="1118" height="791" alt="QQ20261202-161229" src="https://github.com/user-attachments/assets/f6517b1c-289f-404d-a868-da1ef4a927ae" />
