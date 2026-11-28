import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from shapely.geometry import Point, Polygon, mapping, shape

from app.blind_zone_coverage import build_blind_zone_coverage, local_geometry_to_bd09
from app.poi_categories import CATEGORIES
from app.region_pois import poi_document
from app.sampled_geometry import local_point_to_bd09
from app.service_coverage import collect_service_coverage


class CoverageTests(unittest.IsolatedAsyncioTestCase):
    origin = (121.5, 31.3)

    def report(self):
        area = Polygon([(-1400, -1400), (1400, -1400), (1400, 1400), (-1400, 1400)],
                       [[(-100, -100), (-100, 100), (100, 100), (100, -100)]])
        return {'coordinateSystem': 'bd09ll', 'isochrone': local_geometry_to_bd09(mapping(area), self.origin)}

    async def query(self, *, complete=False, records=None, stale=0):
        info = {'categories': [{'category': key, 'paginationComplete': complete, 'error': None}
                               for key in CATEGORIES], 'stalePages': stale}
        with patch('app.service_coverage.search_tiles', AsyncMock(return_value=(records or [], info))) as search:
            result = await collect_service_coverage(object(), self.report())
            self.assertTrue(search.call_args.kwargs['cache_only'])
            self.assertIs(search.call_args.args[1], CATEGORIES)
            bounds = search.call_args.kwargs['bounds']
            self.assertLess(bounds[0], shape(self.report()['isochrone']).bounds[0])
            return result

    async def test_no_observations_never_invents_red_estimate(self):
        result = await self.query()
        self.assertFalse(result['complete'])
        self.assertFalse(result['canEstimate'])
        self.assertEqual(result['estimated']['features'], [])

    async def test_incomplete_inventory_is_only_an_estimate(self):
        record = {'uid': 'hospital1', 'lng': self.origin[0], 'lat': self.origin[1],
                  'categories': ['healthcare'], 'category': 'healthcare'}
        result = await self.query(records=[record])
        self.assertTrue(result['canEstimate'])
        self.assertEqual(result['assessed']['features'], [])
        self.assertTrue(result['estimated']['features'])
        self.assertEqual(result['estimated']['properties']['assessedCategoryIds'], ['healthcare'])
        domain = shape(result['domain'])
        for feature in result['estimated']['features']:
            self.assertEqual(feature['properties']['confidence'], 'estimate')
            self.assertLess(shape(feature['geometry']).difference(domain).area, 1e-14)
            self.assertFalse(shape(feature['geometry']).contains(Point(self.origin)))

    async def test_complete_empty_queries_can_report_five_missing(self):
        result = await self.query(complete=True)
        self.assertTrue(result['complete'])
        self.assertEqual(result['assessed']['features'][0]['properties']['missingCount'], 5)
        self.assertIsNone(result['positionalAccuracyMeters'])
        self.assertFalse(result['inventoryVerified'])

    async def test_stale_queries_cannot_claim_completeness(self):
        self.assertFalse((await self.query(complete=True, stale=1))['complete'])

    async def test_fixed_wgs_geometry_and_edge_search_share_the_companion_grid(self):
        grid_points = []
        for x, y in [(0, 250), (250, 250), (0, 0), (250, 0)]:
            lng, lat = local_point_to_bd09([x, y], self.origin)
            grid_points.append([lng + .011, lat + .005])
        asset = {'input': {'originWgs84': list(self.origin)}, 'alignment': {
            'columns': 2, 'rows': 2, 'minLocalMeters': [0, -250], 'stepMeters': 250, 'pointsBd09': grid_points}}
        ring = [local_point_to_bd09(p, self.origin) for p in [(0, 0), (100, 0), (100, 100), (0, 100), (0, 0)]]
        report = {'coordinateSystem': 'wgs84ll', 'isochrone': {'type': 'Polygon', 'coordinates': [ring]},
                  'metadata': {'regionId': 'shanghai-yangpu', 'graphId': 'fixed-revision'}}
        fixed = Mock(alignment_asset=asset)
        edge_lng, edge_lat = grid_points[1]
        fixed.search_pois.return_value = ([{'lng': edge_lng, 'lat': edge_lat, 'categories': ['education']}],
                                          {'dataSource': 'region_package', 'categories': []})
        with (patch('app.service_coverage.resolve_region') as resolve,
              patch('app.service_coverage.search_tiles', new_callable=AsyncMock) as live):
            result = await collect_service_coverage(object(), report, fixed_context=fixed)
        resolve.assert_not_called()
        live.assert_not_awaited()
        first = result['domain']['coordinates'][0][0]
        self.assertAlmostEqual(first[0], self.origin[0] + .011)
        self.assertAlmostEqual(first[1], self.origin[1] + .005)
        center, radius, categories = fixed.search_pois.call_args.args
        self.assertEqual(center.coordType, 'wgs84ll')
        self.assertAlmostEqual(center.lng, (ring[0][0] + ring[2][0]) / 2)
        self.assertAlmostEqual(center.lat, (ring[0][1] + ring[2][1]) / 2)
        self.assertGreater(radius, 1000)
        self.assertIs(categories, CATEGORIES)
        self.assertEqual(result['categoryCounts']['education'], 1)

    async def test_versioned_snapshot_uses_edge_candidates_and_estimates_region_inventory(self):
        region = Mock(storage_backend='file', manifest={'id': 'shanghai-yangpu', 'files': {'pois': 'pois.json'}})
        graph = {'originBd09': {'lng': self.origin[0], 'lat': self.origin[1]}}
        region.graph_header.return_value = graph
        items = []
        for key, x, y in [('education', 1900, 0), ('shopping', 2200, 2200), ('public_service', 8000, 8000)]:
            lng, lat = local_point_to_bd09([x, y], self.origin)
            items.append({'uid': key, 'name': key, 'category': key, 'categories': [key], 'address': '',
                          'lng': lng, 'lat': lat, 'coordType': 'bd09ll', 'localPointMeters': [x, y]})
        snapshot = poi_document('shanghai-yangpu', graph, items, source={'provider': 'OpenStreetMap contributors'})
        region.read_asset.return_value = json.dumps(snapshot).encode()
        report = {**self.report(), 'regionId': 'shanghai-yangpu', 'packageVersionId': 'pinned-version'}
        with (patch('app.service_coverage.resolve_region', return_value=region) as resolve,
              patch('app.service_coverage.search_tiles', new_callable=AsyncMock) as live):
            result = await collect_service_coverage(object(), report, online=True)
        resolve.assert_called_once_with('shanghai-yangpu', 'pinned-version')
        live.assert_not_awaited()
        self.assertEqual(result['metadata']['dataSource'], 'region_package')
        self.assertEqual(result['categoryCounts'], {**dict.fromkeys(CATEGORIES, 0), 'education': 1})
        self.assertFalse(result['complete'])
        self.assertTrue(result['canEstimate'])
        self.assertEqual(result['assessed']['features'], [])
        estimated = result['estimated']
        self.assertEqual(set(estimated['properties']['unknownCategoryIds']), {'healthcare', 'dining'})
        for feature in estimated['features']:
            self.assertIn('public_service', feature['properties']['missingCategories'])
            self.assertIn('shopping', feature['properties']['missingCategories'])
            self.assertEqual(feature['properties']['confidence'], 'estimate')

    def test_facility_outside_domain_still_covers_domain(self):
        area = mapping(Polygon([(0, 0), (100, 0), (100, 100), (0, 100)]))
        point = local_geometry_to_bd09({'type': 'Polygon', 'coordinates': [[[200, 50]]]}, self.origin)['coordinates'][0][0]
        facility = {'geometry': {'type': 'Point', 'coordinates': point}, 'properties': {'category': 'healthcare'}}
        result = build_blind_zone_coverage(area, [facility], self.origin, category_ids=['healthcare'])
        self.assertEqual(result['features'], [])


if __name__ == '__main__':
    unittest.main()
