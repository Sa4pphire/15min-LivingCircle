# 原生分块区域包功能验收（2026-11-12）

用户本轮明确授权 Python 回归、C++ 构建与边界验证、临时区域包转换及新旧计算结果核对。所有运行输入、构建和原始日志在独立临时目录准备，新的交付包另存于项目外的工作区 output。没有替换当前区域、修改实际配置、导入生产数据库或进行压测。

## 交付物

- 区域目录：[shanghai-new-jiangwan v2](F:/OSChina/output/region-packages/native-v2-20261112/shanghai-new-jiangwan/manifest.json)。包版本 0.2.0，保持原区域 ID。
- [ZIP 发布包](F:/OSChina/output/region-packages/native-v2-20261112/shanghai-new-jiangwan-0.2.0-native-v2.zip)：808,598 字节，42 个成员。解压 CRC 检查与成员精确集合检查通过。
- [交付摘要](F:/OSChina/output/region-packages/native-v2-20261112/delivery.json)：记录包／图／归档摘要。
- [格式与接口说明](F:/OSChina/15min-LivingCircle/docs/native-region-package-v2.md)。

ZIP SHA256 为 `dfeb7431c35aab7ae663ecd50b80ff5d25805f5923c5d4d64a6cd565990dedd3`；外层包清单摘要为 `0ab25c21a9acd915c4b810f93b2ee8946142c2de33b8a1b30c2346d0077aac01`，图目录摘要为 `dd4c55f4891c1594286c23f068d30d321da7a6a8969b89cc7f5ae19e3ee5f080`。

## 真实数据转换与计算一致性

源为当前 `data/regions/shanghai-new-jiangwan`：6,668 个节点、7,463 条边、642 条 POI。转换为 36 个 1000 米图块。全部块完整合并后，节点、边、源顺序及公共头与 v1 归一化读取结果完全相同。

转换前后对原清单声明的全部资产、manifest 和 README 比较 SHA256，全部不变。交付拷贝再次核对所有声明摘要；包检查 CLI 实际执行成功，逐块完整性、结构和容量检查通过。这不等同于新的现实道路核实或全图拓扑审计。

使用本轮新构建的 Linux Debug CLI，对三个真实路网起点分别提交完整图与分块图，共六次计算。比较结果去除 diagnostics 后逐字段相等，没有坐标取整或浮点容差：包括可达边、显示几何、前沿、起点吸附与接入耗时、设施时间和灰区字段。此处设施列表为空，设施非空语义另由核心及 RPC 小图用例覆盖。

| 样例 | 读取图块 | 加载节点／边 | 完整输入字节 | 分块输入字节 | 业务结果 |
| --- | --- | --- | ---: | ---: | --- |
| 0 | 9 / 36 | 3,335 / 3,824 | 2,532,613 | 1,247,368 | 完全一致 |
| 1 | 9 / 36 | 2,720 / 3,047 | 2,532,615 | 992,432 | 完全一致 |
| 2 | 9 / 36 | 3,335 / 3,824 | 2,532,643 | 1,247,398 | 完全一致 |

这是输入规模与功能证据，不是吞吐或时延测量；不能据此给出 QPS、P99、内存上限或全浦东容量。

证据：[转换与读取记录](F:/OSChina/output/region-packages/native-v2-20261112/package-verification.json)、[新 CLI 对照](F:/OSChina/output/region-packages/native-v2-20261112/engine-comparison.json)、[源文件前摘要](F:/OSChina/output/region-packages/native-v2-20261112/source-hashes-before.json)、[源文件后摘要](F:/OSChina/output/region-packages/native-v2-20261112/source-hashes-after.json)、[独立包检查 CLI](F:/OSChina/output/region-packages/native-v2-20261112/evidence/package-cli.log)。

## Python 验收

项目 venv：Python 3.13.2、pytest 8.4.2、FastAPI 0.141.1、Shapely 2.2.0。最终 90 个不同用例有通过记录；这是分组、按失败修订后定向复验的合计，没有执行一次整仓 90 项测试套件。

| 分组 | 通过结果与范围 |
| --- | --- |
| native + spatial | 29 项：v1/v2 转换、无完整源图读取、跨块整边／外部端点、去重、缺块／篡改／序号冲突、字节／计数预算、SQL native 模型与图版本身份 |
| 区域兼容 | 30 项最终通过：包、POI、区域展示、坐标上下文、导出；首次23通过7失败，修订旧夹具后重跑相关17项通过，另13项保留原通过记录 |
| 原 HTTP／预检／执行预算 | 23 项通过 |
| 新 native API／编码边界 | 8 项通过：默认元数据／资产／能力与预检不读块；首算超限422并释放名额；POI超限保留首算；路线超限明确拒绝；SQL局部实验带预算；两编码器精确字节上限；超限不创建子进程 |

7 项旧兼容失败的原因是当前路网与旧预览文件不再相同、版本绑定资产 URL、夹具只替换了一个模块的根目录、模拟函数缺包版本参数、绕过构造的 POI 服务缺初始化，以及 ZIP 成员固定为旧数量。修订保留原验证目的：完整比较声明路网并禁止读旧预览，精确核对版本 URL／SHA，正确隔离临时区域，核对包版本参数，正常构造无网络客户端，按 manifest 精确核对 ZIP 成员且无重复。没有修改生产逻辑以迎合测试。

HTTP 使用内存中的真实 ASGI 应用，不监听端口；部分引擎回复、POI 全图拒绝、SQL 连接使用受控替身。SQL 用例不证明真实服务器事务或索引执行计划。区域兼容用例调用了项目现存的 2026-10-07 Windows C++ 二进制；这部分和本轮新 Linux 二进制证据分开。

证据保存于 [evidence](F:/OSChina/output/region-packages/native-v2-20261112/evidence/python-verification-summary.json)，包含 native-spatial.log、compatibility.log、compatibility-r2.log、existing.log、native-api.log、validation-record.txt，以及旧二进制路径与摘要。原失败日志保留。

## C++ 与 RPC

WSL2 Ubuntu，CMake 4.2.3、G++ 15.2、gRPC 1.51.1、Protobuf 3.21.12、OpenSSL 3.5.5。独立 Debug 构建目录为 `/var/tmp/livingcircle-native-verify-20261112-OHqY6TX5/build`，启用本地测试、RPC 与快照加载器。新 CLI 摘要为 `bbee7d66c423f6b8e22d1b5dab8e01925248439410b4b824a4857c427e230c8d`。

相关核心用例 graph_engine、input_reader、facility_route、local_experiment、engine_health 均通过。旧测试里已移除的 sidewalk/shared_way 枚举已按现有 walkway + access_mode API 修订，原场景断言保留。

额外运行的 network_file 未通过：其断言要求节点数大于 8,518、边数大于 9,232，并绑定历史路口清单；当前数据不满足旧规模断言。该测试和数据未被放宽／改写，失败记录保留。因此不能宣称整仓 CTest 全绿。

构建过程中出现过 PowerShell 宿主异常和 Abseil/libmvec 链接诊断；没有修改系统库。RPC client 单目标重链成功，最后全目标串行构建成功、退出码0，包含 CLI、RPC server/client 和当前配置的本地测试目标。构建成功与上面的历史数据测试失败分别记录。

真实小图 RPC 使用自有临时进程，监听前确认端口空闲：2节点／1边、目标路线58秒，CLI、Compute、连续两次 ComputeOnGraph 的业务结果一致。Health 返回所加载快照的 ID 与计数；请求夹带图字段返回 INVALID_INPUT；错误图 ID 返回 gRPC FAILED_PRECONDITION。CLI 实际接受 20,000,000 字节有效输入，20,000,001 字节返回 exit2／INVALID_INPUT。服务验证后正常退出，无遗留监听。

原生新江湾包到固定快照的导出 CLI 也已实际成功，保留来源包版本，图产物2,532,579字节、配套上下文314,778字节。对应 graphId 为 `sha256:fe78a927d6ec79265bcce9f7300cd76878fd902bf7d1baebbc834d119df55592`。

随后真实服务成功预加载该6,668节点／7,463边快照。样例0的局部图经 Compute 发送1,247,368字节，剔除 nodes/edges 后经 ComputeOnGraph 发送429字节，两种调用均退出0，业务结果与完整图 CLI 逐字段一致。后者依赖已经预加载的完整固定图；429字节仅是这次轻请求大小，不能当作分块数据加载成本或性能结论。两轮自有服务均正常退出、端口19372已释放，原有18091服务保留。

稳定证据：[C++ 验收索引](F:/OSChina/output/region-packages/native-v2-20261112/evidence/cpp-verification-index.json)、[最终构建日志](F:/OSChina/output/region-packages/native-v2-20261112/evidence/cpp-build-final-serial.log)、[5通过／1历史失败](F:/OSChina/output/region-packages/native-v2-20261112/evidence/cpp-ctest-targeted.log)、[小图 RPC 与边界](F:/OSChina/output/region-packages/native-v2-20261112/evidence/cpp-rpc-summary.json)、[实际区域 RPC](F:/OSChina/output/region-packages/native-v2-20261112/evidence/cpp-rpc-native-summary.json)、[53份证据摘要](F:/OSChina/output/region-packages/native-v2-20261112/evidence/cpp-evidence-manifest.json)。

## 按原目标核对

| 原目标 | 当前交付 | 直接证据 |
| --- | --- | --- |
| 修改区域包结构 | v2 图目录＋36块的实际区域目录与 ZIP，v1兼容，转换不覆盖源包 | 转换报告、逐资产摘要、完整组装相等、包CLI及ZIP检查 |
| 调整 Python 选块接口 | 原生目录加载、按范围组装、文件／SQL共用解码与预算，元数据不隐式全图加载 | native/spatial/API用例、三个实际起点的块数与输入、SQL模型替身用例 |
| C++ 计算引擎适配 | 普通输入契约保持，统一输入上限并有界读流；既有RPC方法接受新来源输入 | 新构建、输入精确边界、核心用例、3组CLI结果、实际区域Compute/ComputeOnGraph结果 |

上述实现与指定功能验证已经交付；不把下节未执行的环境部署或性能专项计为通过。

## 范围与后续边界

- v2 文件包、Python 选块及普通 C++ 计算已取得转换、接口、边界和真实计算证据；没有启用新的默认区域或切换现有运行服务。
- PowerShell 启动脚本通过解析器语法检查，Python 启动配置与零图块读取已有回归；没有启动完整 Windows 前端／后端进程组做浏览器验收。
- 没有在真实 MySQL 中导入或发布新包；SQL 新模型和选块语义通过内存替身验证，现有 SQL 表结构未改变。
- 任意远距离导航、POI 全图超预算后的动态扩块、C++ 图块缓存、A*、浦东真实数据采集与性能测量仍不在本改动内。
- 只读发布包通过新版本目录交付，原制作包仍用于编辑。测试源码按仓库原有规则保留在本地被忽略目录，未强制暂存；本轮没有提交或推送 Git。
