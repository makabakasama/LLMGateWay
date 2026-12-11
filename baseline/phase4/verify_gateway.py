"""Drive isolated Phase 4 Gateway and Coding-Agent integration and save raw evidence."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from threading import Barrier
import time
from uuid import uuid4

import requests

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'baseline'))
from check_phase2 import reserve_payload

BASES = ('http://127.0.0.1:13812', 'http://127.0.0.1:13814')
MOCK = 'http://127.0.0.1:13813'
COMPOSE = ['docker', 'compose', '-f', 'baseline/compose.yml', '-f', 'baseline/phase2.compose.yml',
           '-f', 'baseline/phase4/compose.yml']


def command(args, stdin=None):
    result = subprocess.run(args, cwd=ROOT, input=stdin, capture_output=True, check=True, encoding='utf-8')
    return result.stdout.strip()


def sql(query):
    return command(COMPOSE + ['exec', '-T', 'db', 'psql', '-XAt', '-v', 'ON_ERROR_STOP=1',
                              '-U', 'gateway', '-d', 'gateway'], query)


def session():
    client = requests.Session()
    client.trust_env = False
    return client


def mock():
    with session() as client:
        result = client.get(MOCK + '/phase4', timeout=5)
        result.raise_for_status()
        return result.json()


def provision():
    assert sql("SELECT count(*) FROM tokens WHERE id IN (40,41)") == '0'
    keys = ['agent_' + secrets.token_hex(21) for _ in range(2)]
    sql(f"""
        INSERT INTO tokens (id,user_id,key,status,name,expired_time,unlimited_quota)
        VALUES (40,1,'{keys[0]}',1,'phase4-agent',-1,true), (41,1,'{keys[1]}',1,'phase4-other',-1,true);
        SELECT setval(pg_get_serial_sequence('tokens','id'), (SELECT max(id) FROM tokens));
        CREATE DATABASE phase4_worker;
    """)
    # Token ids are fixed only in this disposable fixture. Keys stay in memory.
    return keys


def snapshot(task):
    assert re.fullmatch(r'[a-z-]+', task)
    return json.loads(sql(f"""
        SELECT jsonb_build_object('task', to_jsonb(t), 'attempts',
          COALESCE((SELECT jsonb_agg(to_jsonb(a) ORDER BY a.created_at) FROM agent_attempts a WHERE a.task_id=t.id),
          '[]'::jsonb))
        FROM agent_tasks t WHERE id='{task}';
    """))


def until(get, predicate, seconds=20):
    for _ in range(int(seconds * 5)):
        value = get()
        if predicate(value):
            return value
        time.sleep(0.2)
    raise AssertionError(f'timed out in {get.__name__}')


def raw(key, task=None, request_id=None, *, method='POST', path='/v1/chat/completions', case='raw',
        node=0, reserve=None, extra_payload=None, timeout=12):
    headers = {'Authorization': 'Bearer ' + key}
    if task is not None:
        headers['X-Agent-Task-ID'] = task
    if request_id is not None:
        headers['X-Agent-Request-ID'] = request_id
    text = 'phase4:' + case
    body = (reserve_payload(text, reserve) if reserve is not None else
            {'model': 'gpt-4o-mini', 'messages': [{'role': 'user', 'content': text}], 'max_tokens': 128})
    try:
        with session() as client:
            response = client.request(method, BASES[node] + path, headers=headers, json={**body, **(extra_payload or {})},
                                      timeout=timeout, allow_redirects=False)
    except requests.Timeout:
        return {'task': task, 'request_id': request_id, 'node': node + 1, 'status': None, 'error': 'client_timeout'}
    data = response.json()
    return {'task': task, 'request_id': request_id, 'node': node + 1, 'status': response.status_code,
            'error': data.get('error', {}).get('code'),
            'echo': response.headers.get('X-Agent-Request-ID'),
            'attempt_id': response.headers.get('X-Agent-Attempt-ID'),
            'budget_status': response.headers.get('X-Agent-Budget-Status'),
            'usage_source': response.headers.get('X-Agent-Usage-Source'),
            'provider_tokens': response.headers.get('X-Agent-Provider-Tokens'), 'body_usage': data.get('usage')}


def attempt_id(task, request_id):
    return sha256(f'{request_id}/1/{task}'.encode()).hexdigest()


def rejected(key, other):
    request_id = str(uuid4())
    before = mock()['counts']
    scenarios = [
        ('omitted_task', 400, 'agent_task_required', lambda: raw(key, request_id=request_id)),
        ('omitted_uuid', 400, 'invalid_agent_request', lambda: raw(key, 'repair')),
        ('bad_uuid', 400, 'invalid_agent_request', lambda: raw(key, 'repair', 'not-a-uuid')),
        ('unregistered_task', 403, 'agent_task_forbidden', lambda: raw(key, 'other-task', request_id)),
        ('unbudgeted_task', 403, 'agent_task_forbidden', lambda: raw(key, 'unbudgeted', request_id)),
        ('other_token', 403, 'agent_task_forbidden', lambda: raw(other, 'repair', request_id)),
        ('streaming', 400, 'invalid_agent_request', lambda: raw(key, 'repair', request_id, extra_payload={'stream': True})),
    ]
    for method, path in [('GET', '/v1/models'), ('POST', '/v1/embeddings'), ('POST', '/v1/responses'),
                         ('POST', '/v1/messages'), ('POST', '/v1beta/models/gpt-4o-mini:generateContent'),
                         ('POST', '/v1/videos'), ('POST', '/suno/submit/music')]:
        scenarios.append((path, 403, 'agent_endpoint_forbidden',
                          lambda method=method, path=path: raw(key, method=method, path=path)))
    results = {}
    for name, status, code, call in scenarios:
        results[name] = call()
        assert (results[name]['status'], results[name]['error']) == (status, code), results[name]
    assert mock()['counts'] == before
    return results


def check_gateway(key, other, report):
    report['rejected'] = rejected(key, other)
    uid = str(uuid4())
    first = raw(key, 'replay', uid, case='replay')
    second = raw(key, 'replay', uid, case='replay', node=1)
    assert (first['status'], first['echo'], first['attempt_id'], first['provider_tokens']) == (
        200, uid, attempt_id('replay', uid), '10'), first
    assert (second['status'], second['error']) == (409, 'agent_attempt_conflict'), second
    assert mock()['counts']['replay'] == 1
    report['replay'] = {'http': [first, second], 'ledger': snapshot('replay')}

    barrier = Barrier(2)
    def race(node):
        barrier.wait()
        return raw(key, 'shared-race', str(uuid4()), reserve=100_000, case='shared-race', node=node)
    with ThreadPoolExecutor(2) as pool:
        shared = list(pool.map(race, range(2)))
    assert sorted(result['status'] for result in shared) == [200, 429], shared
    assert next(row for row in shared if row['status'] == 429)['error'] == 'agent_budget_exhausted'
    assert mock()['counts']['shared-race'] == 1
    report['shared_budget_race'] = {'http': shared, 'ledger': snapshot('shared-race')}

    uid = str(uuid4())
    missing = raw(key, 'missing-usage', uid, case='missing-usage')
    assert (missing['status'], missing['echo'], missing['attempt_id'], missing['budget_status'],
            missing['usage_source'], missing['provider_tokens']) == (
                200, uid, attempt_id('missing-usage', uid), 'unknown', 'estimated', None), missing
    report['usage_spoof_rejected'] = {'http': missing, 'ledger': snapshot('missing-usage')}

    uid = str(uuid4())
    timeout = raw(key, 'timeout', uid, case='timeout', reserve=100_000, timeout=1)
    assert timeout['error'] == 'client_timeout', timeout
    withheld = until(lambda: snapshot('timeout'), lambda state: bool(state['attempts'])
                     and state['attempts'][0]['state'] == 'UNKNOWN')
    duplicate = raw(key, 'timeout', uid, case='timeout', node=1)
    assert duplicate['error'] == 'agent_attempt_conflict' and mock()['counts']['timeout'] == 1
    assert withheld['task']['held_tokens'] == 100_000
    report['timeout'] = {'http': [timeout, duplicate], 'ledger': withheld}

    sql("""
        CREATE FUNCTION phase4_fail_settle() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.id='recovery' AND NEW.used_tokens > OLD.used_tokens THEN
                RAISE EXCEPTION 'injected phase4 settlement failure';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER phase4_fail_settle BEFORE UPDATE ON agent_tasks
        FOR EACH ROW EXECUTE FUNCTION phase4_fail_settle();
    """)
    try:
        pending = raw(key, 'recovery', str(uuid4()), case='recovery', node=1)
        pending_ledger = snapshot('recovery')
        assert (pending['status'], pending['budget_status'], pending['provider_tokens']) == (200, 'pending_settlement', '10')
        assert pending_ledger['attempts'][0]['actual_tokens'] == 10
        assert pending_ledger['task']['held_tokens'] > 0 and pending_ledger['task']['used_tokens'] == 0
    finally:
        sql('DROP TRIGGER phase4_fail_settle ON agent_tasks; DROP FUNCTION phase4_fail_settle();')
    settled = until(lambda: snapshot('recovery'), lambda state: state['attempts'][0]['state'] == 'SETTLED')
    assert settled['task']['held_tokens'] == 0 and settled['task']['used_tokens'] == 10
    assert mock()['counts']['recovery'] == 1
    report['recovery'] = {'http': pending, 'pending': pending_ledger, 'settled': settled}


def correlate(worker):
    results = {}
    sent_ids = set()
    for case, entry in worker['cases'].items():
        current = snapshot(entry['gatewayTaskId'])
        sent = [e for e in entry['events'] if e['type'] == 'gateway_request']
        replies = [e for e in entry['events'] if e['type'] == 'gateway_response']
        assert len(sent) == len(replies) and sent, entry
        for request, reply in zip(sent, replies):
            uid = request['gatewayRequestId']
            assert uid not in sent_ids and reply['gatewayRequestId'] == uid
            assert request['gatewayTaskId'] == reply['gatewayTaskId'] == entry['gatewayTaskId']
            sent_ids.add(uid)
            if reply['httpStatus'] == 200:
                assert reply['attemptId'] == attempt_id(entry['gatewayTaskId'], uid)
                assert any(row['id'] == reply['attemptId'] for row in current['attempts'])
        results[case] = current
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--agent', type=Path, required=True)
    parser.add_argument('--python', type=Path, required=True)
    parser.add_argument('--output', type=Path, default=ROOT / 'baseline/.phase4/integration')
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    key, other = provision()
    report = {'postgres': sql('SHOW server_version;')}
    try:
        check_gateway(key, other, report)
        worker_dsn = f'postgresql://gateway:{os.environ["AGENT_LAB_DB_PASSWORD"]}@127.0.0.1:13817/phase4_worker'
        subprocess.run([str(args.python), '-m', 'tests.integration_gateway_worker', '--output', str(out / 'worker.json')],
                       cwd=args.agent, check=True, env={**os.environ, 'CODING_AGENT_GATEWAY_API_KEY': 'sk-' + key,
                           'PHASE4_WORKER_DSN': worker_dsn})
        worker = json.loads((out / 'worker.json').read_text(encoding='utf-8'))
        report['worker_ledger'] = correlate(worker)
        observed = mock()
        report['mock'] = observed
        assert not any(row['task_header_received'] or row['request_header_received'] for row in observed['calls'])
        for case, expected in {'repair': 5, 'parallel-a': 1, 'parallel-b': 1, 'shared-a': 1, 'shared-b': 1,
                               'missing-usage-worker': 1, 'empty-budget': 0}.items():
            assert observed['counts'].get(case, 0) == expected, observed['counts']
        for case_a, case_b in [('parallel-a', 'parallel-b'), ('shared-a', 'shared-b')]:
            a, b = (next(row for row in observed['calls'] if row['case'] == name) for name in (case_a, case_b))
            assert max(a['started'], b['started']) < min(a['finished'], b['finished']), (a, b)
        logs = command(COMPOSE + ['logs', '--no-color', 'gateway', 'gateway2'])
        correlated = [line for line in logs.splitlines() if 'agent_request task=' in line]
        for entry in worker['cases'].values():
            for event in (row for row in entry['events'] if row['type'] == 'gateway_response'):
                assert any(f'request_id={event["gatewayRequestId"]}' in line and
                           f'task="{event["gatewayTaskId"]}"' in line for line in correlated), event
        (out / 'gateway-requests.log').write_text('\n'.join(correlated) + '\n', encoding='utf-8')
        report['passed'] = True
    finally:
        (out / 'gateway.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print('Phase 4 Gateway and Coding-Agent integration passed.')


if __name__ == '__main__':
    main()
