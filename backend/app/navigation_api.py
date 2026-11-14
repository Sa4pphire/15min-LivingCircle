"""Public navigation endpoints: no analysis identity and no model session."""
import sqlite3

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from .baidu.errors import BaiduApiError, BaiduAuthError, BaiduQuotaError
from .engine_errors import EngineError
from .graph_limits import GraphLimitExceeded
from .navigation import NavigationError
from .mysql_regions import RegionStoreError
from .region_access import RegionVersionUnavailable
from .schemas import CenterPoint


router = APIRouter(prefix='/api/navigation', tags=['navigation'])


class NavigationRouteRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    regionId: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,79}$')
    regionVersion: str = Field(pattern=r'^[a-f0-9]{64}$')
    candidateId: str = Field(pattern=r'^[a-f0-9]{32}$')
    origin: CenterPoint
    originEdgeId: str | None = Field(default=None, min_length=1, max_length=255)


class NavigationPoiRouteRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    regionId: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,79}$')
    regionVersion: str = Field(pattern=r'^[a-f0-9]{64}$')
    poiUid: str = Field(min_length=1, max_length=255)
    origin: CenterPoint
    originEdgeId: str | None = Field(default=None, min_length=1, max_length=255)


async def _respond(operation):
    try:
        return await operation
    except NavigationError as exc:
        raise HTTPException(exc.status, detail={'code': exc.code, 'message': str(exc)}) from exc
    except BaiduQuotaError as exc:
        raise HTTPException(429, detail={'code': 'NAVIGATION_SEARCH_QUOTA', 'message': '百度地点搜索额度或频率已达上限，请稍后重试。'}) from exc
    except BaiduAuthError as exc:
        raise HTTPException(503, detail={'code': 'NAVIGATION_SEARCH_CONFIGURATION', 'message': '地点搜索服务未配置或未获接口授权。'}) from exc
    except (BaiduApiError, TimeoutError) as exc:
        raise HTTPException(502, detail={'code': 'NAVIGATION_SEARCH_UNAVAILABLE', 'message': '地点搜索暂时不可用，请稍后重试。'}) from exc
    except RegionVersionUnavailable as exc:
        raise HTTPException(409, detail={'code': 'NAVIGATION_REGION_CHANGED', 'message': '区域版本已更新，请重新加载区域。'}) from exc
    except GraphLimitExceeded as exc:
        raise HTTPException(422, detail={'code': exc.code, 'message': '当前完整区域图超过计算预算，未使用截断路网计算。'}) from exc
    except RegionStoreError as exc:
        raise HTTPException(503, detail={'code': 'NAVIGATION_REGION_UNAVAILABLE', 'message': '区域数据服务暂时不可用，请稍后重试。'}) from exc
    except EngineError as exc:
        if exc.code in ('QUERY_BUDGET_EXCEEDED', 'ROUTING_BUDGET_EXCEEDED'):
            raise HTTPException(422, detail={'code': exc.code,
                'message': '本次路线超过计算或读取预算，尚未完成；请缩短路线后重试。'}) from exc
        origin_errors = {
            'ORIGIN_NOT_ON_WALKWAY': '起点无法接入当前步行路网，请在道路附近重新选择。',
            'AMBIGUOUS_ORIGIN_SIDE': '起点靠近道路两侧，暂时无法确定接入侧，请在目标人行通道上重新选择。',
        }
        if exc.code in origin_errors:
            raise HTTPException(422, detail={'code': exc.code, 'message': origin_errors[exc.code]}) from exc
        raise HTTPException(503, detail={'code': exc.code, 'message': str(exc)}) from exc
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        raise HTTPException(422, detail={'code': 'NAVIGATION_DATA_UNAVAILABLE', 'message': '当前区域数据或坐标校准不可用，请重新加载区域。'}) from exc


@router.get('/places')
async def search_places(request: Request, query: str = Query(min_length=1, max_length=100),
                        regionId: str = Query(pattern=r'^[a-z0-9][a-z0-9_-]{0,79}$'),
                        regionVersion: str | None = Query(default=None, pattern=r'^[a-f0-9]{64}$')):
    query = query.strip()
    if not query:
        raise HTTPException(422, detail={'code': 'NAVIGATION_QUERY_EMPTY', 'message': '请输入目的地名称。'})
    return await _respond(request.app.state.navigation_service.search(query, regionId, regionVersion))


@router.post('/routes')
async def create_route(payload: NavigationRouteRequest, request: Request):
    return await _respond(request.app.state.navigation_service.route(payload))


@router.post('/poi-routes')
async def create_poi_route(payload: NavigationPoiRouteRequest, request: Request):
    return await _respond(request.app.state.navigation_service.route_to_poi(payload))
