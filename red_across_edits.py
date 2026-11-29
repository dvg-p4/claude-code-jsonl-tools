#!/usr/bin/env python3
"""
Find tests that stayed red across an edit to non-test code in Claude Code transcripts.

A test that fails, then fails again after the session edited source code, survived an
implementation attempt. That's the candidate for a TDD catch: the test then went green
either because the code was fixed or because the test was changed, which only reading
the transcript can tell.

The report has one row per session and test, using the first such pair of failing
runs. `test_edited_between` says whether the test's name also appears in an edit
between the two runs, which makes the episode ambiguous.

Usage:
    python3 red_across_edits.py [--root DIR] [--skip-invalid] [--exclude-session ID ...]
"""

import argparse
import collections
import os

from test_failures import scan


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[1])
    parser.add_argument('--root', default=os.path.expanduser('~/.claude/projects'))
    parser.add_argument('--skip-invalid', action='store_true', help='Skip lines that are not valid JSON, reporting each on stderr.')
    parser.add_argument('--exclude-session', action='append', default=[], help='Session UUID to leave out; repeatable.')
    args = parser.parse_args()

    edits, _, failures = scan(args.root, args.skip_invalid)
    edits_by_session = collections.defaultdict(list)
    for edit in edits:
        edits_by_session[edit[1]].append(edit)

    runs_by_test = collections.defaultdict(list)
    for tool_use_id, failure in failures.items():
        if failure['session'].split('/')[1] in args.exclude_session:
            continue
        for test_file, name in failure['tests']:
            runs_by_test[(failure['session'], test_file, name)].append((failure['timestamp'], tool_use_id, failure))

    columns = ['session', 'test', 'first_red', 'first_file', 'first_line', 'second_red', 'second_file', 'second_line', 'source_edits', 'test_edited_between', 'source_paths']
    print('\t'.join(columns))
    for (session, test_file, name), runs in sorted(runs_by_test.items(), key=lambda item: min(run[0] for run in item[1])):
        runs.sort(key=lambda run: run[0])
        for (start, _, first), (end, second_id, second) in zip(runs, runs[1:]):
            between = [edit for edit in edits_by_session[session] if start < edit[0] < end or edit[2] == second_id]
            source_paths = set().union(*(edit[4] for edit in between))
            if not source_paths:
                continue
            test_edited = any(name in edit[3] and (edit[2] != second_id or '<<' in edit[3]) for edit in between)
            row = [
                session,
                f'{test_file}::{name}',
                start.isoformat(timespec='seconds'),
                os.path.relpath(first['path'], args.root),
                first['line'],
                end.isoformat(timespec='seconds'),
                os.path.relpath(second['path'], args.root),
                second['line'],
                sum(1 for edit in between if edit[4]),
                test_edited,
                ' '.join(sorted(os.path.basename(path) for path in source_paths)),
            ]
            print('\t'.join(str(value) for value in row))
            break


if __name__ == '__main__':
    main()
