"""Programmable local OpenAI-compatible Provider for the Phase 4 fixtures."""
from collections import Counter
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
from threading import Barrier, BrokenBarrierError, Lock
import time


lock = Lock()
counts = Counter()
calls = []
TEST = 'tests/test_calc.py'
parallel = {'parallel-a': Barrier(2, timeout=8), 'shared-a': Barrier(2, timeout=8)}
parallel['parallel-b'] = parallel['parallel-a']
parallel['shared-b'] = parallel['shared-a']


def decision(case, messages):
    if case != 'repair':
        return 'finish', {'answer': 'Read-only integration observation.'}
    observations = [json.loads(msg['content']) for msg in messages if msg['role'] == 'tool']
    step = len(observations)
    if step == 0:
        return 'run_tests', {'target': TEST}
    if step == 1:
        return 'read_file', {'path': 'calc.py'}
    if step == 2:
        return 'replace_lines', {'snapshot_id': observations[-1]['data']['snapshot_id'],
                                 'start': 2, 'end': 2, 'new_text': '    return a + b\n'}
    if step == 3:
        return 'run_tests', {'target': TEST}
    return 'finish', {'answer': 'Repaired add and reran the fixed regression.', 'outcome': 'completed',
                      'evidence': 'calc.py changed; tests/test_calc.py now passes.'}


class Mock(BaseHTTPRequestHandler):
    def do_GET(self):
        with lock:
            if self.path == '/counts':
                data = {'gpt-4o-mini': sum(counts.values())}
            elif self.path == '/phase4':
                data = {'counts': dict(counts), 'calls': [dict(row) for row in calls]}
            else:
                self.send_error(404)
                return
        self.write_json(data)

    def do_POST(self):
        if self.path != '/v1/chat/completions':
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        messages = request['messages']
        prompt = next((msg.get('content') or '' for msg in messages
                       if msg['role'] == 'user' and (msg.get('content') or '').startswith(('Coding task:', 'phase4:'))), '')
        match = re.search(r'PHASE4_([a-z-]+)|^phase4:([a-z-]+)', prompt)
        case = next(value for value in match.groups() if value) if match else 'ordinary'
        with lock:
            counts[case] += 1
            record = {'case': case, 'call': counts[case], 'model': request['model'], 'started': time.time(),
                      'task_header_received': 'X-Agent-Task-ID' in self.headers,
                      'request_header_received': 'X-Agent-Request-ID' in self.headers}
            calls.append(record)
        message = {'role': 'assistant', 'content': 'mock-ok'}
        reason = 'stop'
        if request.get('tools'):
            action, args = decision(case, messages)
            record['tool'] = action
            message = {'role': 'assistant', 'content': None, 'tool_calls': [{
                'id': f'call-{case}-{record["call"]}', 'type': 'function',
                'function': {'name': action, 'arguments': json.dumps(args)},
            }]}
            reason = 'tool_calls'
        if case in parallel:
            try:
                parallel[case].wait()
            except BrokenBarrierError:
                self.send_error(504, 'Timed out waiting for the other concurrent request')
                return
        if case == 'shared-race':
            time.sleep(0.7)
        if case == 'timeout':
            time.sleep(9)
        result = {'id': f'chatcmpl-{case}-{record["call"]}', 'object': 'chat.completion',
                  'model': request['model'], 'created': 1,
                  'choices': [{'index': 0, 'finish_reason': reason, 'message': message}]}
        if case not in ('missing-usage', 'missing-usage-worker'):
            total = 100_000 if case == 'shared-race' else 10
            result['usage'] = {'prompt_tokens': total - 2, 'completion_tokens': 2, 'total_tokens': total}
        with lock:
            record['finished'] = time.time()
        self.write_json(result, spoof=case == 'missing-usage')

    def write_json(self, value, *, spoof=False):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        if spoof:
            for name, value in {'X-Agent-Request-ID': 'spoof', 'X-Agent-Attempt-ID': 'a' * 64,
                                'X-Agent-Budget-Status': 'settled', 'X-Agent-Usage-Source': 'provider',
                                'X-Agent-Provider-Tokens': '999'}.items():
                self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0', 8080), Mock).serve_forever()
