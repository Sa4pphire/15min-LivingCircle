# 新江湾 POI 来源样本交付

2026-11-05，按用户要求完成实际 OSM / Overture 采集、统一格式转换和 SVG 比较。成果保存在项目外 `F:/OSChina/output/poi-comparison/2026-11-05/`，当前业务读取器及现有区域数据未替换。

## 查看交付

- [完整报告与全部文件入口](F:/OSChina/output/poi-comparison/2026-11-05/README.md)
- [并排 SVG](F:/OSChina/output/poi-comparison/2026-11-05/comparison.svg) / [PNG 预览](F:/OSChina/output/poi-comparison/2026-11-05/comparison.png)
- [OSM 单图](F:/OSChina/output/poi-comparison/2026-11-05/osm.svg) / [Overture 单图](F:/OSChina/output/poi-comparison/2026-11-05/overture.svg)
- [OSM 规范化快照](F:/OSChina/output/poi-comparison/2026-11-05/osm-pois.v2.json) / [Overture 规范化快照](F:/OSChina/output/poi-comparison/2026-11-05/overture-pois.v2.json)
- [v2 样本 Schema](../contracts/poi-snapshot-v2.schema.json) / [字段说明](F:/OSChina/output/poi-comparison/2026-11-05/format-notes.md)
- [独立交付文件核对](F:/OSChina/output/poi-comparison/2026-11-05/artifact-audit.json)

## 结果与选择

同一当前路网外接范围约5.23×5.21公里，OSM基准2026-11-05、Overture发布版2026-10-21.0。原始OSM731元素包含入口等其他对象、Overture130条为全部places，原始总数不直接比较。

| 五类可比样本 | OSM | Overture |
|---|---:|---:|
| 学校教育 | 58 | 10 |
| 医院诊所 | 13 | 2 |
| 商超便利 | 52 | 3 |
| 公共服务 | 14 | 2 |
| 餐饮 | 131 | 36 |
| 合计 | 268 | 53 |

建议先接OSM，Overture作为候选补充。OSM在本次五类数量及空间分布上更丰富；Overture详细地址39/53，OSM19/268，体现属性提供率优势，不等于地址正确率。原始样本和未分类记录完整保留，没有为比较结论手工删改数据。

OSM取得63个独立入口节点，仅1个地点能通过返回way成员关系明确关联入口；仍未核实通行。Overture该主题没有入口字段，不能说现实没有入口。全部routing为unbound/null。主动核查发现Overture中上海音乐学院实验学校分类为music_venue，与官方学校名录冲突；这是单例证据，不是总体错误率。详细出处、重复候选和位置疑点见完整报告。

## 格式与实施边界

来源中立v2样本保存provider/sourceId、原始WGS-84、局部米制坐标、来源分类、版本/许可/时间/原文件SHA、入口候选与明确未绑定状态。首版只承接WGS-84样本，不代表已支持任意坐标系；现有后端/前端/Agent仍有BD-09假设，运行兼容改造尚未实施。

实际执行了本次采集、规范化、SVG/PNG渲染和独立文件核对。两份JSON通过Draft2020-12 Schema与计数/坐标/摘要核对，SVG已查看并排渲染。未运行项目测试、构建、服务、路线算法或压测；未替换现有百度POI、路网或发布版本。性能与真实可达性没有新增结论。

下一阶段只推进OSM到区域包的运行读取适配与合成查询去百度依赖，再处理入口绑定，最后接A*。继续使用原有 [POI 区域数据设计](poi-region-data-design.md) 管理方案。
