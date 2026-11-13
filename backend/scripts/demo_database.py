"""Database actions for start-demo; startup never performs implicit migrations.

Configuration output contains no password or connection string. Administrative
commands reuse the application's repositories and only run when explicitly named.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import time

# Compose inherits this environment, not values loaded later by app.settings.
_PROCESS_ENV = dict(os.environ)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class LaunchDatabaseError(Exception):
    pass


def configuration():
    from app.settings import settings

    mode = os.getenv('DEMO_MYSQL_MODE', 'external').strip().lower()
    if mode not in ('external', 'docker', 'service'):
        raise LaunchDatabaseError('DEMO_MYSQL_MODE must be external, docker or service.')
    try:
        port = int(os.getenv('MYSQL_PORT', '3306'))
    except ValueError:
        raise LaunchDatabaseError('MYSQL_PORT must be an integer from 1 to 65535.') from None
    if not 1 <= port <= 65535:
        raise LaunchDatabaseError('MYSQL_PORT must be an integer from 1 to 65535.')
    provider = settings.provider_cache_backend
    if provider == 'auto':
        provider = settings.region_storage_backend
    return {'databaseRequired': settings.region_storage_backend == 'mysql' or provider == 'mysql',
            'storageBackend': settings.region_storage_backend, 'providerCacheBackend': provider,
            'editorEnabled': settings.network_editor_enabled, 'mode': mode,
            'serviceName': os.getenv('DEMO_MYSQL_SERVICE', '').strip(),
            'host': os.getenv('MYSQL_HOST', '127.0.0.1'), 'port': port}


def docker_configuration(path):
    """Check that the separately configured container is the application's DB."""
    from dotenv import dotenv_values

    config = configuration()
    if config['mode'] != 'docker':
        raise LaunchDatabaseError('docker-config requires DEMO_MYSQL_MODE=docker.')
    path = Path(path).resolve()
    if not path.is_file():
        raise LaunchDatabaseError('The selected MySQL Compose environment file does not exist.')
    values = dotenv_values(path, interpolate=False)

    def compose_value(name, default=''):
        value = _PROCESS_ENV.get(name, values.get(name))
        if value is None or value == '':
            value = default
        # Compose interpolation and dotenv interpolation differ. Keep this
        # launcher contract literal, rather than risk pointing at another DB.
        if not isinstance(value, str) or re.search(r'\$(?:\{|[A-Za-z_])', value):
            raise LaunchDatabaseError('MySQL Compose values must be literal; variable references are not supported by start-demo.')
        return value

    if config['host'].lower() not in ('127.0.0.1', 'localhost'):
        raise LaunchDatabaseError('Docker startup from Windows requires MYSQL_HOST=127.0.0.1 or localhost in the application configuration.')
    try:
        local_port = int(compose_value('MYSQL_LOCAL_PORT', '3306'))
    except ValueError:
        raise LaunchDatabaseError('MYSQL_LOCAL_PORT must be a valid local port.') from None
    if not 1 <= local_port <= 65535 or config['port'] != local_port:
        raise LaunchDatabaseError('Application MYSQL_PORT must match the Compose MYSQL_LOCAL_PORT.')
    for name, default in (('MYSQL_USER', 'livingcircle'), ('MYSQL_DATABASE', 'livingcircle'), ('MYSQL_PASSWORD', '')):
        expected = compose_value(name, default)
        if not expected or os.getenv(name, default) != expected:
            raise LaunchDatabaseError('Application and selected MySQL Compose database/account/password settings must match; no credentials were printed.')
    if not compose_value('MYSQL_ROOT_PASSWORD'):
        raise LaunchDatabaseError('The selected MySQL Compose configuration requires MYSQL_ROOT_PASSWORD.')
    network = compose_value('DEPLOY_NETWORK', 'vct')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', network):
        raise LaunchDatabaseError('DEPLOY_NETWORK must be a valid Docker network name.')
    return {'network': network, 'localPort': local_port}


def _repository():
    # Resolve dotenv before the repository reads its environment variables.
    configuration()
    from app.mysql_regions import MySQLRegionRepository
    return MySQLRegionRepository()


def _probe(repository):
    try:
        import pymysql
    except ImportError:
        raise LaunchDatabaseError('Install backend/requirements-mysql.txt before using database actions.') from None
    try:
        # Short socket timeouts bound each attempt, independently of the
        # repository's longer administrative read/write limits.
        with pymysql.connect(host=repository._host, port=repository._port,
                             user=repository._user, password=repository._password,
                             database=repository._database, charset='utf8mb4',
                             autocommit=True, connect_timeout=3, read_timeout=3,
                             write_timeout=3) as connection:
            with connection.cursor() as cursor:
                cursor.execute('SELECT 1')
                if cursor.fetchone() != (1,):
                    raise LaunchDatabaseError('MySQL did not return the expected readiness result.')
    except pymysql.MySQLError:
        return False
    return True


def wait_for_database(timeout):
    repository = _repository()
    deadline = time.monotonic() + timeout
    while True:
        if _probe(repository):
            return {'connected': True}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LaunchDatabaseError('MySQL is not ready. Check its service, endpoint, application account and database; no credentials were printed.')
        time.sleep(min(1, remaining))


def check_ready():
    config = configuration()
    if not config['databaseRequired']:
        return {'required': False, 'ready': True, 'publishedRegions': 0}
    from app.mysql_read_models import MODEL_VERSION
    from app.settings import settings
    repository = _repository()
    # Fixed SQL identifiers only; LIMIT 0 verifies shape without reading blobs.
    columns = {}
    if config['storageBackend'] == 'mysql':
        columns.update({
            'regions': 'region_id,current_version_id',
            'region_versions': 'region_id,version_id,manifest_bytes,manifest_sha256',
            'region_files': 'region_id,version_id,relative_path,sha256,payload',
            'region_read_models': 'region_id,version_id,model_version,ready,model_bytes,model_sha256',
            'region_graph_chunks': 'region_id,version_id,model_version,cell_x,cell_y,sha256,payload',
            'region_pois': 'region_id,version_id,model_version,source_ordinal,cell_x,cell_y,x_meters,y_meters,poi_rank,category_mask,sha256,payload',
        })
    if config['providerCacheBackend'] == 'mysql':
        columns.update({
            'provider_response_cache': 'cache_kind,cache_key,fetched_at,payload',
            'provider_cache_leases': 'cache_key,owner,expires_at',
            'provider_cache_failures': 'provider_key,expires_at,kind',
            'provider_request_slots': 'provider_key,next_allowed',
        })
    with repository._connection() as connection, connection.cursor() as cursor:
        for table, selected in columns.items():
            cursor.execute(f'SELECT {selected} FROM {table} LIMIT 0')
        releases = []
        if config['storageBackend'] == 'mysql':
            cursor.execute('SELECT r.region_id,m.ready FROM regions r '
                           'LEFT JOIN region_read_models m ON m.region_id=r.region_id '
                           'AND m.version_id=r.current_version_id AND m.model_version=%s '
                           'WHERE r.current_version_id IS NOT NULL', (MODEL_VERSION,))
            releases = cursor.fetchall()
            if not any(row['region_id'] == settings.region_id for row in releases):
                raise LaunchDatabaseError('Default REGION_ID has not been published. Use start-demo db-import with an explicit region directory.')
            if any(not row['ready'] for row in releases):
                raise LaunchDatabaseError('Published region read models are not ready. Run start-demo db-backfill before starting the backend.')
    return {'required': True, 'ready': True, 'publishedRegions': len(releases)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for command in ('config', 'ready', 'status', 'init', 'backfill'):
        commands.add_parser(command)
    docker = commands.add_parser('docker-config')
    docker.add_argument('--env-file', type=Path, required=True)
    waiter = commands.add_parser('wait')
    waiter.add_argument('--timeout', type=int, default=60)
    importer = commands.add_parser('import-region')
    importer.add_argument('--directory', type=Path, required=True)
    cache = commands.add_parser('import-cache')
    cache.add_argument('--json-dir', type=Path)
    cache.add_argument('--legacy-sqlite', type=Path)
    args = parser.parse_args()
    if args.command == 'wait' and not 1 <= args.timeout <= 300:
        parser.error('--timeout must be between 1 and 300 seconds')
    if args.command == 'import-cache' and args.json_dir is None and args.legacy_sqlite is None:
        parser.error('import-cache requires --json-dir or --legacy-sqlite')
    connected = False
    try:
        if args.command == 'config':
            result = configuration()
        elif args.command == 'docker-config':
            result = docker_configuration(args.env_file)
        elif args.command == 'wait':
            result = wait_for_database(args.timeout)
        elif args.command == 'ready':
            result = check_ready()
        elif args.command == 'status':
            if not _probe(_repository()):
                raise LaunchDatabaseError('MySQL connection is unavailable.')
            connected = True
            result = {'connected': True, **check_ready()}
        elif args.command == 'init':
            _repository().initialize_schema()
            result = {'schema': 3, 'initialized': True}
        elif args.command == 'backfill':
            repository = _repository()
            releases = repository.list_published()
            result = {'backfilled': [repository.backfill(row['region_id'], row['version_id'])
                                     for row in releases]}
        elif args.command == 'import-region':
            result = _repository().import_directory(args.directory.resolve(), publish=True)
        else:
            configuration()
            from app.mysql_cache import MySQLProviderCache
            from app.provider_cache_cli import import_cache
            result = import_cache(MySQLProviderCache(), args.json_dir, args.legacy_sqlite)
        print(json.dumps(result, ensure_ascii=True))
        return 0
    except LaunchDatabaseError as exc:
        message = str(exc)
    except Exception:
        # Driver messages, dotenv contents and provider payloads stay private.
        message = ('Database action failed. Check MySQL connection/settings and install '
                   'backend/requirements-mysql.txt. Use db-init for missing tables, '
                   'db-backfill for existing published versions, or db-import for a new region.')
    if args.command == 'status':
        print(json.dumps({'connected': connected, 'ready': False, 'message': message}, ensure_ascii=True))
    print(message, file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
