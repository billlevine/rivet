"""Tests for pinned source freezing, strict validation, conflicts, and replacement identity."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import build
import dg_write


def run_cli(script, *args, cwd=None, stdin=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith('DG_')}
    return subprocess.run(
        [sys.executable, str(ROOT / script), *map(str, args)],
        cwd=cwd,
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
    )


def git(repo, *args):
    done = subprocess.run(
        ['git', '-c', 'commit.gpgsign=false', *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            'GIT_AUTHOR_NAME': 'test',
            'GIT_AUTHOR_EMAIL': 'test',
            'GIT_COMMITTER_NAME': 'test',
            'GIT_COMMITTER_EMAIL': 'test',
        },
    )
    return done.stdout.strip()


def snapshot_dir(directory):
    if not directory.exists():
        return {}
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in sorted(directory.rglob('*'))
        if path.is_file()
    }


def conflict_block(ours, theirs):
    return '\n'.join(['<' * 7 + ' ours', ours, '=' * 7, theirs, '>' * 7 + ' theirs', ''])


class FreezeAndValidationTests(unittest.TestCase):
    def _init_repo(self, repo):
        git(repo, 'init', '-q', '-b', 'main')
        (repo / 'guides').mkdir(parents=True, exist_ok=True)
        (repo / 'guides' / 'note.md').write_text('A durable engineering reason.\n', encoding='utf-8')
        git(repo, 'add', 'guides/note.md')
        git(repo, 'commit', '-q', '-m', 'base')
        return repo

    def test_freeze_hashes_content_and_is_idempotent(self):
        with tempfile.TemporaryDirectory(prefix='rivet-freeze-') as tmp:
            repo = self._init_repo(Path(tmp))
            sources = repo / '.rivet' / 'sources'
            body = b'A durable engineering reason.\n'
            expected = f"guides-note-{hashlib.sha256(body).hexdigest()[:12]}.md"

            first = run_cli('dg_write.py', 'freeze', repo / 'guides' / 'note.md', '--sources', sources, '--json')
            self.assertEqual(0, first.returncode, first.stdout + first.stderr)
            row = json.loads(first.stdout.strip())
            self.assertEqual('accepted', row['outcome'])
            self.assertEqual(expected, row['ref'])
            frozen = sources / expected
            self.assertEqual(body, frozen.read_bytes())
            mtime = frozen.stat().st_mtime_ns

            second = run_cli('dg_write.py', 'freeze', repo / 'guides' / 'note.md', '--sources', sources, '--json')
            self.assertEqual(0, second.returncode, second.stdout + second.stderr)
            self.assertEqual('merged', json.loads(second.stdout.strip())['outcome'])
            self.assertEqual(mtime, frozen.stat().st_mtime_ns)

    def test_freeze_refuses_invalid_inputs_and_writes_nothing(self):
        with tempfile.TemporaryDirectory(prefix='rivet-freeze-bad-') as tmp, tempfile.TemporaryDirectory(
            prefix='rivet-outside-'
        ) as out_tmp:
            repo = self._init_repo(Path(tmp))
            sources = repo / '.rivet' / 'sources'
            (repo / 'guides' / 'untracked.md').write_text('Untracked note.\n', encoding='utf-8')
            (repo / 'guides' / 'link.md').symlink_to('note.md')
            (repo / 'guides' / 'sub').mkdir()
            (repo / 'guides' / 'sub' / 'inner.md').write_text('Inside dir.\n', encoding='utf-8')
            (repo / 'guides' / 'dirlink').symlink_to('sub')
            (repo / 'guides' / 'binary.md').write_bytes(b'\xff\xfe\x00')
            (repo / 'guides' / 'conflicted.md').write_text(conflict_block('a', 'b'), encoding='utf-8')
            host_fragment = '/' + 'home/' + 'secret-user/path.md'
            (repo / 'guides' / 'host.md').write_text(f'See {host_fragment}.\n', encoding='utf-8')
            email_addr = 'person' + '@' + 'example' + '.invalid'
            (repo / 'guides' / 'addr.md').write_text(f'Contact {email_addr}.\n', encoding='utf-8')
            (repo / 'guides' / 'ticket.md').write_text('Reason.\nSee TICKET-42.\n', encoding='utf-8')
            git(
                repo, 'add',
                'guides/link.md', 'guides/sub/inner.md', 'guides/dirlink',
                'guides/binary.md', 'guides/conflicted.md', 'guides/host.md',
                'guides/addr.md', 'guides/ticket.md',
            )
            outside = Path(out_tmp) / 'external.md'
            outside.write_text('Outside.\n', encoding='utf-8')

            before = snapshot_dir(sources)
            cases = [
                (repo / 'guides' / 'link.md', [], 'symlink', None),
                (repo / 'guides' / 'dirlink' / 'inner.md', [], 'symlink', None),
                (repo / 'guides' / 'untracked.md', [], 'not tracked', None),
                (repo / 'guides' / 'missing.md', [], 'not a file', None),
                (outside, ['--root', str(repo)], 'outside the repository', None),
                (repo / '..' / 'external.md', ['--root', str(repo)], 'outside the repository', None),
                (repo / 'guides' / 'binary.md', [], 'UTF-8', None),
                (repo / 'guides' / 'conflicted.md', [], 'conflict marker', None),
                (repo / 'guides' / 'host.md', [], 'host path or an address', 'secret-user'),
                (repo / 'guides' / 'addr.md', [], 'host path or an address', 'person'),
                (
                    repo / 'guides' / 'ticket.md',
                    ['--deny-pattern', r'\bTICKET-[0-9]+\b'],
                    'guides/ticket.md:2 matches a forbidden pattern',
                    'TICKET-42',
                ),
            ]
            for target, extra, expected_msg, must_not_leak in cases:
                with self.subTest(target=str(target)):
                    res = run_cli('dg_write.py', 'freeze', target, '--sources', sources, *extra)
                    self.assertNotEqual(0, res.returncode, res.stdout + res.stderr)
                    combined = res.stdout + res.stderr
                    self.assertIn(expected_msg, combined)
                    if must_not_leak:
                        self.assertNotIn(must_not_leak, combined)
                    self.assertEqual(before, snapshot_dir(sources))

    def test_pinned_sources_validation_detects_hash_uncited_and_private_text(self):
        with tempfile.TemporaryDirectory(prefix='rivet-pinned-') as tmp:
            base = Path(tmp)
            graph = base / 'graph'
            sources = graph / 'sources'
            sources.mkdir(parents=True)
            body = b'Standalone evidence with durable facts.\n'
            valid_name = build.frozen_name('evidence', body)
            (sources / valid_name).write_bytes(body)
            add = run_cli(
                'dg_write.py', 'add', '--records', graph, '--sources', sources,
                '--label', 'durable-facts', '--kind', 'decision', '--topic', 'policy',
                '--title', 'Durable evidence facts', '--claim', 'Standalone evidence with durable facts.',
                '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
                '--date', '2025-01-01', '--source', f'{valid_name}:1-1',
            )
            self.assertEqual(0, add.returncode, add.stdout + add.stderr)

            # Clean control passes.
            ok = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', 'none', '--pinned-sources',
            )
            self.assertEqual(0, ok.returncode, ok.stdout + ok.stderr)

            # Wrong content hash fails.
            bad_hash = sources / ('fixture-' + '0' * 12 + '.md')
            bad_hash.write_bytes(body)
            fail_hash = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', 'none', '--pinned-sources',
            )
            self.assertNotEqual(0, fail_hash.returncode)
            self.assertIn('does not match its content hash', fail_hash.stdout)
            bad_hash.unlink()

            # Uncited frozen copy fails.
            uncited_body = b'Uncited extra document.\n'
            uncited = sources / build.frozen_name('extra', uncited_body)
            uncited.write_bytes(uncited_body)
            fail_uncited = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', 'none', '--pinned-sources',
            )
            self.assertNotEqual(0, fail_uncited.returncode)
            self.assertIn('cited by no record or edge', fail_uncited.stdout)
            uncited.unlink()

            # Private host path in cited frozen source fails.
            private_body = ('Durable rule referencing ' + '/' + 'home/' + 'sample.\n').encode('utf-8')
            private_name = build.frozen_name('private', private_body)
            (sources / private_name).write_bytes(private_body)
            add_priv = run_cli(
                'dg_write.py', 'add', '--records', graph, '--sources', sources,
                '--label', 'private-rule', '--kind', 'decision', '--topic', 'policy',
                '--title', 'Durable rule', '--claim', 'Durable rule referencing sample.',
                '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
                '--date', '2025-01-02', '--source', f'{private_name}:1-1',
            )
            self.assertEqual(0, add_priv.returncode, add_priv.stdout + add_priv.stderr)
            fail_priv = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', 'none', '--pinned-sources',
            )
            self.assertNotEqual(0, fail_priv.returncode)
            self.assertIn('holds a host path or an address', fail_priv.stdout)

    def test_short_claim_and_edge_note_checks(self):
        with tempfile.TemporaryDirectory(prefix='rivet-short-') as tmp:
            base = Path(tmp)
            graph = base / 'graph'
            sources = base / 'sources'
            sources.mkdir()
            (sources / 'gamma.md').write_text('Gamma is the third letter.\n', encoding='utf-8')
            (sources / 'delta.md').write_text('Delta is the fourth letter.\n', encoding='utf-8')
            (sources / 'neither.md').write_text('Nothing relevant is said here.\n', encoding='utf-8')
            (sources / 'join.md').write_text('The first line ends with alpha\nbeta begins the second\n', encoding='utf-8')

            def add_rec(label, title, claim, *spans, force=False):
                cmd = [
                    'add', '--records', graph, '--sources', sources,
                    '--label', label, '--kind', 'decision', '--topic', 'letters',
                    '--title', title, '--claim', claim, '--actor', 'author',
                    '--authority', 'unspecified', '--state', 'accepted', '--date', '2025-01-01',
                ]
                for span in spans:
                    cmd += ['--source', span]
                if force:
                    cmd.append('--force')
                return run_cli('dg_write.py', *cmd)

            # 1-word short claim whose span does not hold the word is held on add and fails check.
            held = add_rec('short-bad', 'Gamma', 'Gamma', 'neither.md:1-1')
            self.assertEqual(1, held.returncode)
            self.assertIn('short_span_unsupported', held.stdout)

            forced = add_rec('short-bad', 'Gamma', 'Gamma', 'neither.md:1-1', force=True)
            self.assertEqual(0, forced.returncode, forced.stdout + forced.stderr)
            bad_check = run_cli('dg_write.py', 'check', '--records', graph, '--sources', sources, '--against', 'none')
            self.assertNotEqual(0, bad_check.returncode)
            self.assertIn('short_span_unsupported', bad_check.stdout)
            self.assertIn('gamma', bad_check.stdout)

            # Fresh graph: 2-word short claim missing words fails check.
            graph2 = base / 'graph2'
            res2 = run_cli(
                'dg_write.py', 'add', '--records', graph2, '--sources', sources,
                '--label', 'two-bad', '--kind', 'decision', '--topic', 'letters',
                '--title', 'Gamma delta', '--claim', 'Gamma delta', '--actor', 'author',
                '--authority', 'unspecified', '--state', 'accepted', '--date', '2025-01-01',
                '--source', 'neither.md:1-1', '--force',
            )
            self.assertEqual(0, res2.returncode)
            chk2 = run_cli('dg_write.py', 'check', '--records', graph2, '--sources', sources, '--against', 'none')
            self.assertNotEqual(0, chk2.returncode)
            self.assertIn('short_span_unsupported', chk2.stdout)

            # Fresh graph: 1-word supported, 2-word union across two spans, and line-boundary words all pass.
            graph3 = base / 'graph3'
            for args in (
                ('one-ok', 'Gamma', 'Gamma', ['gamma.md:1-1']),
                ('union-ok', 'Delta', 'Gamma', ['gamma.md:1-1', 'delta.md:1-1']),
                ('join-ok', 'Alpha beta', 'Alpha beta', ['join.md:1-2']),
            ):
                cmd = [
                    'add', '--records', graph3, '--sources', sources,
                    '--label', args[0], '--kind', 'decision', '--topic', 'letters',
                    '--title', args[1], '--claim', args[2], '--actor', 'author',
                    '--authority', 'unspecified', '--state', 'accepted', '--date', '2025-01-01',
                ]
                for sp in args[3]:
                    cmd += ['--source', sp]
                r = run_cli('dg_write.py', *cmd)
                self.assertEqual(0, r.returncode, r.stdout + r.stderr)
            ok3 = run_cli('dg_write.py', 'check', '--records', graph3, '--sources', sources, '--against', 'none')
            self.assertEqual(0, ok3.returncode, ok3.stdout + ok3.stderr)

            # Short edge note unsupported by its cited span fails check.
            id_a = dg_write.derive_id('one-ok')
            id_b = dg_write.derive_id('join-ok')
            edge_res = run_cli(
                'dg_write.py', 'link', '--records', graph3, '--sources', sources,
                '--from', id_a, '--to', id_b, '--relation', 'supports',
                '--note', 'gamma', '--source', 'neither.md:1-1', '--force',
            )
            self.assertEqual(0, edge_res.returncode, edge_res.stdout + edge_res.stderr)
            edge_chk = run_cli('dg_write.py', 'check', '--records', graph3, '--sources', sources, '--against', 'none')
            self.assertNotEqual(0, edge_chk.returncode)
            self.assertIn('short_span_unsupported', edge_chk.stdout)
            self.assertIn(f'{id_a} supports {id_b}', edge_chk.stdout)

    def test_edge_must_cite_lines_ahead_of_short_text(self):
        for note in ('quartz nebula', 'quartz nebula volcano'):
            for cited_exists in (False, True):
                with self.subTest(note=note, cited_exists=cited_exists):
                    with tempfile.TemporaryDirectory(prefix='rivet-uncited-edge-') as tmp:
                        base = Path(tmp)
                        graph = base / 'graph'
                        sources = base / 'sources'
                        sources.mkdir()
                        (sources / 'delta.md').write_text('Delta is the fourth letter.\n', encoding='utf-8')
                        (sources / 'gamma.md').write_text('Gamma is the third letter.\n', encoding='utf-8')

                        def mk(label, kind, title, claim, span):
                            r = run_cli(
                                'dg_write.py', 'add', '--records', graph, '--sources', sources,
                                '--label', label, '--kind', kind, '--topic', 'letters',
                                '--title', title, '--claim', claim, '--actor', 'author',
                                '--authority', 'unspecified', '--state', 'accepted',
                                '--date', '2025-01-01', '--source', span,
                            )
                            self.assertEqual(0, r.returncode, r.stdout + r.stderr)
                            return dg_write.derive_id(label)

                        holder = mk('holder', 'decision', 'Delta', 'Delta', 'delta.md:1-1')
                        cond = mk('cond', 'requirement', 'Fourth letter', 'Fourth letter', 'delta.md:1-1')
                        other_h = mk('other-h', 'decision', 'Gamma', 'Gamma', 'gamma.md:1-1')
                        other_c = mk('other-c', 'requirement', 'Third letter', 'Third letter', 'gamma.md:1-1')

                        if cited_exists:
                            ok_edge = run_cli(
                                'dg_write.py', 'link', '--records', graph, '--sources', sources,
                                '--from', other_h, '--to', other_c, '--relation', 'requires',
                                '--note', 'gamma is the third letter', '--source', 'gamma.md:1-1',
                            )
                            self.assertEqual(0, ok_edge.returncode, ok_edge.stdout + ok_edge.stderr)

                        # Default link refuses uncited structural edge.
                        refused = run_cli(
                            'dg_write.py', 'link', '--records', graph, '--sources', sources,
                            '--from', holder, '--to', cond, '--relation', 'requires', '--note', note,
                        )
                        self.assertNotEqual(0, refused.returncode)
                        self.assertIn('cites no lines', refused.stdout)

                        # Even if written via legacy opt-out, default check fails citing no lines ahead of short text.
                        legacy_link = run_cli(
                            'dg_write.py', 'link', '--records', graph, '--sources', sources,
                            '--from', holder, '--to', cond, '--relation', 'requires', '--note', note,
                            '--allow-uncited-structural',
                        )
                        self.assertEqual(0, legacy_link.returncode, legacy_link.stdout + legacy_link.stderr)
                        chk = run_cli('dg_write.py', 'check', '--records', graph, '--sources', sources, '--against', 'none')
                        self.assertNotEqual(0, chk.returncode)
                        self.assertIn('cites no lines', chk.stdout)
                        self.assertIn(f'{holder} requires {cond}', chk.stdout)
                        self.assertNotIn(f'{other_h} requires {other_c}', chk.stdout)
                        self.assertNotIn('short_span_unsupported', chk.stdout)

    def test_lone_carriage_return_exact_line_numbering_and_unreadable_files(self):
        with tempfile.TemporaryDirectory(prefix='rivet-cr-') as tmp:
            base = Path(tmp)
            graph = base / 'graph'
            sources = base / 'sources'
            sources.mkdir()
            # LF-only numbering puts `Delta` on line 2; universal-newlines would put `Quartz nebula` there.
            (sources / 'cr.md').write_bytes(b'Alpha\rQuartz nebula\nDelta\n')

            add = run_cli(
                'dg_write.py', 'add', '--records', graph, '--sources', sources,
                '--label', 'cr-rec', '--kind', 'decision', '--topic', 'lines',
                '--title', 'Quartz nebula', '--claim', 'Quartz nebula', '--actor', 'author',
                '--authority', 'unspecified', '--state', 'accepted', '--date', '2025-01-01',
                '--source', 'cr.md:2-2', '--force',
            )
            self.assertEqual(0, add.returncode, add.stdout + add.stderr)
            chk = run_cli('dg_write.py', 'check', '--records', graph, '--sources', sources, '--against', 'none')
            self.assertNotEqual(0, chk.returncode)
            self.assertIn('short_span_unsupported', chk.stdout)

            # Edge citing line 2 also fails.
            add_ok = run_cli(
                'dg_write.py', 'add', '--records', graph, '--sources', sources,
                '--label', 'cr-delta', '--kind', 'decision', '--topic', 'lines',
                '--title', 'Delta', '--claim', 'Delta', '--actor', 'author',
                '--authority', 'unspecified', '--state', 'accepted', '--date', '2025-01-01',
                '--source', 'cr.md:2-2',
            )
            self.assertEqual(0, add_ok.returncode, add_ok.stdout + add_ok.stderr)
            id_a = dg_write.derive_id('cr-delta')
            id_b = dg_write.derive_id('cr-rec')
            run_cli(
                'dg_write.py', 'link', '--records', graph, '--sources', sources,
                '--from', id_a, '--to', id_b, '--relation', 'supports',
                '--note', 'Quartz nebula', '--source', 'cr.md:2-2', '--force',
            )
            chk_edge = run_cli('dg_write.py', 'check', '--records', graph, '--sources', sources, '--against', 'none')
            self.assertNotEqual(0, chk_edge.returncode)
            self.assertIn(f'{id_a} supports {id_b}', chk_edge.stdout)

            # Missing or non-UTF-8 capture files stop cleanly without traceback or absolute path leak.
            missing = base / 'missing.json'
            res_missing = run_cli('dg_write.py', 'check', '--records', missing, '--sources', sources, '--against', 'none')
            self.assertNotEqual(0, res_missing.returncode)
            self.assertIn('missing.json', res_missing.stdout)
            self.assertNotIn(str(base), res_missing.stdout + res_missing.stderr)
            self.assertNotIn('Traceback', res_missing.stdout + res_missing.stderr)

            bad_utf8 = base / 'bad.json'
            bad_utf8.write_bytes(b'\xff\xfe not utf8')
            res_bad = run_cli('dg_write.py', 'check', '--records', bad_utf8, '--sources', sources, '--against', 'none')
            self.assertNotEqual(0, res_bad.returncode)
            self.assertIn('bad.json', res_bad.stdout)
            self.assertNotIn(str(base), res_bad.stdout + res_bad.stderr)
            self.assertNotIn('Traceback', res_bad.stdout + res_bad.stderr)

    def test_conflict_markers_stop_commands_without_false_positives(self):
        cases = [
            ('<' * 7 + ' a\nx\n' + '=' * 7 + '\ny\n' + '>' * 7 + ' b\n', True),
            ('<' * 7 + ' a\nx\n', False),
            ('>' * 7 + ' b\nx\n', False),
            ('>' * 7 + ' b\nx\n' + '<' * 7 + ' a\n', False),
            ('inline ' + '<' * 7 + ' a\ninline ' + '>' * 7 + ' b\n', False),
            ('<' * 7 + ' quoted\ntext\n' + '>' * 7 + ' quoted\n', True),
            ('  ' + '<' * 7 + ' quoted\ntext\n  ' + '>' * 7 + ' quoted\n', False),
            ('', False),
        ]
        for text, expected in cases:
            self.assertIs(expected, build.conflicted(text), repr(text))

        with tempfile.TemporaryDirectory(prefix='rivet-conflict-') as tmp:
            base = Path(tmp)
            graph = base / 'graph'
            sources = base / 'sources'
            sources.mkdir()
            (sources / 'notes.md').write_text('Keep durable logs.\n', encoding='utf-8')
            add = run_cli(
                'dg_write.py', 'add', '--records', graph, '--sources', sources,
                '--label', 'durable-logs', '--kind', 'decision', '--topic', 'logs',
                '--title', 'Keep durable logs', '--claim', 'Keep durable logs.',
                '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
                '--date', '2025-01-01', '--source', 'notes.md:1-1',
            )
            self.assertEqual(0, add.returncode)
            ident = dg_write.derive_id('durable-logs')
            rec_file = graph / 'records' / f'{ident}.json'
            rec_file.write_text(conflict_block('one', 'two'), encoding='utf-8')
            before = snapshot_dir(graph)

            for cmd in (
                ('check', '--records', graph, '--sources', sources, '--against', 'none'),
                ('add', '--records', graph, '--sources', sources, '--label', 'other', '--kind', 'decision',
                 '--topic', 'logs', '--title', 'Other', '--claim', 'Keep durable logs.', '--actor', 'author',
                 '--authority', 'unspecified', '--state', 'accepted', '--date', '2025-01-02', '--source', 'notes.md:1-1'),
            ):
                res = run_cli('dg_write.py', *cmd)
                self.assertNotEqual(0, res.returncode)
                self.assertIn('conflict_marker', res.stdout)
                self.assertIn('Do not edit it by hand', res.stdout)
                self.assertEqual(before, snapshot_dir(graph))

            built = run_cli('build.py', '--records', graph, '--sources', sources, '--out', base / 'store')
            self.assertNotEqual(0, built.returncode)
            self.assertIn('conflict marker', built.stderr)

    def test_replacement_identity_and_forced_causes_preview(self):
        desc = {
            'claim': 'Alpha beta gamma delta.',
            'kind': 'decision',
            'topic': 'tests',
            'title': 'Alpha beta gamma delta',
            'actor': 'author',
            'authority': 'unspecified',
            'state': 'accepted',
            'date': '2025-01-07',
        }
        base_label = 'decision-2025-01-07-alpha-beta-gamma-delta'
        taken = {dg_write.derive_id(base_label)}
        self.assertEqual(base_label, dg_write.replacement_label(base_label, desc, set(), 'r-any'))
        one = dg_write.replacement_label(base_label, desc, taken, 'r-one')
        two = dg_write.replacement_label(base_label, desc, taken, 'r-two')
        self.assertNotEqual(one, two)
        canonical = json.dumps(desc, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
        expected_one = f"{base_label}-{hashlib.sha256((canonical + chr(10) + 'r-one').encode()).hexdigest()[:8]}"
        self.assertEqual(expected_one, one)

        with tempfile.TemporaryDirectory(prefix='rivet-repl-') as tmp:
            base = Path(tmp)
            graph = base / 'graph'
            sources = base / 'sources'
            sources.mkdir()
            (sources / 'notes.md').write_text(
                'Use bounded memory queues for image previews.\n'
                'Unrelated source line about cold storage.\n',
                encoding='utf-8',
            )
            add = run_cli(
                'dg_write.py', 'add', '--records', graph, '--sources', sources,
                '--label', 'queue-rule', '--kind', 'decision', '--topic', 'queues',
                '--title', 'Bounded memory queues',
                '--claim', 'Use bounded memory queues for image previews.',
                '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
                '--date', '2025-01-01', '--source', 'notes.md:1-1',
            )
            self.assertEqual(0, add.returncode, add.stdout + add.stderr)
            ids = [dg_write.derive_id('queue-rule')]

            # Cycle state accepted -> provisional -> observed -> accepted under the SAME label.
            for state in ('provisional', 'observed', 'accepted'):
                res = run_cli(
                    'dg_write.py', 'amend', '--records', graph, '--sources', sources,
                    '--label', 'queue-rule', '--kind', 'decision', '--topic', 'queues',
                    '--title', 'Bounded memory queues',
                    '--claim', 'Use bounded memory queues for image previews.',
                    '--actor', 'author', '--authority', 'unspecified', '--state', state,
                    '--date', '2025-01-01', '--source', 'notes.md:1-1',
                    '--supersedes', ids[-1],
                    '--note', 'Use bounded memory queues for image previews.',
                    '--allow-same-title', '--json',
                )
                self.assertEqual(0, res.returncode, res.stdout + res.stderr)
                rows = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
                accepted_rec = next(r['ref'] for r in rows if r['outcome'] == 'accepted' and r['object'] == 'record')
                ids.append(accepted_rec)

            self.assertEqual(4, len(set(ids)))

            # If a record already exists under the suffixed replacement ID, amend refuses even with --force.
            next_desc = {
                'claim': 'Use bounded memory queues for image previews.',
                'kind': 'decision',
                'topic': 'queues',
                'title': 'Bounded memory queues',
                'actor': 'author',
                'authority': 'unspecified',
                'state': 'provisional',
                'date': '2025-01-02',
            }
            forged_label = dg_write.suffixed_label('queue-rule', next_desc, ids[-1])
            forge = run_cli(
                'dg_write.py', 'add', '--records', graph, '--sources', sources,
                '--label', forged_label, '--kind', 'decision', '--topic', 'queues',
                '--title', 'Different title for collision',
                '--claim', 'Use bounded memory queues for image previews.',
                '--actor', 'author', '--authority', 'unspecified', '--state', 'provisional',
                '--date', '2025-01-02', '--source', 'notes.md:1-1',
            )
            self.assertEqual(0, forge.returncode, forge.stdout + forge.stderr)
            before = snapshot_dir(graph)
            collide = run_cli(
                'dg_write.py', 'amend', '--records', graph, '--sources', sources,
                '--label', 'queue-rule', '--kind', 'decision', '--topic', 'queues',
                '--title', 'Bounded memory queues',
                '--claim', 'Use bounded memory queues for image previews.',
                '--actor', 'author', '--authority', 'unspecified', '--state', 'provisional',
                '--date', '2025-01-02', '--source', 'notes.md:1-1',
                '--supersedes', ids[-1],
                '--note', 'Use bounded memory queues for image previews.', '--force',
            )
            self.assertNotEqual(0, collide.returncode)
            self.assertIn('replacement_label_taken', collide.stdout)
            self.assertIn('never forced', collide.stdout)
            self.assertEqual(before, snapshot_dir(graph))

            # --allow-same-title refuses unsupported_span holds (does not blindly force).
            bad_span = run_cli(
                'dg_write.py', 'amend', '--records', graph, '--sources', sources,
                '--label', 'queue-rule-bad', '--kind', 'decision', '--topic', 'queues',
                '--title', 'Bounded memory queues',
                '--claim', 'Use bounded memory queues for image previews.',
                '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
                '--date', '2025-01-03', '--source', 'notes.md:2-2',
                '--supersedes', ids[-1],
                '--note', 'Use bounded memory queues for image previews.',
                '--allow-same-title',
            )
            self.assertNotEqual(0, bad_span.returncode)
            self.assertIn('disallowed_force', bad_span.stdout)
            self.assertEqual(before, snapshot_dir(graph))

            # --unique-label allows two distinct records sharing the same base label.
            u = run_cli(
                'dg_write.py', 'add', '--records', graph, '--sources', sources,
                '--label', 'queue-rule', '--unique-label', '--kind', 'decision', '--topic', 'queues',
                '--title', 'Cold storage archive note',
                '--claim', 'Unrelated source line about cold storage.',
                '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
                '--date', '2025-01-04', '--source', 'notes.md:2-2',
            )
            self.assertEqual(0, u.returncode, u.stdout + u.stderr)

        # Direct unit checks of forced_causes preview branches.
        def mk_row(outc, obj, cause=''):
            row = {'outcome': outc, 'object': obj, 'ref': 'r-x'}
            if cause:
                row['cause'] = cause
            return row

        with self.assertRaises(dg_write.Refusal):
            dg_write.forced_causes([], 0, 'broken')
        with self.assertRaises(dg_write.Refusal):
            dg_write.forced_causes([mk_row('warning', 'record', 'forced:near_duplicate_title')], 1)
        with self.assertRaises(dg_write.Refusal):
            dg_write.forced_causes([mk_row('refused', 'record', 'span_out_of_range')], 0)
        with self.assertRaises(dg_write.Refusal):
            dg_write.forced_causes([
                mk_row('warning', 'record', 'forced:near_duplicate_title'),
                mk_row('warning', 'edge', 'forced:duplicate_edge_triple'),
            ], 0)
        self.assertEqual(
            {'near_duplicate_title'},
            dg_write.forced_causes([
                mk_row('warning', 'record', 'forced:near_duplicate_title'),
                mk_row('accepted', 'edge'),
            ], 0),
        )
        self.assertEqual(set(), dg_write.forced_causes([mk_row('accepted', 'record')], 0))

    def test_strict_spans_marks_code_anchors_maintenance_and_dg_fail_unavailable(self):
        with tempfile.TemporaryDirectory(prefix='rivet-strict-') as tmp:
            repo = Path(tmp)
            git(repo, 'init', '-q', '-b', 'main')
            graph = repo / '.rivet'
            sources = graph / 'sources'
            code = repo / 'src'
            code.mkdir()
            (code / 'ok.py').write_text('VALUE = 1\n', encoding='utf-8')
            (code / 'fixture.bin').write_bytes(b'\xff\xfe\x00')
            body = (
                'Archive closed work with durable labels.\n'
                'Archive closed work with durable labels and receipts.\n'
            ).encode('utf-8')
            src_name = build.frozen_name('guides-work', body)
            sources.mkdir(parents=True)
            (sources / src_name).write_bytes(body)

            add = run_cli(
                'dg_write.py', 'add', '--records', graph, '--sources', sources,
                '--label', 'work-old', '--kind', 'decision', '--topic', 'work',
                '--title', 'Durable archive labels',
                '--claim', 'Archive closed work with durable labels.',
                '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
                '--date', '2025-01-01', '--source', f'{src_name}:1-1',
            )
            self.assertEqual(0, add.returncode, add.stdout + add.stderr)
            old_id = dg_write.derive_id('work-old')
            amend = run_cli(
                'dg_write.py', 'amend', '--records', graph, '--sources', sources,
                '--label', 'work-new', '--kind', 'decision', '--topic', 'work',
                '--title', 'Durable archive labels and receipts',
                '--claim', 'Archive closed work with durable labels and receipts.',
                '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
                '--date', '2025-01-02', '--source', f'{src_name}:2-2',
                '--supersedes', old_id, '--note', 'Archive closed work with durable labels and receipts.',
                '--allow-same-title',
            )
            self.assertEqual(0, amend.returncode, amend.stdout + amend.stderr)
            new_id = dg_write.derive_id('work-new')

            # Anchor pointing to superseded old_id is reported as informational maintenance candidate.
            (code / 'reason.py').write_text('# Keep original reason (' + 'rivet' + f': {old_id})\n', encoding='utf-8')
            git(repo, 'add', '-A')
            git(repo, 'commit', '-q', '-m', 'base')

            # Binary non-python file passes; maintenance candidate reported without failing.
            chk = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--code', code, '--against', 'HEAD', '--strict', '--json',
            )
            self.assertEqual(0, chk.returncode, chk.stdout + chk.stderr)
            summary = json.loads(chk.stdout.splitlines()[-1])
            self.assertEqual('pass', summary['outcome'])
            maint = '\n'.join(summary['detail']['maintenance'])
            self.assertIn('1 occurrences, 1 distinct anchored IDs', maint)
            self.assertIn(f'src/reason.py:1 | {old_id} -> {new_id}', maint)

            # Unknown anchor fails.
            unknown_id = 'r-' + '0' * 16
            (code / 'bad_anchor.py').write_text('# (' + 'rivet' + f': {unknown_id})\n', encoding='utf-8')
            fail_anchor = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--code', code, '--against', 'HEAD', '--strict',
            )
            self.assertNotEqual(0, fail_anchor.returncode)
            self.assertIn('unknown_anchor', fail_anchor.stdout)
            self.assertIn(f'src/bad_anchor.py:1', fail_anchor.stdout)
            (code / 'bad_anchor.py').unlink()

            # Unreadable tracked .py file fails.
            (code / 'bad_utf8.py').write_bytes(b'\xff\xfe\x00')
            git(repo, 'add', 'src/bad_utf8.py')
            fail_py = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--code', code, '--against', 'HEAD', '--strict',
            )
            self.assertNotEqual(0, fail_py.returncode)
            self.assertIn('unreadable_code', fail_py.stdout)
            git(repo, 'rm', '-qf', 'src/bad_utf8.py')

            # operator_mark fails under --forbid-operator-marks / --strict.
            marked = run_cli(
                'dg_write.py', 'mark', new_id, '--why', 'operator check',
                '--records', graph, '--sources', sources,
            )
            self.assertEqual(0, marked.returncode, marked.stdout + marked.stderr)
            fail_mark = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', 'HEAD', '--forbid-operator-marks',
            )
            self.assertNotEqual(0, fail_mark.returncode)
            self.assertIn('operator_mark', fail_mark.stdout)
            run_cli('dg_write.py', 'unmark', new_id, '--records', graph, '--sources', sources)

            # Weak and unsupported spans fail under --strict-spans.
            add_weak = run_cli(
                'dg_write.py', 'add', '--records', graph, '--sources', sources,
                '--label', 'weak-rec', '--kind', 'decision', '--topic', 'work',
                '--title', 'Weak support claim',
                '--claim', 'Archive alpha beta gamma delta epsilon zeta theta kappa lambda.',
                '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
                '--date', '2025-01-03', '--source', f'{src_name}:1-1',
            )
            self.assertEqual(0, add_weak.returncode)
            fail_weak = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', 'none', '--strict-spans',
            )
            self.assertNotEqual(0, fail_weak.returncode)
            self.assertIn('weak_span_support', fail_weak.stdout)

            # dg.py --fail-unavailable exits 1 on unavailable, 0 on no_results.
            store = repo / 'store'
            built = run_cli('build.py', '--records', graph, '--sources', sources, '--out', store, '--derive-superseded')
            self.assertEqual(0, built.returncode, built.stdout + built.stderr)
            no_res = run_cli('dg.py', '--root', store, '--fail-unavailable', 'context', 'zzzznonexistentterm')
            self.assertEqual(0, no_res.returncode, no_res.stdout + no_res.stderr)
            self.assertEqual('no_results', json.loads(no_res.stdout)['status'])
            unavail = run_cli('dg.py', '--root', store, '--fail-unavailable', 'context', '--entry', unknown_id)
            self.assertEqual(1, unavail.returncode)
            self.assertEqual('unavailable', json.loads(unavail.stdout)['status'])
            missing_store = run_cli('dg.py', '--root', repo / 'no-store', '--fail-unavailable', 'stats')
            self.assertEqual(1, missing_store.returncode)
            self.assertEqual('unavailable', json.loads(missing_store.stdout)['status'])

    def test_maintenance_tips_match_rivet_reader_and_reject_malformed_store(self):
        def make_id(ch):
            return 'r-' + ch * 16

        def write_store(out, links):
            ids = [make_id(ch) for ch in 'abcd']
            edges = [
                {'from': src, 'to': dst, 'relation': 'supersedes', 'sources': [], 'note': 'Correction'}
                for src, dst in links
            ]
            store = {
                'schema': 'decision-store.v1',
                'records': [
                    {
                        'id': ident, 'recorded_at': f'2025-01-{20 - idx:02}', 'sources': [],
                        'claim': 'Keep context findable.', 'kind': 'decision', 'state': 'accepted',
                        'authority': 'unspecified', 'actor': 'guides/reason.md',
                    }
                    for idx, ident in enumerate(ids)
                ],
                'edges': edges,
            }
            derived = [
                {
                    'id': target, 'state': 'superseded', 'prior_state': 'accepted',
                    'derived_from': [{'from': src} for src, dst in links if dst == target],
                }
                for target in sorted({dst for _, dst in links})
            ]
            out.mkdir(parents=True, exist_ok=True)
            (out / 'store.json').write_text(json.dumps(store), encoding='utf-8')
            (out / 'metadata.json').write_text(
                json.dumps({'schema': 'decision-store-metadata.v1', 'derived_states': {'records': derived}}),
                encoding='utf-8',
            )
            (out / 'anchors.json').write_text(
                json.dumps({
                    'schema': 'decision-anchors.v1', 'unknown_ids': {},
                    'anchors': {ids[0]: ['src/reason.py:1']},
                }),
                encoding='utf-8',
            )

        cases = [
            ([('b', 'a'), ('b', 'a')], ['b'], False),
            ([('b', 'a'), ('c', 'a')], ['b', 'c'], False),
            ([('b', 'a'), ('b', 'a'), ('c', 'b'), ('c', 'a')], ['c'], False),
            ([('b', 'a'), ('a', 'b')], [], True),
            ([('b', 'a'), ('a', 'b'), ('d', 'a')], ['d'], True),
        ]
        for links, expected_tips, expected_cycle in cases:
            with self.subTest(links=links):
                with tempfile.TemporaryDirectory(prefix='rivet-tips-') as tmp:
                    out = Path(tmp)
                    write_store(out, [(make_id(a), make_id(b)) for a, b in links])
                    (candidate,) = build.maintenance_candidates(out)
                    self.assertEqual(tuple(make_id(ch) for ch in expected_tips), candidate.tips.recorded_tips)
                    self.assertIs(expected_cycle, candidate.tips.cycle)
                    self.assertIs(expected_cycle or len(expected_tips) != 1, candidate.tips.ambiguous)
                    reader = run_cli('rivet.py', '--store', out, 'context', make_id('a'), '--format', 'json')
                    self.assertEqual(0, reader.returncode, reader.stdout + reader.stderr)
                    self.assertEqual(
                        {
                            'recorded_tips': list(candidate.tips.recorded_tips),
                            'cycle': expected_cycle,
                            'ambiguous': candidate.tips.ambiguous,
                        },
                        json.loads(reader.stdout)['tips'][make_id('a')],
                    )

        # Limit truncation & full listing.
        with tempfile.TemporaryDirectory(prefix='rivet-limit-') as tmp:
            out = Path(tmp)
            write_store(out, [(make_id('b'), make_id('a'))])
            cands = build.maintenance_candidates(out, {make_id('a'): ['src/a.py:10', 'src/a.py:2', 'lib/b.py:1']})
            limited = '\n'.join(build.format_maintenance_report(cands, limit=2))
            self.assertIn('3 occurrences, 1 distinct anchored IDs', limited)
            self.assertIn('lib/b.py:1', limited)
            self.assertIn('src/a.py:2', limited)
            self.assertNotIn('src/a.py:10', limited)
            self.assertIn('1 occurrences omitted', limited)
            full = '\n'.join(build.format_maintenance_report(cands, limit=0))
            self.assertIn('src/a.py:10', full)
            self.assertNotIn('omitted', full)

            # Malformed store metadata fails loudly.
            (out / 'metadata.json').write_text('{"schema": "decision-store-metadata.v1", "derived_states": {"records": []}}', encoding='utf-8')
            with self.assertRaises(ValueError):
                build.maintenance_candidates(out)


if __name__ == '__main__':
    unittest.main()
