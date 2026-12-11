"""Audit committed release deltas without printing credential values."""
import argparse
import gzip
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
import tempfile


PATTERNS = {
    'provider_key': rb'(?<![A-Za-z0-9])(?:sk-(?:proj-|svcacct-|agent_)?[A-Za-z0-9_-]{30,}|'
                    rb'agent_[A-Za-z0-9]{32,80})(?![A-Za-z0-9])',
    'github_key': rb'\b(?:gh[pousr]_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{30,})\b',
    'google_api_key': rb'\bAIza[A-Za-z0-9_-]{35}\b',
    'aws_access_key': rb'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b',
    'private_key': rb'-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----',
    'database_uri_password': rb'(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|rediss?)://'
                             rb'[^\s:/@{}\x22\x27]+:[^\s/@{}\x22\x27]+@',
    'literal_postgres_password': rb'(?im)^\s*POSTGRES_PASSWORD\s*:\s*[\x22\x27]?[a-z0-9_!.-]{4,}'
                                 rb'[\x22\x27]?\s*$',
}
COMPILED = {name: re.compile(pattern) for name, pattern in PATTERNS.items()}


def git(repo, *args, **kwargs):
    return subprocess.run(['git', '-C', repo, '-c', f'safe.directory={repo}', *args], check=True, **kwargs)


def forbidden_artifact(path):
    name = PurePosixPath(path)
    return (name.suffix.lower() in {'.db', '.sqlite', '.sqlite3', '.db-wal', '.dump', '.pyc'}
            or name.name in {'.local-password', '.monitor-key', 'debug.log'}
            or (name.name.startswith('.env') and name.name not in {'.env.example', '.env.template'})
            or any(part in {'__pycache__', 'node_modules', '.release'} or part.startswith('.phase')
                   for part in name.parts))


def scan(repo, base, ref, seen):
    raw = git(repo, 'diff', '--name-only', '-z', '--diff-filter=ACMR', base, ref, stdout=subprocess.PIPE).stdout
    paths = {item.decode('utf-8') for item in raw.split(b'\0') if item}
    result = {'ref': ref, 'paths': len(paths), 'expanded_gzip': 0, 'findings': []}
    with tempfile.TemporaryFile() as archive:
        git(repo, 'archive', '--format=tar', ref, stdout=archive)
        archive.seek(0)
        with tarfile.open(fileobj=archive) as tree:
            for member in tree:
                if member.name not in paths or not member.isfile():
                    continue
                data = tree.extractfile(member).read()
                kinds = set()
                if forbidden_artifact(member.name) or data.startswith((b'SQLite format 3\0', b'PGDMP')):
                    kinds.add('runtime_artifact')
                if member.name.endswith('.gz'):
                    data = gzip.decompress(data)
                    result['expanded_gzip'] += 1
                kinds.update(name for name, pattern in COMPILED.items() if pattern.search(data))
                for name in sorted(kinds):
                    finding = (member.name, name)
                    if finding not in seen:
                        result['findings'].append({'path': member.name, 'kind': name})
                        seen.add(finding)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--repo', default='.')
    parser.add_argument('--base', required=True)
    parser.add_argument('--ref', default='HEAD')
    parser.add_argument('--history', action='store_true')
    args = parser.parse_args()
    # The release tree always has its own findings even if they previously occurred in history.
    repo = Path(args.repo).resolve().as_posix()
    report = {'release': scan(repo, args.base, args.ref, set())}
    if args.history:
        revisions = git(repo, 'rev-list', '--reverse', f'{args.base}..{args.ref}',
                        stdout=subprocess.PIPE, text=True).stdout.splitlines()
        seen = set()
        report['history'] = [scan(repo, args.base, revision, seen) for revision in revisions]
    print(json.dumps(report, indent=2, ensure_ascii=True))
    return int(bool(report['release']['findings']))


if __name__ == '__main__':
    raise SystemExit(main())
