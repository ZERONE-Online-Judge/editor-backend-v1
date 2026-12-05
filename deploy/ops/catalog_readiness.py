"""Temporary, read-only diagnostic; emit plaintext only to a private temp file."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess

PROJECT = 'zoj-editor'
SERVICES = {'api', 'api-blue', 'api-green', 'worker', 'worker-blue', 'worker-green'}
CONTAINER_QUERY = r'''
import hashlib, json, os, sqlite3, stat
from pathlib import Path
from urllib.parse import quote, urlsplit

def origin_path(value):
    if not value:
        return None
    url = urlsplit(value)
    if url.scheme not in ('http', 'https') or not url.hostname:
        raise ValueError('Invalid configured URL')
    return {'scheme': url.scheme, 'hostname': url.hostname, 'port': url.port,
            'path': url.path}

urls = {name: origin_path(os.environ.get(name, '')) for name in (
    'EDITOR_CORE_JUDGE_API_URL', 'EDITOR_ZOJ_API_URL', 'EDITOR_PROBLEMS_API_URL')}
dsn = os.environ['EDITOR_DATABASE_URL']
queries = {name: 'SELECT status, COUNT(*) FROM '+name+' GROUP BY status ORDER BY status'
           for name in ('jobs', 'folder_package_exports')}
counts = {}
if dsn.startswith('sqlite:///'):
    filename = dsn[len('sqlite:///'):]
    if not filename or filename == ':memory:' or '?' in filename or '#' in filename:
        raise ValueError('A persistent SQLite file is required')
    path = Path(filename).resolve(strict=True)
    with sqlite3.connect('file:'+quote(str(path), safe='/')+'?mode=ro',
                         uri=True, timeout=5) as connection:
        connection.execute('PRAGMA query_only=ON')
        connection.execute('BEGIN')
        for name, query in queries.items():
            counts[name] = {str(status): count for status, count in connection.execute(query)}
        connection.rollback()
    database = {'backend': 'sqlite', 'read_only': True, 'mode': 'ro'}
elif dsn.startswith(('postgresql://', 'postgresql+psycopg://')):
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    engine = create_engine(dsn, poolclass=NullPool, echo=False,
                           connect_args={'connect_timeout': 5})
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                connection.exec_driver_sql('SET TRANSACTION READ ONLY')
                connection.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
                assert connection.exec_driver_sql('SHOW transaction_read_only').scalar() == 'on'
                for name, query in queries.items():
                    counts[name] = {str(status): count for status, count
                                    in connection.exec_driver_sql(query)}
            finally:
                transaction.rollback()
    finally:
        engine.dispose()
    database = {'backend': 'postgresql', 'read_only': True}
else:
    raise ValueError('Unsupported configured database')
sources = {}
for name in ('taskfs.py', 'taskfs.provenance.json', 'taskfs_docker.py', 'workspace_registry.py'):
    path = Path('/app/app') / name
    if not path.exists():
        sources[name] = None
        continue
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 1024*1024:
        raise ValueError('Unexpected trusted application source')
    sources[name] = hashlib.sha256(path.read_bytes()).hexdigest()
runtime = {'execution_transport': os.environ.get('EDITOR_EXECUTION_TRANSPORT'),
           'taskfs_helper_ref': os.environ.get('EDITOR_TASKFS_HELPER_IMAGE'),
           'source_sha256': sources}
print(json.dumps({'selected_url_origins_and_paths': urls,
                  'taskfs_runtime_identity': runtime,
                  'database_transaction': database, 'status_counts': counts}, sort_keys=True))
'''


class DiagnosticError(RuntimeError):
    pass


def docker(*args, stdin=None):
    result = subprocess.run(['docker', *args], input=stdin, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            check=False, timeout=40)
    if result.returncode:
        # Never place Docker stderr, environment, DSNs or exception messages
        # in Actions logs or in a report assembled on a failure path.
        raise DiagnosticError('Docker diagnostic command failed')
    return result.stdout


def collect():
    ids = docker('ps', '-aq', '--filter', 'label=com.docker.compose.project='+PROJECT).split()
    report = {'sampled_at': datetime.now(timezone.utc).isoformat(),
              'read_only': True, 'compose_project': PROJECT, 'containers': [],
              'api_readiness': [], 'passed': False}
    for short_id in ids:
        if not re.fullmatch(r'[a-f0-9]{12,64}', short_id):
            raise DiagnosticError('Invalid container identity')
        template = ('{"id":{{json .Id}},"image_id":{{json .Image}},'
                    '"image_ref":{{json .Config.Image}},'
                    '"service":{{json (index .Config.Labels "com.docker.compose.service")}},'
                    '"project":{{json (index .Config.Labels "com.docker.compose.project")}},'
                    '"running":{{json .State.Running}}}')
        item = json.loads(docker('inspect', '--type', 'container', '--format', template, short_id))
        if item['project'] != PROJECT or item['service'] not in SERVICES:
            continue
        if not re.fullmatch(r'[a-f0-9]{64}', item['id']):
            raise DiagnosticError('Invalid full container identity')
        report['containers'].append(item)
        if item['running'] and item['service'].startswith('api'):
            value = json.loads(docker('exec', '-i', item['id'], 'python', '-c', CONTAINER_QUERY))
            helper = value['taskfs_runtime_identity']['taskfs_helper_ref']
            if helper:
                if '://' in helper or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9@:/_.-]{0,199}', helper):
                    raise DiagnosticError('Invalid configured taskFS helper identity')
                template = ('{"id":{{json .Id}},"source_labels":{'
                            '"taskfs":{{json (index .Config.Labels "zoj.taskfs.source.taskfs")}},'
                            '"workspace_registry":{{json (index .Config.Labels "zoj.taskfs.source.workspace_registry")}}}}')
                image = json.loads(docker('image', 'inspect', '--format', template, helper))
                if not re.fullmatch(r'sha256:[a-f0-9]{64}', image['id']):
                    raise DiagnosticError('Invalid taskFS helper image ID')
                value['taskfs_runtime_identity']['helper_image'] = image
            report['api_readiness'].append({'container_id': item['id'], **value})
    if not report['api_readiness']:
        raise DiagnosticError('No running project API found')
    report['passed'] = True
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    # The workflow creates this private directory beneath RUNNER_TEMP first.
    parent = args.output.parent.resolve(strict=True)
    temp = Path(os.environ['RUNNER_TEMP']).resolve(strict=True)
    if parent == temp or not parent.is_relative_to(temp) or parent.stat().st_mode & 0o077:
        raise DiagnosticError('A private runner-temp directory is required')
    try:
        report = collect()
    except Exception as error:
        report = {'sampled_at': datetime.now(timezone.utc).isoformat(),
                  'read_only': True, 'passed': False, 'error_type': type(error).__name__}
    descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w') as output:
        json.dump(report, output, sort_keys=True)
        output.write('\n')
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
