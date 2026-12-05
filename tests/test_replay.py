"""Tests for replaying decision graph writes and preserving evidence during Git rebases."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import build
import dg_write

POLICY = 'guides/policy.md'
CONTEXT = 'guides/context.md'
EVIDENCE = 'guides/evidence.md'
MARKER = 'Preserve the literal identifier $Id: frozen marker $ in audit evidence.'
DETAIL = 'Citations name traceable supporting evidence.'
ENDING = 'A third line records the exact same audit evidence.'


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


def git_run(repo, *args, check=False):
    return subprocess.run(
        ['git', '-c', 'commit.gpgsign=false', '-c', 'merge.conflictStyle=merge', *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=check,
        env={
            **os.environ,
            'GIT_AUTHOR_NAME': 'test',
            'GIT_AUTHOR_EMAIL': 'test',
            'GIT_COMMITTER_NAME': 'test',
            'GIT_COMMITTER_EMAIL': 'test',
            'GIT_EDITOR': 'true',
        },
    )


def git(repo, *args):
    return git_run(repo, *args, check=True).stdout.strip()


def commit_all(repo, message):
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', message)
    return git(repo, 'rev-parse', 'HEAD')


def conflicted_files(repo):
    return git(repo, 'diff', '--name-only', '--diff-filter=U').split()


def rebase_in_progress(repo):
    return (repo / '.git' / 'rebase-merge').exists() or (repo / '.git' / 'rebase-apply').exists()


def graph_snapshot(repo):
    return (
        git(repo, 'ls-files', '--stage', '--', '.rivet'),
        {
            path.relative_to(repo).as_posix(): path.read_bytes()
            for path in sorted((repo / '.rivet').rglob('*'))
            if path.is_file()
        },
    )


def freeze_doc(repo, relpath):
    res = run_cli('dg_write.py', 'freeze', repo / relpath, '--sources', repo / '.rivet/sources', '--json', cwd=repo)
    assert res.returncode == 0, res.stdout + res.stderr
    return json.loads(res.stdout.strip())['ref']


def add_rec(repo, label, title, claim, span, *, supersedes=None, force=False, allow_same_title=False, records_path=None):
    target = records_path or (repo / '.rivet')
    cmd = [
        'amend' if supersedes else 'add',
        '--records', target, '--sources', repo / '.rivet/sources',
        '--label', label, '--kind', 'decision', '--topic', 'policy',
        '--title', title, '--claim', claim, '--actor', 'author',
        '--authority', 'unspecified', '--state', 'accepted', '--date', '2025-02-01',
        '--source', span,
    ]
    if supersedes:
        cmd += ['--supersedes', supersedes, '--note', claim]
    if force:
        cmd.append('--force')
    if allow_same_title:
        cmd.append('--allow-same-title')
    res = run_cli('dg_write.py', *cmd, cwd=repo)
    assert res.returncode == 0, res.stdout + res.stderr
    return dg_write.derive_id(label)


def link_rec(repo, frm, to, relation, note, span, *, records_path=None):
    target = records_path or (repo / '.rivet')
    res = run_cli(
        'dg_write.py', 'link', '--records', target, '--sources', repo / '.rivet/sources',
        '--from', frm, '--to', to, '--relation', relation, '--note', note, '--source', span,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def write_legacy_capture(repo):
    data = build.load_capture(repo / '.rivet')
    shutil.rmtree(repo / '.rivet/records')
    if (repo / '.rivet/edges').exists():
        shutil.rmtree(repo / '.rivet/edges')
    (repo / '.rivet/schema.json').unlink()
    (repo / '.rivet/records.json').write_bytes(build.json_bytes(data))


def run_replay(repo, *labels, records_path=None):
    target = records_path or (repo / '.rivet')
    return run_cli('dg_write.py', 'replay', *labels, '--records', target, '--sources', repo / '.rivet/sources', cwd=repo)


class ReplayTests(unittest.TestCase):
    def _init_repo(self, repo):
        git(repo, 'init', '-q', '-b', 'main')
        (repo / 'guides').mkdir()
        (repo / POLICY).write_text(
            'Archive closed work with durable timestamps.\n'
            'Keep audit receipts beside original evidence.\n',
            encoding='utf-8',
        )
        (repo / CONTEXT).write_text('Shared context.\n', encoding='utf-8')
        git(repo, 'add', POLICY, CONTEXT)
        copy = freeze_doc(repo, POLICY)
        base1 = add_rec(repo, 'base-archive', 'Archive closed work', 'Archive closed work with durable timestamps.', f'{copy}:1-1')
        base2 = add_rec(repo, 'base-receipts', 'Keep audit receipts', 'Keep audit receipts beside original evidence.', f'{copy}:2-2')
        head = commit_all(repo, 'base')
        git(repo, 'update-ref', 'refs/remotes/origin/main', head)
        git(repo, 'checkout', '-q', '-b', 'work')
        return repo, base1, base2

    def _init_evidence_repo(self, repo):
        repo, base1, base2 = self._init_repo(repo)
        git(repo, 'checkout', '-q', 'main')
        (repo / EVIDENCE).write_text(f'{MARKER}\n{DETAIL}\n{ENDING}\n', encoding='utf-8')
        git(repo, 'add', EVIDENCE)
        copy = freeze_doc(repo, EVIDENCE)
        add_rec(repo, 'source-owner', 'Exact audit evidence', ENDING, f'{copy}:3-3')
        head = commit_all(repo, 'shared frozen evidence')
        git(repo, 'update-ref', 'refs/remotes/origin/main', head)
        git(repo, 'checkout', '-q', '-B', 'work')
        return repo, copy, base1, base2

    def _stop_on_context(self, repo, upstream_fn):
        (repo / CONTEXT).write_text('Branch context.\n', encoding='utf-8')
        git(repo, 'add', '--', '.rivet', CONTEXT)
        if (repo / '.gitattributes').exists():
            git(repo, 'add', '.gitattributes')
        git(repo, 'commit', '-q', '-m', 'branch evidence and context')
        git(repo, 'checkout', '-q', 'main')
        (repo / CONTEXT).write_text('Upstream context.\n', encoding='utf-8')
        upstream_fn()
        head = commit_all(repo, 'upstream context')
        git(repo, 'update-ref', 'refs/remotes/origin/main', head)
        git(repo, 'checkout', '-q', 'work')
        self.assertNotEqual(0, git_run(repo, 'rebase', 'main').returncode)
        self.assertIn(CONTEXT, conflicted_files(repo))
        git(repo, 'checkout', '--ours', '--', CONTEXT)
        git(repo, 'add', CONTEXT)
        return head

    def test_replay_both_sides_add_records_and_conflict_on_shared_document(self):
        with tempfile.TemporaryDirectory(prefix='rivet-rep-basic-') as tmp:
            repo, base1, _ = self._init_repo(Path(tmp))
            branch_line = 'Use bounded queues for preview image jobs.'
            up_line = 'Upstream keeps the ledger append only and explicit.'

            # Branch appends line 3 to guides/policy.md.
            (repo / POLICY).write_text((repo / POLICY).read_text(encoding='utf-8') + branch_line + '\n', encoding='utf-8')
            branch_copy = freeze_doc(repo, POLICY)
            mine = add_rec(repo, 'branch-queue', 'Bounded preview queues', branch_line, f'{branch_copy}:3-3')
            link_rec(repo, mine, base1, 'supports', 'Bounded preview queues support durable archive work.', f'{branch_copy}:1-3')
            commit_all(repo, 'branch policy rule')

            # Upstream appends a different line 3 to guides/policy.md.
            git(repo, 'checkout', '-q', 'main')
            (repo / POLICY).write_text((repo / POLICY).read_text(encoding='utf-8') + up_line + '\n', encoding='utf-8')
            up_copy = freeze_doc(repo, POLICY)
            theirs = add_rec(repo, 'upstream-ledger', 'Append only ledger', up_line, f'{up_copy}:3-3')
            upstream = commit_all(repo, 'upstream policy rule')
            git(repo, 'update-ref', 'refs/remotes/origin/main', upstream)
            git(repo, 'checkout', '-q', 'work')

            self.assertNotEqual(0, git_run(repo, 'rebase', 'main').returncode)
            self.assertEqual([POLICY], conflicted_files(repo))
            # Resolve keeping branch line at its original line 3 and upstream line at line 4.
            base_lines = (repo / POLICY).read_text(encoding='utf-8')
            resolved = (
                'Archive closed work with durable timestamps.\n'
                'Keep audit receipts beside original evidence.\n'
                f'{branch_line}\n'
                f'{up_line}\n'
            )
            (repo / POLICY).write_text(resolved, encoding='utf-8')
            git(repo, 'add', POLICY)

            # Missing label stops without modifying the graph.
            before = graph_snapshot(repo)
            missing = run_replay(repo)
            self.assertNotEqual(0, missing.returncode)
            self.assertIn('original label required', missing.stdout)
            self.assertIn(mine, missing.stdout)
            self.assertEqual(before, graph_snapshot(repo))

            # Supplying the label replays cleanly and preserves record + edge.
            done = run_replay(repo, 'branch-queue')
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)
            self.assertEqual([], conflicted_files(repo))
            git(repo, 'rebase', '--continue')
            self.assertFalse(rebase_in_progress(repo))

            data = build.load_capture(repo / '.rivet')
            ids = {r['id'] for r in data['records']}
            self.assertTrue({base1, mine, theirs} <= ids)
            self.assertTrue(any(e['from'] == mine and e['to'] == base1 for e in data['edges']))
            chk = run_cli(
                'dg_write.py', 'check', '--records', repo / '.rivet', '--sources', repo / '.rivet/sources',
                '--against', upstream, '--strict',
            )
            self.assertEqual(0, chk.returncode, chk.stdout + chk.stderr)

    def test_replay_stops_on_label_collision_moved_citation_and_upstream_supersession(self):
        # 1. Label collision with HEAD.
        with tempfile.TemporaryDirectory(prefix='rivet-rep-col-') as tmp:
            repo, copy, _, _ = self._init_evidence_repo(Path(tmp))
            mine = add_rec(repo, 'shared-label', 'Traceable citations', DETAIL, f'{copy}:2-2')
            self._stop_on_context(
                repo,
                lambda: add_rec(repo, 'shared-label', 'Literal identifier', MARKER, f'{copy}:1-1'),
            )
            before = graph_snapshot(repo)
            done = run_replay(repo, 'shared-label')
            self.assertNotEqual(0, done.returncode)
            self.assertIn('label collision', done.stdout)
            self.assertIn(mine, done.stdout)
            self.assertEqual(before, graph_snapshot(repo))

        # 2. Cited content moved or changed in resolved document.
        with tempfile.TemporaryDirectory(prefix='rivet-rep-moved-') as tmp:
            repo, _, _ = self._init_repo(Path(tmp))
            branch_line = 'Use bounded queues for preview image jobs.'
            up_line = 'Upstream keeps the ledger append only and explicit.'
            (repo / POLICY).write_text((repo / POLICY).read_text(encoding='utf-8') + branch_line + '\n', encoding='utf-8')
            branch_copy = freeze_doc(repo, POLICY)
            mine = add_rec(repo, 'branch-moved', 'Bounded preview queues', branch_line, f'{branch_copy}:3-3')
            commit_all(repo, 'branch rule')
            git(repo, 'checkout', '-q', 'main')
            (repo / POLICY).write_text((repo / POLICY).read_text(encoding='utf-8') + up_line + '\n', encoding='utf-8')
            up_copy = freeze_doc(repo, POLICY)
            add_rec(repo, 'up-rule', 'Append only ledger', up_line, f'{up_copy}:3-3')
            commit_all(repo, 'upstream rule')
            git(repo, 'checkout', '-q', 'work')
            self.assertNotEqual(0, git_run(repo, 'rebase', 'main').returncode)
            # Put upstream's line on line 3, shifting branch's cited line to line 4.
            (repo / POLICY).write_text(
                'Archive closed work with durable timestamps.\n'
                'Keep audit receipts beside original evidence.\n'
                f'{up_line}\n{branch_line}\n',
                encoding='utf-8',
            )
            git(repo, 'add', POLICY)
            before = graph_snapshot(repo)
            done = run_replay(repo, 'branch-moved')
            self.assertNotEqual(0, done.returncode)
            self.assertIn('cited content moved or changed', done.stdout)
            self.assertIn(mine, done.stdout)
            self.assertEqual(before, graph_snapshot(repo))

        # 3. Upstream already superseded target record.
        with tempfile.TemporaryDirectory(prefix='rivet-rep-sup-') as tmp:
            repo, copy, base1, _ = self._init_evidence_repo(Path(tmp))
            add_rec(repo, 'branch-rep', 'Branch replacement', DETAIL, f'{copy}:2-2', supersedes=base1)
            self._stop_on_context(
                repo,
                lambda: add_rec(repo, 'up-rep', 'Upstream replacement', MARKER, f'{copy}:1-1', supersedes=base1),
            )
            before = graph_snapshot(repo)
            done = run_replay(repo, 'branch-rep')
            self.assertNotEqual(0, done.returncode)
            self.assertIn(f'upstream already superseded {base1}', done.stdout)
            self.assertEqual(before, graph_snapshot(repo))

    def test_replay_refuses_git_content_conversion_and_autocrlf(self):
        for mode in ('ident', 'eol', 'autocrlf'):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory(prefix=f'rivet-attr-{mode}-') as tmp:
                    repo, copy, _, _ = self._init_evidence_repo(Path(tmp))
                    add_rec(repo, 'branch-evidence', 'Traceable citations', DETAIL, f'{copy}:2-2')
                    if mode == 'ident':
                        (repo / '.gitattributes').write_text('.rivet/records/* ident\n', encoding='utf-8')
                    self._stop_on_context(
                        repo,
                        lambda: add_rec(repo, 'upstream-marker', 'Literal identifier', MARKER, f'{copy}:1-1'),
                    )
                    if mode == 'eol':
                        (repo / '.git' / 'info' / 'attributes').write_text('.rivet/sources/* eol=crlf\n', encoding='utf-8')
                    elif mode == 'autocrlf':
                        git(repo, 'config', 'core.autocrlf', 'true')

                    marker_rel = f".rivet/records/{dg_write.derive_id('upstream-marker')}.json"
                    self.assertIn(MARKER, git(repo, 'show', f'HEAD:{marker_rel}'))
                    index_before = (repo / '.git' / 'index').read_bytes()
                    before = graph_snapshot(repo)

                    done = run_replay(repo, 'branch-evidence')
                    self.assertNotEqual(0, done.returncode, done.stdout + done.stderr)
                    if mode == 'autocrlf':
                        self.assertIn('core.autocrlf', done.stdout)
                    else:
                        self.assertIn(f'conversion attribute {mode}', done.stdout)
                    self.assertEqual(index_before, (repo / '.git' / 'index').read_bytes())
                    self.assertEqual(before, graph_snapshot(repo))

                    # Clearing the conversion lets replay succeed with exact raw staged bytes.
                    if mode == 'ident':
                        (repo / '.gitattributes').write_text('', encoding='utf-8')
                        git(repo, 'add', '.gitattributes')
                    elif mode == 'eol':
                        (repo / '.git' / 'info' / 'attributes').unlink()
                    else:
                        git(repo, 'config', '--unset', 'core.autocrlf')

                    retry = run_replay(repo, 'branch-evidence')
                    self.assertEqual(0, retry.returncode, retry.stdout + retry.stderr)
                    staged = git_run(repo, 'show', f':{marker_rel}', check=True).stdout
                    self.assertIn(MARKER, staged)
                    self.assertEqual((repo / marker_rel).read_bytes(), staged.encode('utf-8'))

    def test_replay_checks_reused_live_vs_historical_citations(self):
        for historical in (False, True):
            with self.subTest(historical=historical):
                with tempfile.TemporaryDirectory(prefix=f'rivet-hist-{historical}-') as tmp:
                    repo, copy, _, _ = self._init_evidence_repo(Path(tmp))
                    doc = repo / EVIDENCE
                    if historical:
                        git(repo, 'checkout', '-q', 'main')
                        doc.write_text('Current heading.\n' + doc.read_text(encoding='utf-8'), encoding='utf-8')
                        commit_all(repo, 'advance doc beyond frozen copy')
                        git(repo, 'checkout', '-q', '-B', 'work')
                    ident = add_rec(repo, 'branch-evidence', 'Traceable citations', DETAIL, f'{copy}:2-2')
                    self._stop_on_context(
                        repo,
                        lambda: doc.write_text('Upstream heading.\n' + doc.read_text(encoding='utf-8'), encoding='utf-8'),
                    )
                    before = graph_snapshot(repo)
                    done = run_replay(repo, 'branch-evidence')
                    if historical:
                        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                        actual = next(r['sources'] for r in build.load_capture(repo / '.rivet')['records'] if r['id'] == ident)
                        self.assertEqual([{'path': copy, 'start_line': 2, 'end_line': 2}], actual)
                    else:
                        self.assertNotEqual(0, done.returncode)
                        self.assertIn(ident, done.stdout)
                        self.assertIn(f'cited content moved or changed: {EVIDENCE}:2-2', done.stdout)
                        self.assertEqual(before, graph_snapshot(repo))

    def test_replay_keeps_shared_frozen_copy_when_both_sides_froze_it(self):
        with tempfile.TemporaryDirectory(prefix='rivet-shared-copy-') as tmp:
            repo, base1, _ = self._init_repo(Path(tmp))
            reason_rel = 'guides/reason.md'
            reason = 'A reason, written in words, for a choice, and a second reason, written in other words.'
            git(repo, 'checkout', '-q', 'main')
            (repo / reason_rel).write_text(reason + '\n', encoding='utf-8')
            commit_all(repo, 'shared reason doc')
            git(repo, 'checkout', '-q', '-B', 'work')

            branch_copy = freeze_doc(repo, reason_rel)
            mine = add_rec(repo, 'hand-reason', 'A hand written reason', 'A reason, written in words, for a choice', f'{branch_copy}:1-1')
            link_rec(repo, mine, base1, 'supports', 'the reason supports the first record of the capture', f'{branch_copy}:1-1')

            def upstream_fn():
                up_copy = freeze_doc(repo, reason_rel)
                self.assertEqual(branch_copy, up_copy)
                add_rec(repo, 'hand-upstream', 'An upstream reason', 'A second reason, written in other words', f'{up_copy}:1-1')
                with (repo / reason_rel).open('a', encoding='utf-8') as stream:
                    stream.write('A line that upstream adds afterwards.\n')

            upstream = self._stop_on_context(repo, upstream_fn)
            done = run_replay(repo, 'hand-reason')
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)
            git(repo, 'rebase', '--continue')
            self.assertFalse(rebase_in_progress(repo))
            data = build.load_capture(repo / '.rivet')
            self.assertTrue((repo / '.rivet/sources' / branch_copy).exists())
            cited_by = {r['id'] for r in data['records'] if any(s['path'] == branch_copy for s in r['sources'])}
            self.assertEqual({mine, dg_write.derive_id('hand-upstream')}, cited_by)
            chk = run_cli(
                'dg_write.py', 'check', '--records', repo / '.rivet', '--sources', repo / '.rivet/sources',
                '--against', upstream, '--strict',
            )
            self.assertEqual(0, chk.returncode, chk.stdout + chk.stderr)

    def test_replay_checks_staged_blob_bytes_after_interleaved_worktree_edit(self):
        with tempfile.TemporaryDirectory(prefix='rivet-interleave-') as tmp:
            repo, copy, _, _ = self._init_evidence_repo(Path(tmp))
            ident = add_rec(repo, 'branch-evidence', 'Traceable citations', DETAIL, f'{copy}:2-2')
            self._stop_on_context(repo, lambda: None)

            name = f'.rivet/records/{ident}.json'
            target = repo / name
            body = target.read_bytes()
            before = graph_snapshot(repo)
            index = repo / '.git/index'
            index_before = index.read_bytes()
            real_git_bytes = dg_write.git_bytes
            interleaved = []

            def hash_during_edit(root, *args, **kwargs):
                if args[:2] != ('hash-object', '-w'):
                    return real_git_bytes(root, *args, **kwargs)
                interleaved.append(args)
                target.write_bytes(body.replace(DETAIL.encode('utf-8'), b'Intermediate edit.'))
                try:
                    return real_git_bytes(root, *args, **kwargs)
                finally:
                    target.write_bytes(body)

            buf = io.StringIO()
            with mock.patch.object(dg_write, 'git_bytes', hash_during_edit), contextlib.redirect_stdout(buf):
                rc = dg_write.main([
                    'replay', 'branch-evidence', '--records', str(repo / '.rivet'),
                    '--sources', str(repo / '.rivet/sources'), '--root', str(repo),
                ])
            self.assertEqual(1, rc)
            self.assertIn('staged entry bytes differ', buf.getvalue())
            self.assertEqual(1, len(interleaved))
            self.assertEqual(index_before, index.read_bytes())
            self.assertEqual(before, graph_snapshot(repo))
            self.assertFalse(index.with_name('index.lock').exists())

            # Clean retry succeeds with exact staged bytes.
            ok = run_replay(repo, 'branch-evidence')
            self.assertEqual(0, ok.returncode, ok.stdout + ok.stderr)
            self.assertEqual(body, git_run(repo, 'show', f':{name}', check=True).stdout.encode('utf-8'))

    def test_replay_orders_two_chained_amends_topologically(self):
        for original_is_best_match in (False, True):
            with self.subTest(original_is_best_match=original_is_best_match):
                with tempfile.TemporaryDirectory(prefix='rivet-topo-') as tmp:
                    repo, copy, _, _ = self._init_evidence_repo(Path(tmp))
                    git(repo, 'checkout', '-q', 'main')
                    original = add_rec(repo, 'chain-base', 'Traceable citations', DETAIL, f'{copy}:2-2')
                    commit_all(repo, 'original record')
                    git(repo, 'checkout', '-q', '-B', 'work')

                    candidates = [f'chain-step-{i}' for i in range(30)]
                    first_label = max(
                        (lbl for lbl in candidates if (dg_write.derive_id(lbl) < original) == original_is_best_match),
                        key=dg_write.derive_id,
                    )
                    second_label = min(candidates, key=dg_write.derive_id)
                    first = add_rec(repo, first_label, 'Traceable citations', DETAIL, f'{copy}:1-2', supersedes=original, force=True)
                    second = add_rec(repo, second_label, 'Traceable citations', DETAIL, f'{copy}:1-3', supersedes=first, force=True)
                    self.assertLess(second, min(first, original))
                    expected = build.load_capture(repo / '.rivet')

                    self._stop_on_context(repo, lambda: None)
                    done = run_replay(repo, first_label, second_label)
                    self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                    self.assertEqual(expected, build.load_capture(repo / '.rivet'))
                    for rel in git(repo, 'ls-files', '--', '.rivet/records', '.rivet/edges').splitlines():
                        self.assertEqual((repo / rel).read_bytes(), git_run(repo, 'show', f':{rel}', check=True).stdout.encode('utf-8'))

    def test_replay_across_legacy_cutover_busy_lock_and_layout_only_migration(self):
        # 1. Stopped commit wrote legacy records.json; upstream migrated to per-file + added a record.
        with tempfile.TemporaryDirectory(prefix='rivet-cutover-') as tmp:
            repo, _, _ = self._init_repo(Path(tmp))
            git(repo, 'checkout', '-q', 'main')
            write_legacy_capture(repo)
            commit_all(repo, 'legacy base')
            git(repo, 'checkout', '-q', '-B', 'work')

            branch_line = 'Branch adds a bounded queue decision.'
            (repo / POLICY).write_text((repo / POLICY).read_text(encoding='utf-8') + branch_line + '\n', encoding='utf-8')
            branch_copy = freeze_doc(repo, POLICY)
            mine = add_rec(
                repo, 'legacy-branch', 'Bounded queue decision', branch_line, f'{branch_copy}:3-3',
                records_path=repo / '.rivet/records.json',
            )
            commit_all(repo, 'legacy branch append')

            git(repo, 'checkout', '-q', 'main')
            mig = run_cli('dg_write.py', 'migrate', '--records', repo / '.rivet/records.json', '--sources', repo / '.rivet/sources')
            self.assertEqual(0, mig.returncode, mig.stdout + mig.stderr)
            up_line = 'Upstream appends a separate ledger decision.'
            (repo / POLICY).write_text((repo / POLICY).read_text(encoding='utf-8') + up_line + '\n', encoding='utf-8')
            up_copy = freeze_doc(repo, POLICY)
            add_rec(repo, 'up-perfile', 'Separate ledger decision', up_line, f'{up_copy}:3-3')
            upstream = commit_all(repo, 'upstream migrate and add')
            git(repo, 'checkout', '-q', 'work')

            self.assertNotEqual(0, git_run(repo, 'rebase', 'main').returncode)
            self.assertIn('.rivet/records.json', conflicted_files(repo))
            (repo / POLICY).write_text(
                'Archive closed work with durable timestamps.\n'
                'Keep audit receipts beside original evidence.\n'
                f'{branch_line}\n{up_line}\n',
                encoding='utf-8',
            )
            git(repo, 'add', POLICY)

            before = graph_snapshot(repo)
            index = repo / '.git/index'
            index_before = index.read_bytes()
            lock = index.with_name('index.lock')
            lock.touch(exist_ok=False)
            try:
                busy = run_replay(repo, 'legacy-branch')
                self.assertNotEqual(0, busy.returncode)
                self.assertIn('index.lock', busy.stdout)
                self.assertEqual(index_before, index.read_bytes())
                self.assertEqual(before, graph_snapshot(repo))
            finally:
                lock.unlink()

            done = run_replay(repo, 'legacy-branch')
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)
            self.assertEqual([], conflicted_files(repo))
            self.assertFalse((repo / '.rivet/records.json').exists())
            git(repo, 'rebase', '--continue')
            self.assertIn(mine, {r['id'] for r in build.load_capture(repo / '.rivet')['records']})
            chk = run_cli(
                'dg_write.py', 'check', '--records', repo / '.rivet', '--sources', repo / '.rivet/sources',
                '--against', upstream, '--strict',
            )
            self.assertEqual(0, chk.returncode, chk.stdout + chk.stderr)

        # 2. Layout-only migration rebased over an upstream legacy append.
        with tempfile.TemporaryDirectory(prefix='rivet-layout-only-') as tmp:
            repo, _, _ = self._init_repo(Path(tmp))
            git(repo, 'checkout', '-q', 'main')
            write_legacy_capture(repo)
            commit_all(repo, 'legacy base')
            git(repo, 'checkout', '-q', '-B', 'work')
            mig = run_cli('dg_write.py', 'migrate', '--records', repo / '.rivet/records.json', '--sources', repo / '.rivet/sources')
            self.assertEqual(0, mig.returncode, mig.stdout + mig.stderr)
            commit_all(repo, 'layout-only migration')

            git(repo, 'checkout', '-q', 'main')
            up_line = 'Upstream appends in legacy layout.'
            (repo / POLICY).write_text((repo / POLICY).read_text(encoding='utf-8') + up_line + '\n', encoding='utf-8')
            up_copy = freeze_doc(repo, POLICY)
            up_id = add_rec(
                repo, 'legacy-upstream', 'Legacy upstream append', up_line, f'{up_copy}:3-3',
                records_path=repo / '.rivet/records.json',
            )
            expected = build.load_capture(repo / '.rivet/records.json')
            upstream = commit_all(repo, 'legacy upstream append')
            git(repo, 'checkout', '-q', 'work')

            self.assertNotEqual(0, git_run(repo, 'rebase', 'main').returncode)
            self.assertEqual(['.rivet/records.json'], conflicted_files(repo))

            done = run_replay(repo)
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)
            self.assertEqual([], conflicted_files(repo))
            self.assertFalse((repo / '.rivet/records.json').exists())
            self.assertEqual(expected, build.load_capture(repo / '.rivet'))
            self.assertTrue(git(repo, 'ls-files', '--', f'.rivet/records/{up_id}.json'))
            git(repo, 'rebase', '--continue')
            chk = run_cli(
                'dg_write.py', 'check', '--records', repo / '.rivet', '--sources', repo / '.rivet/sources',
                '--against', upstream, '--strict',
            )
            self.assertEqual(0, chk.returncode, chk.stdout + chk.stderr)

    def test_disjoint_per_file_merge_and_two_conflicting_branch_commits(self):
        # 1. Disjoint per-file record + edge appends merge cleanly with zero conflicts.
        with tempfile.TemporaryDirectory(prefix='rivet-merge-') as tmp:
            repo, base1, _ = self._init_repo(Path(tmp))
            base = git(repo, 'rev-parse', 'HEAD')
            (repo / 'guides/extra.md').write_text('Extra reason written in words.\n', encoding='utf-8')
            git(repo, 'add', 'guides/extra.md')
            extra_copy = freeze_doc(repo, 'guides/extra.md')
            mine = add_rec(repo, 'extra-rule', 'Extra written reason', 'Extra reason written in words.', f'{extra_copy}:1-1')
            link_rec(repo, mine, base1, 'supports', 'Extra written reason supports archive work.', f'{extra_copy}:1-1')
            commit_all(repo, 'branch add')

            git(repo, 'checkout', '-q', 'main')
            (repo / 'guides/up.md').write_text('Upstream reason written in words.\n', encoding='utf-8')
            git(repo, 'add', 'guides/up.md')
            up_copy = freeze_doc(repo, 'guides/up.md')
            theirs = add_rec(repo, 'up-rule', 'Upstream written reason', 'Upstream reason written in words.', f'{up_copy}:1-1')
            commit_all(repo, 'upstream add')
            git(repo, 'checkout', '-q', 'work')

            git(repo, 'merge', '--no-edit', 'main')
            self.assertEqual([], conflicted_files(repo))
            chk = run_cli(
                'dg_write.py', 'check', '--records', repo / '.rivet', '--sources', repo / '.rivet/sources',
                '--against', base, '--strict',
            )
            self.assertEqual(0, chk.returncode, chk.stdout + chk.stderr)
            diff_names = git(repo, 'diff', '--name-status', base, 'HEAD', '--', '.rivet/records', '.rivet/edges').splitlines()
            expected_recs = {f'A\t.rivet/records/{mine}.json', f'A\t.rivet/records/{theirs}.json'}
            self.assertEqual(3, len(diff_names))
            self.assertTrue(expected_recs < set(diff_names))

        # 2. Two conflicting branch commits where commit 2 amends commit 1.
        with tempfile.TemporaryDirectory(prefix='rivet-two-commits-') as tmp:
            repo, copy, _, _ = self._init_evidence_repo(Path(tmp))
            first = add_rec(repo, 'step-one', 'Traceable citations', DETAIL, f'{copy}:2-2')
            (repo / CONTEXT).write_text('Branch context step one.\n', encoding='utf-8')
            commit_all(repo, 'branch step one')

            second = add_rec(repo, 'step-two', 'Traceable citations', DETAIL, f'{copy}:1-2', supersedes=first, force=True)
            (repo / CONTEXT).write_text('Branch context step two.\n', encoding='utf-8')
            commit_all(repo, 'branch step two')

            git(repo, 'checkout', '-q', 'main')
            (repo / CONTEXT).write_text('Upstream context.\n', encoding='utf-8')
            up_id = add_rec(repo, 'upstream-step', 'Literal identifier', MARKER, f'{copy}:1-1')
            upstream = commit_all(repo, 'upstream change')
            git(repo, 'checkout', '-q', 'work')

            self.assertNotEqual(0, git_run(repo, 'rebase', 'main').returncode)
            labels_per_stop = ['step-one', 'step-two']
            stops = 0
            while rebase_in_progress(repo):
                git(repo, 'checkout', '--ours', '--', CONTEXT)
                git(repo, 'add', CONTEXT)
                done = run_replay(repo, labels_per_stop[stops])
                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
                stops += 1
                git_run(repo, 'rebase', '--continue')
            self.assertEqual(2, stops)
            data = build.load_capture(repo / '.rivet')
            self.assertTrue({first, second, up_id} <= {r['id'] for r in data['records']})
            self.assertTrue(any(e['from'] == second and e['to'] == first and e['relation'] == 'supersedes' for e in data['edges']))
            chk = run_cli(
                'dg_write.py', 'check', '--records', repo / '.rivet', '--sources', repo / '.rivet/sources',
                '--against', upstream, '--strict',
            )
            self.assertEqual(0, chk.returncode, chk.stdout + chk.stderr)


if __name__ == '__main__':
    unittest.main()
