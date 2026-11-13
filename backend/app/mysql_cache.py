"""MySQL response cache and short-lived request coordination, without local files.

Public async methods send synchronous SQL to worker threads. Connections and
transactions end before HTTP requests or asyncio sleeps. Import helpers are
synchronous administrative operations, never called by the HTTP startup path.
"""
import asyncio
from contextlib import contextmanager
import hashlib
import json
import math
import time
from uuid import uuid4

from .baidu.errors import BaiduAuthError, BaiduQuotaError
from .cache import SharedBaiduCache, ProviderCacheUnavailable
from .mysql_regions import MySQLRegionRepository, RegionStoreError
from .poi_cache import PoiCache
from .settings import settings


class MySQLProviderCache:
    backend_name = 'mysql_provider_cache'
    key = staticmethod(SharedBaiduCache.key)

    def __init__(self, ttl_seconds=None, stale_seconds=None):
        self.ttl = settings.cache_ttl_hours * 3600 if ttl_seconds is None else ttl_seconds
        self.stale = max(self.ttl, settings.poi_cache_stale_hours * 3600
                         if stale_seconds is None else stale_seconds)
        try:
            self.repository = MySQLRegionRepository()
        except RegionStoreError:
            raise ProviderCacheUnavailable('MySQL 请求缓存配置不可用') from None

    @contextmanager
    def _connection(self):
        try:
            with self.repository._connection() as connection:
                yield connection
        except RegionStoreError:
            raise ProviderCacheUnavailable('MySQL 请求缓存不可用，请检查连接、权限和表结构') from None

    @staticmethod
    async def _sql(function, *args):
        # Finish an in-flight SQL operation before releasing its lease on cancel.
        # Cancelling to_thread alone cannot stop a transaction already executing.
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await task
            except Exception:
                pass  # Cancellation remains the caller's terminal outcome.
            raise

    def _read(self, key, max_age, kind='response'):
        with self._connection() as db, db.cursor() as cursor:
            cursor.execute('SELECT fetched_at, payload FROM provider_response_cache '
                           'WHERE cache_kind=%s AND cache_key=%s', (kind, key))
            row = cursor.fetchone()
        if row is None:
            return None
        fetched = float(row['fetched_at'])
        age = time.time() - fetched
        if not math.isfinite(fetched) or not 0 <= age <= max_age:
            return None
        try:
            value = json.loads(row['payload'])
        except (ValueError, TypeError):
            raise ProviderCacheUnavailable('MySQL 请求缓存内容无效') from None
        if kind == 'response':
            if not isinstance(value, dict) or type(value.get('status')) is not int or value['status'] != 0:
                raise ProviderCacheUnavailable('MySQL 请求缓存包含非成功响应')
            if value.get('results') == [] and age > settings.poi_empty_cache_ttl_hours * 3600:
                return None
        return value, fetched

    def _write(self, key, value, fetched, kind='response'):
        if (len(key) != 64 or any(c not in '0123456789abcdef' for c in key)
                or not math.isfinite(fetched) or kind not in ('response', 'legacy')):
            raise ValueError('请求缓存标识或时间无效')
        if kind == 'response' and (not isinstance(value, dict) or
                                  type(value.get('status')) is not int or value['status'] != 0):
            raise ValueError('仅缓存成功的服务响应')
        payload = json.dumps(value, ensure_ascii=False, allow_nan=False)
        with self._connection() as db, db.cursor() as cursor:
            # Importing older observations never replaces a newer active value.
            cursor.execute('INSERT INTO provider_response_cache '
                           '(cache_kind, cache_key, fetched_at, payload) VALUES (%s,%s,%s,%s) '
                           'ON DUPLICATE KEY UPDATE '
                           'payload=IF(VALUES(fetched_at)>=fetched_at,VALUES(payload),payload), '
                           'fetched_at=GREATEST(fetched_at,VALUES(fetched_at))',
                           (kind, key, fetched, payload))
            db.commit()

    async def peek(self, parameters, *, ttl_seconds=None):
        return await self._sql(self._read, self.key(parameters),
                               self.ttl if ttl_seconds is None else ttl_seconds)

    async def migrate_legacy(self, parameters, legacy_parameters, transform, ttl_seconds):
        key = self.key(parameters)
        if await self._sql(self._read, key, ttl_seconds) is not None:
            return
        legacy = await self._sql(self._read, PoiCache.key(legacy_parameters), ttl_seconds, 'legacy')
        if legacy is None:
            return
        try:
            value = transform(legacy[0])
            if not isinstance(value, dict) or type(value.get('status')) is not int or value['status'] != 0:
                return
        except (KeyError, TypeError, ValueError):
            return
        await self._sql(self._write, key, value, legacy[1])

    def _acquire(self, key, owner):
        with self._connection() as db, db.cursor() as cursor:
            cursor.execute('INSERT INTO provider_cache_leases (cache_key,owner,expires_at) '
                           'VALUES (%s,%s,UNIX_TIMESTAMP(NOW(6))+30) ON DUPLICATE KEY UPDATE '
                           'owner=IF(expires_at<UNIX_TIMESTAMP(NOW(6)),VALUES(owner),owner), '
                           'expires_at=IF(expires_at<UNIX_TIMESTAMP(NOW(6)),VALUES(expires_at),expires_at)',
                           (key, owner))
            cursor.execute('SELECT owner FROM provider_cache_leases WHERE cache_key=%s', (key,))
            acquired = cursor.fetchone()['owner'] == owner
            db.commit()
            return acquired

    def _release(self, key, owner):
        with self._connection() as db, db.cursor() as cursor:
            cursor.execute('DELETE FROM provider_cache_leases WHERE cache_key=%s AND owner=%s', (key, owner))
            db.commit()

    @staticmethod
    def _provider_key(provider):
        return hashlib.sha256(provider.encode('utf-8')).hexdigest()

    def _failure(self, provider):
        with self._connection() as db, db.cursor() as cursor:
            cursor.execute('SELECT kind FROM provider_cache_failures WHERE provider_key=%s '
                           'AND expires_at > UNIX_TIMESTAMP(NOW(6))', (provider,))
            row = cursor.fetchone()
            return row['kind'] if row else None

    def _remember_failure(self, provider, kind):
        with self._connection() as db, db.cursor() as cursor:
            # Store only the failure category, never provider response messages.
            cursor.execute('INSERT INTO provider_cache_failures (provider_key,expires_at,kind) '
                           'VALUES (%s,UNIX_TIMESTAMP(NOW(6))+60,%s) ON DUPLICATE KEY UPDATE '
                           'expires_at=VALUES(expires_at),kind=VALUES(kind)', (provider, kind))
            db.commit()

    def _reserve_slot(self, provider, maximum_qps):
        with self._connection() as db, db.cursor() as cursor:
            cursor.execute('INSERT IGNORE INTO provider_request_slots (provider_key,next_allowed) '
                           'VALUES (%s,0)', (provider,))
            cursor.execute('SELECT next_allowed '
                           'FROM provider_request_slots WHERE provider_key=%s FOR UPDATE', (provider,))
            row = cursor.fetchone()
            cursor.execute('SELECT UNIX_TIMESTAMP(NOW(6)) AS now_seconds')
            now = float(cursor.fetchone()['now_seconds'])
            delay = max(0, float(row['next_allowed']) - now)
            if delay == 0:
                cursor.execute('UPDATE provider_request_slots SET next_allowed=%s WHERE provider_key=%s',
                               (now + 1 / maximum_qps, provider))
            db.commit()
            return delay

    async def wait_for_request_slot(self, provider, maximum_qps):
        if maximum_qps <= 0:
            return
        provider = self._provider_key(provider)
        while True:
            delay = await self._sql(self._reserve_slot, provider, maximum_qps)
            if delay == 0:
                return
            await asyncio.sleep(min(delay, 1))

    async def get_or_fetch(self, parameters, fetch, *, refresh=False, ttl_seconds=None):
        key = self.key(parameters)
        provider = self._provider_key(str(parameters.get('provider', 'baidu')))
        ttl = self.ttl if ttl_seconds is None else ttl_seconds
        started, waited = time.time(), time.monotonic()
        cached = await self._sql(self._read, key, ttl)
        if cached and not refresh:
            return cached[0], 'hit', cached[1]
        owner = uuid4().hex
        try:
            while not await self._sql(self._acquire, key, owner):
                await asyncio.sleep(.1)
                cached = await self._sql(self._read, key, ttl)
                if cached and (not refresh or cached[1] >= started):
                    return cached[0], 'hit', cached[1]
                if time.monotonic() - waited > 30:
                    raise TimeoutError('POI 缓存请求合并等待超时')
            cached = await self._sql(self._read, key, ttl)
            if cached and (not refresh or cached[1] >= started):
                return cached[0], 'hit', cached[1]
            failure = await self._sql(self._failure, provider)
            if failure:
                stale = await self._sql(self._read, key, self.stale)
                if stale:
                    return stale[0], 'stale', stale[1]
                error = BaiduQuotaError if failure == 'quota' else BaiduAuthError
                raise error('服务额度或认证失败，短时冷却中，未重复调用')
            try:
                value = await fetch()
            except Exception as exc:
                if isinstance(exc, (BaiduAuthError, BaiduQuotaError)):
                    await self._sql(self._remember_failure, provider,
                                    'quota' if isinstance(exc, BaiduQuotaError) else 'auth')
                # A database failure must not turn into an online retry or miss.
                if isinstance(exc, ProviderCacheUnavailable):
                    raise
                stale = await self._sql(self._read, key, self.stale)
                if stale:
                    return stale[0], 'stale', stale[1]
                raise
            fetched = time.time()
            await self._sql(self._write, key, value, fetched)
            return value, 'miss', fetched
        finally:
            await self._sql(self._release, key, owner)
