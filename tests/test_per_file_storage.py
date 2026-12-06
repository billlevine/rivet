"""Tests for per-file record/edge storage, migration, and pinned Git baselines."""

import contextlib
import hashlib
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


def commit_all(repo, message='change'):
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', message)
    return git(repo, 'rev-parse', 'HEAD')


def write_frozen(sources_dir, stem, text):
    body = text.encode('utf-8')
    name = build.frozen_name(stem, body)
    sources_dir.mkdir(parents=True, exist_ok=True)
    (sources_dir / name).write_bytes(body)
    return name


class PerFileStorageTests(unittest.TestCase):
    def _seed_per_file(self, base):
        graph = base / 'graph'
        sources = graph / 'sources'
        source_name = write_frozen(
            sources,
            'guides-policy',
            'Archive closed records with durable timestamps.\n'
            'Keep audit receipts beside original evidence.\n'
            'Use bounded memory queues for background jobs.\n',
        )
        res1 = run_cli(
            'dg_write.py', 'add', '--records', graph, '--sources', sources,
            '--label', 'policy-archive', '--kind', 'decision', '--topic', 'storage',
            '--title', 'Archive closed records',
            '--claim', 'Archive closed records with durable timestamps.',
            '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
            '--date', '2025-01-10', '--source', f'{source_name}:1-1',
        )
        self.assertEqual(0, res1.returncode, res1.stdout + res1.stderr)
        res2 = run_cli(
            'dg_write.py', 'add', '--records', graph, '--sources', sources,
            '--label', 'policy-receipts', '--kind', 'decision', '--topic', 'storage',
            '--title', 'Keep audit receipts',
            '--claim', 'Keep audit receipts beside original evidence.',
            '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
            '--date', '2025-01-11', '--source', f'{source_name}:2-2',
        )
        self.assertEqual(0, res2.returncode, res2.stdout + res2.stderr)
        id1 = dg_write.derive_id('policy-archive')
        id2 = dg_write.derive_id('policy-receipts')
        return graph, sources, source_name, id1, id2

    def test_per_file_add_link_amend_disjoint_files_and_record_before_edge_order(self):
        with tempfile.TemporaryDirectory(prefix='rivet-perfile-') as tmp:
            base = Path(tmp)
            graph, sources, source_name, id1, id2 = self._seed_per_file(base)

            self.assertEqual('"decision-records.v2"\n', (graph / 'schema.json').read_text(encoding='utf-8'))
            rec1_path = graph / 'records' / f'{id1}.json'
            rec2_path = graph / 'records' / f'{id2}.json'
            self.assertTrue(rec1_path.is_file())
            self.assertTrue(rec2_path.is_file())
            rec1_bytes = rec1_path.read_bytes()
            rec2_bytes = rec2_path.read_bytes()
            rec1_mtime = rec1_path.stat().st_mtime_ns
            rec2_mtime = rec2_path.stat().st_mtime_ns

            # Adding an edge writes only its edge file and leaves endpoint record files untouched.
            linked = run_cli(
                'dg_write.py', 'link', '--records', graph, '--sources', sources,
                '--from', id2, '--to', id1, '--relation', 'supports',
                '--note', 'Audit receipts support archived durable timestamps.',
                '--source', f'{source_name}:1-2',
            )
            self.assertEqual(0, linked.returncode, linked.stdout + linked.stderr)
            self.assertEqual(rec1_bytes, rec1_path.read_bytes())
            self.assertEqual(rec2_bytes, rec2_path.read_bytes())
            self.assertEqual(rec1_mtime, rec1_path.stat().st_mtime_ns)
            self.assertEqual(rec2_mtime, rec2_path.stat().st_mtime_ns)
            edge_files = list((graph / 'edges').iterdir())
            self.assertEqual(1, len(edge_files))

            # Amending writes the new record file BEFORE the new edge file.
            writes = []
            real_write_bytes = Path.write_bytes

            def observe_write(path_obj, body):
                if path_obj.parent in (graph / 'records', graph / 'edges'):
                    writes.append(path_obj.parent.name)
                return real_write_bytes(path_obj, body)

            with mock.patch.object(Path, 'write_bytes', observe_write), contextlib.redirect_stdout(io.StringIO()):
                rc = dg_write.main([
                    'amend', '--records', str(graph), '--sources', str(sources),
                    '--label', 'policy-queue', '--kind', 'decision', '--topic', 'storage',
                    '--title', 'Bounded memory queues',
                    '--claim', 'Use bounded memory queues for background jobs.',
                    '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
                    '--date', '2025-02-01', '--source', f'{source_name}:3-3',
                    '--supersedes', id1,
                    '--note', 'Bounded memory queues replace archive timestamps.',
                ])
            self.assertEqual(0, rc)
            self.assertEqual(['records', 'edges'], writes)

            # build.py reads the per-file directory directly and derives superseded state.
            store_dir = base / 'store'
            built = run_cli(
                'build.py', '--records', graph, '--sources', sources,
                '--out', store_dir, '--derive-superseded', '--pinned-sources',
            )
            self.assertEqual(0, built.returncode, built.stdout + built.stderr)
            report = json.loads(built.stdout)
            self.assertEqual(3, report['records'])
            self.assertEqual(2, report['edges'])
            self.assertEqual(1, report['derived_superseded'])

            ctx = run_cli('rivet.py', '--store', store_dir, 'context', id1)
            self.assertEqual(0, ctx.returncode, ctx.stdout + ctx.stderr)
            self.assertIn('superseded', ctx.stdout)
            self.assertIn(dg_write.derive_id('policy-queue'), ctx.stdout)

    def test_per_file_rollback_restores_previous_state_on_write_error(self):
        with tempfile.TemporaryDirectory(prefix='rivet-rollback-') as tmp:
            root = Path(tmp) / 'graph'
            root.mkdir()
            existing = root / 'records' / ('r-' + 'a' * 16 + '.json')
            existing.parent.mkdir()
            existing.write_bytes(b'original\n')
            new_record = 'records/' + ('r-' + 'b' * 16) + '.json'
            new_edge = 'edges/' + ('c' * 64) + '.json'

            with self.assertRaises(RuntimeError):
                with build.graph_file_changes(
                    root,
                    {
                        f'records/{existing.name}': b'modified\n',
                        new_record: b'new-record\n',
                        new_edge: b'new-edge\n',
                    },
                    set(),
                ):
                    self.assertEqual(b'modified\n', existing.read_bytes())
                    self.assertTrue((root / new_record).exists())
                    raise RuntimeError('simulated write interruption')

            self.assertEqual(b'original\n', existing.read_bytes())
            self.assertFalse((root / new_record).exists())
            self.assertFalse((root / new_edge).exists())

    def test_per_file_validation_rejects_structural_and_json_mutations(self):
        cases = [
            'duplicate_json_key',
            'nan_constant',
            'filename_mismatch',
            'non_canonical_json',
            'duplicate_record_identity',
            'duplicate_edge_identity',
            'mixed_layout',
            'missing_schema',
            'non_string_schema',
            'symlink_entry',
            'executable_entry',
            'nested_subdir',
        ]
        for case in cases:
            with self.subTest(case=case):
                with tempfile.TemporaryDirectory(prefix=f'rivet-mut-{case}-') as tmp:
                    base = Path(tmp)
                    graph, sources, source_name, id1, id2 = self._seed_per_file(base)
                    link = run_cli(
                        'dg_write.py', 'link', '--records', graph, '--sources', sources,
                        '--from', id2, '--to', id1, '--relation', 'supports',
                        '--note', 'Audit receipts support archived durable timestamps.',
                        '--source', f'{source_name}:1-2',
                    )
                    self.assertEqual(0, link.returncode, link.stdout + link.stderr)
                    rec1_path = graph / 'records' / f'{id1}.json'
                    (edge_path,) = list((graph / 'edges').iterdir())

                    if case == 'duplicate_json_key':
                        raw = rec1_path.read_text(encoding='utf-8')
                        rec1_path.write_text(raw.replace('{', '{"topic": "dup", ', 1), encoding='utf-8')
                    elif case == 'nan_constant':
                        rec1_path.write_text('{"id": NaN}\n', encoding='utf-8')
                    elif case == 'filename_mismatch':
                        wrong = graph / 'records' / ('r-' + '0' * 16 + '.json')
                        rec1_path.rename(wrong)
                    elif case == 'non_canonical_json':
                        rec1_path.write_text(
                            json.dumps(json.loads(rec1_path.read_text(encoding='utf-8')), indent=2) + '\n',
                            encoding='utf-8',
                        )
                    elif case == 'duplicate_record_identity':
                        shutil.copyfile(rec1_path, graph / 'records' / ('r-' + '0' * 16 + '.json'))
                    elif case == 'duplicate_edge_identity':
                        shutil.copyfile(edge_path, graph / 'edges' / ('0' * 64 + '.json'))
                    elif case == 'mixed_layout':
                        (graph / 'records.json').write_bytes(build.json_bytes(build.load_capture(graph)))
                    elif case == 'missing_schema':
                        (graph / 'schema.json').unlink()
                    elif case == 'non_string_schema':
                        (graph / 'schema.json').write_text('{"schema": "decision-records.v2"}\n', encoding='utf-8')
                    elif case == 'symlink_entry':
                        target = base / 'outside.json'
                        target.write_bytes(rec1_path.read_bytes())
                        rec1_path.unlink()
                        rec1_path.symlink_to(target)
                    elif case == 'executable_entry':
                        rec1_path.chmod(0o755)
                    elif case == 'nested_subdir':
                        (graph / 'records' / 'sub').mkdir()

                    checked = run_cli(
                        'dg_write.py', 'check', '--records', graph, '--sources', sources,
                        '--against', 'none',
                    )
                    self.assertNotEqual(0, checked.returncode, checked.stdout + checked.stderr)
                    built = run_cli(
                        'build.py', '--records', graph, '--sources', sources,
                        '--out', base / 'store',
                    )
                    self.assertNotEqual(0, built.returncode, built.stdout + built.stderr)

    def test_migrate_splits_legacy_capture_and_refuses_mixed_or_invalid(self):
        with tempfile.TemporaryDirectory(prefix='rivet-migrate-') as tmp:
            base = Path(tmp)
            graph = base / 'graph'
            sources = graph / 'sources'
            source_name = write_frozen(
                sources,
                'guides-queue',
                'Use a disk queue for small workloads.\nUse a bounded memory queue for previews.\n',
            )
            legacy = graph / 'records.json'
            add = run_cli(
                'dg_write.py', 'add', '--records', legacy, '--sources', sources,
                '--label', 'disk-queue', '--kind', 'decision', '--topic', 'jobs',
                '--title', 'Disk queue', '--claim', 'Use a disk queue for small workloads.',
                '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
                '--date', '2025-01-01', '--source', f'{source_name}:1-1',
            )
            self.assertEqual(0, add.returncode, add.stdout + add.stderr)
            amend = run_cli(
                'dg_write.py', 'amend', '--records', legacy, '--sources', sources,
                '--label', 'memory-queue', '--kind', 'decision', '--topic', 'jobs',
                '--title', 'Bounded memory queue', '--claim', 'Use a bounded memory queue for previews.',
                '--actor', 'author', '--authority', 'unspecified', '--state', 'accepted',
                '--date', '2025-02-01', '--source', f'{source_name}:2-2',
                '--supersedes', dg_write.derive_id('disk-queue'),
                '--note', 'Bounded memory queue replaces disk queue.',
            )
            self.assertEqual(0, amend.returncode, amend.stdout + amend.stderr)
            expected = json.loads(legacy.read_text(encoding='utf-8'))

            migrated = run_cli('dg_write.py', 'migrate', '--records', legacy, '--sources', sources)
            self.assertEqual(0, migrated.returncode, migrated.stdout + migrated.stderr)
            self.assertFalse(legacy.exists())
            self.assertTrue((graph / 'schema.json').is_file())
            self.assertEqual(2, len(list((graph / 'records').iterdir())))
            self.assertEqual(1, len(list((graph / 'edges').iterdir())))
            self.assertEqual(expected, build.load_capture(graph))

            checked = run_cli('dg_write.py', 'check', '--records', graph, '--sources', sources, '--against', 'none')
            self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)

            # Migrating again fails because records.json no longer exists.
            again = run_cli('dg_write.py', 'migrate', '--records', legacy, '--sources', sources)
            self.assertNotEqual(0, again.returncode)

            # A legacy file sitting next to per-file entries is refused without writing.
            legacy.write_bytes(build.json_bytes(expected))
            mixed = run_cli('dg_write.py', 'migrate', '--records', legacy, '--sources', sources)
            self.assertNotEqual(0, mixed.returncode)
            self.assertIn('legacy capture and no per-record files', mixed.stdout + mixed.stderr)

    def test_pinned_git_baseline_cutover_missing_blob_malformed_dangling_and_competing(self):
        with tempfile.TemporaryDirectory(prefix='rivet-git-base-') as tmp:
            repo = Path(tmp)
            graph = repo / '.rivet'
            sources = graph / 'sources'
            (repo / 'README.txt').write_text('initial\n', encoding='utf-8')
            git(repo, 'init', '-q', '-b', 'main')
            before_graph = commit_all(repo, 'before graph exists')

            source_name = write_frozen(
                sources,
                'guides-rules',
                'Archive closed records with durable timestamps.\n'
                'Keep audit receipts beside original evidence.\n'
                'Preserve durable timestamps in every ledger entry.\n',
            )
            legacy = graph / 'records.json'
            for label, title, claim, line in (
                ('rule-one', 'Archive closed records', 'Archive closed records with durable timestamps.', 1),
                ('rule-two', 'Keep audit receipts', 'Keep audit receipts beside original evidence.', 2),
                ('rule-three', 'Preserve durable timestamps', 'Preserve durable timestamps in every ledger entry.', 3),
            ):
                done = run_cli(
                    'dg_write.py', 'add', '--records', legacy, '--sources', sources,
                    '--label', label, '--kind', 'decision', '--topic', 'rules',
                    '--title', title, '--claim', claim, '--actor', 'author',
                    '--authority', 'unspecified', '--state', 'accepted',
                    '--date', '2025-01-10', '--source', f'{source_name}:{line}-{line}',
                )
                self.assertEqual(0, done.returncode, done.stdout + done.stderr)
            id1 = dg_write.derive_id('rule-one')
            id2 = dg_write.derive_id('rule-two')
            id3 = dg_write.derive_id('rule-three')
            link = run_cli(
                'dg_write.py', 'link', '--records', legacy, '--sources', sources,
                '--from', id2, '--to', id1, '--relation', 'supersedes',
                '--note', 'Audit receipts replace archive timestamps.',
                '--source', f'{source_name}:1-2',
            )
            self.assertEqual(0, link.returncode, link.stdout + link.stderr)
            legacy_commit = commit_all(repo, 'legacy capture')
            git(repo, 'update-ref', 'refs/remotes/origin/main', legacy_commit)

            # Migrate to per-file layout and compare against legacy baseline and merge-base.
            migrated = run_cli('dg_write.py', 'migrate', '--records', legacy, '--sources', sources)
            self.assertEqual(0, migrated.returncode, migrated.stdout + migrated.stderr)
            ok_legacy = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', legacy_commit, '--strict',
            )
            self.assertEqual(0, ok_legacy.returncode, ok_legacy.stdout + ok_legacy.stderr)
            ok_mb = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', 'merge-base:origin/main', '--strict',
            )
            self.assertEqual(0, ok_mb.returncode, ok_mb.stdout + ok_mb.stderr)

            # Earlier commit where the graph did not exist runs against none and passes.
            ok_absent = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', before_graph, '--strict',
            )
            self.assertEqual(0, ok_absent.returncode, ok_absent.stdout + ok_absent.stderr)
            self.assertIn('--against none', ok_absent.stderr)

            # Nonexistent baseline SHA fails cleanly.
            bad_sha = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', '0' * 40,
            )
            self.assertNotEqual(0, bad_sha.returncode)
            self.assertIn('not present', bad_sha.stdout + bad_sha.stderr)

            # Multiple supersedes edges from the SAME successor are allowed.
            extra_same = run_cli(
                'dg_write.py', 'link', '--records', graph, '--sources', sources,
                '--from', id2, '--to', id1, '--relation', 'supersedes',
                '--note', 'Keep audit receipts beside original evidence.',
                '--source', f'{source_name}:2-2', '--force',
            )
            self.assertEqual(0, extra_same.returncode, extra_same.stdout + extra_same.stderr)
            per_file_commit = commit_all(repo, 'per-file capture with two notes from one successor')
            ok_same = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', per_file_commit, '--strict',
            )
            self.assertEqual(0, ok_same.returncode, ok_same.stdout + ok_same.stderr)

            # Competing successor fails on candidate and at pinned baseline.
            competing = run_cli(
                'dg_write.py', 'link', '--records', graph, '--sources', sources,
                '--from', id3, '--to', id1, '--relation', 'supersedes',
                '--note', 'Preserve durable timestamps in every ledger entry.',
                '--source', f'{source_name}:3-3',
            )
            self.assertEqual(0, competing.returncode, competing.stdout + competing.stderr)
            fail_competing = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', per_file_commit, '--single-successor',
            )
            self.assertNotEqual(0, fail_competing.returncode)
            self.assertIn(f'competing corrections for {id1}', fail_competing.stdout)
            competing_commit = commit_all(repo, 'competing corrections')
            git(repo, 'checkout', '-q', per_file_commit, '--', '.rivet')
            fail_pinned_competing = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', competing_commit, '--single-successor',
            )
            self.assertNotEqual(0, fail_pinned_competing.returncode)
            self.assertIn(f'competing corrections for {id1}', fail_pinned_competing.stdout)

            # Repaired candidate cannot hide a dangling edge at a pinned baseline commit.
            rec1_path = graph / 'records' / f'{id1}.json'
            saved_rec1 = rec1_path.read_bytes()
            rec1_path.unlink()
            dangling_commit = commit_all(repo, 'dangling endpoint at pin')
            rec1_path.write_bytes(saved_rec1)
            fail_dangling = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', dangling_commit,
            )
            self.assertNotEqual(0, fail_dangling.returncode)
            self.assertIn(f'missing endpoint {id1}', fail_dangling.stdout)

            # Malformed historical JSON entry at pinned baseline fails naming commit SHA.
            rec1_path.write_text('{ broken JSON', encoding='utf-8')
            broken_commit = commit_all(repo, 'malformed historical entry')
            rec1_path.write_bytes(saved_rec1)
            fail_broken = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', broken_commit,
            )
            self.assertNotEqual(0, fail_broken.returncode)
            self.assertIn(broken_commit, fail_broken.stdout)
            self.assertIn('not readable JSON', fail_broken.stdout)

            # Editing a committed record is caught against the baseline.
            rec_data = json.loads(saved_rec1.decode('utf-8'))
            rec_data['claim'] += ' Edited.'
            rec1_path.write_bytes(build.json_bytes(rec_data))
            fail_changed = run_cli(
                'dg_write.py', 'check', '--records', graph, '--sources', sources,
                '--against', per_file_commit,
            )
            self.assertNotEqual(0, fail_changed.returncode)
            self.assertIn('committed_record_changed', fail_changed.stdout)
            rec1_path.write_bytes(saved_rec1)

            # Deleting a listed Git blob in .git/objects fails loudly (for both layouts).
            for base_rev, blob_rel in (
                (legacy_commit, '.rivet/records.json'),
                (per_file_commit, f'.rivet/records/{id1}.json'),
            ):
                blob_oid = git(repo, 'rev-parse', f'{base_rev}:{blob_rel}')
                obj_path = repo / '.git' / 'objects' / blob_oid[:2] / blob_oid[2:]
                obj_bytes = obj_path.read_bytes()
                obj_path.unlink()
                try:
                    missing_blob = run_cli(
                        'dg_write.py', 'check', '--records', graph, '--sources', sources,
                        '--against', base_rev,
                    )
                    self.assertNotEqual(0, missing_blob.returncode)
                    self.assertIn('blob is not present', missing_blob.stdout)
                    self.assertIn(blob_rel, missing_blob.stdout)
                finally:
                    obj_path.write_bytes(obj_bytes)


if __name__ == '__main__':
    unittest.main()
