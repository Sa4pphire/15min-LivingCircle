# Windows 演示服务启停

2026-11-12 原生 v2 文件包适配：预检只打开图目录和运行资产，不要求 network.json／旧局部实验图，不自动生成或转换路网；启动两个应用进程，不启动旧全图编辑器。控制台区分目录预检与完整图检查，跳过旧两组样例分析；所选图块到真实请求时才校验。完整逐块检查可显式使用 `package_region.py --region-dir <目录>`。Python 配置／零图块读取回归与 PowerShell 解析检查已通过，尚未启动完整 Windows 进程组验收；详见 [验证范围](native-region-package-validation-2026-11-12.md)。

双击仓库根目录的 `start-demo.bat`，会直接启动服务并自动打开生活圈展示页，无需选择菜单：

- 生活圈展示：`http://127.0.0.1:5173/`
- 路网编辑器：`http://127.0.0.1:5174/`（仅后端允许编辑时启动，按需手动打开）

主站监听 5173，后端监听 8000；允许编辑时另起监听 5174 的编辑器 Vite，共用同一后端。主站不再提供编辑入口，旧 `?mode=editor` 地址不再进入编辑器。双击时重启本启动器登记的应用进程，让最新代码和区域配置生效；全部启动检查成功后才打开展示页。MySQL 区域模式只启动后端和主站，编辑器仍使用独立的文件模式工作流。

区域或在线响应缓存配置为 MySQL 时，启动器先按配置启动或复用指定数据库，等待应用账号能够查询，再检查表结构与区域发布状态，最后启动应用。默认 `REGION_STORAGE_BACKEND=file`、`PROVIDER_CACHE_BACKEND=auto` 不需要数据库。服务在后台运行，关闭浏览器不会停止服务；`start-demo.bat stop` 停止本启动器登记的应用进程，MySQL 保持运行。

浏览器本地草稿按端口隔离。切换前先在旧编辑页恢复草稿并保存到后端，或恢复草稿后使用“导出 JSON”，再到新编辑器导入；已有后端区域文件继续共用。“下载草稿”得到的是恢复材料，不能直接当作完整路网 JSON 导入。

以下命令在仓库根目录执行；使用 BAT 的绝对路径时，也可从其他目录调用：

```bat
start-demo.bat start
start-demo.bat status
start-demo.bat stop
start-demo.bat restart
```

带参数运行时保留原有命令行用法，不自动打开浏览器；`start`、`restart` 根据当前区域模式及后端编辑能力决定是否启动编辑器。
API 默认在 `127.0.0.1:8000`。
启动器仅管理自身创建并记录了 PID、创建时间和可执行路径的进程。会检查 Python
虚拟环境启动器的子进程，避免只停止外层进程而留下后端。

## 首次运行

按 [README 的 Windows 快速开始](../README.md#windows-快速开始)准备运行环境和 AK；本地后端配置从 `.env.windows.example` 创建，浏览器配置从 `frontend/.env.example` 创建。修改配置后再次双击 BAT 或执行 `restart`。

需要已安装的 Python 虚拟环境、前端依赖、Node.js 和 C++ 编译器。脚本不安装这些依赖，
不修改系统执行策略。Docker 数据库模式另需已安装且可用的 Docker；Compose 启动可能拉取尚未缓存的 MySQL 镜像。BAT 的 `ExecutionPolicy Bypass` 仅适用于本次
PowerShell 进程。PS1 使用 UTF-8 带 BOM，可由 Windows PowerShell 5.1 或 PowerShell 7 运行。

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r backend/requirements.txt
npm.cmd --prefix frontend ci
```

引擎缺失或默认 CLI 源码、头文件、构建配置、启动脚本比可执行文件新时，启动器自动构建。通过 Visual Studio Installer 的
`vswhere.exe` 查找同时安装了 C++ 工具链与 CMake 组件的稳定版 Visual Studio（包括 Build Tools），优先选择 VS 2026，
其次选择 VS 2022，使用选中实例的自带 CMake，并明确选择对应的 `Visual Studio 18 2026` 或 `Visual Studio 17 2022` x64 生成器。
这支持安装在其他盘符的 Visual Studio，无需修改系统 PATH。控制台会打印实际使用的 CMake 路径。
没有上述可用 VS 实例时才使用 PATH 中的 CMake；仍找不到 CMake 时使用 PATH 中的 MinGW `g++` 直接编译。
VS 2026 生成器需要 CMake 4.2 或更新版本，因此切换时也使用该实例自带的新 CMake。默认命令行引擎（CLI）无额外链接依赖。
MinGW 路径使用显式源码清单，对应 CMake 的 `isochrone_geometry`、`isochrone_core`、
`isochrone_json` 和 `isochrone_engine` 四个目标，包含独立导航的 `route.cpp`；增加默认引擎源文件时需同步维护清单。
可选的 `graph_snapshot_loader.cpp` 不参与此路径，它的 OpenSSL 依赖只属于显式启用的
固定图文件加载器。如果旧启动脚本报 `openssl/evp.h: No such file or directory`，
原因是把该可选文件一起编译了；使用修正后的启动脚本重新构建即可避开这个错误，无需为普通 CLI 安装 OpenSSL。
MinGW 回退分支中，GCC 10 及以上使用 `-std=c++20`，更旧版本使用实验性的 `-std=c++2a`。
本机 GCC 8.1 曾在该模式下报 `internal compiler error: Segmentation fault`，不能把这个回退路径视为完整的 C++20 支持。
2026-11-12 的启动失败日志在 `graph_builder.cpp`、`main.cpp` 的编译阶段记录了此错误，属于编译器自身崩溃，
并非应用运行时的段错误。此前脚本只查 PATH，漏掉了本机已安装的 VS 2022 工具链；新增发现逻辑后可改走 CMake/MSVC，
保留项目 C++20 配置。该修正仅完成安装元数据查询和源码静态审阅，尚未执行本轮构建或启动验收。
编译产物放在已忽略的
`cpp-engine/build/demo-launcher/`，不覆盖手工构建的引擎或其 CMake 缓存。
VS 2026 使用独立的 `<Debug或Release>/cmake-vs18/` 目录，保留原来的 `cmake/` 缓存；选择 VS 2026 后，
自动复用仅限新目录的引擎，避免旧工具链产物使切换失效。显式设置的 `CPP_ENGINE_PATH` 仍按原有行为加入候选，
同样接受配置、健康信息和源码时间检查；`-BuildEngine` 仍强制使用所选工具链构建。
还会用局部实验契约检查 `localGrayZones`，不会只凭 `--health` 认为旧引擎兼容。

强制重编译并重启：

```bat
start-demo.bat restart -BuildEngine
```

保留原来的前台调试方式：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-demo.ps1 -Action run
```

前台模式按 Ctrl+C 清理本次启动的应用进程，MySQL 保持运行；不要直接结束 PowerShell 进程。若被强制结束，仍可用 BAT 的停止命令清理已登记进程。

## 数据库联动与准备

后端连接参数仍由根 `.env`、`backend/.env` 和已有进程环境按应用规则读取，不把密码放进 BAT 参数或前端。MySQL 功能需要先安装 `backend/requirements-mysql.txt`。Windows 后端读取根 `.env`；`.env.mysql` 仅供 Docker Compose 配置数据库容器，两份文件用途不同。

在根 `.env` 中选择启动方式：

| `DEMO_MYSQL_MODE` | 启动器行为 |
| --- | --- |
| `external`（默认） | 连接已有数据库并等待就绪，适用于远程实例或已由其他方式管理的本机 MySQL |
| `docker` | 通过既有两份 MySQL Compose 配置启动数据库，默认项目名 `vct-mysql`，沿用该项目的数据卷和本机回环端口 |
| `service` | 启动 `DEMO_MYSQL_SERVICE` 指定的 Windows 服务，再等待应用账号能够查询；启动服务需当前用户具有相应系统权限 |

例如，用现有 Docker MySQL 展示区域，根 `.env` 使用：

```dotenv
REGION_STORAGE_BACKEND=mysql
PROVIDER_CACHE_BACKEND=auto
DEMO_MYSQL_MODE=docker
MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
```

同时填好根 `.env` 的 `MYSQL_DATABASE`、`MYSQL_USER`、`MYSQL_PASSWORD`，以及 `.env.mysql` 的对应数据库初始化值和 `MYSQL_ROOT_PASSWORD`。两处应用账号、密码、库名须一致；Windows 的 `MYSQL_PORT` 须与 Compose 的 `MYSQL_LOCAL_PORT`（默认 3306）一致。启动器核对这些配置后才启动 Docker，不打印密码。此入口要求相关 Compose 值直接填写，不使用 `${VAR}`／`$VAR` 变量引用；已有进程环境仍优先于配置文件。已有卷上的账号不会因为修改初始化环境变量而自动改密。共享 Docker 网络不存在时，启动器会按 `DEPLOY_NETWORK`（默认 `vct`）创建；现有网络直接复用。

也可以只为一次调用覆盖启动方式：

```bat
start-demo.bat start -MySqlMode docker
start-demo.bat start -MySqlMode service -MySqlService MySQL84
start-demo.bat db-start -MySqlMode external
start-demo.bat db-status
```

`MySQL84` 是示例服务名，应替换为本机已有服务名。`-MySqlMode`、`-MySqlService` 只覆盖本次调用；日常双击请把选择写入根 `.env`。Docker 参数 `-MySqlEnvFile` 默认 `.env.mysql`，`-MySqlProject` 默认 `vct-mysql`，应与已有实例一致。`-DatabaseTimeoutSeconds` 默认 60 秒，控制数据库认证等待期限。`db-start` 只启动或等待数据库，不启动应用；`db-status` 做一次数据库连接检查，并按当前区域／缓存模式检查所需表与发布状态，不启动数据库。文件区域且缓存也为文件时，`db-status` 只确认数据库连通，不检查 MySQL 区域模型。

首次安装或升级查询模型时，使用同一个入口显式准备数据。以下是命令说明，本轮未执行：

```bat
start-demo.bat db-init
start-demo.bat db-backfill
start-demo.bat db-import -RegionDirectory data/regions/shanghai-new-jiangwan
```

- `db-init` 复用仓储初始化，创建缺失的 001–003 业务表；数据库与账号本身需已存在。
- `db-backfill` 为所有已发布版本补建图块和 POI 读取模型，不切换发布指针；已有归档升级时使用。
- `db-import` 将显式指定的本地完整区域包导入并发布，新导入同时生成读取模型；新库准备区域或发布新版本时使用。

已有库升级和新库导入是两种准备路径，不要求每次依次执行全部命令。日常 `start`／`restart` 不建表、不自动回填，也不自动选择目录导入；缺表、默认区域未发布或任一已发布版本缺少就绪模型时会给出准备提示。数据库准备完成后，执行 `start-demo.bat restart` 或再次双击 BAT。

旧在线缓存可单独导入。先停止所有使用旧文件缓存的写者，再执行：

```bat
start-demo.bat stop
start-demo.bat db-cache-import -CacheJsonDirectory data/cache -LegacySqlitePath data/cache/baidu-pois.sqlite3
```

两种缓存来源参数至少提供一个。导入沿用原获取时间，源文件保留；历史租约、冷却和请求时隙不迁入。`stop` 只停止本启动器登记的应用，其他手动启动的缓存写者需要在其原入口停止。更多数据边界见 [MySQL 存储与缓存迁移](mysql-region-storage.md)。

数据库不纳入应用 PID 清理：`stop`、`restart`、前台 Ctrl+C 和应用启动失败都不会停止 MySQL 或删除数据卷。需要维护数据库时，使用原 Docker／Windows 服务管理入口。

## 路网与坐标

文件模式默认区域为 `shanghai-new-jiangwan`，启动器从当前区域包的 `manifest.json` 解析
路网和地图文件，同时检查 900 秒合成分析和 180 秒局部实验。未配置独立局部文件时，
两者共用区域包内的 `network.json`。路网及设施入口仍需核查，不能据此声称真实设施
匮乏。启动器不生成、修改或补造路网。

MySQL 模式读取数据库中默认区域的轻量元数据与包版本，不要求本地 `network.json`、标定文件或本地区域目录。数据库就绪检查覆盖当前全部已发布区域的读取模型；启动不全量导出区域，也不通过默认样例分析代替数据检查。`-LocalNetworkPath` 仅用于文件模式。

如需小型三色契约样例，显式指定文件；该文件使用 BD-09 起点，而默认现有路网使用
WGS-84，页面坐标类型和起点也应随之调整，不能只修改坐标类型标签。

```bat
start-demo.bat restart -LocalNetworkPath "contracts/engine-local-experiment.input.example.json"
```

指定其他局部文件也用 `-LocalNetworkPath`；已有 `LOCAL_EXPERIMENT_NETWORK_PATH` 环境
变量会被保留使用，未设置时才共用 `SYNTHETIC_NETWORK_PATH`。自检选择文件声明的
演示中心或真实边上的中点／端点。特殊选区建议在 JSON 中声明 `demoCenterWgs84`
或 `demoCenterBd09`，并提供有效 `originEdgeId`。

## 端口冲突与配置更新

本次需要启动的 8000／5173／5174 被手工启动的服务占用时，启动器明确报错，既不接管也不停止它们。MySQL 模式不占用编辑器端口。
请在原终端停止旧服务，或者用另一组端口启动；代理会自动指向同组后端。
同一组启动器进程、路网及代码未变时，重复 `start` 不会再次启动；检测到配置
或源码变化时要求 `restart`，防止继续使用旧引擎和旧后端。

```bat
start-demo.bat start -BackendPort 8129 -FrontendPort 5182 -EditorPort 5183
start-demo.bat status -BackendPort 8129 -FrontendPort 5182
start-demo.bat stop -BackendPort 8129 -FrontendPort 5182
```

后端与主站端口决定进程登记文件，启停命令必须带相同的 `BackendPort` / `FrontendPort`。`status` 从登记文件显示实际启用的编辑器端口，`stop` 按已登记进程停止，因此这两个命令不必重复传入 `EditorPort`。需要改变编辑器端口时使用 `restart -EditorPort 新端口`，会先停止同组旧服务。本次启用的端口必须互不相同。

启动器保留旧版进程登记文件的定位方式，允许 `stop` / `restart` 清理自身登记的旧版服务；普通 `start` 核对当前模式、版本及所需进程，旧登记格式需通过 `restart` 更新。

启动器专用的 `frontend/scripts/demo-vite.mjs` 将两个前端的 `/api` 都代理到本组后端，并为主站和编辑器使用各自的 Vite 依赖缓存。手动开发可分别使用 `npm --prefix frontend run dev` 和 `npm --prefix frontend run dev:editor`；`API_UPSTREAM` 可指定代理地址，默认后端为 `http://127.0.0.1:8000`。

## 日志和自检

日志与进程登记位于 `data/cache/demo-*`，均已由仓库现有规则忽略。
启动失败会清理本次创建的进程，显示具体错误及日志目录，并返回非零退出码。
同步构建失败时会显示 `.out.log` 与 `.err.log` 两份路径，以及各自最后 20 行；
MSBuild 的编译错误可能写在标准输出中，空 `.err.log` 不能说明没有详细错误。
日志摘要明确按 UTF-8 读取，避免 Windows PowerShell 5.1 将无 BOM 的 UTF-8 日志按 ANSI 解码造成中文乱码。
同步命令通过返回的进程对象等待命令本身退出，再读取退出码；不使用会等待整个后代进程树的
`Start-Process -Wait`，避免 CMake 已完成后仍等待编译辅助进程退出。每个同步阶段成功后会打印
`cmake-configure completed.`、`cmake-build completed.` 等完成提示。
不会按进程名或仅凭端口杀进程；PID 被复用时也不会停止新的无关进程。

2026-11-12 启动故障续查：`demo-cmake-build-20261112-193814-468.out.log` 记录
`MSB6006: CL.exe` 退出 `-1073741819`，对应的 `.err.log` 为 0 字节。Windows Application
19:38:16 的事件 1000 确认 MSVC 19.44.35228 的 `c1xx.dll` 发生 `0xC0000005` 访问冲突。
CMake 已使用发现的 VS 2022 实例；工具链发现修正已生效，编译器崩溃根因仍未确定。

同机 11 月 5 日至 11 月 12 日 19:40 的 System 日志有 20 条 WHEA 事件，当天 8 条，
报告处理器核心已更正的内部校验／TLB 错误；19:24:17 的一条紧邻此前 GCC 错误日志时间。
这些是环境稳定性排查线索，不证明它们直接造成两次编译崩溃，也不能据此诊断 CPU 永久损坏。
用户不确定是否有调压或超频配置，观察到 Armoury Crate 进程不等于确认启用了这些设置。
原始事件与只读设备元数据见 [事件记录](F:/OSChina/output/startup-diagnostics/20261112/existing-events.json)。

用户随后明确允许一次隔离编译诊断。19:47 使用相同 MSVC 和 geometry 目标的原有关键编译选项，
在仓库外串行编译 `grid.cpp`、`idw.cpp`、`marching_squares.cpp` 各两次，6 次均退出 0 并生成目标文件；
三个源文件前后哈希一致，观察窗口未发现新增 WHEA／CL 崩溃事件。
记录、命令和日志位于 [隔离编译目录](F:/OSChina/tmp/startup-compile-diagnostic-20261112/results.json)。
该对照为每个源文件单独调用 CL、使用独立 PDB 和输出目录，不等同原 MSBuild 的批量编译上下文；
只能说明此次未复现单文件编译失败，不能排除编译器缺陷或证明整机稳定。
初次诊断辅助脚本在调用 CL 前因 Windows PowerShell 模块命令不可用退出，随后改用当前 PowerShell 7 完成上述 6 次编译。
本轮未链接完整引擎、运行测试／应用或修改系统设置；启动是否恢复尚未验证。

用户 19:51 再次启动的日志 `demo-cmake-build-20261112-195156-274.out.log` 显示 geometry 已成功生成
`isochrone_geometry.lib`（19:51:59），随后 core 阶段在 `xstring(1537)` 编译 `std::basic_string`
模板时报告 C1001（编译器内部文件 `msc1.cpp:1589`）。该标准库位置是 `basic_string::append` 声明，
不等于用户代码执行字符串追加时越界，也不能据日志最后输出的 `graph_builder.cpp` 直接判定业务算法有错。
19:52:03 的 Application 事件与 19:38 崩溃具有相同的 MSVC／c1xx 版本、`0xC0000005` 和偏移 `0x3a0d4`；
19:50–19:54 窗口未查到新增 WHEA 事件，根因仍不能在编译器缺陷、输入触发条件与环境稳定性之间确定。
参见 [本次事件记录](F:/OSChina/output/startup-diagnostics/20261112/events-1952.json)。
本次续查仅读取用户重试生成的日志、产物、系统事件及源码，并修正日志读取编码；未另行编译或测试。

文件模式启动自检经过 Vite `/api` 代理，分别调用合成分析及局部实验，再检查任务结果。
单次分析等待 35 秒，以涵盖引擎的 25 秒调用上限。前后端就绪检查使用实际经过时间，
并在 PowerShell 5.1 使用 `UseBasicParsing`，避免依赖旧 IE 解析器。

MySQL 模式检查数据库准备状态、后端与代理返回的区域版本，不自动提交合成或局部实验样例。引擎契约检查沿用现有启动逻辑。这些检查是用户后续执行启动命令时的脚本行为，并非本轮已经取得的运行证据。

不启动服务的依赖／契约检查：

```bat
start-demo.bat check
```

`check` 不启动数据库或应用，也不自动编译；配置需要 MySQL 时检查已有数据库，未就绪会失败。引擎过期时提示通过 `start` 或 `restart -BuildEngine` 构建。

2026-11-10 增加数据库启动联动、显式管理动作和 MySQL 模式预检查，仅完成源码与差异静态审阅。本轮没有执行本页任何启动、检查、构建、测试、建表、回填或导入命令；实际服务启停、数据库就绪和数据准备结果仍待运行验收。

### 2026-11-15 局部实验超时与原生崩溃诊断

启动日志`demo-backend-20261115-154916-248.err.log`中，普通分析完成，随后局部实验在约25.04秒后返回`ENGINE_TIMEOUT`。Application事件1000在15:49:24记录同一启动器路径下的`isochrone_engine.exe`发生`0xC0000005`访问冲突；15:49:51的WER事件1001为BEX64。故障报告只有Report.wer，临时minidump已不存在。这证明该时段存在原生进程崩溃，不能仅按算法慢解释超时；WER处理延迟退出是本次时间线支持的解释，原始崩溃栈及具体触发原因尚未恢复。

本轮经用户明确授权做隔离排查。按现有启动预检重新生成新江湾城同一起点请求（6668节点／7463边，0设施／0类别），原Debug程序同步和异步调用均在约0.74秒完成；隔离ASGI进程按原顺序执行两类请求也成功。因此没有通过修改Dijkstra、重试或提高超时来掩盖问题。

代码修正限定于错误处理：Windows CLI入口设置本进程的`SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX`，避免后台子进程等待错误报告交互；异常退出仍是失败，Python保留`ENGINE_EXIT_ERROR`并显示十六进制Windows状态，`0xC0000005`附访问冲突说明。设置不改变机器级策略，但会抑制该CLI进程自身的WER自动报告；若需后续原生崩溃栈，应使用受控调试器抓取。启动器从HTTP响应原始字节按UTF-8解析JSON，解决PowerShell 5.1对无charset的中文错误解码错误。

针对性结果：17项Python异常退出／取消清理回归通过；Windows PowerShell 5.1对临时本地响应的UTF-8 GET／POST及脚本解析通过；C++局部实验测试程序退出0；修正CLI的受控访问冲突约0.115秒返回`ENGINE_EXIT_ERROR / 0xC0000005`；修正后隔离ASGI普通分析与局部实验均完成，局部任务日志总耗时约0.794秒。上述是单次功能证据，不是性能对照或稳定性结论。

完整独立Debug构建两次遇到`CL.exe`退出`-1073741819`：第一次在geometry目标，第二次geometry完成后在core目标。随后仅编译修改后的CLI入口与验收程序，链接原启动器目录中未改动算法对应的既有Debug库，构建及上述功能检查成功；不能将此表述为全量源码重建通过。原生引擎访问冲突及工具链不稳定的根因仍未解决，不能据此确认硬件或某行算法代码有故障。

证据与隔离产物位于`F:/OSChina/tmp/local-timeout-20261115`，包括`windows-crash-events.json`、`request.json`、`api-sequence.json`、`api-fixed.json`、`controlled-native-crash.json`、`artifact-hashes.json`与修正CLI。未替换现有引擎、重启服务、调用百度、压测或修改系统设置。后续启动器会按源码时间检查并尝试重建，完整构建可能仍受本次编译器异常影响。

### 2026-11-15 VS 2026 工具链切换

为配合安装新版 MSVC，启动器增加稳定版 VS 2026 优先、VS 2022 回退，并将 VS 2026 的缓存和自动复用产物放在独立的 `cmake-vs18` 目录。仅安装新工具链时，旧启动器仍会因版本范围和生成器设置选择 VS 2022；本次修改使后续启动能够选择新实例。本次启动器适配只完成源码与差异静态审阅，未执行启动器、编译、测试或应用启动，尚不能确认新版工具链已消除此前的访问冲突。

本机安装登记已确认 VS 2026 Build Tools `18.12.0`，路径为 `F:/DevTools/VS2026/BuildTools`；默认工具集目录 `14.52.37025`，`cl.exe` 文件版本 `19.52.37029.0`，自带 CMake `4.3.1-msvc1`。带 C++ 与 CMake 组件筛选的 `vswhere` 能发现该实例。安装器返回 `3010`（成功、需要重启），未自动重启；安装记录位于 `F:/OSChina/tmp/msvc-install-20261115`。这些是安装元数据和文件版本核对，不代表项目已经重新构建或通过运行验收。
