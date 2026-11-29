#!/usr/bin/env python3
"""
Find failing test runs in Claude Code transcripts, and report whether each failing
test was written or edited before it failed.

A test that fails right after it was written is usually a red-phase TDD run. A test
that fails without having been touched beforehand is a candidate for a real catch.
"Touched" means the test's name appears in the input of an earlier Edit, MultiEdit,
Write, NotebookEdit, or Bash call in any transcript. Bash counts because tests are
sometimes written with heredocs.

Recognized output formats: pytest (`FAILED path::name`, `path::name FAILED`,
`ERROR path::name`), vitest (`FAIL  file > ... > name`), and cargo
(`test path::name ... FAILED`).

Only Bash results count, since reading a file that quotes test output isn't a test run.
Each tool result is counted once, keyed by tool_use_id, since forks copy entries
between files.

Usage:
    python3 test_failures.py [--root DIR] [--tsv OUT.tsv]
"""

import argparse
import collections
import datetime
import glob
import json
import os
import re
import sys

PYTEST_SHORT = re.compile(r'^(?:FAILED|ERROR) (\S+?\.py)::(?:\w+::)*(\w+)')
PYTEST_VERBOSE = re.compile(r'^(\S+?\.py)::(?:\w+::)*(\w+)\S* (?:FAILED|ERROR)\b')
VITEST = re.compile(r'^\s*(?:FAIL|×|✗)\s+(\S+\.(?:test|spec)\.\w+) > (?:.* > )?(.+?)(?:\s+\d+ms)?$')
CARGO = re.compile(r'^test (?:\w+::)*(\w+) \.\.\. FAILED')

EDIT_TOOLS = {'Edit', 'MultiEdit', 'Write', 'NotebookEdit', 'Bash'}
SOURCE_PATH = re.compile(r'[\w./~-]+\.(?:py|rs|ts|tsx|R|sql|toml|ya?ml)\b')
SCRATCH_PATH = re.compile(r'claude-scratch-dirs/|scratchpad/|^/tmp/|/tmp/|_probe')
BASH_WRITE =re.compile(r'sed -i|<<|>>?\s*[\w./~"\'$]|\.write\(|write_text\(|open\([^)]*["\']w')


def tool_result_text(item):
    """Return the plain text of a tool_result content item."""
    content = item.get('content')
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(c.get('text', '') for c in content if isinstance(c, dict))
    return ''


def failing_tests(text):
    """Return the set of (file, test name) pairs that a test run's output reports as failing."""
    found = set()
    for line in text.splitlines():
        for pattern in (PYTEST_SHORT, PYTEST_VERBOSE, VITEST):
            match = pattern.match(line)
            if match:
                found.add((match.group(1), match.group(2).strip()))
                break
        else:
            match = CARGO.match(line)
            if match:
                found.add(('', match.group(1)))
    return found


def parse_timestamp(value):
    """Parse a transcript ISO timestamp into an aware datetime."""
    return datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))


def is_test_path(path):
    """Report whether a file path belongs to a test suite: a tests directory, a test module, or a conftest."""
    name = os.path.basename(path)
    return (
        '/tests/' in f'/{path}'
        or name.startswith(('test_', 'conftest'))
        or re.search(r'[._](test|spec)\.\w+$', name) is not None
    )


def edited_source_paths(tool_name, tool_input):
    """Return the non-test files an edit-capable tool call writes, as far as its input shows.

    For Edit, MultiEdit, Write, and NotebookEdit that's the target file. For Bash it's a
    guess: the source-like paths a command mentions, counted only when the command also
    contains something that writes files (`sed -i`, a redirect, a heredoc, or a Python
    write call). Only code and configuration files count, and scratch files and
    throwaway probe scripts don't.
    """
    if tool_name != 'Bash':
        candidates = [tool_input.get('file_path') or tool_input.get('notebook_path') or '']
    elif BASH_WRITE.search(tool_input.get('command', '')):
        candidates = SOURCE_PATH.findall(tool_input['command'])
    else:
        candidates = []
    return frozenset(
        path for path in candidates
        if SOURCE_PATH.fullmatch(path) and not is_test_path(path) and not SCRATCH_PATH.search(path)
    )


def session_key(path, root):
    """Identify the session a transcript belongs to; subagent transcripts map to their parent."""
    relative = os.path.relpath(path, root).split(os.sep)
    return f'{relative[0]}/{relative[1].removesuffix(".jsonl")}'


def scan(root, skip_invalid):
    """Collect edit events and failing test runs from every transcript under root.

    Edits the harness rejected, such as an Edit on a file not yet read, are left out.

    Args:
        root: Directory searched recursively for transcript files.
        skip_invalid: Report lines that are not valid JSON on stderr and skip them, instead of raising.
    """
    edits = []
    edit_ids = set()
    rejected = set()
    commands = {}
    failures = {}
    for path in sorted(glob.glob(os.path.join(root, '**', '*.jsonl'), recursive=True)):
        session = session_key(path, root)
        with open(path) as fh:
            for line_number, line in enumerate(fh, 1):
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError as error:
                    if not skip_invalid:
                        raise
                    print(f'skipping {path}:{line_number}: {error}', file=sys.stderr)
                    continue
                if entry['type'] not in ('user', 'assistant'):
                    continue
                message = entry.get('message')
                if not isinstance(message, dict) or not isinstance(message.get('content'), list):
                    continue
                for item in message['content']:
                    if not isinstance(item, dict):
                        continue
                    if item.get('type') == 'tool_use':
                        tool_input = json.dumps(item.get('input'))
                        if item.get('name') == 'Bash':
                            commands[item['id']] = item['input'].get('command', '')
                        if item.get('name') in EDIT_TOOLS:
                            edit_ids.add(item['id'])
                            edits.append((
                                parse_timestamp(entry['timestamp']),
                                session,
                                item['id'],
                                tool_input,
                                edited_source_paths(item['name'], item['input']),
                            ))
                    elif item.get('type') == 'tool_result' and item['tool_use_id'] in edit_ids and '<tool_use_error>' in tool_result_text(item):
                        rejected.add(item['tool_use_id'])
                    elif item.get('type') == 'tool_result' and item['tool_use_id'] in commands and item['tool_use_id'] not in failures:
                        tests = failing_tests(tool_result_text(item))
                        if tests:
                            failures[item['tool_use_id']] = {
                                'path': path,
                                'line': line_number,
                                'session': session,
                                'timestamp': parse_timestamp(entry['timestamp']),
                                'tests': tests,
                            }
    edits = [edit for edit in edits if edit[2] not in rejected]
    return edits, commands, failures


def last_touch(name, before, own_tool_use_id, edits):
    """Return the most recent edit event mentioning name before the given time, or None.

    The test run's own command counts only when it contains a heredoc, since a command
    can write a test and run it, while a command that only selects a test by name
    doesn't touch it.
    """
    latest = None
    for timestamp, session, tool_use_id, tool_input, _ in edits:
        if tool_use_id == own_tool_use_id:
            if '<<' in tool_input and name in tool_input:
                return (timestamp, session)
            continue
        if timestamp >= before:
            continue
        if name in tool_input and (latest is None or timestamp > latest[0]):
            latest = (timestamp, session)
    return latest


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[1])
    parser.add_argument('--root', default=os.path.expanduser('~/.claude/projects'))
    parser.add_argument('--tsv', help='Write one row per failing test to this file.')
    parser.add_argument('--skip-invalid', action='store_true', help='Skip lines that are not valid JSON, reporting each on stderr.')
    args = parser.parse_args()

    edits, commands, failures = scan(args.root, args.skip_invalid)
    rows = []
    for tool_use_id, failure in failures.items():
        for test_file, name in sorted(failure['tests']):
            touch = last_touch(name, failure['timestamp'], tool_use_id, edits)
            if touch is None:
                status = 'never-touched'
            elif touch[1] == failure['session']:
                status = 'touched-this-session'
            else:
                status = 'touched-other-session'
            rows.append({
                'status': status,
                'touch_age_hours': '' if touch is None else f'{(failure["timestamp"] - touch[0]).total_seconds() / 3600:.1f}',
                'timestamp': failure['timestamp'].isoformat(timespec='seconds'),
                'session': failure['session'],
                'file': os.path.relpath(failure['path'], args.root),
                'line': failure['line'],
                'tool_use_id': tool_use_id,
                'test': f'{test_file}::{name}',
                'command': commands.get(tool_use_id, '').replace('\n', ' ')[:200],
            })

    by_status = collections.Counter(row['status'] for row in rows)
    runs_by_status = collections.Counter()
    for tool_use_id in failures:
        statuses = {row['status'] for row in rows if row['tool_use_id'] == tool_use_id}
        runs_by_status['any-untouched' if statuses - {'touched-this-session'} else 'all-touched-this-session'] += 1
    print(f'{len(edits)} edit events, {len(failures)} failing test runs, {len(rows)} failing tests')
    for status, count in by_status.most_common():
        print(f'  tests {status}: {count}')
    for status, count in runs_by_status.most_common():
        print(f'  runs {status}: {count}')

    if args.tsv:
        if os.path.exists(args.tsv):
            raise FileExistsError(args.tsv)
        with open(args.tsv, 'w') as out:
            columns = list(rows[0])
            out.write('\t'.join(columns) + '\n')
            for row in sorted(rows, key=lambda r: r['timestamp']):
                out.write('\t'.join(str(row[c]) for c in columns) + '\n')


if __name__ == '__main__':
    main()
