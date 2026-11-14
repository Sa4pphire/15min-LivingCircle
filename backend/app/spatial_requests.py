"""Budget-scoped first results, with explicit same-version full-graph expansion."""
from .network import (_local_point, build_engine_payload, prepare_engine_request,
                      UnsupportedAreaError)
from .graph_limits import ENGINE_GRAPH_LIMITS


def prepare_spatial_request(context, center, origin_edge_id=None):
    store = context.store
    header = store.header
    coord_type = 'wgs84ll' if header.get('synthetic') is True and 'originWgs84' in header else 'bd09ll'
    if center.coordType != coord_type:
        raise UnsupportedAreaError(f'路网需要 {coord_type} 坐标，收到 {center.coordType}')
    origin_key = 'originWgs84' if coord_type == 'wgs84ll' else 'originBd09'
    x, y = _local_point(center, header[origin_key])
    # Use the same request defaults as the full-input path. The budget already
    # includes origin access; do not subtract it again here or in Dijkstra.
    defaults = build_engine_payload({**header, 'nodes': [], 'edges': []}, x, y, origin_edge_id)
    full = bool(header.get('facilities'))
    if full:
        # Existing facilities expose exact times even beyond the budget.
        graph, stats = store.load_all(limits=ENGINE_GRAPH_LIMITS)
        reason = 'exact_facility_times'
    else:
        radius = defaults['walkingSpeedMetersPerSecond'] * defaults['thresholdSeconds']
        if any(item.get('dataStatus') == 'reviewed_online'
               for item in header.get('serviceCategories', [])):
            radius *= 2  # origin-to-street plus facility-to-street service budget
        # Strict shared-way snapping compares distance to the road surface.
        snap_radius = defaults['maxOriginSnapMeters']
        if not defaults['allowOffNetworkOrigin']:
            snap_radius = max(snap_radius, store.max_shared_width_meters / 2 + 3)
        radius = max(radius, snap_radius) + 1e-6
        graph, stats = store.load_bounds({'minX': x-radius, 'maxX': x+radius,
                                         'minY': y-radius, 'maxY': y+radius})
        reason = 'time_budget'
    source_bounds = header['supportedCenterBoundsMeters']
    payload, metadata = prepare_engine_request(
        center, graph, context.network_path, origin_edge_id,
        source_info={'boundsMeters': source_bounds, 'revision': store.revision,
                     'nodeCount': store.node_count, 'edgeCount': store.edge_count})
    metadata.update({'_regionReadContext': context, '_spatialGraphComplete': full,
                     'networkRevision': store.revision, 'engineInputMode': 'spatial_graph',
                     'graphReadStages': [{**stats, 'reason': reason}]})
    if context._snapshot is not None:
        metadata['readModelVersion'] = context.source_metadata['readModelVersion']
        metadata['storageBackend'] = 'mysql'
    if context.region_id is not None:
        metadata['regionId'] = context.region_id
        metadata['packageVersionId'] = context.package_version_id
    return payload, metadata


def complete_spatial_payload(payload, metadata, *, reason):
    """Expand only when exact outside-budget answers are required.

    Read immutable chunks owned by the original analysis, never the latest
    editor network. Call from a worker thread; no mutation of graph templates.
    """
    if metadata.get('_routingRegionRef') is not None:
        # The C++ view follows adjacency on demand even for exact facilities
        # and routes. No whole-graph Python expansion in this mode.
        return payload
    context = metadata.get('_regionReadContext')
    if context is None or metadata.get('_spatialGraphComplete'):
        return payload
    # Keep exact-time semantics. Reject an oversized complete graph before
    # materializing it; never turn an unread part into an unreachable result.
    graph, stats = context.store.load_all(limits=ENGINE_GRAPH_LIMITS)
    metadata['_spatialGraphComplete'] = True
    metadata['graphReadStages'] = [*metadata.get('graphReadStages', []),
                                 {**stats, 'reason': reason}]
    return {**payload, 'nodes': graph['nodes'], 'edges': graph['edges']}
