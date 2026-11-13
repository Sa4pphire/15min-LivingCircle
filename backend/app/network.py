"""Load a manually annotated walking graph and convert local meter coordinates."""

import json
import math
from pathlib import Path
from typing import Any

from .boundary_smoothing import build_smoothed_display_geometry
from .schemas import CenterPoint
from .settings import settings
from .walking_types import normalize_graph

METERS_PER_DEGREE = 111_320.0


class UnsupportedAreaError(ValueError):
    pass


def _valid_xy(point: Any) -> bool:
    return (isinstance(point, list) and len(point) == 2 and
            all(not isinstance(value, bool) and isinstance(value, (int, float))
                and math.isfinite(value) for value in point))


def _contains_point(ring: list[list[float]], x: float, y: float) -> bool:
    inside = False
    for first, second in zip(ring, ring[1:]):
        ax, ay = first
        bx, by = second
        cross = (x - ax) * (by - ay) - (y - ay) * (bx - ax)
        if abs(cross) <= 1e-7 and min(ax, bx) - 1e-7 <= x <= max(ax, bx) + 1e-7 and \
                min(ay, by) - 1e-7 <= y <= max(ay, by) + 1e-7:
            return True
        if (ay > y) != (by > y) and x < (bx - ax) * (y - ay) / (by - ay) + ax:
            inside = not inside
    return inside


def _facility_entrances(facility: dict[str, Any]) -> list[dict[str, Any]]:
    if "entrances" in facility:
        return facility["entrances"]
    return [{"id": facility["id"], "accessEdgeId": facility["accessEdgeId"],
             "streetAccessPointMeters": facility["accessPointMeters"]}]


def _local_point(center: CenterPoint, origin: dict[str, float]) -> tuple[float, float]:
    latitude = float(origin["lat"])
    scale_x = METERS_PER_DEGREE * math.cos(math.radians(latitude))
    return (
        (center.lng - float(origin["lng"])) * scale_x,
        (center.lat - latitude) * METERS_PER_DEGREE,
    )


def _to_map_coordinate(point: list[float], origin: dict[str, float]) -> list[float]:
    latitude = float(origin["lat"])
    scale_x = METERS_PER_DEGREE * math.cos(math.radians(latitude))
    return [float(origin["lng"]) + point[0] / scale_x,
            latitude + point[1] / METERS_PER_DEGREE]


def build_engine_payload(network: dict[str, Any], x_meters: float, y_meters: float,
                         origin_edge_id: str | None = None) -> dict[str, Any]:
    """Build request defaults after the caller has validated its graph/context.

    Graph containers are borrowed; mutable facilities/categories must belong to
    this request. FixedGraphContext supplies independent copies of those lists.
    """
    synthetic = network.get("synthetic") is True
    payload = {
        "schemaVersion": 2,
        "originMeters": {"xMeters": x_meters, "yMeters": y_meters},
        "thresholdSeconds": 900,
        "walkingSpeedMetersPerSecond": 1.3,
        "crossingWaitSeconds": 20,
        # Only the synthetic preview may estimate an unverified straight-line
        # connector from an arbitrary point to the nearest walkable edge.
        "maxOriginSnapMeters": 900 * 1.3 if synthetic else 5,
        "allowOffNetworkOrigin": synthetic,
        "displayBufferMeters": 15,
        "displayAreaRadiusMeters": 80,
        "displayMinHoleAreaSquareMeters": 2500,
        "displayGridStepMeters": 10,
        "nodes": network["nodes"],
        "edges": network["edges"],
        "facilities": network.get("facilities", []),
        "serviceCategories": network.get("serviceCategories", []),
    }
    if origin_edge_id is not None:
        if not origin_edge_id:
            raise UnsupportedAreaError("originEdgeId 不能为空")
        payload["originEdgeId"] = origin_edge_id
    elif math.hypot(x_meters, y_meters) < 1 and network.get("originEdgeId"):
        payload["originEdgeId"] = network["originEdgeId"]
    return payload


def load_engine_request(center: CenterPoint, origin_edge_id: str | None = None,
                        network_path: Path | None = None, *,
                        allow_local_experiment: bool = False
                        ) -> tuple[dict[str, Any], dict[str, Any]]:
    path: Path = network_path if network_path is not None else settings.walking_network_path
    if not path.is_file():
        raise UnsupportedAreaError("演示区域尚未提供经核实的步行路网")
    try:
        network = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UnsupportedAreaError(f"步行路网文件无效：{exc}") from exc
    return prepare_engine_request(center, network, path, origin_edge_id,
                                  allow_local_experiment=allow_local_experiment)


def prepare_engine_request(center: CenterPoint, network: dict, path: Path | str,
                           origin_edge_id: str | None = None, *,
                           allow_local_experiment: bool = False,
                           source_info: dict | None = None
                           ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate a request-owned graph, optionally loaded from immutable chunks.

    source_info describes the whole source version, not the query window. No
    authoring-file reads are needed when its revision/bounds/counts are supplied.
    """
    try:
        network = normalize_graph(network)
        if "localExperiment" in network and not allow_local_experiment:
            raise ValueError("局部实验路网只能通过独立 local-experiments 入口加载")
        if network["schemaVersion"] != 2:
            raise ValueError("schemaVersion must be 2")
        synthetic = network.get("synthetic") is True
        coord_type = "wgs84ll" if synthetic and "originWgs84" in network else "bd09ll"
        if center.coordType != coord_type:
            raise UnsupportedAreaError(f"路网需要 {coord_type} 坐标，收到 {center.coordType}")
        origin_key = "originWgs84" if coord_type == "wgs84ll" else "originBd09"
        origin = network[origin_key]
        if (not isinstance(origin, dict) or
                any(isinstance(origin.get(key), bool) or
                    not isinstance(origin.get(key), (int, float)) or
                    not math.isfinite(origin[key]) for key in ("lng", "lat"))):
            raise ValueError(f"invalid {origin_key}")
        bounds = network["supportedCenterBoundsMeters"]
        if source_info is not None:
            bounds = source_info['boundsMeters']
        elif network.get("selectionSource") == "network-path-extent":
            from .region_package import network_bounds
            bounds = network_bounds(network)
        x_meters, y_meters = _local_point(center, origin)
        for key in ("minX", "maxX", "minY", "maxY"):
            if (isinstance(bounds[key], bool) or
                    not isinstance(bounds[key], (int, float)) or
                    not math.isfinite(bounds[key])):
                raise ValueError(f"supportedCenterBoundsMeters.{key} must be numeric")
        for key in ("nodes", "edges"):
            if not isinstance(network[key], list) or not network[key]:
                raise ValueError(f"{key} must be a non-empty list")
        if not synthetic:
            areas = network.get("publicWalkableAreasMeters")
            if not isinstance(areas, list) or not areas:
                raise ValueError("real network needs publicWalkableAreasMeters")
            for ring in areas:
                if (not isinstance(ring, list) or len(ring) < 4 or
                        ring[0] != ring[-1] or
                        any(not _valid_xy(point) for point in ring)):
                    raise ValueError("invalid public walkable area ring")
            if not any(_contains_point(ring, x_meters, y_meters) for ring in areas):
                raise UnsupportedAreaError("中心点不在已核实的公共步行空间内")
        elif network.get("selectionSource") != "network-path-extent" and "supportedCenterPolygonMeters" in network:
            ring = network["supportedCenterPolygonMeters"]
            if (not isinstance(ring, list) or len(ring) < 4 or
                    ring[0] != ring[-1] or any(not _valid_xy(point) for point in ring)):
                raise ValueError("invalid synthetic center selection polygon")
            if not _contains_point(ring, x_meters, y_meters):
                raise UnsupportedAreaError("中心点不在合成演示选区内")
        categories = network.get("serviceCategories", [])
        if (not isinstance(categories, list) or len(categories) > 10 or
                (not synthetic and not categories)):
            raise ValueError("real network needs serviceCategories")
        category_ids: set[str] = set()
        for category in categories:
            if (not isinstance(category, dict) or
                    not isinstance(category.get("id"), str) or
                    not category["id"] or category["id"] in category_ids or
                    category.get("dataStatus") not in ("reviewed_online", "incomplete")):
                raise ValueError("invalid service category")
            category_ids.add(category["id"])
        facilities = network.get("facilities", [])
        if not isinstance(facilities, list):
            raise ValueError("facilities must be a list")
        facility_ids: set[str] = set()
        for facility in facilities:
            if not isinstance(facility, dict):
                raise ValueError("facility must be an object")
            if (not isinstance(facility.get("id"), str) or not facility["id"] or
                    facility["id"] in facility_ids):
                raise ValueError("facility.id must be a non-empty string")
            facility_ids.add(facility["id"])
            if "entrances" in facility or not synthetic:
                if facility.get("category") not in category_ids:
                    raise ValueError("facility.category must name a service category")
                entrances = facility.get("entrances")
                if not isinstance(entrances, list) or not entrances:
                    raise ValueError("facility.entrances must be non-empty")
                if "accessEdgeId" in facility or "accessPointMeters" in facility:
                    raise ValueError("facility cannot mix legacy and entrance fields")
            else:
                entrances = _facility_entrances(facility)
            entrance_ids: set[str] = set()
            for entrance in entrances:
                if (not isinstance(entrance, dict) or
                        not isinstance(entrance.get("id"), str) or
                        not entrance["id"] or entrance["id"] in entrance_ids or
                        not isinstance(entrance.get("accessEdgeId"), str) or
                        not entrance["accessEdgeId"] or
                        not _valid_xy(entrance.get("streetAccessPointMeters"))):
                    raise ValueError("invalid facility entrance")
                entrance_ids.add(entrance["id"])
                if "accessPathMeters" in entrance:
                    path_points = entrance["accessPathMeters"]
                    if (not isinstance(path_points, list) or len(path_points) < 2 or
                            any(not _valid_xy(point) for point in path_points) or
                            path_points[0] != entrance["streetAccessPointMeters"]):
                        raise ValueError("invalid facility access path")
    except UnsupportedAreaError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise UnsupportedAreaError(f"步行路网文件无效：{exc}") from exc

    if not (bounds["minX"] <= x_meters <= bounds["maxX"] and
            bounds["minY"] <= y_meters <= bounds["maxY"]):
        raise UnsupportedAreaError("该中心点不在已标注的演示区域内")

    payload = build_engine_payload(
        {**network, "facilities": facilities, "serviceCategories": categories},
        x_meters, y_meters, origin_edge_id)
    metadata = {
        origin_key: origin,
        "coordType": coord_type,
        "networkSource": "synthetic" if network.get("synthetic") else "manual",
        "facilities": facilities,
        "serviceCategories": categories,
        "networkFile": Path(path).name,
        "networkNodeCount": source_info['nodeCount'] if source_info is not None else len(network["nodes"]),
        "networkEdgeCount": source_info['edgeCount'] if source_info is not None else len(network["edges"]),
        "displayGridStepMeters": payload["displayGridStepMeters"],
        "displayGeometryParameters": {
            key: payload[key] for key in (
                "thresholdSeconds", "walkingSpeedMetersPerSecond",
                "displayBufferMeters", "displayAreaRadiusMeters",
                "displayMinHoleAreaSquareMeters", "displayGridStepMeters")
        },
    }
    if network.get("selectionSource") == "network-path-extent":
        from .region_package import sha256
        metadata.update({"regionId": network.get("regionId", settings.region_id),
                         "networkRevision": source_info['revision'] if source_info is not None else sha256(path),
                         "coverageBoundsMeters": bounds,
                         "coverageStatus": "bounded-model"})
    if "localExperiment" in network:
        metadata["localExperiment"] = network["localExperiment"]
    return payload, metadata


def build_analysis_result(engine_result: dict[str, Any],
                          network_meta: dict[str, Any], *,
                          display_report: dict[str, Any] | None = None) -> dict[str, Any]:
    coord_type = network_meta.get("coordType", "bd09ll")
    origin = network_meta["originWgs84" if coord_type == "wgs84ll" else "originBd09"]
    display_geometry = engine_result.get("displayGeometryMeters")
    if display_geometry is not None:
        if (not isinstance(display_geometry, dict) or
                display_geometry.get("type") != "MultiPolygon"):
            raise ValueError("C++ 引擎展示面必须是 MultiPolygon")
        polygon_meters = display_geometry["coordinates"]
        if ("displayPolygonMeters" in engine_result and
                polygon_meters != engine_result["displayPolygonMeters"]):
            raise ValueError("C++ 引擎展示面两种表示不一致")
    else:
        polygon_meters = engine_result["displayPolygonMeters"]
    polygons = [
        [[_to_map_coordinate(point, origin) for point in ring] for ring in polygon]
        for polygon in polygon_meters
    ]
    # Keep the engine contour canonical. Smoothing is an optional display layer
    # in the same local meter frame, before either geometry is map-projected.
    grid_step = network_meta.get("displayGridStepMeters", 10)
    if display_report is not None:
        # A POI-only publication reuses the same single display geometry.
        display_feature = display_report["displayIsochrone"]
        smoothing_metadata = display_report["metadata"]["boundarySmoothing"]
    else:
        smoothing = build_smoothed_display_geometry(
            {"type": "MultiPolygon", "coordinates": polygon_meters},
            grid_step_meters=grid_step,
        )
        display_feature = {
            "type": "Feature",
            "geometry": {"type": "MultiPolygon", "coordinates": [
                [[_to_map_coordinate(point, origin) for point in ring] for ring in polygon]
                for polygon in smoothing["geometry"]["coordinates"]
            ]},
            "properties": {"approximate": True, "coordType": coord_type,
                           "displayOnly": True, "smoothingMode": "unconstrained"},
        }
        smoothing_metadata = {
            **smoothing["metadata"],
            "inputParameters": network_meta.get("displayGeometryParameters", {}),
            "reference": "raw_cpp_display_geometry",
        }
    walkways = []
    for edge in engine_result["reachableEdges"]:
        walkways.append({
            "type": "Feature",
            "geometry": {
                "type": "LineString",
                "coordinates": [_to_map_coordinate(point, origin) for point in edge["pathMeters"]],
            },
            "properties": {"edgeId": edge["edgeId"], "kind": edge["kind"],
                           "widthMeters": edge.get("widthMeters")},
        })
    warnings = list(engine_result["diagnostics"].get("warnings", []))
    if network_meta["networkSource"] == "synthetic":
        warnings.append("SYNTHETIC_NETWORK_NOT_REAL_WORLD")
    if network_meta.get("coverageStatus") == "bounded-model":
        warnings.append("NETWORK_EXTENT_LIMITS_RESULTS")
    requested_facilities = {facility["id"]: facility
                            for facility in network_meta.get("facilities", [])}
    facility_times = engine_result.get("facilityTravelTimes", [])
    if len(facility_times) != len(requested_facilities):
        raise ValueError("C++ 引擎设施耗时数量与路网标注不一致")
    facilities = []
    seen_facilities: set[str] = set()
    for timing in facility_times:
        facility_id = timing["id"]
        if facility_id not in requested_facilities or facility_id in seen_facilities:
            raise ValueError("C++ 引擎返回了未知或重复的设施 ID")
        seen_facilities.add(facility_id)
        facility = requested_facilities[facility_id]
        entrances = _facility_entrances(facility)
        best_entrance_id = timing.get("bestEntranceId")
        if best_entrance_id is not None and not isinstance(best_entrance_id, str):
            raise ValueError("C++ 引擎设施入口 ID 无效")
        selected_entrance = next(
            (entry for entry in entrances if entry["id"] == best_entrance_id), None)
        if best_entrance_id is not None and selected_entrance is None:
            raise ValueError("C++ 引擎返回了未知设施入口")
        if selected_entrance is None:
            selected_entrance = entrances[0]
        if timing["accessEdgeId"] != selected_entrance["accessEdgeId"]:
            raise ValueError("C++ 引擎返回的设施接入边不匹配")
        category = facility.get("category", "")
        if timing.get("category", category) != category:
            raise ValueError("C++ 引擎设施类别不匹配")
        reachable = timing["reachable"]
        seconds = timing["travelTimeSeconds"]
        if not isinstance(reachable, bool):
            raise ValueError("C++ 引擎设施可达状态无效")
        if (seconds is not None and
                (isinstance(seconds, bool) or
                 not isinstance(seconds, (int, float)) or
                 not math.isfinite(seconds) or seconds < 0)):
            raise ValueError("C++ 引擎设施步行耗时无效")
        if reachable and seconds is None:
            raise ValueError("可达设施必须返回步行耗时")
        if reachable and best_entrance_id is None and "entrances" in facility:
            raise ValueError("可达设施必须指出最佳入口")
        point = (selected_entrance.get("accessPathMeters") or
                 [selected_entrance["streetAccessPointMeters"]])[-1]
        facilities.append({
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": _to_map_coordinate(point, origin),
            },
            "properties": {
                "id": facility_id,
                "category": category,
                "accessEdgeId": timing["accessEdgeId"],
                "bestEntranceId": best_entrance_id,
                "reachable": reachable,
                "travelTimeSeconds": seconds,
                "name": facility.get("name", facility_id),
                "source": facility.get("source", "annotated"),
                "accessVerified": facility.get("accessVerified", True),
            },
        })
    requested_categories = {category["id"]: category
                            for category in network_meta.get("serviceCategories", [])}
    gray_zones = engine_result.get("grayZones", [])
    if len(gray_zones) != len(requested_categories):
        raise ValueError("C++ 引擎灰区类别数量与路网标注不一致")
    blind_zone_features = []
    blind_walkway_features = []
    gray_metrics = []
    seen_categories: set[str] = set()
    recommendations = []
    for zone in gray_zones:
        category = zone["category"]
        if category not in requested_categories or category in seen_categories:
            raise ValueError("C++ 引擎返回了未知或重复的灰区类别")
        seen_categories.add(category)
        status = zone["status"]
        expected_status = ("candidate" if requested_categories[category]["dataStatus"] ==
                           "reviewed_online" else "data_insufficient")
        if status != expected_status:
            raise ValueError("C++ 引擎灰区数据状态不一致")
        length = zone["uncoveredLengthMeters"]
        ratio = zone["uncoveredLengthRatio"]
        if status == "data_insufficient":
            if length is not None or ratio is not None or zone["uncoveredEdges"]:
                raise ValueError("数据不足时不能输出灰区断言")
            warnings.append(f"FACILITY_DATA_INCOMPLETE:{category}")
        elif (not isinstance(length, (int, float)) or
              not isinstance(ratio, (int, float)) or
              not math.isfinite(length) or not math.isfinite(ratio) or
              length < 0 or not 0 <= ratio <= 1):
            raise ValueError("C++ 引擎灰区指标无效")
        geometry = zone["displayGeometryMeters"]
        if not isinstance(geometry, dict) or geometry.get("type") != "MultiPolygon":
            raise ValueError("C++ 引擎灰区展示面必须是 MultiPolygon")
        for polygon in geometry["coordinates"]:
            blind_zone_features.append({
                "type": "Feature",
                "geometry": {"type": "Polygon", "coordinates": [
                    [_to_map_coordinate(point, origin) for point in ring] for ring in polygon]},
                "properties": {"category": category, "status": status,
                               "approximate": True},
            })
        for edge in zone["uncoveredEdges"]:
            blind_walkway_features.append({
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": [
                    _to_map_coordinate(point, origin) for point in edge["pathMeters"]]},
                "properties": {"category": category, "edgeId": edge["edgeId"],
                               "kind": edge["kind"], "status": status},
            })
        gray_metrics.append({"category": category, "status": status,
                             "reachableLengthMeters": zone["reachableLengthMeters"],
                             "uncoveredLengthMeters": length,
                             "uncoveredLengthRatio": ratio})
        if status == "candidate" and length > 0:
            recommendations.append(
                f"{category}：当前等时圈内存在基于在线核查数据的疑似服务灰区，"
                "建议复核入口和设施清单。")
    return {
        "isochrone": {
            "type": "Feature",
            "geometry": {"type": "MultiPolygon", "coordinates": polygons},
            "properties": {"approximate": True, "coordType": coord_type},
        },
        "displayIsochrone": display_feature,
        "reachableWalkways": {"type": "FeatureCollection", "features": walkways},
        "durationSamples": [
            {"lng": position[0], "lat": position[1], "durationSeconds": 900}
            for position in (_to_map_coordinate(point, origin)
                             for point in engine_result["frontierMeters"])
        ],
        "facilities": {"type": "FeatureCollection", "features": facilities},
        "blindZones": {"type": "FeatureCollection", "features": blind_zone_features},
        "blindZoneWalkways": {"type": "FeatureCollection",
                              "features": blind_walkway_features},
        "metrics": {
            "reachableNodeCount": engine_result["diagnostics"]["reachableNodeCount"],
            "reachableCrossingCount": engine_result["diagnostics"]["reachableCrossingCount"],
            "closedRoadFaceCount": engine_result["diagnostics"].get(
                "closedRoadFaceCount", 0),
            "roadClosureFilledCellCount": engine_result["diagnostics"].get(
                "roadClosureFilledCellCount", 0),
            "displayPolygonCount": len(polygons),
            "displayHoleCount": sum(max(0, len(polygon) - 1) for polygon in polygons),
            "facilityCount": len(facilities),
            "reachableFacilityCount": sum(
                bool(feature["properties"]["reachable"]) for feature in facilities
            ),
            "grayZonesByCategory": gray_metrics,
        },
        "recommendations": recommendations,
        "warnings": warnings,
        "metadata": {
            "schemaVersion": 1,
            "engineSchemaVersion": 2,
            "networkSource": network_meta["networkSource"],
            "coordType": coord_type,
            "isochroneApproximate": True,
            "boundarySmoothing": smoothing_metadata,
            "grayZonePolygonsApproximate": True,
            "grayZoneBasis": ("synthetic preview; no verified facility coverage"
                              if network_meta["networkSource"] == "synthetic"
                              else "15-minute network travel to online-reviewed entrances"),
            "originSnapMeters": engine_result["snapDistanceMeters"],
            "originAccessSeconds": engine_result["originAccessSeconds"],
            "snappedOrigin": _to_map_coordinate(
                engine_result["snappedOriginMeters"], origin),
        },
    }
