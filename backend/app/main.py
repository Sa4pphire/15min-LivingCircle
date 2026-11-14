from pathlib import Path
import asyncio
from collections.abc import Awaitable, Callable
from collections import OrderedDict
from contextlib import asynccontextmanager
from functools import partial
import math
import sqlite3
import json
import logging
from time import perf_counter
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from .analysis_scheduler import AnalysisScheduler, ScheduledAnalysis
from .analysis_errors import analysis_error_code
from .agent_api import router as agent_router
from .agent_config import AgentConfig
from .agent_runtime import AgentError, AgentRuntime
from .agent_navigation import AgentNavigation
from .navigation import NavigationService
from .navigation_api import router as navigation_router
from .agent_tools import ToolError
from .engine import (EngineBusy, EngineError, check_engine, engine_wait_scope,
                     get_engine_runtime, run_engine)
from .fixed_graph import FixedGraphContext, load_fixed_graph_context
from .local_experiment import (build_local_experiment_result,
                               load_local_experiment_request)
from .network import UnsupportedAreaError, build_analysis_result
from .graph_limits import GraphLimitExceeded
from .spatial_context import load_spatial_analysis_context
from .spatial_requests import prepare_spatial_request, complete_spatial_payload
from .pois import CATEGORIES, PoiService, add_poi_result, enrich_engine_pois
from .poi_routes import PoiRouteStore, RouteUnavailable
from .sampled_poi_routes import route_sampled_poi
from .service_coverage import collect_service_coverage
from .baidu.client import BaiduClient
from .sampled_service import run_sampled_analysis as build_sampled_result
from .baidu.errors import BaiduApiError
from .schemas import (
    AnalysisAccepted,
    AnalysisRequest,
    AnalysisState,
    CenterPoint,
    HealthResponse,
    LocalExperimentRequest,
    PoiSearchRequest,
    PoiRouteRequest,
    Progress,
)
from .settings import settings
from .shutdown import shutdown_services
from .region_package import load_region, list_display_regions, validate_region_center
from .region_storage import initialize_region_storage, close_region_storage
from .region_access import resolve_region, viewport_pois, RegionVersionUnavailable
from .mysql_regions import RegionStoreError
from .cache import ProviderCacheUnavailable

analysis_logger = logging.getLogger("livingcircle.analysis")
analysis_logger.setLevel(logging.INFO)
analysis_logger.propagate = False

if not analysis_logger.handlers:
    analysis_logger.addHandler(logging.StreamHandler())


_fixed_graph_context: FixedGraphContext | None = None


@asynccontextmanager
async def lifespan(application: FastAPI):
    global _sampled_task_semaphore, _coverage_gate, _fixed_graph_context
    # A contended semaphore belongs to its event loop, just like the scheduler.
    _sampled_task_semaphore = asyncio.Semaphore(1)
    _coverage_gate = asyncio.Semaphore(1)
    _coverage_cache.clear()
    engine_runtime = get_engine_runtime(restart=True)
    application.state.engine_runtime = engine_runtime
    scheduler = AnalysisScheduler(workers=2, pending_limit=8,
                                  forget_context=_poi_routes.forget)
    application.state.analysis_scheduler = scheduler
    agent_runtime = None
    navigation_service = NavigationService(
        fixed_selector=lambda identity, version: _select_fixed_graph(identity, None, version))
    application.state.navigation_service = navigation_service
    try:
        # Pin release headers once; SQL chunks/assets are read on demand.
        await _prepare_analysis_input(initialize_region_storage)
        if settings.cpp_engine_graph_artifact is not None:
            _fixed_graph_context = await _prepare_analysis_input(partial(
                load_fixed_graph_context, settings.cpp_engine_graph_artifact,
                settings.cpp_engine_graph_id, settings.cpp_engine_graph_context))
            # Fixed serving starts only after both sides report the selected
            # identity. Every ComputeOnGraph reply is checked again by transport.
            engine_health = await engine_runtime.check_engine()
            if engine_health.status != "ok":
                raise EngineError(engine_health.detail or "固定图 RPC 服务尚未准备好",
                                  code="ENGINE_CONFIGURATION_ERROR")
        await scheduler.start()
        agent_runtime = AgentRuntime(AgentConfig.from_env(), _resolve_agent_context, _route_agent_poi,
                                     navigation=AgentNavigation(), poi_routes=_poi_routes)
        application.state.agent_runtime = agent_runtime
        yield
    finally:
        # Stop all admissions together, before the first await. Agent cleanup
        # must not postpone the existing shared five-second drain deadline.
        scheduler.stop_accepting()
        engine_runtime.begin_drain()
        navigation_service.closed = True
        if agent_runtime is not None:
            agent_runtime.closed = True

        async def cleanup():
            global _fixed_graph_context
            operations = [shutdown_services(scheduler, engine_runtime), navigation_service.close()]
            if agent_runtime is not None:
                operations.append(agent_runtime.close())
            try:
                results = await asyncio.gather(*operations, return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
            finally:
                # Requests/routes are settled before releasing their shared
                # context. Persisted public reports do not own graph internals.
                _poi_routes.contexts.clear()
                _fixed_graph_context = None
                close_region_storage()

        owner = asyncio.create_task(cleanup(), name='application-agent-shutdown')
        cancelled = False
        while not owner.done():
            try:
                await asyncio.shield(owner)
            except asyncio.CancelledError:
                if owner.cancelled():
                    raise
                cancelled = True
        owner.result()
        if cancelled:
            raise asyncio.CancelledError


app = FastAPI(
    title="15-Minute Life Circle API",
    version="0.1.0",
    description="Competition demo API for walkability and facility coverage analysis.",
    lifespan=lifespan,
)
if settings.network_editor_enabled:
    from .network_editor import router as network_editor_router
    app.include_router(network_editor_router)
app.include_router(agent_router)
app.include_router(navigation_router)


@app.get("/api/v1/capabilities")
async def runtime_capabilities() -> JSONResponse:
    # Publish only UI capabilities, never configuration or credentials.
    editable = settings.network_editor_enabled
    if editable:
        try:
            editable = await asyncio.to_thread(lambda: not load_region(verify_chunks=False).is_chunked)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise HTTPException(503, detail={"message": f"区域包无法加载：{exc}"}) from exc
    return JSONResponse({"networkEditor": editable},
                        headers={"Cache-Control": "no-store"})


@app.exception_handler(EngineBusy)
async def engine_busy_response(_request: Request, exc: EngineBusy) -> JSONResponse:
    return JSONResponse(status_code=503,
                        content={"detail": {"code": "ENGINE_BUSY", "message": str(exc)}},
                        headers={"Retry-After": "1"})


@app.exception_handler(GraphLimitExceeded)
async def graph_input_limit_response(_request: Request, exc: GraphLimitExceeded) -> JSONResponse:
    return JSONResponse(status_code=422,
                        content={"detail": {"code": exc.code, "message": str(exc)}})


@app.get("/api/v1/region")
async def active_region() -> dict:
    try:
        return await asyncio.to_thread(lambda: load_region(verify_chunks=False).public_metadata())
    except RegionStoreError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(503, detail={"message": f"区域包无法加载：{exc}"}) from exc


@app.get("/api/v1/region/assets/{asset}")
async def region_asset(asset: str) -> Response:
    if asset not in ("context", "alignment", "pois"):
        raise HTTPException(404, detail="Unknown region asset")
    try:
        return await asyncio.to_thread(lambda: _asset_response(load_region(verify_chunks=False), asset))
    except RegionStoreError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(503, detail={"message": f"区域资源无法加载：{exc}"}) from exc


@app.get('/api/v1/regions')
async def display_regions() -> dict:
    return await asyncio.to_thread(list_display_regions)


def _display_region(identity: str, version: str | None = None):
    try:
        return resolve_region(identity, version)
    except (RegionStoreError, RegionVersionUnavailable):
        raise
    except FileNotFoundError as exc:
        raise HTTPException(404, detail={'code': 'REGION_NOT_FOUND', 'message': '区域包不存在，请刷新列表。'}) from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(422, detail={'code': 'INVALID_REGION_PACKAGE', 'message': f'区域包无法加载：{exc}'}) from exc


@app.get('/api/v1/regions/{region_id}')
async def display_region_metadata(region_id: str) -> dict:
    try:
        return await asyncio.to_thread(lambda: _display_region(region_id).public_metadata(
            asset_base=f'/api/v1/regions/{region_id}/assets'))
    except RegionStoreError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(422, detail={'code': 'INVALID_REGION_PACKAGE', 'message': str(exc)}) from exc


@app.get('/api/v1/regions/{region_id}/assets/{asset}')
async def display_region_asset(region_id: str, asset: str) -> Response:
    if asset not in ('context', 'alignment', 'pois'):
        raise HTTPException(404, detail='Unknown region asset')
    return await asyncio.to_thread(lambda: _asset_response(_display_region(region_id), asset))


def _asset_response(region, asset, *, immutable=False):
    if asset not in ('context', 'alignment', 'pois') or asset not in region.manifest['files']:
        raise HTTPException(404, detail='Unknown region asset')
    content = region.read_asset(asset)
    checksum = region.manifest['sha256'][asset]
    return Response(content, media_type='application/json', headers={
        'ETag': f'"{checksum}"',
        'Cache-Control': 'public, max-age=31536000, immutable' if immutable else 'no-cache'})


@app.exception_handler(RegionStoreError)
@app.exception_handler(ProviderCacheUnavailable)
async def region_store_error(_request, _exc):
    return JSONResponse(status_code=503, content={'detail': {
        'code': 'STORAGE_UNAVAILABLE', 'message': '区域数据库或共享缓存暂时不可用，请稍后重试。'}})


@app.exception_handler(RegionVersionUnavailable)
async def region_version_error(_request, exc):
    return JSONResponse(status_code=409, content={'detail': {
        'code': 'REGION_VERSION_UNAVAILABLE', 'message': str(exc)}})


@app.get('/api/v1/regions/{region_id}/versions/{version}/assets/{asset}')
async def versioned_region_asset(region_id: str, version: str, asset: str):
    return await asyncio.to_thread(lambda: _asset_response(
        _display_region(region_id, version), asset, immutable=True))


@app.get('/api/v1/regions/{region_id}/pois')
async def query_region_pois(region_id: str, bbox: str,
                           coordType: str = 'localMeters', maxRank: int = Query(3, ge=1, le=3),
                           categories: str = '', limit: int = Query(500, ge=1, le=1000),
                           cursor: str | None = None):
    return await _query_region_pois(region_id, None, bbox, coordType, maxRank, categories, limit, cursor)


@app.get('/api/v1/regions/{region_id}/versions/{version}/pois')
async def query_versioned_region_pois(region_id: str, version: str, bbox: str,
                                     coordType: str = 'localMeters', maxRank: int = Query(3, ge=1, le=3),
                                     categories: str = '', limit: int = Query(500, ge=1, le=1000),
                                     cursor: str | None = None):
    return await _query_region_pois(region_id, version, bbox, coordType, maxRank, categories, limit, cursor)


async def _query_region_pois(region_id, version, bbox, coordType, maxRank, categories, limit, cursor):
    if coordType != 'localMeters':
        raise HTTPException(422, detail={'code': 'INVALID_POI_QUERY', 'message': '视口范围须使用区域本地米制坐标。'})
    try:
        bounds = [float(value) for value in bbox.split(',')]
        keys = tuple(dict.fromkeys(value for value in categories.split(',') if value))
        return await asyncio.to_thread(lambda: viewport_pois(_display_region(region_id, version), bounds,
            max_rank=maxRank, categories=keys, limit=limit, cursor=cursor))
    except (RegionStoreError, RegionVersionUnavailable):
        raise
    except ValueError as exc:
        raise HTTPException(422, detail={'code': 'INVALID_POI_QUERY', 'message': str(exc)}) from exc


def _analysis_region(identity: str | None, version: str | None = None):
    if identity is None:
        if settings.region_storage_backend == 'file' and version is None:
            return None
        identity = settings.region_id
    region = _display_region(identity, version)
    if not region.public_metadata()['edgeCount']:
        raise HTTPException(422, detail={'code': 'REGION_NOT_READY', 'message': '该区域尚无路网，请先在编辑器中保存步行通道。'})
    return region

_analyses: dict[str, AnalysisState] = {}
_sampled_analyses: dict[str, AnalysisState] = {}
_local_experiments: dict[str, AnalysisState] = {}
_poi_routes = PoiRouteStore()
_sampled_task_semaphore = asyncio.Semaphore(1)


def _resolve_agent_context(context: dict) -> dict:
    """Resolve browser references against completed server-owned analysis data."""
    store = _sampled_analyses if context['mode'] == 'real' else _analyses
    state = store.get(context['analysisId'])
    if state is None:
        raise AgentError('ROUTE_CONTEXT_EXPIRED', '当前分析已过期，请重新计算生活圈后开始新对话。')
    if state.status != 'completed':
        raise AgentError('ANALYSIS_NOT_READY', '请先等待当前生活圈分析完成。')
    if not isinstance(state.result, dict):
        raise AgentError('ROUTE_CONTEXT_EXPIRED', '当前分析结果不可用，请重新计算生活圈。')
    report = state.result
    region_id = report.get('regionId') or report.get('metadata', {}).get('regionId') or settings.region_id
    actual_mode = ('real' if report.get('sourceMode') == 'baidu-sampled'
                   else 'synthetic' if report.get('metadata', {}).get('networkSource') == 'synthetic' else None)
    if (region_id != context['regionId'] or actual_mode != context['mode']
            or state.resultRevision != context['resultRevision']):
        raise AgentError('AGENT_CONTEXT_CHANGED', '区域、计算模式或分析版本已变化，请重新打开当前结果并开始新对话。')
    if context['mode'] == 'synthetic':
        route_context = _poi_routes.contexts.get(context['analysisId'])
        if route_context is None:
            raise AgentError('ROUTE_CONTEXT_EXPIRED', '当前分析的路线信息已过期，请重新计算生活圈。')
        origin = route_context[0].get('originMeters', {})
        # A private same-coordinate origin is only used for query ordering.
        return {**report, '_agentOriginMeters': [origin.get('xMeters'), origin.get('yMeters')]}
    return report


async def _route_agent_poi(context: dict, poi_id: str) -> dict:
    report = _resolve_agent_context(context)
    try:
        if context['mode'] == 'synthetic':
            return await _poi_routes.route(context['analysisId'], poi_id)
        client = BaiduClient(cache_enabled=True)
        try:
            return await route_sampled_poi(client, context['analysisId'], poi_id, report)
        finally:
            await client.aclose()
    except RouteUnavailable as exc:
        raise ToolError(exc.code, str(exc)) from exc
    except EngineBusy as exc:
        raise ToolError('ENGINE_BUSY', '路线计算服务较忙，当前设施未完成比较。') from exc
    except (EngineError, BaiduApiError, OSError, sqlite3.Error, TimeoutError, ValueError, KeyError, TypeError) as exc:
        raise ToolError('POI_ROUTE_UNAVAILABLE', '未能取得当前设施的有效路线；未据此判断它不存在或不可达。') from exc


@app.get("/api/v1/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    engine = await check_engine()
    return HealthResponse(
        status="ok" if engine.status == "ok" else "degraded",
        environment=settings.app_env,
        baiduServerAkConfigured=bool(settings.baidu_server_ak),
        engine=engine,
    )


@app.get("/api/v1/presets")
async def presets() -> dict:
    region = await asyncio.to_thread(lambda: load_region(verify_chunks=False).public_metadata())
    return {
        "items": [
            {
                "id": region['id'],
                "name": region['name'],
                "query": region['name'],
                "center": None,
            }
        ]
    }


async def _run_analysis(analysis_id: str, engine_input: dict,
                        network_meta: dict, center: CenterPoint | None = None,
                        include_pois: bool = False, refresh_pois: bool = False) -> None:
    analysis = _analyses[analysis_id]
    analysis.status = "running"
    analysis.progress = Progress(stage="walking-graph", percent=30)
    started = perf_counter()

    async def compute(payload: dict) -> dict:
        # Carry the identity selected during preparation through every stage;
        # never attach today's configured ID to an independently loaded graph.
        region_ref = network_meta.get('_routingRegionRef')
        if region_ref is not None:
            return await run_engine(payload, region_ref=region_ref)
        graph_id = network_meta.get("graphId")
        if graph_id is not None:
            return await run_engine(payload, graph_id=graph_id)
        return await run_engine(payload)

    def record_engine(prefix: str, result: dict, elapsed: float) -> None:
        analysis.timingsMs[prefix] = round(elapsed * 1000, 3)
        for name, value in result.get("diagnostics", {}).get("timingsMs", {}).items():
            analysis.timingsMs[f"{prefix}.{name}"] = round(value, 3)
        invocation = result.get("diagnostics", {}).get("invocation", {})
        if "permitWaitMs" in invocation:
            analysis.timingsMs[f"{prefix}.permitWait"] = invocation["permitWaitMs"]

    def publish(result: dict, metadata: dict, geometry_revision: int = 1) -> None:
        before = perf_counter()
        previous = analysis.result
        display_report = previous if (previous is not None and
            previous.get("metadata", {}).get("geometryRevision") == geometry_revision and
            previous.get("metadata", {}).get("boundarySmoothing", {}).get("mode") == "unconstrained" and
            "displayIsochrone" in previous) else None
        report = add_poi_result(build_analysis_result(
            result, metadata, display_report=display_report), result, metadata)
        if metadata.get('regionId'):
            report['metadata']['regionId'] = metadata['regionId']
        if metadata.get('packageVersionId'):
            report['metadata']['packageVersionId'] = metadata['packageVersionId']
        for key in ('readModelVersion', 'routingModelVersion', 'storageBackend'):
            if metadata.get(key) is not None:
                report['metadata'][key] = metadata[key]
        if metadata.get('graphId'):
            report['metadata']['graphId'] = metadata['graphId']
        report['metadata']['engineInputMode'] = metadata.get('engineInputMode', 'full_graph')
        if 'graphReadStages' in metadata:
            report['metadata']['graphReadStages'] = metadata['graphReadStages']
            report['metadata']['networkRevision'] = metadata['networkRevision']
            report['metadata']['sourceNodeCount'] = metadata['networkNodeCount']
            report['metadata']['sourceEdgeCount'] = metadata['networkEdgeCount']
        analysis.timingsMs["report"] = round((perf_counter() - before) * 1000, 3)
        report["metadata"].update({"timingsMs": dict(analysis.timingsMs),
                                  "engineBuildMode": result.get("diagnostics", {}).get("buildMode", "unknown"),
                                  "geometryRevision": geometry_revision})
        analysis.result = report
        analysis.resultRevision += 1

    try:
        before = perf_counter()
        engine_result = await compute(engine_input)
        record_engine("cpp", engine_result, perf_counter() - before)
        wants_pois = include_pois and center is not None
        pending_meta = {**network_meta, "poiRecords": [], "poi": {
            "status": "pending", "cacheOnly": not refresh_pois,
            "inventoryVerified": False, "accessVerified": False}} if wants_pois else network_meta
        publish(engine_result, pending_meta)
        analysis.timingsMs["firstResult"] = round((perf_counter() - started) * 1000, 3)
        analysis.result["metadata"]["timingsMs"] = dict(analysis.timingsMs)
        if not wants_pois:
            analysis.timingsMs["total"] = analysis.timingsMs["firstResult"]
            analysis.result["metadata"]["timingsMs"] = dict(analysis.timingsMs)
            analysis.status = "completed"
            analysis.progress = Progress(stage="completed", percent=100)
            _poi_routes.remember(analysis_id, engine_input, network_meta, analysis.result)
            return
    except (EngineError, BaiduApiError, OSError, KeyError, TypeError, ValueError) as exc:
        analysis.status = "failed"
        analysis.error = str(exc)
        analysis.errorCode = analysis_error_code(exc)
        analysis.progress = Progress(stage="failed", percent=100)
        analysis.timingsMs["total"] = round((perf_counter() - started) * 1000, 3)
        return

    # Publish geometry before doing any online/cache POI work.
    analysis.poiStatus = "pending"
    analysis.progress = Progress(stage="poi-refresh" if refresh_pois else "poi-cache", percent=70)
    await asyncio.sleep(0)
    original_facilities = engine_input.get("facilities", [])
    geometry_revision = 1
    try:
        # POI binding and facilitiesOnly promise exact times/side selection even
        # outside 900 seconds. Expand this stage explicitly, after publishing
        # the budget-scoped first result; keep the same immutable source version.
        engine_input = await asyncio.to_thread(complete_spatial_payload,
            engine_input, network_meta, reason='poi_binding_and_exact_times')
        before = perf_counter()
        await enrich_engine_pois(engine_input, network_meta, center, refresh=refresh_pois,
                                 engine_result=engine_result, cache_only=not refresh_pois)
        analysis.timingsMs["poi"] = round((perf_counter() - before) * 1000, 3)
        categories = network_meta.get("serviceCategories", [])
        incomplete_only = all(item["dataStatus"] == "incomplete" for item in categories)
        if incomplete_only:
            # Unverified online inventories cannot create confirmed gray zones.
            # Reuse the first surface and compute only new facility travel times.
            if engine_input.get("facilities", []) != original_facilities:
                analysis.progress = Progress(stage="facility-times", percent=90)
                before = perf_counter()
                facility_result = await compute({**engine_input, "facilitiesOnly": True})
                record_engine("facilityCpp", facility_result, perf_counter() - before)
                if facility_result.get("displayGeometryMeters", {}).get("coordinates"):
                    raise EngineError("当前引擎不支持设施专用计算，请重新构建 Debug 引擎",
                                      code="ENGINE_PROTOCOL_ERROR")
                engine_result = {**engine_result, "facilityTravelTimes": facility_result["facilityTravelTimes"]}
            reachable_length = sum(math.dist(a, b) for edge in engine_result["reachableEdges"]
                                   if edge.get("kind") in ("walkway", "sidewalk", "shared_way")
                                   for a, b in zip(edge["pathMeters"], edge["pathMeters"][1:]))
            engine_result = {**engine_result, "grayZones": [{
                "category": item["id"], "status": "data_insufficient", "uncoveredEdges": [],
                "displayGeometryMeters": {"type": "MultiPolygon", "coordinates": []},
                "reachableLengthMeters": reachable_length, "uncoveredLengthMeters": None,
                "uncoveredLengthRatio": None} for item in categories]}
        else:
            # Preserve full coverage semantics for any reviewed categories.
            before = perf_counter()
            engine_result = await compute(engine_input)
            record_engine("coverageCpp", engine_result, perf_counter() - before)
            geometry_revision = 2
        status = network_meta.get("poi", {}).get("status", "unavailable")
        analysis.poiStatus = status if status in ("ready", "partial", "unavailable") else "unavailable"
        publish(engine_result, network_meta, geometry_revision)
    except (EngineError, BaiduApiError, OSError, sqlite3.Error, KeyError, TypeError, ValueError) as exc:
        analysis.poiStatus = "error"
        metadata = {**network_meta, "poi": {**network_meta.get("poi", {}),
                    "status": "unavailable", "error": str(exc),
                    "errorCode": analysis_error_code(exc)}}
        analysis.result = add_poi_result(analysis.result, engine_result, metadata)
        analysis.resultRevision += 1
    finally:
        analysis.timingsMs["total"] = round((perf_counter() - started) * 1000, 3)
        analysis.result["metadata"]["timingsMs"] = dict(analysis.timingsMs)
        analysis.result["metadata"]["poiStageStatus"] = analysis.poiStatus
        _poi_routes.remember(analysis_id, engine_input, network_meta, analysis.result)
        analysis.status = "completed"
        analysis.progress = Progress(stage="completed", percent=100)

# 后台执行百度采样、IDW 插值和等时圈提取
async def _run_sampled_task(
    analysis_id: str,
    center: CenterPoint,
    region_id: str | None = None,
    package_version_id: str | None = None,
) -> None:
    analysis = _sampled_analyses[analysis_id]
    analysis.status = "running"
    analysis.progress = Progress(
        stage="coordinate-normalization",
        percent=10,
    )

    client = BaiduClient()

    try:
        analysis.progress = Progress(
            stage="route-matrix",
            percent=30,
        )

        async with _sampled_task_semaphore:
            result = await build_sampled_result(
                client,
                center,
                **({'region_id': region_id} if region_id else {}),
                **({'package_version_id': package_version_id} if package_version_id else {}),
            )

        analysis.result = result
        analysis.status = "completed"
        analysis.progress = Progress(
            stage="completed",
            percent=100,
        )
    except (
        BaiduApiError,
        OSError,
        TypeError,
        ValueError,
    ) as exc:
        analysis.status = "failed"
        analysis.error = str(exc)
        analysis.errorCode = analysis_error_code(exc)
        analysis.progress = Progress(
            stage="failed",
            percent=100,
        )
    finally:
        await client.aclose()


async def _run_local_experiment(experiment_id: str, engine_input: dict,
                                network_meta: dict, center: CenterPoint | None = None,
                                include_pois: bool = False, refresh_pois: bool = False) -> None:
    experiment = _local_experiments[experiment_id]
    experiment.status = "running"
    experiment.progress = Progress(stage="local-walking-graph", percent=30)
    try:
        engine_result = await run_engine(engine_input)
        if include_pois and center is not None:
            experiment.progress = Progress(stage="cached-baidu-pois", percent=35)
            await enrich_engine_pois(engine_input, network_meta, center, refresh=refresh_pois,
                                     engine_result=engine_result)
            experiment.progress = Progress(stage="local-walking-graph", percent=45)
            engine_result = await run_engine(engine_input)
        experiment.result = add_poi_result(build_local_experiment_result(engine_result, network_meta),
                                          engine_result, network_meta)
        for key in ('regionId', 'packageVersionId', 'readModelVersion', 'storageBackend', 'graphReadStages'):
            if network_meta.get(key) is not None:
                experiment.result['metadata'][key] = network_meta[key]
        experiment.status = "completed"
        experiment.progress = Progress(stage="completed", percent=100)
    except (EngineError, BaiduApiError, OSError, KeyError, TypeError, ValueError) as exc:
        experiment.status = "failed"
        experiment.error = str(exc)
        experiment.errorCode = analysis_error_code(exc)
        experiment.progress = Progress(stage="failed", percent=100)


def _load_analysis_input(request: AnalysisRequest, network_path: Path | None):
    """Only file/input preparation runs in the thread pool, not admission/state."""
    if settings.cpp_engine_paged_sql:
        from .paged_context import load_paged_context, prepare_paged_request
        context = load_paged_context(request.regionId, request.packageVersionId)
        payload, metadata = prepare_paged_request(context, request.center, request.originEdgeId)
        return payload, metadata, request.center, request.includePois, request.refreshPois
    fixed = _select_fixed_graph(request.regionId, network_path, request.packageVersionId)
    if fixed is not None:
        engine_input, network_meta = fixed.prepare_request(request.center, request.originEdgeId)
        return (engine_input, network_meta, request.center,
                request.includePois, request.refreshPois)
    try:
        context = load_spatial_analysis_context(request.regionId, network_path, request.packageVersionId)
        engine_input, network_meta = prepare_spatial_request(context, request.center, request.originEdgeId)
    except (RegionStoreError, RegionVersionUnavailable, GraphLimitExceeded):
        raise
    except FileNotFoundError as exc:
        if request.regionId is not None:
            raise HTTPException(404, detail={'code': 'REGION_NOT_FOUND', 'message': '区域包不存在，请刷新列表。'}) from exc
        raise UnsupportedAreaError(f'步行路网文件不可用：{exc}') from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise UnsupportedAreaError(f'步行路网文件无效：{exc}') from exc
    return (engine_input, network_meta, request.center,
            request.includePois, request.refreshPois)


def _select_fixed_graph(region_id: str | None, network_path: Path | None,
                        package_version_id: str | None = None) -> FixedGraphContext | None:
    """Select before reading editable files, following existing region precedence.

    An explicit region chooses its graph for either analysis endpoint. Without
    one, SQL chooses REGION_ID; file mode preserves the real/synthetic endpoints.
    Other regions and local experiments continue their explicit complete input.
    """
    fixed = _fixed_graph_context
    if fixed is None:
        return None
    # Older exports may lack a package version. A pinned request must instead
    # read its own snapshot; Compute still accepts ordinary graph input on gRPC.
    if package_version_id is not None and fixed._metadata.get('packageVersionId') != package_version_id:
        return None
    if region_id is not None:
        return fixed if region_id == fixed.region_id else None
    if settings.region_id != fixed.region_id:
        return None
    if settings.region_storage_backend == "mysql":
        return fixed
    synthetic_endpoint = network_path is not None
    if synthetic_endpoint and network_path.resolve() != settings.synthetic_network_path.resolve():
        return None
    return fixed if fixed.synthetic == synthetic_endpoint else None


def _load_sampled_input(request: AnalysisRequest):
    region = _analysis_region(request.regionId or settings.region_id, request.packageVersionId)
    try:
        validate_region_center(request.center, region)
    except RegionStoreError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise UnsupportedAreaError(str(exc)) from exc
    version = region.storage_version if region.storage_backend == 'mysql' else region.data_version
    return request.center, region.manifest['id'], version


def _load_local_experiment_input(request: LocalExperimentRequest,
                                 network_path: Path | None):
    if settings.cpp_engine_paged_sql:
        raise UnsupportedAreaError('局部边界实验暂不支持 SQL 分页模式，请使用独立的文件模式实例。')
    region = load_region() if settings.region_storage_backend == 'mysql' else None
    engine_input, network_meta = load_local_experiment_request(
        request.center, request.originEdgeId, network_path=network_path, region=region)
    if region is not None:
        network_meta['regionId'] = region.manifest['id']
        network_meta['packageVersionId'] = region.storage_version
    return (engine_input, network_meta, request.center,
            request.includePois, request.refreshPois)


async def _prepare_analysis_input(prepare: Callable[[], Any]):
    preparation = asyncio.create_task(asyncio.to_thread(prepare))
    try:
        return await asyncio.shield(preparation)
    except asyncio.CancelledError:
        # Cancelling to_thread's await does not stop its underlying thread.
        # Keep the pending reservation until the actual preparation has ended.
        while not preparation.done():
            try:
                await asyncio.shield(preparation)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not preparation.cancelled():
            preparation.exception()  # Retrieve any exception; cancellation stays authoritative.
        raise


def _analysis_busy() -> HTTPException:
    return HTTPException(503, detail={"code": "ANALYSIS_BUSY", "message": "分析任务已满或服务正在关闭，请稍后重试"},
                         headers={"Retry-After": "1"})


async def _run_scheduled_analysis(execute: Callable[..., Awaitable[None]],
                                   analysis_id: str, *prepared) -> None:
    # Keep the admitted identity across all stages, including shutdown drain.
    # Direct HTTP computations keep the adapter's default fast-fail policy.
    with engine_wait_scope(wait_timeout=5.0):
        await execute(analysis_id, *prepared)


async def _submit_analysis(store: dict[str, AnalysisState],
                           prepare: Callable[[], tuple],
                           execute: Callable[..., Awaitable[None]]) -> AnalysisAccepted:
    """Share admission/rollback while each analysis keeps its inputs and state store."""
    scheduler: AnalysisScheduler | None = getattr(app.state, "analysis_scheduler", None)
    reservation = scheduler.reserve() if scheduler is not None else None
    if reservation is None:
        analysis_logger.info(json.dumps({"event": "analysis.rejected", "reason": "busy"}))
        raise _analysis_busy()
    assert scheduler is not None

    started = perf_counter()
    analysis_id: str | None = None
    submitted = False
    try:
        try:
            prepared = await _prepare_analysis_input(prepare)
        except UnsupportedAreaError as exc:
            raise HTTPException(422, detail={"code": "UNSUPPORTED_AREA", "message": str(exc)}) from exc
        analysis_id = uuid4().hex
        analysis = AnalysisState(analysisId=analysis_id, status="queued",
                                 progress=Progress(stage="queued", percent=0),
                                 timingsMs={"networkLoad": round((perf_counter() - started) * 1000, 3)})
        store[analysis_id] = analysis
        job = ScheduledAnalysis(analysis, partial(_run_scheduled_analysis, execute,
                                                 analysis_id, *prepared), store=store)
        submitted = scheduler.submit(reservation, job)
        if not submitted:
            raise _analysis_busy()
        analysis_logger.info(json.dumps({"event": "analysis.accepted", "analysisId": analysis_id,
                                         "status": "queued", "networkLoadMs": analysis.timingsMs["networkLoad"]},
                                        ensure_ascii=False))
        return AnalysisAccepted(analysisId=analysis_id, status="queued")
    finally:
        if not submitted:
            if analysis_id is not None:
                store.pop(analysis_id, None)
            scheduler.release(reservation)


async def _queue_analysis(request: AnalysisRequest,
                          network_path: Path | None = None) -> AnalysisAccepted:
    return await _submit_analysis(
        _analyses, partial(_load_analysis_input, request, network_path), _run_analysis)


async def _queue_local_experiment(request: LocalExperimentRequest,
                                  network_path: Path | None = None) -> AnalysisAccepted:
    return await _submit_analysis(
        _local_experiments, partial(_load_local_experiment_input, request, network_path),
        _run_local_experiment)


@app.post("/api/v1/analyses", status_code=202, response_model=AnalysisAccepted)
async def create_analysis(request: AnalysisRequest) -> AnalysisAccepted:
    return await _queue_analysis(request)

@app.post(
    "/api/v1/sampled-analyses",
    status_code=202,
    response_model=AnalysisAccepted,
)
async def create_sampled_analysis(request: AnalysisRequest) -> AnalysisAccepted:
    return await _submit_analysis(
        _sampled_analyses, partial(_load_sampled_input, request), _run_sampled_task)


@app.post("/api/v1/synthetic-analyses", status_code=202,
          response_model=AnalysisAccepted)
async def create_synthetic_analysis(request: AnalysisRequest) -> AnalysisAccepted:
    """Run the clearly labelled synthetic fixture, independent of the real network setting."""
    return await _queue_analysis(request, settings.synthetic_network_path)


@app.post("/api/v1/local-experiments", status_code=202,
          response_model=AnalysisAccepted)
async def create_local_experiment(request: LocalExperimentRequest) -> AnalysisAccepted:
    """Use the existing synthetic graph by default, without inventing facility data."""
    return await _queue_local_experiment(request)


@app.post("/api/v1/pois/search")
async def search_pois(request: PoiSearchRequest) -> dict:
    """Cached POI discovery only, without asserting entrances or walkability."""
    try:
        region = await asyncio.to_thread(resolve_region, request.regionId, request.packageVersionId)
        service = PoiService(region=region)
    except (RegionStoreError, RegionVersionUnavailable):
        raise
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail={"code": "POI_CACHE_UNAVAILABLE",
                            "message": "POI 缓存不可用，未调用百度接口，请检查缓存目录权限。"}) from exc
    try:
        items, metadata = await service.search(request.center, request.radiusMeters,
                                               request.categories, refresh=request.refresh)
        version = region.storage_version if region.storage_backend == 'mysql' else region.data_version
        return {"items": items, "metadata": {**metadata, 'packageVersionId': version},
                "categoryLabels": {key: CATEGORIES[key]["label"] for key in request.categories}}
    except (RegionStoreError, ProviderCacheUnavailable):
        raise
    except ValueError as exc:
        raise HTTPException(422, detail={'code': 'INVALID_POI_QUERY', 'message': str(exc)}) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, detail={'code': 'POI_CACHE_UNAVAILABLE',
            'message': '地点数据暂时无法读取，请检查区域包和缓存目录。'}) from exc
    finally:
        await service.client.aclose()


@app.post("/api/v1/analyses/{analysis_id}/poi-route")
async def route_analysis_poi(analysis_id: str, request: PoiRouteRequest) -> dict:
    try:
        return await _poi_routes.route(analysis_id, request.poiId)
    except RouteUnavailable as exc:
        raise HTTPException(status_code=409 if exc.code == "ROUTE_CONTEXT_EXPIRED" else 404,
                            detail={"code": exc.code, "message": str(exc)}) from exc
    except (EngineBusy, GraphLimitExceeded):
        raise
    except (EngineError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=503,
                            detail={"code": "POI_ROUTE_ENGINE_ERROR", "message": str(exc)}) from exc


@app.post('/api/v1/sampled-analyses/{analysis_id}/poi-route')
async def route_sampled_analysis_poi(analysis_id: str, request: PoiRouteRequest) -> dict:
    state = _sampled_analyses.get(analysis_id)
    if state is None:
        raise HTTPException(409, detail={'code': 'ROUTE_CONTEXT_EXPIRED',
                                        'message': '该分析不存在或已过期，请重新计算真实区域分析。'})
    if state.status != 'completed':
        raise HTTPException(409, detail={'code': 'ANALYSIS_NOT_READY', 'message': '请等待真实区域分析完成后再规划路线。'})
    if state.result is None:
        raise HTTPException(409, detail={'code': 'ROUTE_CONTEXT_EXPIRED', 'message': '当前分析结果不可用，请重新计算。'})
    client = BaiduClient(cache_enabled=True)
    try:
        return await route_sampled_poi(client, analysis_id, request.poiId, state.result)
    except RouteUnavailable as exc:
        raise HTTPException(409 if exc.code == 'ROUTE_CONTEXT_EXPIRED' else 404,
                            detail={'code': exc.code, 'message': str(exc)}) from exc
    except (BaiduApiError, OSError, sqlite3.Error, TimeoutError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(503, detail={'code': 'BAIDU_ROUTE_UNAVAILABLE', 'message': str(exc)}) from exc
    finally:
        await client.aclose()


# Bounded cache is separate from published reports/revisions and POI browsing.
_coverage_cache = OrderedDict()
_coverage_gate = asyncio.Semaphore(1)


async def _service_coverage(store, mode, analysis_id, revision, online):
    state = store.get(analysis_id)
    if state is None or state.result is None:
        raise HTTPException(409, detail={'message': '分析已过期，请重新计算步行范围。'})
    if state.status != 'completed' or state.resultRevision != revision:
        raise HTTPException(409, detail={'message': '分析尚未完成或已更新，请等待最新结果。'})
    report = state.result
    key = (mode, analysis_id, revision)
    async with _coverage_gate:
        if not online and key in _coverage_cache:
            _coverage_cache.move_to_end(key)
            return _coverage_cache[key]
        client = BaiduClient(cache_enabled=True)
        try:
            result = await collect_service_coverage(client, report, online=online)
        except (BaiduApiError, OSError, sqlite3.Error, TimeoutError, ValueError, KeyError) as exc:
            raise HTTPException(503, detail={'message': '服务覆盖数据暂不可用：' + str(exc)}) from exc
        finally:
            await client.aclose()
        result.update(analysisId=analysis_id, resultRevision=revision)
        _coverage_cache[key] = result
        _coverage_cache.move_to_end(key)
        while len(_coverage_cache) > 16:
            _coverage_cache.popitem(last=False)
        return result


@app.post('/api/v1/analyses/{analysis_id}/service-coverage')
async def cpp_service_coverage(analysis_id: str, revision: int = Query(ge=0), online: bool = False):
    return await _service_coverage(_analyses, 'synthetic', analysis_id, revision, online)


@app.post('/api/v1/sampled-analyses/{analysis_id}/service-coverage')
async def sampled_service_coverage(analysis_id: str, revision: int = Query(ge=0), online: bool = False):
    return await _service_coverage(_sampled_analyses, 'real', analysis_id, revision, online)


@app.get("/api/v1/local-experiments/{experiment_id}", response_model=AnalysisState)
async def get_local_experiment(experiment_id: str) -> AnalysisState:
    experiment = _local_experiments.get(experiment_id)
    if experiment is None:
        raise HTTPException(status_code=404, detail="local experiment not found")
    return experiment


@app.get("/api/v1/analyses/{analysis_id}", response_model=AnalysisState)
async def get_analysis(analysis_id: str, afterRevision: int | None = Query(default=None, ge=0)) -> AnalysisState:
    analysis = _analyses.get(analysis_id)
    if analysis is None:
        raise HTTPException(status_code=404, detail="analysis not found")
    if afterRevision is not None and analysis.resultRevision <= afterRevision:
        # Polling stage changes must not repeatedly encode the full map/POIs.
        return analysis.model_copy(update={"result": None})
    return analysis

@app.get(
    "/api/v1/sampled-analyses/{analysis_id}",
    response_model=AnalysisState,
)
async def get_sampled_analysis(
    analysis_id: str,
) -> AnalysisState:
    analysis = _sampled_analyses.get(analysis_id)

    if analysis is None:
        raise HTTPException(
            status_code=404,
            detail="sampled analysis not found",
        )

    return analysis
