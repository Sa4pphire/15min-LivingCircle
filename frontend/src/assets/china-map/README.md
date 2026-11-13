# China outline asset

This is a navigation overview for the region-entry page, not a survey, coordinate-conversion or boundary-determination map.

## Source and license

- Official repository: [apache/echarts](https://github.com/apache/echarts).
- Release: 5.4.3; fixed commit: `18b361adfcafda1bd182e9a5168f5e917e1bd6b7`.
- Original source: [test/data/map/json/china.json](https://raw.githubusercontent.com/apache/echarts/18b361adfcafda1bd182e9a5168f5e917e1bd6b7/test/data/map/json/china.json).
- Source SHA-256: `d392f651a48e6213c9bfc83f406711069de296c17f426cffc0ad1148078ee226`.
- Retrieved at UTC: `2026-11-06T02:50:26.712899+00:00`.
- Complete Apache License 2.0 LICENSE and original NOTICE are preserved from the same commit.
- china.source.json is the original source byte stream; source-metadata.json records the conversion.

## Coordinate contract

Exports: chinaMapViewBox = '0 0 1000 760', chinaOutlinePaths, projectChinaPoint([lng, lat]).

The fixed geographic frame covers 73..136 degrees east and 18..54 degrees north. All overview markers use the same function as the map. The function accepts geographic longitude/latitude values; it does not convert between WGS-84, BD-09 or other datums. The caller retains the original datum label and may position regional origins approximately in this nationwide overview. These schematic positions must not be reused as precise navigation, entrance or engine-computation coordinates.

    scale = 900 / (63 * cos(35 degrees))
    top = (760 - 36 * scale) / 2
    x = 50 + (lng - 73) * cos(35 degrees) * scale
    y = top + (54 - lat) * scale

Coordinates are not clamped. X points right and Y points down. The existing WGS-84 Shanghai origin [121.505,31.333] maps to [742.9285714285713, 461.3907857964245].

## Shape preservation and islands

All 34 features and 177 source polygons are retained in their original polygon/ring sequence. UTF8 delta coordinates were decoded at the source's 1/1024-degree precision, projected, and serialized to three SVG decimal places. No union, topology repair, simplification or small-island filtering is applied. Generalized self-intersections and degenerate tiny rings remain as supplied. Render all paths using one fill and stroke:none so no province-border stroke is drawn.

Mainland, Hainan, Taiwan and all offshore polygons in this source remain in their source geographic positions. The actual extent is [73.5029296875, 18.14453125, 135.0927734375, 53.564453125] (west, south, east, north). This particular upstream source has no geometry below 18 degrees north and no South China Sea inset. No additional islands or inset were invented. Any future inset requires separately sourced geometry and a clear inset label.

## Production scope

Only independent content-production operations downloaded, decoded and projected source material. No application import, tests/builds, browser, or rendered UI validation was performed. The module requires no online map service or npm dependency at runtime.
