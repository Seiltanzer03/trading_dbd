#!/usr/bin/env python3
"""Recover already collected public chart bars from completed main runs."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile

from seiltanzer.reference_market_history import MAX_ARCHIVES
from seiltanzer.reference_market_series import SYMBOLS

MAX_ZIP_BYTES = 20_000_000
MAX_SOURCE_JSON_BYTES = 72_000_000
MAX_RESTORED_BYTES = 112_000_000


def reference_sources_from_archive(raw, digest):
    if len(raw) > MAX_ZIP_BYTES or 'sha256:' + sha256(raw).hexdigest() != digest:
        raise ValueError('REFERENCE_ARCHIVE_DIGEST_MISMATCH')
    with ZipFile(BytesIO(raw)) as archive:
        members = [item for item in archive.infolist() if item.filename == 'refreshed_sources.json']
        if len(members) != 1 or members[0].file_size > MAX_SOURCE_JSON_BYTES:
            raise ValueError('REFERENCE_ARCHIVE_MEMBER_INVALID')
        with archive.open(members[0]) as source:
            data = json.loads(source.read(MAX_SOURCE_JSON_BYTES + 1))
    sources = data.get('family_target_sources') if isinstance(data, dict) else None
    if not isinstance(sources, list) or not 1 <= len(sources) <= len(SYMBOLS):
        raise ValueError('REFERENCE_ARCHIVE_TARGETS_UNAVAILABLE')
    return sources


def _read(url, token, deadline, limit):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('REFERENCE_ARCHIVE_READ_BUDGET')
    request = Request(url, headers={'Accept': 'application/vnd.github+json',
                                    'User-Agent': 'seiltanzer-reference-history'})
    if token:
        # A signed artifact redirect does not receive the GitHub token.
        request.add_unredirected_header('Authorization', 'Bearer ' + token)
    with urlopen(request, timeout=min(remaining, 12.)) as response:
        payload = response.read(limit + 1)
    if len(payload) > limit:
        raise ValueError('REFERENCE_ARCHIVE_RESPONSE_OVER_BOUND')
    return payload


def _select_runs(runs, now):
    groups = [[] for _ in range(MAX_ARCHIVES)]
    for run in runs:
        sha = run.get('head_sha', '')
        if (type(run.get('id')) is not int or run.get('head_branch') != 'main'
                or run.get('conclusion') != 'success' or not isinstance(sha, str)
                or re.fullmatch('[0-9a-f]{40}', sha) is None):
            continue
        stamp = datetime.fromisoformat(run['created_at'].replace('Z', '+00:00'))
        age = (now - stamp).total_seconds() / 86400
        for index, (lower, upper) in enumerate(((0, 7), (7, 14), (14, 22), (22, 30))):
            if lower <= age < upper:
                groups[index].append((age, run['id'], sha))
                break
    # The latest result carries forward accumulated history. The older windows
    # provide coverage on the first run and after a missed publication.
    return [min(group) if i == 0 else max(group) for i, group in enumerate(groups) if group]


def restore(repo, token):
    if re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo) is None:
        raise ValueError('REFERENCE_ARCHIVE_REPOSITORY_INVALID')
    base = f'https://api.github.com/repos/{repo}/actions'
    query = urlencode({'branch': 'main', 'status': 'success', 'per_page': 100})
    deadline = time.monotonic() + 55
    runs = json.loads(_read(f'{base}/workflows/mathematical-edge.yml/runs?{query}', token,
                            deadline, 1_500_000))['workflow_runs']
    archives = []
    for _, run_id, head in _select_runs(runs, datetime.now(timezone.utc)):
        try:
            if deadline <= time.monotonic():
                break
            metadata = json.loads(_read(f'{base}/runs/{run_id}/artifacts', token, deadline, 350_000))
            artifacts = [row for row in metadata['artifacts']
                         if row.get('name') == f'mathematical-edge-{head}'
                         and row.get('expired') is False
                         and type(row.get('id')) is int
                         and 0 < row.get('size_in_bytes', 0) <= MAX_ZIP_BYTES]
            if len(artifacts) != 1:
                continue
            artifact = artifacts[0]
            raw = _read(f"{base}/artifacts/{artifact['id']}/zip", token, deadline, MAX_ZIP_BYTES)
            archives.append(reference_sources_from_archive(raw, artifact.get('digest')))
            print(f'REFERENCE_ARCHIVE_RESTORED run_id={run_id}')
        except (OSError, ValueError, TypeError, KeyError, BadZipFile) as exc:
            print(f'REFERENCE_ARCHIVE_UNAVAILABLE run_id={run_id} reason={type(exc).__name__}')
    return archives


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        archives = restore(os.environ.get('GITHUB_REPOSITORY', ''), os.environ.get('GH_TOKEN'))
        raw = json.dumps(archives, allow_nan=False, separators=(',', ':')).encode()
        if len(raw) > MAX_RESTORED_BYTES:
            raise ValueError('REFERENCE_ARCHIVE_MERGE_INPUT_OVER_BOUND')
        args.output.write_bytes(raw)
        print(f'REFERENCE_ARCHIVES_READY count={len(archives)}')
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f'REFERENCE_ARCHIVES_UNAVAILABLE reason={type(exc).__name__}')


if __name__ == '__main__':
    main()
