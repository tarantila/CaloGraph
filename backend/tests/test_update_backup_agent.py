"""Exercise the complete updater with synthetic Docker metadata and private paths."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = next(root for root in (Path(__file__).resolve().parents[2], Path('/workspace'))
            if (root / 'scripts/update-backup-agent.py').exists())
OLD_ID = 'b' * 64
NEW_ID = 'c' * 64
OLD_IMAGE = 'sha256:' + '1' * 64
NEW_IMAGE = 'sha256:' + '2' * 64


@pytest.fixture
def update_harness(tmp_path):
    project = tmp_path / 'project'
    scripts = project / 'scripts'
    scripts.mkdir(parents=True)
    for name in ('update-containers.sh', 'update-backup-agent.py'):
        shutil.copyfile(ROOT / 'scripts' / name, scripts / name)
    for name in ('backup-postgres.sh', 'backup-secrets.sh'):
        path = scripts / name
        path.write_text('#!/bin/sh\nprintf "backup\\n" >>"$CAPTURE_ROOT/events"\n')
        path.chmod(0o700)
    (project / 'docker-compose.yml').write_text('services: {}\n')
    (project / 'operator-vpn.yml').write_text('services: {}\n')
    recipients = tmp_path / 'recipients.txt'
    recipients.write_text('synthetic public recipient\n')
    source = tmp_path / 'environment $literal.env'
    source.write_text('SYNTHETIC=never-print-secret-content\n')
    directory = tmp_path / 'secrets $literal'
    directory.mkdir()
    private = tmp_path / 'private'
    private.mkdir()
    container = {'id': OLD_ID, 'project': 'synthetic-update', 'service': 'backup-agent',
                 'oneoff': 'False', 'running': True, 'image': OLD_IMAGE,
                 'environment': ['BACKUP_AGENT_ENABLED=true', 'BACKUP_INCLUDE_SECRETS=false'],
                 'mounts': []}
    target = {'name': 'synthetic-update', 'services': {
        'postgres': {'image': 'synthetic-postgres', 'networks': {'data': {}}},
        'backend': {'image': 'synthetic-backend', 'networks': {'data': {}, 'edge': {}},
                    'environment': {'YAZIO_PROXY_URL': 'http://vpn-egress:8888'}},
        'frontend': {'image': 'synthetic-frontend'},
        'vpn-egress': {'image': 'synthetic-vpn', 'networks': {'egress': {}}},
        'backup-agent': {'image': 'synthetic-backup:edge', 'profiles': ['backup'],
                         'environment': {'BACKUP_AGENT_ENABLED': 'false', 'BACKUP_INCLUDE_SECRETS': 'false'},
                         'volumes': [{'type': 'volume', 'source': 'backup-artifacts',
                                      'target': '/var/lib/calograph-backups/artifacts', 'read_only': False},
                                     {'type': 'volume', 'source': 'backup-status',
                                      'target': '/var/lib/calograph-backups/status', 'read_only': False}]},
    }, 'networks': {'data': {'internal': True}, 'edge': {}, 'egress': {}},
        'volumes': {'backup-artifacts': {'name': 'synthetic-update_backup-artifacts'},
                    'backup-status': {'name': 'synthetic-update_backup-status'}}}
    state = {'container': container, 'target': target, 'ids': [OLD_ID],
             'effective': 'COMPOSE_FILE=docker-compose.yml:operator-vpn.yml\nUNRELATED=never-print-secret-content\n'}
    state_path = tmp_path / 'state.json'
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    docker = bindir / 'docker'
    docker.write_text('''#!/usr/bin/env python3
import copy, json, os, pathlib, subprocess, sys
root = pathlib.Path(os.environ['CAPTURE_ROOT'])
path = root / 'state.json'
state = json.loads(path.read_text())
args = sys.argv[1:]
with (root / 'calls.jsonl').open('a') as stream:
    stream.write(json.dumps({'args': args, 'compose_file': os.environ.get('COMPOSE_FILE')}) + '\\n')
with (root / 'events').open('a') as stream:
    stream.write('docker:' + ' '.join(args) + '\\n')
def save(): path.write_text(json.dumps(state))
if state.get('real_docker') and args[0] == 'compose' and 'config' in args:
    raise SystemExit(subprocess.run([state['real_docker'], *args]).returncode)
if args[0] == 'ps':
    assert 'label=com.docker.compose.project=synthetic-update' in args
    if 'label=com.docker.compose.service=backup-agent' in args:
        print(' '.join(state['ids']))
    else:
        assert 'label=com.docker.compose.service=yazio-scheduler' in args
elif args[0] == 'inspect':
    print(json.dumps(state['container']))
elif args[:2] == ['image', 'inspect']:
    print('sha256:' + ('3' if state.get('tag_changed') else '2') * 64)
elif args[0] == 'compose':
    if '--environment' in args:
        print(state['effective'])
    elif 'config' in args and '--format' in args:
        target = copy.deepcopy(state['target'])
        files = os.environ.get('COMPOSE_FILE', '')
        if 'backup-agent-override.json' in files:
            separator = os.environ.get('COMPOSE_PATH_SEPARATOR', ':')
            override = pathlib.Path(files.split(separator)[-1])
            patch = json.loads(override.read_text())['services']['backup-agent']
            (root / 'captured-override.json').write_text(json.dumps(patch))
            (root / 'metadata.json').write_text(json.dumps({'path': str(override),
                'mode': override.stat().st_mode & 0o777,
                'directory_mode': override.parent.stat().st_mode & 0o777}))
            service = target['services']['backup-agent']
            service['environment'].update(patch['environment'])
            mounts = {m['target']: m for m in service.get('volumes', [])}
            mounts.update({m['target']: m for m in patch.get('volumes', [])})
            if mounts: service['volumes'] = list(mounts.values())
            if state.get('drop_overlay'): del target['services']['vpn-egress']
        print(json.dumps(target))
    elif 'pull' in args and args[-1] == 'backup-agent':
        if state.get('pull_fail'): sys.exit(1)
    elif 'up' in args and args[-1] == 'backup-agent':
        assert all(arg in args for arg in ['--no-deps', '--no-build', '--wait', '--pull', 'never'])
        assert state.get('backend_checked'), 'agent updated before backend health'
        if state.get('agent_up_fail'): sys.exit(1)
        state['container']['id'] = 'c' * 64
        state['container']['image'] = 'sha256:' + ('3' if state.get('wrong_image') else '2') * 64
        state['ids'] = ['c' * 64]
        if state.get('agent_dead'): state['container']['running'] = False
        save()
    elif 'up' in args and args[-1] == 'frontend':
        if state.get('backend_up_fail'): sys.exit(1)
    elif args[-1:] == ['app.healthcheck']:
        state['backend_checked'] = True
        if state.get('stopped_later'): state['container']['running'] = False
        if state.get('changed_later'): state['container']['project'] = 'foreign'
        if state.get('change_tag_later'): state['tag_changed'] = True
        save()
else:
    raise SystemExit('unexpected command')
''')
    docker.chmod(0o700)
    env = {'PATH': f'{bindir}:{os.environ["PATH"]}', 'HOME': str(tmp_path),
           'CAPTURE_ROOT': str(tmp_path), 'TMPDIR': str(private),
           'BACKUP_AGE_RECIPIENTS_FILE': str(recipients)}
    return {'root': tmp_path, 'project': project, 'state': state, 'state_path': state_path,
            'source': source, 'directory': directory, 'env': env, 'private': private}


def run_update(h):
    h['state_path'].write_text(json.dumps(h['state']))
    return subprocess.run(['sh', str(h['project'] / 'scripts/update-containers.sh')],
                          cwd=h['project'], env=h['env'], capture_output=True, text=True)


def calls(h):
    return [json.loads(line) for line in (h['root'] / 'calls.jsonl').read_text().splitlines()]


def secret_mode(h):
    h['state']['container']['environment'] = [
        'BACKUP_AGENT_ENABLED=true', 'BACKUP_INCLUDE_SECRETS=true',
        'SECRETS_SOURCE_FILE=/backup-input/environment.env', 'SECRETS_SOURCE_DIR=/backup-input/secrets',
    ]
    h['state']['container']['mounts'] = [
        {'Destination': '/backup-input/environment.env', 'Type': 'bind', 'RW': False, 'Source': str(h['source'])},
        {'Destination': '/backup-input/secrets', 'Type': 'bind', 'RW': False, 'Source': str(h['directory'])},
    ]


def test_running_agent_is_pulled_before_quiescence_and_updated_after_backend_health(update_harness):
    h = update_harness
    result = run_update(h)
    assert result.returncode == 0, result.stderr
    trace = (h['root'] / 'events').read_text()
    assert trace.index('backup\n') < trace.index('pull backup-agent') < trace.index('compose stop --timeout')
    assert trace.index('app.scheduler_healthcheck') < trace.index('app.healthcheck') < trace.index('up -d --no-build --pull never --no-deps --wait backup-agent')
    selected = [c for c in calls(h) if 'backup' in c['args'] and 'compose' in c['args']]
    assert selected
    assert all(c['compose_file'].startswith('docker-compose.yml:operator-vpn.yml:') for c in selected)
    patch = json.loads((h['root'] / 'captured-override.json').read_text())
    assert patch == {'environment': {'BACKUP_AGENT_ENABLED': 'true', 'BACKUP_INCLUDE_SECRETS': 'false'}}
    assert not list(h['private'].iterdir())
    assert '--remove-orphans' not in trace and '--volumes' not in trace
    assert 'docker:rm ' not in trace


def test_secret_archive_optin_and_exact_readonly_sources_survive_defaults_and_literal_dollars(update_harness):
    h = update_harness
    secret_mode(h)
    result = run_update(h)
    assert result.returncode == 0, result.stderr
    patch = json.loads((h['root'] / 'captured-override.json').read_text())
    assert patch['environment']['BACKUP_INCLUDE_SECRETS'] == 'true'
    assert [mount['source'].replace('$$', '$') for mount in patch['volumes']] == [str(h['source']), str(h['directory'])]
    assert all(mount['read_only'] and mount['bind']['create_host_path'] is False for mount in patch['volumes'])
    assert 'never-print-secret-content' not in result.stdout + result.stderr
    metadata = json.loads((h['root'] / 'metadata.json').read_text())
    assert metadata['mode'] == 0o600 and metadata['directory_mode'] == 0o700
    assert not Path(metadata['path']).exists()
    assert not list(h['private'].iterdir())


@pytest.mark.parametrize('kind', ['absent', 'stopped', 'oneoff'])
def test_optional_agent_is_not_activated(update_harness, kind):
    h = update_harness
    if kind == 'absent':
        h['state']['ids'] = []
    elif kind == 'stopped':
        h['state']['container']['running'] = False
    else:
        h['state']['container']['oneoff'] = 'True'
    result = run_update(h)
    assert result.returncode == 0, result.stderr
    assert not any(c['args'][-1:] == ['backup-agent'] and ('up' in c['args'] or 'pull' in c['args']) for c in calls(h))
    assert not (h['root'] / 'captured-override.json').exists()


@pytest.mark.parametrize('kind', ['foreign', 'multiple', 'disabled', 'rw', 'missing', 'symlink',
                                   'runtime-parent', 'target-parent', 'target-parent-trailing', 'drop-overlay'])
def test_invalid_agent_or_archive_configuration_aborts_before_backup_and_stops(update_harness, kind):
    h = update_harness
    secret_mode(h)
    state = h['state']
    if kind == 'foreign':
        state['container']['project'] = 'foreign'
    elif kind == 'multiple':
        state['ids'].append('d' * 64)
    elif kind == 'disabled':
        state['container']['environment'][0] = 'BACKUP_AGENT_ENABLED=false'
    elif kind == 'rw':
        state['container']['mounts'][0]['RW'] = True
    elif kind == 'missing':
        state['container']['mounts'].pop()
    elif kind == 'symlink':
        link = h['root'] / 'link.env'
        link.symlink_to(h['source'])
        state['container']['mounts'][0]['Source'] = str(link)
    elif kind == 'runtime-parent':
        state['container']['mounts'][0]['Destination'] = '/backup-input'
    elif kind.startswith('target-parent'):
        state['target']['services']['backup-agent']['volumes'].append({
            'type': 'bind', 'source': str(h['directory']),
            'target': '/backup-input/' if kind.endswith('trailing') else '/backup-input',
            'read_only': True})
    else:
        state['drop_overlay'] = True
    result = run_update(h)
    assert result.returncode != 0
    trace = (h['root'] / 'events').read_text()
    assert 'backup\n' not in trace and 'compose stop' not in trace
    assert 'never-print-secret-content' not in result.stdout + result.stderr
    assert not list(h['private'].iterdir())


@pytest.mark.parametrize('failure', ['pull_fail', 'backend_up_fail', 'agent_up_fail', 'agent_dead',
                                      'wrong_image', 'stopped_later', 'changed_later', 'change_tag_later'])
def test_agent_update_errors_never_report_success_or_restart_unsafe_state(update_harness, failure):
    h = update_harness
    h['state'][failure] = True
    result = run_update(h)
    assert result.returncode != 0
    assert 'Container-Update abgeschlossen' not in result.stdout
    agent_up = [c for c in calls(h) if 'up' in c['args'] and c['args'][-1] == 'backup-agent']
    if failure in {'pull_fail', 'backend_up_fail', 'stopped_later', 'changed_later', 'change_tag_later'}:
        assert not agent_up
    if failure == 'pull_fail':
        assert 'compose stop' not in (h['root'] / 'events').read_text()
    assert not list(h['private'].iterdir())


def test_repeated_updates_keep_one_agent_and_retained_secret_configuration(update_harness):
    h = update_harness
    secret_mode(h)
    assert run_update(h).returncode == 0
    h['state'] = json.loads(h['state_path'].read_text())
    h['state']['backend_checked'] = False
    assert run_update(h).returncode == 0
    state = json.loads(h['state_path'].read_text())
    assert state['ids'] == [NEW_ID]
    assert state['container']['environment'] == h['state']['container']['environment']
    assert not list(h['private'].iterdir())


def test_target_pull_always_cannot_override_prepared_image_policy(update_harness):
    h = update_harness
    h['state']['target']['services']['backup-agent']['pull_policy'] = 'always'
    assert run_update(h).returncode == 0
    command = next(c['args'] for c in calls(h) if 'up' in c['args'] and c['args'][-1] == 'backup-agent')
    assert command[command.index('--pull') + 1] == 'never'


@pytest.mark.parametrize("dollar_count", [1, 2])
def test_real_compose_merge_preserves_operator_vpn_and_exact_archive_paths(update_harness, dollar_count):
    real_docker = shutil.which('docker')
    if real_docker is None:
        if os.environ.get('CALOGRAPH_REQUIRE_COMPOSE_TESTS') == '1':
            pytest.fail('Docker Compose CLI required for update contract checks')
        pytest.skip('Docker Compose CLI required for configuration-only integration')
    h = update_harness
    if dollar_count == 2:
        h['source'] = h['source'].rename(h['root'] / 'environment $$literal.env')
        h['directory'] = h['directory'].rename(h['root'] / 'secrets $$literal')
    secret_mode(h)
    h['state']['real_docker'] = real_docker
    shutil.copyfile(ROOT / 'docker-compose.yml', h['project'] / 'docker-compose.yml')
    (h['project'] / '.env').write_text('COMPOSE_FILE=docker-compose.yml:operator-vpn.yml\n')
    (h['project'] / 'operator-vpn.yml').write_text("""
services:
  vpn-egress:
    image: synthetic-vpn:unused
    networks:
      - egress
      - data
  backend:
    environment:
      YAZIO_PROXY_URL: http://vpn-egress:8888
networks:
  egress:
    driver: bridge
""")
    h['env'].update({
        'COMPOSE_PROJECT_NAME': 'synthetic-update',
        'ENVIRONMENT': 'test', 'CALOGRAPH_PUBLIC_URL': 'http://localhost:8180',
        'COOKIE_SECURE': 'false', 'ENABLE_HSTS': 'false', 'TRUSTED_HOSTS': 'localhost',
        'TRUSTED_ORIGINS': 'http://localhost:8180',
    })
    for key in ('POSTGRES_PASSWORD_FILE', 'SESSION_SECRET_FILE', 'RATE_LIMIT_SECRET_FILE',
                'CREDENTIAL_ENCRYPTION_KEY_FILE', 'MFA_ENCRYPTION_KEY_FILE'):
        h['env'][key] = str(h['root'] / key.lower())
    result = run_update(h)
    assert result.returncode == 0, result.stderr
    selected = [c for c in calls(h) if 'backup' in c['args'] and 'compose' in c['args']]
    assert selected and all(c['compose_file'].startswith('docker-compose.yml:operator-vpn.yml:') for c in selected)
    assert not list(h['private'].iterdir())
