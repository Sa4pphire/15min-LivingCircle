"""Explicit one-way import of existing JSON/legacy SQLite observations to MySQL.

Run with old file-cache writers stopped when switching backends. Expiring lease,
cooldown and pacing state is deliberately not imported. Source files are kept.
"""
import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
import sys
import time

from .mysql_cache import MySQLProviderCache, ProviderCacheUnavailable


def _valid_key(key):
    return isinstance(key, str) and len(key) == 64 and all(c in '0123456789abcdef' for c in key)


def import_cache(cache, json_dir=None, legacy_sqlite=None):
    result = {'jsonImported': 0, 'jsonSkipped': 0, 'legacyImported': 0, 'legacySkipped': 0}
    now = time.time()
    if json_dir is not None:
        directory = Path(json_dir).resolve()
        if not directory.is_dir():
            raise ValueError('JSON 缓存目录不存在')
        for path in sorted(directory.glob('*.json')):
            try:
                if not _valid_key(path.stem):
                    raise ValueError('not a cache key')
                document = json.loads(path.read_text(encoding='utf-8'))
                observed = datetime.fromisoformat(document['createdAt'])
                if observed.tzinfo is None:
                    observed = observed.replace(tzinfo=timezone.utc)
                fetched = observed.timestamp()
                value = document['payload']
                if (not math.isfinite(fetched) or not 0 <= now - fetched <= cache.stale or
                        not isinstance(value, dict) or type(value.get('status')) is not int or
                        value['status'] != 0):
                    raise ValueError('not a reusable response')
                # Check serialization before issuing SQL; never transform time.
                json.dumps(value, ensure_ascii=False, allow_nan=False)
            except (OSError, ValueError, KeyError, TypeError, OverflowError):
                result['jsonSkipped'] += 1
                continue
            cache._write(path.stem, value, fetched)
            result['jsonImported'] += 1
    if legacy_sqlite is not None:
        path = Path(legacy_sqlite).resolve()
        if not path.is_file():
            raise ValueError('旧 SQLite 缓存文件不存在')
        # Legacy hashes cannot be reversed to API request parameters. Preserve
        # them in a separate namespace; client.migrate_legacy converts on lookup.
        connection = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
        try:
            for key, fetched, payload in connection.execute('SELECT key,fetched,value FROM entries'):
                try:
                    fetched = float(fetched)
                    if not _valid_key(key) or not math.isfinite(fetched) or not 0 <= now - fetched <= cache.stale:
                        raise ValueError('not a reusable legacy observation')
                    value = json.loads(payload)
                    json.dumps(value, ensure_ascii=False, allow_nan=False)
                except (ValueError, TypeError, OverflowError):
                    result['legacySkipped'] += 1
                    continue
                cache._write(key, value, fetched, 'legacy')
                result['legacyImported'] += 1
        finally:
            connection.close()
    return {**result, 'sourceFilesUnchanged': True, 'timestampsPreserved': True}


def main():
    parser = argparse.ArgumentParser(description='将已有服务响应缓存导入 MySQL，不调用外部服务、不修改源文件')
    parser.add_argument('--json-dir', type=Path)
    parser.add_argument('--legacy-sqlite', type=Path)
    args = parser.parse_args()
    if args.json_dir is None and args.legacy_sqlite is None:
        parser.error('至少提供 --json-dir 或 --legacy-sqlite')
    try:
        result = import_cache(MySQLProviderCache(), args.json_dir, args.legacy_sqlite)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except ProviderCacheUnavailable as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError, sqlite3.Error):
        # Do not print provider responses, SQLite payloads or driver diagnostics.
        print('缓存导入失败，请检查源文件格式和读取权限', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
