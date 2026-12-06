#!/usr/bin/env python3
"""Decision graph capture writer."""

import argparse
import datetime
from graphlib import CycleError, TopologicalSorter
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import build
KINDS, AUTHORITIES, STATES, RELATIONS = (build.KINDS, build.AUTHORITIES, build.STATES, build.RELATIONS)
CONDITIONS, HOLDERS = (build.CONDITIONS, build.HOLDERS)
OVERTURN_SOURCES, PREMISE_KINDS = (build.OVERTURN_SOURCES, build.PREMISE_KINDS)
EDGE_OPTIONAL_KEYS = build.EDGE_OPTIONAL_KEYS
ID_RE, DATE_RE = (build.ID_RE, build.DATE_RE)
RECORD_KEYS, EDGE_KEYS, SPAN_KEYS = (build.RECORD_KEYS, build.EDGE_KEYS, build.SPAN_KEYS)
OPTIONAL_KEYS = build.OPTIONAL_KEYS
STRUCTURAL = {'applies_to', 'implements', 'maintains', 'requires', 'part_of'}
RECORD_ORDER = ('id', 'kind', 'topic', 'title', 'claim', 'actor', 'authority', 'state', 'recorded_at', 'sources', 'operator_mark')
EDGE_ORDER = ('from', 'to', 'relation', 'note', 'order', 'sources', 'operator_mark')
SCHEMAS = build.SCHEMAS
DESCRIPTOR_KEYS = ('claim', 'kind', 'topic', 'title', 'actor', 'authority', 'state', 'date')
SPAN_FINDINGS = ('weak_span_support', 'unsupported_span')
ARM_FILES = {'store.json', 'metadata.json', 'NOTES.md', 'summaries.json', 'anchors.json', 'policy.json'}
MASKED = re.compile('\\[[A-Z_]{3,}\\]')
STOP = frozenset('a an and are as at be by for from has have how in into is it of on or that the their these this to was were what when where which who why with not no'.split())
RANDOM_LABEL = re.compile('(?:r-)?[0-9a-f-]{16,}\\Z')
SIMILARITY = 0.6
SUPPORT_WARN = 0.2
CLAUSE_KINDS = build.CLAUSE_KINDS

def derive_id(label):
    return 'r-' + hashlib.sha256(label.encode('utf-8')).hexdigest()[:16]

def record_descriptor(record):
    return {key: record['recorded_at' if key == 'date' else key] for key in DESCRIPTOR_KEYS}

def suffixed_label(base_label, descriptor, superseded=''):
    """Hash canonical descriptor and superseded ID so replacements get distinct identities."""
    canonical = json.dumps(descriptor, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    digest = hashlib.sha256(f'{canonical}\n{superseded}'.encode('utf-8')).hexdigest()
    return f'{base_label}-{digest[:8]}'

def replacement_label(base_label, descriptor, taken_ids, superseded=''):
    if derive_id(base_label) not in taken_ids:
        return base_label
    label = suffixed_label(base_label, descriptor, superseded)
    ident = derive_id(label)
    if ident in taken_ids:
        raise Refusal(outcome(
            'refused', 'record', ident, 'replacement_label_taken',
            f'the label {label} is already taken ({ident}): this descriptor superseding '
            f'{superseded or "nothing"} is already recorded; this is never forced',
        ))
    return label

def forced_causes(rows, returncode, stderr='', *, allowed=('near_duplicate_title',)):
    """Return allowed forced causes from a --force --dry-run preview, or raise Refusal."""
    refused = [row for row in rows if row.get('outcome') == 'refused']
    if returncode != 0 or refused or not rows:
        detail = '; '.join(render(row, False) for row in refused or rows) or stderr.strip() or 'preview failed'
        raise Refusal(outcome('refused', 'record', '?', 'replacement_refused', detail))
    causes = {
        row['cause'].removeprefix('forced:')
        for row in rows
        if row.get('outcome') == 'warning' and str(row.get('cause', '')).startswith('forced:')
    }
    disallowed = causes - set(allowed)
    if disallowed:
        raise Refusal(outcome(
            'refused', 'record', '?', 'disallowed_force',
            'holds for ' + ', '.join(sorted(causes)) + '; only ' + ', '.join(sorted(allowed)) + ' may be forced',
        ))
    return causes

def stem(word):
    for suffix in ('ing', 'ed', 's'):
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            return word[:-len(suffix)]
    return word

def content_words(text, minimum=3):
    return {stem(w) for w in re.findall('[a-z0-9]+', text.lower()) if len(w) >= minimum and w not in STOP}

def title_tokens(title):
    return content_words(title, minimum=2)

def jaccard(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0

def is_clause(record, clauses):
    return isinstance(record, dict) and isinstance(record.get('id'), str) and (record['id'] in clauses)

def parse_span(text):
    path, _, lines = text.rpartition(':')
    start, _, end = lines.partition('-')
    try:
        return {'path': path, 'start_line': int(start), 'end_line': int(end or start)}
    except ValueError:
        return {'path': text, 'start_line': None, 'end_line': None}

def normalise_spans(value):
    if isinstance(value, list):
        return [parse_span(s) if isinstance(s, str) else s for s in value]
    return value

def arm_reason(path):
    path = Path(path).resolve()
    if path.name in ARM_FILES:
        return f'{path.name} is a built-store file'
    for parent in path.parents:
        if (parent / 'store.json').exists() and (parent / 'metadata.json').exists():
            return f'{parent} is an arm directory'
    return None

def outcome(kind, obj, ref, cause=None, detail=None):
    row = {'outcome': kind, 'object': obj, 'ref': ref}
    if cause:
        row['cause'] = cause
    if detail is not None:
        row['detail'] = detail
    return row

def render(row, as_json):
    if as_json:
        return json.dumps(row, ensure_ascii=False, sort_keys=True)
    text = f"{row['outcome']} {row['object']} {row['ref']}"
    if row.get('cause'):
        text += f" {row['cause']}"
    if row.get('detail') is not None:
        detail = row['detail'] if isinstance(row['detail'], str) else json.dumps(row['detail'], ensure_ascii=False)
        text += f': {detail}'
    return text

def mark_cause(mark):
    problem = build.mark_problem(mark)
    if problem is None:
        return None
    return ('empty_why' if 'why is empty' in problem else 'bad_mark', problem)

def operator_mark(args):
    return {'why': args.why if args.why is not None else '', 'by': args.by or 'operator', 'at': args.at or datetime.date.today().isoformat()}

def edge_ref(edge):
    if isinstance(edge, dict):
        return f"{edge.get('from')} {edge.get('relation')} {edge.get('to')}"
    return '?'

class Graph:

    def __init__(self, data, sources, code=None, code_check=True, similarity=SIMILARITY, require_edge_sources=True):
        self.schema = data['schema']
        self.records = {}
        self.edges = []
        self.edge_index = {}
        self.triples = {}
        self.supersedes = {}
        self.titles = {}
        self.sources = Path(sources).resolve() if sources else None
        self.code = [Path(c) for c in code or []]
        self.code_check = code_check
        self.similarity = similarity
        self.require_edge_sources = require_edge_sources
        self.lines = {}
        self.alias = {}
        self.clauses = set()
        self.flat = {}

    def resolve(self, name):
        if name.startswith('code/') and self.code:
            for tree in self.code:
                try:
                    return (build.source_path(tree.resolve(), name[5:]), None, None)
                except ValueError:
                    continue
            return (None, 'code_citation_missing', f'{name} not under any --code tree')
        if self.sources is None:
            return (None, 'not_checked', 'no --sources directory given')
        try:
            return (build.source_path(self.sources, name), None, None)
        except ValueError as exc:
            message = str(exc)
            if message.startswith('unsafe') or message.startswith('symlink'):
                return (None, 'unsafe_path', message)
            return (None, 'missing_source', message)

    def file_lines(self, name, target):
        if name not in self.lines:
            try:
                raw = target.read_bytes()
            except OSError as exc:
                raise ValueError(f'cannot read {name}: {exc.strerror or type(exc).__name__}') from exc
            self.lines[name] = build.physical_lines(raw, name)
        return self.lines[name]

    def spans(self, spans, allow_empty, *, for_edge=False):
        hard, warnings, excerpt = ([], [], [])
        if not isinstance(spans, list):
            return ([('bad_span', 'sources must be a list')], warnings, '')
        if not spans:
            if allow_empty:
                return ([], warnings, '')
            detail = (
                'edge cites no lines; every edge must cite lines, whatever its relation'
                if for_edge
                else 'sources is empty and this type may not inherit spans'
            )
            return ([('no_sources', detail)], warnings, '')
        for index, span in enumerate(spans):
            if not isinstance(span, dict) or set(span) != SPAN_KEYS:
                hard.append(('bad_span', f'sources[{index}] needs exactly {sorted(SPAN_KEYS)}'))
                continue
            name, start, end = (span['path'], span['start_line'], span['end_line'])
            if not isinstance(name, str) or not name.strip():
                hard.append(('bad_span', f'sources[{index}] path is empty'))
                continue
            if type(start) is not int or type(end) is not int or start < 1 or (end < start):
                hard.append(('bad_span', f'{name}:{start}-{end}'))
                continue
            if name.startswith('code/') and (not self.code_check):
                warnings.append(('code_not_checked', f'{name}:{start}-{end}'))
                continue
            target, cause, detail = self.resolve(name)
            if cause:
                (warnings if cause == 'not_checked' else hard).append((cause, detail))
                continue
            try:
                lines = self.file_lines(name, target)
            except ValueError as exc:
                hard.append(('unreadable_source', str(exc)))
                continue
            if end > len(lines):
                hard.append(('span_out_of_range', f'{name}:{start}-{end}; file has {len(lines)} lines'))
                continue
            excerpt.append('\n'.join(line.rstrip('\n') for line in lines[start - 1:end]))
        return (hard, warnings, '\n'.join(excerpt))

    def support(self, text, excerpt, spans, held, warnings, what):
        words = content_words(text)
        if not words or not excerpt:
            return
        excerpt_words = content_words(excerpt)
        if len(words) < 3:
            missing = sorted(words - excerpt_words)
            if missing:
                held.append((
                    'short_span_unsupported',
                    {
                        'missing': missing,
                        'of': f'short {what} has fewer than three content words and cited lines do not hold {", ".join(missing)}',
                    },
                ))
            return
        share = len(words & excerpt_words) / len(words)
        if share >= SUPPORT_WARN:
            return
        detail = {'share': round(share, 2), 'of': f"the {what}'s content words found in the cited lines"}
        better = self.nearby(spans, words, share)
        if better:
            detail['nearby'] = better
        held.append(('unsupported_span', detail)) if share == 0 else warnings.append(('weak_span_support', detail))

    def still_present(self, claim, spans):
        if not isinstance(claim, str) or not claim.split() or (not isinstance(spans, list)):
            return None
        wanted = ' '.join(claim.split())
        for span in spans:
            name = span.get('path') if isinstance(span, dict) else None
            if not isinstance(name, str) or name.startswith('code/'):
                continue
            if name not in self.flat:
                target, cause, _ = self.resolve(name)
                try:
                    self.flat[name] = None if cause else ' '.join(''.join(self.file_lines(name, target)).split())
                except (ValueError, OSError):
                    self.flat[name] = None
            if self.flat[name] is not None and wanted in self.flat[name]:
                return name
        return None

    def nearby(self, spans, words, share, reach=10):
        if len(spans) != 1 or spans[0]['path'] not in self.lines:
            return None
        span = spans[0]
        lines, width = (self.lines[span['path']], span['end_line'] - span['start_line'])
        best = None
        for shift in sorted(range(-reach, reach + 1), key=abs):
            start = span['start_line'] + shift
            if shift == 0 or start < 1 or start + width > len(lines):
                continue
            value = len(words & content_words(''.join(lines[start - 1:start + width]))) / len(words)
            if value >= max(2 * share, SUPPORT_WARN) and (best is None or value > best[0]):
                best = (value, f"{span['path']}:{start}-{start + width}")
        return {'window': best[1], 'share': round(best[0], 2)} if best else None

    def validate_record(self, record, label=None, imported=False, merge_identical=True, clause=False):
        hard, held, warnings = ([], [], [])
        if not isinstance(record, dict):
            return ([('fields', 'a record must be a JSON object')], held, warnings, None)
        ident = record.get('id')
        unlabelled = ident is None and (not imported)
        missing, extra = (sorted(RECORD_KEYS - set(record) - ({'id'} if unlabelled else set())), sorted(set(record) - RECORD_KEYS - OPTIONAL_KEYS))
        if missing or extra:
            hard.append(('fields', {'missing': missing, 'unknown': extra}))
        if 'operator_mark' in record:
            if not imported:
                hard.append(('mark_via_add', 'a mark is an explicit operator act: use `dg_write.py mark ID --why`'))
            elif mark_cause(record['operator_mark']):
                hard.append(mark_cause(record['operator_mark']))
        if unlabelled:
            hard.append(('id_without_label', 'give --label; the id is derived from it, never chosen'))
        elif not isinstance(ident, str) or not ID_RE.fullmatch(ident):
            hard.append(('bad_id', f'{ident!r} is not r- plus 16 lowercase hex'))
        elif not imported:
            if not isinstance(label, str) or not label.strip():
                hard.append(('id_without_label', 'give --label; the id is derived from it, never chosen'))
            elif RANDOM_LABEL.fullmatch(label.rpartition(':')[2].strip().lower()):
                hard.append(('random_label', f'{label!r} looks random; use a short stable phrase'))
            elif derive_id(label) != ident:
                hard.append(('id_not_derived', f'{ident} != {derive_id(label)} = derive({label!r})'))
        if isinstance(ident, str) and ident in self.records:
            existing = self.records[ident]
            if merge_identical and canonical_record(record) == existing:
                return ([], [], [], ident)
            hard.append(('duplicate_id', 'an existing record has this id' + ('' if merge_identical else ' (build.py refuses any repeat)')))
        for field, values, cause in (('kind', KINDS, 'bad_kind'), ('authority', AUTHORITIES, 'bad_authority'), ('state', STATES, 'bad_state')):
            if field in record and (not isinstance(record[field], str) or record[field] not in values):
                hard.append((cause, f'{record[field]!r} not in {sorted(values)}'))
        for field in ('topic', 'title', 'claim', 'actor'):
            if field in record and (not isinstance(record[field], str) or not record[field].strip()):
                hard.append(('empty_field', field))
        claim = record.get('claim')
        uncapped = clause and record.get('kind') in CLAUSE_KINDS
        if isinstance(claim, str) and len(claim) > build.CLAIM_MAX and (not uncapped):
            hard.append(('claim_too_long', f'{len(claim)} characters; split it'))
        elif isinstance(claim, str) and uncapped and (len(claim) > build.CLAUSE_CLAIM_WARN):
            warnings.append(('clause_claim_long', f'{len(claim)} characters; a clause has no cap, but over {build.CLAUSE_CLAIM_WARN} is rarely one decision point'))
        for field in ('title', 'claim'):
            if isinstance(record.get(field), str) and MASKED.search(record[field]):
                hard.append(('masked_token', f'{field} quotes {MASKED.search(record[field]).group(0)}'))
        if 'recorded_at' in record:
            date = record['recorded_at']
            if date != 'unknown':
                valid = isinstance(date, str) and DATE_RE.fullmatch(date)
                if valid:
                    try:
                        datetime.date.fromisoformat(date)
                    except ValueError:
                        valid = False
                if not valid:
                    hard.append(('bad_date', f'{date!r}'))
        excerpt = ''
        if 'sources' in record:
            span_hard, span_warn, excerpt = self.spans(record['sources'], allow_empty=False)
            hard += span_hard
            warnings += span_warn
        if isinstance(record.get('title'), str) and len(record['title']) > 60:
            warnings.append(('title_over_60', f"{len(record['title'])} characters"))
        if not hard:
            self.support(f"{record['title']} {record['claim']}", excerpt, record['sources'], held, warnings, 'claim')
            tokens = title_tokens(record['title'])
            best = max(((jaccard(tokens, other), rid) for rid, other in self.titles.items()), default=(0.0, None))
            if best[1] is not None and best[0] >= self.similarity:
                held.append(('near_duplicate_title', {'similar_to': best[1], 'jaccard': round(best[0], 2), 'kind': self.records[best[1]]['kind'], 'title': self.records[best[1]]['title']}))
        return (hard, held, warnings, None)

    def insert_record(self, record):
        record = canonical_record(record)
        self.records[record['id']] = record
        self.titles[record['id']] = title_tokens(record['title'])

    def validate_edge(self, edge, merge_identical=True, pending=None):
        hard, held, warnings = ([], [], [])
        records = self.records if not pending else {**self.records, pending['id']: pending}
        if not isinstance(edge, dict):
            return ([('fields', 'an edge must be a JSON object')], held, warnings, False)
        missing, extra = (sorted(EDGE_KEYS - set(edge)), sorted(set(edge) - EDGE_KEYS - EDGE_OPTIONAL_KEYS))
        if missing or extra:
            hard.append(('fields', {'missing': missing, 'unknown': extra}))
            return (hard, held, warnings, False)
        marked = 'operator_mark' in edge
        if marked and mark_cause(edge['operator_mark']):
            hard.append(mark_cause(edge['operator_mark']))
        source, target, relation, note = (edge['from'], edge['to'], edge['relation'], edge['note'])
        ends = [e for e in (source, target) if not isinstance(e, str) or e not in records]
        if ends:
            hard.append(('dangling_end', {'missing': [str(e) for e in ends]}))
        elif source == target:
            hard.append(('self_loop', source))
        if not isinstance(relation, str) or relation not in RELATIONS:
            hard.append(('unknown_relation', f'{relation!r} not in {sorted(RELATIONS)}'))
        elif not ends and source != target:
            fk, tk = (records[source]['kind'], records[target]['kind'])
            if relation == 'applies_to' and tk != 'mechanism':
                hard.append(('applies_to_target', f'target is a {tk}, not a mechanism'))
            if relation == 'implements' and fk != 'implementation':
                hard.append(('implements_source', f'source is a {fk}, not an implementation'))
            if relation in ('requires', 'maintains') and tk not in CONDITIONS:
                hard.append(('condition_target', f'{relation} must target an invariant or requirement, not a {tk}'))
            if relation == 'requires' and fk not in HOLDERS:
                hard.append(('holder_source', f'requires cannot start at a {fk}'))
            if relation == 'maintains' and fk not in ('mechanism', 'implementation'):
                hard.append(('holder_source', f'maintains must start at a mechanism or implementation, not a {fk}'))
            if relation == 'would_overturn' and (fk not in OVERTURN_SOURCES or tk != 'decision'):
                hard.append(('overturn_ends', f'would_overturn runs from a judgment or evidence record to a decision, not from a {fk} to a {tk}'))
            if relation == 'depends_on_premise' and (fk != 'decision' or tk not in PREMISE_KINDS):
                hard.append(('premise_ends', f'depends_on_premise runs from a decision to a judgment record, not from a {fk} to a {tk}'))
            if relation in ('part_of', 'deprecates') or 'order' in edge:
                problem = build.order_problem(edge, records)
                if problem:
                    hard.append(('part_of_order' if 'order' in problem else 'clause_ends', problem))
            if relation == 'supersedes' and self.reaches(target, source):
                hard.append(('supersedes_cycle', f'{target} already supersedes {source}, directly or through others'))
            if relation == 'supersedes':
                fd, td = (records[source]['recorded_at'], records[target]['recorded_at'])
                if 'unknown' not in (fd, td) and fd < td:
                    warnings.append(('supersedes_earlier', f'{source} ({fd}) supersedes a later record ({td})'))
            if relation == 'supersedes' and target in self.clauses and (tk in CLAUSE_KINDS):
                standing = self.still_present(records[target].get('claim'), records[source].get('sources'))
                subsumed = ' '.join(str(records[target].get('claim', '')).split()) in ' '.join(str(records[source].get('claim', '')).split())
                if standing is not None and (not subsumed):
                    warnings.append(('superseded_text_stands', {'in': standing, 'hint': 'earlier text still stands in the cited document; consider qualifies'}))
        if not isinstance(note, str) or not note.strip():
            hard.append(('empty_note', 'note says why the edge is warranted'))
        elif len(note) > 300:
            hard.append(('note_too_long', f'{len(note)} characters; 300 at most'))
        elif MASKED.search(note):
            hard.append(('masked_token', f'note quotes {MASKED.search(note).group(0)}'))
        allow_empty = marked or ((not self.require_edge_sources) and isinstance(relation, str) and relation in STRUCTURAL)
        span_hard, span_warn, excerpt = self.spans(edge['sources'], allow_empty=allow_empty, for_edge=True)
        hard += span_hard
        warnings += span_warn
        key = (source, target, relation, note)
        if not hard and key in self.edge_index:
            if merge_identical and canonical_edge(edge) == self.edge_index[key]:
                return ([], [], [], True)
            hard.append(('duplicate_edge', 'same from, to, type and note' + ('' if merge_identical else ' (build.py refuses any repeat)')))
        if not hard:
            if (source, target, relation) in self.triples:
                held.append(('duplicate_edge_triple', {'existing_notes': self.triples[source, target, relation]}))
            if excerpt:
                self.support(note, excerpt, normalise_spans(edge['sources']), held, warnings, 'note')
        return (hard, held, warnings, False)

    def reaches(self, start, goal):
        seen, stack = (set(), [start])
        while stack:
            node = stack.pop()
            if node == goal:
                return True
            if node not in seen:
                seen.add(node)
                stack.extend(self.supersedes.get(node, ()))
        return False

    def insert_edge(self, edge):
        edge = canonical_edge(edge)
        self.edges.append(edge)
        self.edge_index[edge['from'], edge['to'], edge['relation'], edge['note']] = edge
        self.triples.setdefault((edge['from'], edge['to'], edge['relation']), []).append(edge['note'])
        if edge['relation'] == 'supersedes':
            self.supersedes.setdefault(edge['from'], set()).add(edge['to'])
        if edge['relation'] == 'part_of':
            self.clauses.add(edge['from'])

    def data(self):
        return {'schema': self.schema, 'records': [self.records[i] for i in sorted(self.records)], 'edges': sorted(self.edges, key=lambda e: (e['from'], e['to'], e['relation'], e['note']))}

def canonical_record(record):
    return {key: normalise_spans(record[key]) if key == 'sources' else record[key] for key in RECORD_ORDER if key in record}

def canonical_edge(edge):
    return {key: normalise_spans(edge[key]) if key == 'sources' else edge[key] for key in EDGE_ORDER if key in edge}

class Refusal(Exception):

    def __init__(self, row, code=1):
        super().__init__(row.get('detail'))
        self.row, self.code = (row, code)

def is_per_file_target(path, layout=None):
    path = Path(path)
    if layout == 'per-file':
        return True
    if layout == 'single-file':
        return False
    if path.exists():
        return path.is_dir()
    return path.suffix != '.json'

def _load_error_to_refusal(exc, ref):
    if isinstance(exc, build.ConflictError):
        return Refusal(outcome('refused', 'file', ref, 'conflict_marker', str(exc)), 1)
    message = str(exc)
    if 'both legacy and per-record' in message:
        return Refusal(outcome('refused', 'file', ref, 'mixed_layout', message), 1)
    if 'migrate the legacy capture' in message:
        return Refusal(outcome('refused', 'file', ref, 'legacy_layout', message), 1)
    if message.startswith('missing graph'):
        return Refusal(outcome('refused', 'file', ref, 'missing_file', message), 2)
    if message.startswith('cannot read '):
        return Refusal(outcome('refused', 'file', ref, 'unreadable', message), 2)
    if 'not readable JSON' in message:
        return Refusal(outcome('refused', 'file', ref, 'unreadable', message), 2)
    return Refusal(outcome('refused', 'file', ref, 'fields', message), 1)

def load_capture(path, create=False, layout=None):
    path = Path(path)
    reason = arm_reason(path)
    if reason:
        raise Refusal(outcome('refused', 'file', path.name, 'arm_directory', reason))
    if path.is_symlink():
        raise Refusal(outcome('refused', 'file', path.name, 'unsafe_path', f'{path.name} must be a regular file or directory'))
    per_file = is_per_file_target(path, layout)
    if per_file:
        if not path.exists():
            if create:
                return ({'schema': 'decision-records.v2', 'records': [], 'edges': []}, True, True)
            raise Refusal(outcome('refused', 'file', path.name, 'missing_file', f'missing graph capture ({build.SCHEMA_FILE})'), 2)
        try:
            paths = build.worktree_graph_paths(path)
        except ValueError as exc:
            raise _load_error_to_refusal(exc, path.name) from exc
        if not paths:
            if create:
                return ({'schema': 'decision-records.v2', 'records': [], 'edges': []}, True, True)
            raise Refusal(outcome('refused', 'file', path.name, 'missing_file', f'missing graph capture ({build.SCHEMA_FILE})'), 2)
        if build.LEGACY_CAPTURE in paths:
            if len(paths) != 1:
                raise Refusal(outcome('refused', 'file', path.name, 'mixed_layout', 'both legacy and per-record graph layouts are present'))
            raise Refusal(outcome('refused', 'file', path.name, 'legacy_layout', 'migrate the legacy capture before using the per-record graph'))
        try:
            files = {name: build.read_exact_text(path / name, name) for name in sorted(paths)}
            data = build.decode_capture_files(files)
        except ValueError as exc:
            raise _load_error_to_refusal(exc, path.name) from exc
        if isinstance(data.get('schema'), str) and data['schema'].startswith('decision-store'):
            raise Refusal(outcome('refused', 'file', path.name, 'arm_directory', 'this is a built store, not a capture'))
        if data['schema'] not in SCHEMAS:
            raise Refusal(outcome('refused', 'file', path.name, 'bad_schema', f"{data['schema']!r} not in {list(SCHEMAS)}"))
        return (data, False, True)
    if not path.exists():
        if create:
            return ({'schema': 'decision-records.v2', 'records': [], 'edges': []}, True, False)
        raise Refusal(outcome('refused', 'file', path.name, 'missing_file', f'cannot read {path.name}: no such records file'), 2)
    try:
        text = build.read_exact_text(path, path.name)
        data = build.parse_strict_json(text, path.name, is_graph=True)
    except ValueError as exc:
        raise _load_error_to_refusal(exc, path.name) from exc
    if not isinstance(data, dict) or set(data) != {'schema', 'records', 'edges'}:
        raise Refusal(outcome('refused', 'file', path.name, 'fields', 'a capture has exactly schema, records, edges'))
    if isinstance(data.get('schema'), str) and data['schema'].startswith('decision-store'):
        raise Refusal(outcome('refused', 'file', path.name, 'arm_directory', 'this is a built store, not a capture'))
    if data['schema'] not in SCHEMAS:
        raise Refusal(outcome('refused', 'file', path.name, 'bad_schema', f"{data['schema']!r} not in {list(SCHEMAS)}"))
    if not isinstance(data['records'], list) or not isinstance(data['edges'], list):
        raise Refusal(outcome('refused', 'file', path.name, 'fields', 'records and edges must be lists'))
    return (data, False, False)

def load(path, create=False, layout=None):
    data, created, _ = load_capture(path, create=create, layout=layout)
    return (data, created)

def graph_from(data, args):
    require_edge_sources = not getattr(args, 'allow_uncited_structural', False)
    graph = Graph(data, args.sources, args.code, not args.no_code_check, args.similarity, require_edge_sources=require_edge_sources)
    for record in data['records']:
        if isinstance(record, dict) and isinstance(record.get('id'), str):
            graph.insert_record(record)
    for edge in data['edges']:
        if isinstance(edge, dict) and EDGE_KEYS <= set(edge) <= EDGE_KEYS | EDGE_OPTIONAL_KEYS:
            graph.insert_edge(edge)
    return graph

def save(graph, path, *, per_file=False, before=None):
    path = Path(path)
    after = graph.data()
    if per_file:
        after_files = build.layout_files(after, include_schema=True)
        if before is not None and (path / build.SCHEMA_FILE).exists():
            before_files = build.layout_files(before, include_schema=True)
            changed = {name: body for name, body in after_files.items() if before_files.get(name) != body}
            removed = set(before_files) - set(after_files)
            with build.graph_file_changes(path, changed, removed):
                pass
        else:
            with build.graph_file_changes(path, after_files, set()):
                pass
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = build.json_bytes(after)
    handle, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=str(path.parent))
    with os.fdopen(handle, 'wb') as stream:
        stream.write(payload)
    os.replace(temporary, path)

def emit(rows, as_json):
    for row in rows:
        sys.stdout.write(render(row, as_json) + '\n')

def judge(obj, ref, hard, held, warnings, force):
    rows = [outcome('refused', obj, ref, c, d) for c, d in hard]
    if hard:
        return (rows, False)
    if held and (not force):
        return ([outcome('held', obj, ref, c, d) for c, d in held] + [outcome('warning', obj, ref, c, d) for c, d in warnings], False)
    rows = [outcome('accepted', obj, ref)]
    rows += [outcome('warning', obj, ref, 'forced:' + c, d) for c, d in held]
    rows += [outcome('warning', obj, ref, c, d) for c, d in warnings]
    return (rows, True)

def record_input(args):
    if args.stdin:
        try:
            value = json.loads(sys.stdin.read())
        except ValueError as exc:
            raise Refusal(outcome('refused', 'record', '?', 'fields', f'stdin is not JSON: {exc}'))
        if not isinstance(value, dict):
            raise Refusal(outcome('refused', 'record', '?', 'fields', 'stdin must hold one JSON object'))
        label = value.pop('label', None) or args.label
        if 'notes' in value and 'claim' not in value:
            value['claim'] = value.pop('notes')
        if 'date' in value and 'recorded_at' not in value:
            value['recorded_at'] = value.pop('date')
        given = value.get('id')
        if given is None and isinstance(label, str):
            value['id'] = derive_id(label)
        value['sources'] = normalise_spans(value.get('sources'))
        return (value, label)
    record = {'kind': args.kind, 'topic': args.topic, 'title': args.title, 'claim': args.claim, 'actor': args.actor, 'authority': args.authority, 'state': args.state, 'recorded_at': args.date, 'sources': [parse_span(s) for s in args.source]}
    record = {k: v for k, v in record.items() if v is not None}
    if args.label:
        record = {'id': derive_id(args.label), **record}
    return (record, args.label)

def resolve_end(value, label):
    return derive_id(label) if label else value

def _can_describe(record):
    return isinstance(record, dict) and all(
        isinstance(record.get('recorded_at' if key == 'date' else key), str)
        for key in DESCRIPTOR_KEYS
    )

def cmd_add(args):
    data, created, per_file = load_capture(args.records, create=True, layout=getattr(args, 'layout', None))
    graph = graph_from(data, args)
    before = graph.data()
    record, label = record_input(args)
    if (
        getattr(args, 'unique_label', False)
        and isinstance(label, str)
        and label.strip()
        and record.get('id') == derive_id(label)
        and record['id'] in graph.records
        and canonical_record(record) != graph.records[record['id']]
        and _can_describe(record)
    ):
        label = replacement_label(label, record_descriptor(record), set(graph.records), '')
        record = {**record, 'id': derive_id(label)}
    ref = record.get('id') or '?'
    if args.clause_of is not None:
        return add_clause(args, graph, record, label, ref, per_file=per_file, before=before, created=created)
    hard, held, warnings, merged = graph.validate_record(record, label=label)
    if merged:
        return ([outcome('merged', 'record', ref, 'identical_record', 'already present; nothing written')], 0)
    rows, ok = judge('record', ref, hard, held, warnings, args.force)
    if ok and (not args.dry_run):
        graph.insert_record(record)
        save(graph, args.records, per_file=per_file, before=before)
        if created:
            rows.insert(0, outcome('created', 'file', str(args.records)))
    if ok and args.dry_run:
        rows[0] = outcome('valid', 'record', ref, None, 'dry run; nothing written')
    return (rows, 0 if ok else 1)

def clause_edge(args, graph, ref, record=None):
    doc = graph.records.get(args.clause_of)
    name = str(doc['title'])[:200] if isinstance(doc, dict) and 'title' in doc else str(args.clause_of)
    note = args.clause_note or (f'Clause of {name} at order {args.order}' if args.order is not None else f'Clause of {name}')
    sources = [parse_span(s) for s in getattr(args, 'clause_source', [])]
    if not sources and not getattr(args, 'allow_uncited_structural', False) and isinstance(record, dict) and isinstance(record.get('sources'), list):
        sources = record['sources']
    edge = {'from': ref, 'to': args.clause_of, 'relation': 'part_of', 'note': note, 'sources': sources}
    if args.order is not None:
        edge['order'] = args.order
    return edge

def add_clause(args, graph, record, label, ref, *, per_file=False, before=None, created=False):
    hard, held, warnings, merged = graph.validate_record(record, label=label, clause=True)
    if merged:
        rows, ok = ([outcome('merged', 'record', ref, 'identical_record', 'already present; nothing written')], True)
    else:
        rows, ok = judge('record', ref, hard, held, warnings, args.force)
    edge = clause_edge(args, graph, ref, record)
    if not ok:
        return (rows + [outcome('refused', 'edge', edge_ref(edge), 'record_refused', 'nothing written')], 1)
    e_hard, e_held, e_warn, e_merged = graph.validate_edge(edge, pending=None if merged else canonical_record(record))
    if e_merged:
        e_rows, e_ok = ([outcome('merged', 'edge', edge_ref(edge), 'identical_edge', 'already present; nothing written')], True)
    else:
        e_rows, e_ok = judge('edge', edge_ref(edge), e_hard, e_held, e_warn, args.force)
    if not e_ok:
        return ([outcome('refused', 'record', ref, 'edge_refused', 'nothing written')] + e_rows, 1)
    if merged and e_merged:
        return (rows + e_rows, 0)
    if args.dry_run:
        if not merged:
            rows[0] = outcome('valid', 'record', ref, None, 'dry run; nothing written')
        if not e_merged:
            e_rows[0] = outcome('valid', 'edge', edge_ref(edge), None, 'dry run; nothing written')
        return (rows + e_rows, 0)
    if not merged:
        graph.insert_record(record)
    if not e_merged:
        graph.insert_edge(edge)
    save(graph, args.records, per_file=per_file, before=before)
    if created:
        rows.insert(0, outcome('created', 'file', str(args.records)))
    return (rows + e_rows, 0)

def edge_input(args):
    edge = {'from': resolve_end(args.source_id, args.from_label), 'to': resolve_end(args.target_id, args.to_label), 'relation': args.type, 'note': args.note, 'sources': [parse_span(s) for s in args.source]}
    if args.order is not None:
        edge['order'] = args.order
    if args.operator:
        edge['operator_mark'] = operator_mark(args)
    return edge

def cmd_link(args):
    data, _, per_file = load_capture(args.records)
    graph = graph_from(data, args)
    before = graph.data()
    edge = edge_input(args)
    hard, held, warnings, merged = graph.validate_edge(edge)
    if merged:
        return ([outcome('merged', 'edge', edge_ref(edge), 'identical_edge', 'already present; nothing written')], 0)
    rows, ok = judge('edge', edge_ref(edge), hard, held, warnings, args.force)
    if ok and (not args.dry_run):
        graph.insert_edge(edge)
        save(graph, args.records, per_file=per_file, before=before)
    if ok and args.dry_run:
        rows[0] = outcome('valid', 'edge', edge_ref(edge), None, 'dry run; nothing written')
    return (rows, 0 if ok else 1)

def cmd_amend(args):
    data, _, per_file = load_capture(args.records)
    graph = graph_from(data, args)
    before = graph.data()
    old, relation = next(((value, name) for name, value in (('supersedes', args.supersedes), ('qualifies', args.qualifies), ('deprecates', args.deprecates)) if value))
    if old not in graph.records:
        return ([outcome('refused', 'edge', f'? {relation} {old}', 'dangling_end', {'missing': [old]})], 1)
    record, label = record_input(args)
    if (
        isinstance(label, str)
        and label.strip()
        and record.get('id') == derive_id(label)
        and record['id'] in graph.records
        and _can_describe(record)
    ):
        label = replacement_label(label, record_descriptor(record), set(graph.records), old)
        record = {**record, 'id': derive_id(label)}
    ref = record.get('id') or '?'
    hard, held, warnings, _ = graph.validate_record(record, label=label, merge_identical=False, clause=args.clause_of is not None)
    allow_same_title = getattr(args, 'allow_same_title', False) and not args.force
    effective_force = args.force
    if allow_same_title and not hard:
        preview_r, _ = judge('record', ref, hard, held, warnings, True)
        edge_sources_preview = [parse_span(s) for s in args.edge_source] or record.get('sources', [])
        edge_preview = {'from': ref, 'to': old, 'relation': relation, 'note': args.note, 'sources': edge_sources_preview}
        candidate_preview = canonical_record(record)
        pe_hard, pe_held, pe_warn, _ = graph.validate_edge(edge_preview, merge_identical=False, pending=candidate_preview)
        preview_e, _ = judge('edge', edge_ref(edge_preview), pe_hard, pe_held, pe_warn, True)
        preview_c = []
        if args.clause_of is not None:
            pc_edge = clause_edge(args, graph, ref, record)
            pc_hard, pc_held, pc_warn, _ = graph.validate_edge(pc_edge, merge_identical=False, pending=candidate_preview)
            preview_c, _ = judge('edge', edge_ref(pc_edge), pc_hard, pc_held, pc_warn, True)
        causes = forced_causes(preview_r + preview_e + preview_c, 0 if not (hard or pe_hard or (args.clause_of is not None and pc_hard)) else 1)
        effective_force = bool(causes)
    rows, ok = judge('record', ref, hard, held, warnings, effective_force)
    if not ok:
        return (rows + [outcome('refused', 'edge', f'{ref} {relation} {old}', 'record_refused', 'nothing written')], 1)
    edge_sources = [parse_span(s) for s in args.edge_source]
    note_rows = []
    if not edge_sources:
        edge_sources = record['sources']
        note_rows.append(outcome('warning', 'edge', f'{ref} {relation} {old}', 'edge_sources_from_record', "no --edge-source; the new record's own spans are the edge's evidence"))
    edge = {'from': ref, 'to': old, 'relation': relation, 'note': args.note, 'sources': edge_sources}
    candidate = canonical_record(record)
    e_hard, e_held, e_warn, _ = graph.validate_edge(edge, merge_identical=False, pending=candidate)
    if relation == 'supersedes' and any((e['relation'] == 'supersedes' and e['to'] == old for e in graph.edges)):
        e_warn.append(('already_superseded', [e['from'] for e in graph.edges if e['relation'] == 'supersedes' and e['to'] == old]))
    e_rows, e_ok = judge('edge', edge_ref(edge), e_hard, e_held, e_warn, effective_force)
    c_edge, c_rows, c_ok = (None, [], True)
    if args.clause_of is not None:
        c_edge = clause_edge(args, graph, ref, record)
        c_hard, c_held, c_warn, _ = graph.validate_edge(c_edge, merge_identical=False, pending=candidate)
        c_rows, c_ok = judge('edge', edge_ref(c_edge), c_hard, c_held, c_warn, effective_force)
    if not e_ok or not c_ok:
        failed = (e_rows if not e_ok else []) + (c_rows if not c_ok else [])
        return ([outcome('refused', 'record', ref, 'edge_refused', 'nothing written')] + failed, 1)
    if not args.dry_run:
        graph.insert_record(record)
        graph.insert_edge(edge)
        if c_edge is not None:
            graph.insert_edge(c_edge)
        save(graph, args.records, per_file=per_file, before=before)
    else:
        rows[0] = outcome('valid', 'record', ref, None, 'dry run; nothing written')
        e_rows[0] = outcome('valid', 'edge', edge_ref(edge), None, 'dry run; nothing written')
        if c_rows:
            c_rows[0] = outcome('valid', 'edge', edge_ref(c_edge), None, 'dry run; nothing written')
    return (rows + e_rows + c_rows + note_rows, 0)

def cmd_mark(args):
    data, _, per_file = load_capture(args.records)
    graph = graph_from(data, args)
    before = graph.data()
    ident = args.id
    if ident not in graph.records:
        return ([outcome('refused', 'record', ident, 'unknown_id', 'no record has this id')], 1)
    mark = operator_mark(args)
    bad = mark_cause(mark)
    if bad:
        return ([outcome('refused', 'record', ident, *bad)], 1)
    existing = graph.records[ident].get('operator_mark')
    if existing == mark:
        return ([outcome('merged', 'record', ident, 'identical_mark', 'already marked so; nothing written')], 0)
    rows = [outcome('marked', 'record', ident, None, mark)]
    if existing is not None:
        if not args.force:
            return ([outcome('held', 'record', ident, 'already_marked', existing)], 1)
        rows.append(outcome('warning', 'record', ident, 'forced:already_marked', {'replaced': existing}))
    if args.dry_run:
        return ([outcome('valid', 'record', ident, None, 'dry run; nothing written')] + rows[1:], 0)
    graph.records[ident] = canonical_record({**graph.records[ident], 'operator_mark': mark})
    save(graph, args.records, per_file=per_file, before=before)
    return (rows, 0)

def cmd_unmark(args):
    data, _, per_file = load_capture(args.records)
    graph = graph_from(data, args)
    before = graph.data()
    ident = args.id
    if ident not in graph.records:
        return ([outcome('refused', 'record', ident, 'unknown_id', 'no record has this id')], 1)
    existing = graph.records[ident].get('operator_mark')
    if existing is None:
        return ([outcome('refused', 'record', ident, 'not_marked', 'the record carries no operator_mark')], 1)
    if args.dry_run:
        return ([outcome('valid', 'record', ident, None, 'dry run; nothing written')], 0)
    graph.records[ident] = {k: v for k, v in graph.records[ident].items() if k != 'operator_mark'}
    save(graph, args.records, per_file=per_file, before=before)
    return ([outcome('unmarked', 'record', ident, None, {'removed': existing})], 0)

def run_check(data, args):
    require_edge_sources = not getattr(args, 'allow_uncited_structural', False)
    strict = getattr(args, 'strict', False)
    strict_spans = strict or getattr(args, 'strict_spans', False)
    forbid_marks = strict or getattr(args, 'forbid_operator_marks', False)
    single_successor = strict or getattr(args, 'single_successor', False)
    graph = Graph(data, args.sources, args.code, not args.no_code_check, args.similarity, require_edge_sources=require_edge_sources)
    clauses = build.clause_ids(data['edges'])
    graph.clauses = set(clauses)
    superseded_targets = {
        edge['to']
        for edge in data['edges']
        if isinstance(edge, dict) and edge.get('relation') == 'supersedes' and isinstance(edge.get('to'), str)
    }
    rows, hard_count, not_checked = ([], 0, 0)
    for index, record in enumerate(data['records']):
        ref = record.get('id', f'records[{index}]') if isinstance(record, dict) else f'records[{index}]'
        hard, held, warnings, _ = graph.validate_record(record, imported=True, merge_identical=False, clause=is_clause(record, clauses))
        if forbid_marks and isinstance(record, dict) and 'operator_mark' in record:
            hard.append(('operator_mark', 'operator_mark is set, and baseline comparisons do not see it'))
        is_current = isinstance(record, dict) and record.get('id') not in superseded_targets
        promoted = []
        remaining = []
        for cause, detail in held + warnings:
            if cause == 'short_span_unsupported' and is_current:
                promoted.append((cause, detail))
            elif strict_spans and cause in SPAN_FINDINGS:
                promoted.append((cause, detail))
            else:
                remaining.append((cause, detail))
        rows += [outcome('fail', 'record', ref, c, d) for c, d in hard + promoted]
        rows += [outcome('finding', 'record', ref, c, d) for c, d in remaining]
        hard_count += len(hard) + len(promoted)
        not_checked += sum((1 for c, _ in warnings if c == 'not_checked'))
        if not hard and isinstance(record, dict) and (record.get('id') not in graph.records):
            graph.insert_record(record)
    ids = [r.get('id') for r in data['records'] if isinstance(r, dict)]
    if ids != sorted(ids):
        rows.append(outcome('fail', 'file', str(args.records), 'unsorted', 'records must be sorted by id'))
        hard_count += 1
    for index, edge in enumerate(data['edges']):
        ref = edge_ref(edge)
        if forbid_marks and isinstance(edge, dict) and 'operator_mark' in edge:
            rows.append(outcome('fail', 'edge', ref, 'operator_mark', 'operator_mark is set, and baseline comparisons do not see it'))
            hard_count += 1
            continue
        hard, held, warnings, _ = graph.validate_edge(edge, merge_identical=False)
        promoted = []
        remaining = []
        for cause, detail in held + warnings:
            if cause == 'short_span_unsupported':
                promoted.append((cause, detail))
            elif strict_spans and cause in SPAN_FINDINGS:
                promoted.append((cause, detail))
            else:
                remaining.append((cause, detail))
        rows += [outcome('fail', 'edge', ref, c, d) for c, d in hard + promoted]
        rows += [outcome('finding', 'edge', ref, c, d) for c, d in remaining]
        hard_count += len(hard) + len(promoted)
        not_checked += sum((1 for c, _ in warnings if c == 'not_checked'))
        if not hard:
            graph.insert_edge(edge)
    if single_successor:
        try:
            build.check_corrections({'records': list(graph.records.values()), 'edges': graph.edges})
        except ValueError as exc:
            rows.append(outcome('fail', 'file', str(args.records), 'competing_corrections', str(exc)))
            hard_count += 1
    keepers = {e['to'] for e in graph.edges if e['relation'] == 'maintains'}
    dependents = {e['to'] for e in graph.edges if e['relation'] == 'requires'}
    qualified = {e['from'] for e in graph.edges if e['relation'] == 'qualifies'}
    for ident, record in sorted(graph.records.items()):
        if record['kind'] == 'invariant' and ident not in keepers:
            rows.append(outcome('finding', 'record', ident, 'invariant_without_keeper'))
        if record['kind'] == 'invariant' and ident not in dependents:
            rows.append(outcome('finding', 'record', ident, 'invariant_without_dependent'))
        if record['kind'] == 'gap' and ident not in qualified:
            rows.append(outcome('finding', 'record', ident, 'gap_qualifies_nothing'))
    return (rows, hard_count, not_checked)

def capture_of(data, label):
    if not isinstance(data, dict) or set(data) != {'schema', 'records', 'edges'}:
        raise Refusal(outcome('refused', 'file', label, 'fields', 'a capture has exactly schema, records, edges'))
    if isinstance(data.get('schema'), str) and data['schema'].startswith('decision-store'):
        raise Refusal(outcome('refused', 'file', label, 'arm_directory', 'this is a built store, not a capture'))
    if data['schema'] not in SCHEMAS:
        raise Refusal(outcome('refused', 'file', label, 'bad_schema', f"{data['schema']!r} not in {list(SCHEMAS)}"))
    if not isinstance(data['records'], list) or not isinstance(data['edges'], list):
        raise Refusal(outcome('refused', 'file', label, 'fields', 'records and edges must be lists'))
    return data

def git_bytes(root, *args, stdin=None, index=None):
    env = (os.environ | {'GIT_INDEX_FILE': str(index)}) if index is not None else None
    done = subprocess.run(['git', *args], cwd=root, input=stdin, env=env, capture_output=True, check=False)
    if done.returncode:
        raise ValueError(f"git {args[0]} failed: {done.stderr.decode('utf-8', errors='replace').strip()}")
    return done.stdout

def git_entries(listing):
    return {
        os.fsdecode(path): fields.decode('utf-8')
        for row in listing.split(b'\0')
        if row
        for fields, path in [row.split(b'\t', 1)]
    }

def read_git_blobs(root, blobs):
    if not blobs:
        return
    output = io.BytesIO(git_bytes(root, 'cat-file', '--batch', stdin=''.join(f'{oid}\n' for oid in blobs.values()).encode('utf-8')))
    for name, oid in blobs.items():
        header = output.readline().split()
        if len(header) != 3 or header[:2] != [oid.encode('utf-8'), b'blob']:
            raise ValueError(f'{name} is listed but its blob is not present here')
        size = int(header[2])
        body = output.read(size)
        if len(body) != size or output.read(1) != b'\n':
            raise ValueError(f'cannot read the full blob for {name}')
        yield (name, body)

def graph_prefix_for(top, records):
    top = Path(top).resolve()
    target = Path(records).resolve()
    directory = target.parent if target.name == build.LEGACY_CAPTURE else target
    relative = directory.relative_to(top).as_posix()
    return '' if relative == '.' else f'{relative}/'

def revision_capture(root, prefix, rev, *, validate_corrections=True):
    graph_paths = tuple(f'{prefix}{name}' for name in build.GRAPH_RELPATHS)
    dir_name = prefix.rstrip('/')
    rec_dir = f'{prefix}{build.RECORD_DIR}'
    edge_dir = f'{prefix}{build.EDGE_DIR}'
    entries = git_entries(git_bytes(root, 'ls-tree', '-rtz', rev, '--', *graph_paths))
    blobs = {}
    for path, entry in entries.items():
        mode, kind, oid = entry.split()
        if path in (dir_name, rec_dir, edge_dir) and kind == 'tree':
            continue
        parent_str = '' if path.find('/') == -1 else path.rsplit('/', 1)[0]
        if mode != '100644' or path in (rec_dir, edge_dir) or (
            path not in graph_paths and parent_str not in (rec_dir, edge_dir)
        ):
            raise ValueError(f'{rev}:{path} must be a regular graph file at its canonical depth')
        blobs[f'{rev}:{path}'] = oid
    if (entries.keys() - ({dir_name} if dir_name else set())) and not blobs:
        raise ValueError(f'{rev}: missing graph schema file {prefix}{build.SCHEMA_FILE}')
    if not blobs:
        return None
    files = {}
    for name, body in read_git_blobs(root, blobs):
        try:
            rel = name.removeprefix(f'{rev}:')
            files[rel.removeprefix(prefix)] = body.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise ValueError(f'cannot read {name}: {exc}') from exc
    try:
        data = build.decode_capture_files(files, prefix=prefix)
        build.check_endpoints(data)
        if validate_corrections:
            build.check_corrections(data)
        return data
    except ValueError as exc:
        raise ValueError(f'{rev}: {exc}') from exc

def resolve_baseline(records, against, *, validate_corrections=False):
    records_path = Path(records).resolve()
    if against == 'none':
        return (None, 'disabled by --against none', False)
    if against is not None and Path(against).exists():
        data, _, _ = load_capture(against)
        try:
            build.check_endpoints(data)
            if validate_corrections:
                build.check_corrections(data)
        except ValueError as exc:
            raise Refusal(outcome('refused', 'file', str(against), 'bad_baseline', str(exc)), 1) from exc
        return (data, str(against), False)
    probe = records_path if records_path.is_dir() else records_path.parent
    try:
        top = Path(subprocess.run(['git', '-C', str(probe), 'rev-parse', '--show-toplevel'], capture_output=True, text=True, check=True).stdout.strip()).resolve()
        single_custom = (not records_path.is_dir()) and records_path.name != build.LEGACY_CAPTURE
        relative_file = records_path.relative_to(top).as_posix() if single_custom else None
        prefix = None if single_custom else graph_prefix_for(top, records_path)
    except (OSError, subprocess.CalledProcessError, ValueError):
        return (None, f'{probe} is not a git checkout' if against is None else f'{against} is not a file, and {probe} is not a git checkout', False)
    ref = against if against is not None else 'HEAD'
    if ref.startswith('merge-base:'):
        target_ref = ref.removeprefix('merge-base:')
        found = subprocess.run(['git', '-C', str(top), 'merge-base', target_ref, 'HEAD'], capture_output=True, text=True)
        if found.returncode != 0 or not found.stdout.strip():
            raise Refusal(outcome('refused', 'file', str(records), 'missing_baseline', f'cannot find a baseline: {target_ref} has no merge base with HEAD'), 1)
        ref = found.stdout.strip()
    verified = subprocess.run(['git', '-C', str(top), 'rev-parse', '--verify', '--quiet', f'{ref}^{{commit}}'], capture_output=True, text=True)
    if verified.returncode != 0 or not verified.stdout.strip():
        if against is None:
            return (None, f'{ref} is not a commit in the repository', False)
        raise Refusal(outcome('refused', 'file', str(records), 'missing_baseline', f'the baseline commit {ref} is not present in this clone'), 1)
    commit_sha = verified.stdout.strip()
    if single_custom:
        label = f'{commit_sha}:{relative_file}'
        try:
            entries = git_entries(git_bytes(top, 'ls-tree', '-rz', commit_sha, '--', relative_file))
            if not entries:
                return (None, f'graph capture does not exist at {label}; running --against none', True)
            _, _, oid = entries[relative_file].split()
            ((_, body),) = list(read_git_blobs(top, {label: oid}))
            data = build.parse_capture_text(body.decode('utf-8'), label)
            build.check_endpoints(data)
            if validate_corrections:
                build.check_corrections(data)
        except (ValueError, UnicodeDecodeError) as exc:
            raise Refusal(outcome('refused', 'file', label, 'bad_baseline', str(exc)), 1) from exc
        return (capture_of(data, label), label, False)
    label = f'{commit_sha}:{prefix or "."}'
    try:
        data = revision_capture(top, prefix, commit_sha, validate_corrections=validate_corrections)
    except ValueError as exc:
        raise Refusal(outcome('refused', 'file', label, 'bad_baseline', str(exc)), 1) from exc
    if data is None:
        return (None, f'graph capture does not exist at {label}; running --against none', True)
    return (capture_of(data, label), label, False)
BASELINE_IGNORED = {'operator_mark'}
EDGE_KEY = ('from', 'to', 'relation', 'note')

def authored(obj, canonical):
    return {k: v for k, v in canonical(obj).items() if k not in BASELINE_IGNORED}

def baseline_rows(candidate, baseline, label):
    rows = []
    if candidate.get('schema') != baseline.get('schema'):
        rows.append(outcome('fail', 'file', label, 'committed_schema_changed', f"schema changed from {baseline.get('schema')!r} to {candidate.get('schema')!r} since {label}"))
    old = {r['id']: authored(r, canonical_record) for r in baseline['records'] if isinstance(r, dict) and isinstance(r.get('id'), str)}
    new = {r['id']: authored(r, canonical_record) for r in candidate['records'] if isinstance(r, dict) and isinstance(r.get('id'), str)}
    for ident in sorted(old):
        if ident not in new:
            rows.append(outcome('fail', 'record', ident, 'committed_record_missing', f'in {label}, not in the candidate'))
        elif new[ident] != old[ident]:
            fields = [k for k in RECORD_ORDER if old[ident].get(k) != new[ident].get(k)]
            rows.append(outcome('fail', 'record', ident, 'committed_record_changed', f"{', '.join(fields)} changed since {label}"))
    unmatched = [authored(e, canonical_edge) for e in candidate['edges'] if isinstance(e, dict) and EDGE_KEYS <= set(e)]
    pending = []
    for edge in (authored(e, canonical_edge) for e in baseline['edges'] if isinstance(e, dict) and EDGE_KEYS <= set(e)):
        if edge in unmatched:
            unmatched.remove(edge)
        else:
            pending.append(edge)
    for edge in sorted(pending, key=lambda e: tuple((str(e.get(k)) for k in EDGE_KEY))):
        match = next((e for e in unmatched if all((e.get(k) == edge.get(k) for k in EDGE_KEY))), None) or next((e for e in unmatched if all((e.get(k) == edge.get(k) for k in EDGE_KEY[:3]))), None)
        if match is None:
            rows.append(outcome('fail', 'edge', edge_ref(edge), 'committed_edge_missing', f'in {label}, not in the candidate'))
        else:
            unmatched.remove(match)
            fields = [k for k in EDGE_ORDER if edge.get(k) != match.get(k)]
            rows.append(outcome('fail', 'edge', edge_ref(edge), 'committed_edge_changed', f"{', '.join(fields)} changed since {label}"))
    return rows

def tracked_files(root, *paths):
    done = subprocess.run(['git', '-C', str(root), 'ls-files', '-z', '--', *paths], capture_output=True, text=True)
    if done.returncode != 0:
        raise ValueError(f'git ls-files failed: {done.stderr.strip()}')
    return [entry for entry in done.stdout.split('\0') if entry]

def check_readable_python(trees):
    unreadable = []
    for tree in trees:
        root = Path(tree).resolve()
        if not root.is_dir():
            unreadable.append(f'{tree}: directory does not exist')
            continue
        top = subprocess.run(['git', '-C', str(root), 'rev-parse', '--show-toplevel'], capture_output=True, text=True)
        if top.returncode == 0 and top.stdout.strip():
            repo_root = Path(top.stdout.strip()).resolve()
            rel_tree = root.relative_to(repo_root).as_posix()
            candidates = [(repo_root / name, name) for name in tracked_files(repo_root, rel_tree)]
        else:
            candidates = [(path, path.relative_to(root).as_posix()) for path in sorted(root.rglob('*')) if path.is_file() or path.is_symlink()]
        for path, name in candidates:
            if not name.endswith('.py') or path.is_symlink():
                continue
            try:
                path.read_bytes().decode('utf-8')
            except (OSError, UnicodeDecodeError) as exc:
                unreadable.append(f'{name}: {type(exc).__name__}')
    return unreadable

def check_code_anchors(records_path, sources_path, code_trees, maintenance_limit=build.MAINTENANCE_LIMIT):
    if maintenance_limit < 0:
        raise ValueError('maintenance limit must be nonnegative (0 displays all)')
    unreadable = check_readable_python(code_trees)
    if unreadable:
        return ([outcome('fail', 'code', '-', 'unreadable_code', 'build skips unreadable files, so anchors would go unchecked: ' + '; '.join(unreadable))], [])
    with tempfile.TemporaryDirectory(prefix='rivet-check-build-') as scratch:
        out = Path(scratch) / 'store'
        resolved_records = Path(records_path).resolve()
        resolved_sources = Path(sources_path).resolve()
        resolved_trees = [Path(tree).resolve() for tree in code_trees]
        run_cwd = None
        probe = resolved_trees[0] if resolved_trees else resolved_records.parent
        top = subprocess.run(['git', '-C', str(probe), 'rev-parse', '--show-toplevel'], capture_output=True, text=True)
        if top.returncode == 0 and top.stdout.strip():
            repo_root = Path(top.stdout.strip()).resolve()
            if all(tree.is_relative_to(repo_root) for tree in resolved_trees):
                run_cwd = repo_root
        cmd = [sys.executable, str(Path(build.__file__).resolve()), '--records', str(resolved_records), '--sources', str(resolved_sources), '--out', str(out), '--derive-superseded']
        for tree in resolved_trees:
            cmd += ['--code', str(tree)]
        done = subprocess.run(cmd, cwd=run_cwd, capture_output=True, text=True)
        if done.returncode != 0:
            detail = (done.stderr or done.stdout).strip()
            return ([outcome('fail', 'code', '-', 'build_failed', detail)], [])
        anchor_doc = build.store_object(out, 'anchors.json', 'decision-anchors.v1')
        anchors = build.validate_anchor_locations(anchor_doc.get('anchors'))
        unknown = build.validate_anchor_locations(anchor_doc.get('unknown_ids'))
        if unknown:
            rows = [outcome('fail', 'anchor', ident, 'unknown_anchor', f"a rivet comment names a record that does not exist at {', '.join(sites)}") for ident, sites in sorted(unknown.items())]
            return (rows, [])
        candidates = build.maintenance_candidates(out, anchors)
        report = build.format_maintenance_report(candidates, maintenance_limit)
        return ([], report)

def cmd_check(args):
    data, _, _ = load_capture(args.records)
    strict = getattr(args, 'strict', False)
    pinned_sources = strict or getattr(args, 'pinned_sources', False)
    single_successor = strict or getattr(args, 'single_successor', False)
    check_anchors = getattr(args, 'check_code_anchors', False) or (strict and bool(args.code))
    rows, hard, not_checked = run_check(data, args)
    if pinned_sources:
        if build.has_private_text(build.json_bytes(data).decode('utf-8')):
            rows.append(outcome('fail', 'file', str(args.records), 'private_text', 'the graph capture holds a host path or an address'))
            hard += 1
        try:
            build.validate_frozen_sources(args.sources, data)
        except ValueError as exc:
            rows.append(outcome('fail', 'sources', str(args.sources), 'invalid_frozen_source', str(exc)))
            hard += 1
    baseline, label, absent_at_baseline = resolve_baseline(args.records, getattr(args, 'against', None), validate_corrections=single_successor)
    gate = None
    if baseline is not None:
        gate = baseline_rows(data, baseline, label)
        rows += gate
        hard += len(gate)
    elif absent_at_baseline:
        sys.stderr.write(f'check: {label}\n')
    elif getattr(args, 'against', None) not in (None, 'none'):
        rows.append(outcome('not_checked', 'file', str(args.records), 'no_baseline', label))
        not_checked += 1
    else:
        sys.stderr.write(f'check: no baseline, skipped ({label})\n')
    maintenance_lines = []
    if check_anchors and args.code:
        try:
            anchor_rows, maintenance_lines = check_code_anchors(
                args.records, args.sources, args.code, getattr(args, 'maintenance_limit', build.MAINTENANCE_LIMIT)
            )
        except ValueError as exc:
            anchor_rows = [outcome('fail', 'code', '-', 'malformed_store', str(exc))]
        rows += anchor_rows
        hard += len(anchor_rows)
    causes = Counter((r['cause'] for r in rows if r['outcome'] == 'fail'))
    findings = Counter((r['cause'] for r in rows if r['outcome'] == 'finding'))
    verdict = 'fail' if hard else 'not_checked' if not_checked else 'pass'
    summary = outcome(verdict, 'file', str(args.records), None, {'records': len(data['records']), 'edges': len(data['edges']), 'hard_by_cause': dict(sorted(causes.items())), 'findings_by_cause': dict(sorted(findings.items()))})
    if gate is not None:
        summary['detail']['baseline'] = {'against': label, 'records': len(baseline['records']), 'edges': len(baseline['edges']), 'differences': len(gate)}
    if maintenance_lines:
        summary['detail']['maintenance'] = maintenance_lines
        if not args.json:
            for line in maintenance_lines:
                sys.stderr.write(f'check: {line}\n')
    shown = rows if not args.summary_only else []
    return (shown + [summary], 1 if hard else 2 if not_checked else 0)

def cmd_freeze(args):
    given = Path(args.path)
    if args.root:
        root = Path(args.root).resolve()
    else:
        probe = (given if given.is_absolute() else Path.cwd() / given).parent
        found = subprocess.run(['git', '-C', str(probe), 'rev-parse', '--show-toplevel'], capture_output=True, text=True)
        if found.returncode != 0 or not found.stdout.strip():
            raise Refusal(outcome('refused', 'source', args.path, 'not_a_repo', 'pass --root or run inside a git repository'))
        root = Path(found.stdout.strip()).resolve()
    here = Path(os.path.realpath(root))
    absolute = given if given.is_absolute() else Path.cwd() / given
    try:
        relative = Path(os.path.normpath(absolute)).relative_to(here)
    except ValueError as exc:
        raise Refusal(outcome('refused', 'source', args.path, 'outside_repo', f'{args.path} is outside the repository')) from exc
    target_src = here / relative
    if not target_src.is_file():
        raise Refusal(outcome('refused', 'source', relative.as_posix(), 'not_a_file', f'{relative.as_posix()} is not a file'))
    if Path(os.path.realpath(target_src)) != target_src:
        raise Refusal(outcome('refused', 'source', relative.as_posix(), 'symlink', f'{relative.as_posix()} is, or sits behind, a symlink'))
    try:
        is_tracked = bool(tracked_files(here, relative.as_posix()))
    except ValueError as exc:
        raise Refusal(outcome('refused', 'source', relative.as_posix(), 'git_error', str(exc))) from exc
    if not is_tracked:
        raise Refusal(outcome('refused', 'source', relative.as_posix(), 'untracked', f'{relative.as_posix()} is not tracked by git; add it first'))
    try:
        body = target_src.read_bytes()
        text = body.decode('utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise Refusal(outcome('refused', 'source', relative.as_posix(), 'not_utf8', f'{relative.as_posix()} cannot be read as UTF-8 ({type(exc).__name__})')) from exc
    try:
        build.check_unconflicted(text, relative.as_posix(), is_graph=False)
    except build.ConflictError as exc:
        raise Refusal(outcome('refused', 'source', relative.as_posix(), 'conflict_marker', str(exc))) from exc
    if build.has_private_text(text):
        raise Refusal(outcome('refused', 'source', relative.as_posix(), 'private_text', f'{relative.as_posix()} holds a host path or an address, and a frozen copy is never edited'))
    for pattern_text in getattr(args, 'deny_pattern', []) or []:
        try:
            compiled = re.compile(pattern_text)
        except re.error as exc:
            raise Refusal(outcome('refused', 'source', relative.as_posix(), 'bad_pattern', f'invalid --deny-pattern: {exc}')) from exc
        for line_number, line in enumerate(build.lines_of(text), start=1):
            if compiled.search(line):
                raise Refusal(outcome('refused', 'source', relative.as_posix(), 'forbidden_pattern', f'{relative.as_posix()}:{line_number} matches a forbidden pattern'))
    stem = build.slug(relative.with_suffix('').as_posix())
    if not stem:
        raise Refusal(outcome('refused', 'source', relative.as_posix(), 'bad_stem', f'cannot derive a frozen stem from {relative.as_posix()}'))
    name = build.frozen_name(stem, body)
    dest = Path(args.sources) / name
    if dest.exists():
        return ([outcome('merged', 'source', name, 'already_frozen', 'already present; nothing written')], 0)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(body)
    return ([outcome('accepted', 'source', name)], 0)

def cmd_migrate(args):
    records_path = Path(args.records)
    if records_path.is_dir() or not records_path.is_file():
        raise Refusal(outcome('refused', 'file', str(records_path), 'bad_source', 'migration needs a legacy single-file capture'))
    out_dir = Path(args.out) if args.out else records_path.parent
    in_place = out_dir.resolve() == records_path.parent.resolve()
    try:
        if in_place:
            if records_path.name == build.LEGACY_CAPTURE:
                if build.worktree_graph_paths(out_dir) != {build.LEGACY_CAPTURE}:
                    raise ValueError('migration needs a legacy capture and no per-record files')
            elif any((out_dir / item).exists() or (out_dir / item).is_symlink() for item in (build.SCHEMA_FILE, build.RECORD_DIR, build.EDGE_DIR)):
                raise ValueError('migration needs no existing per-record files')
        elif out_dir.exists() and build.worktree_graph_paths(out_dir):
            raise ValueError('migration output directory already holds graph files')
        text = build.read_exact_text(records_path, records_path.name)
        data = build.parse_capture_text(text, records_path.name, strict_identities=True)
    except ValueError as exc:
        raise _load_error_to_refusal(exc, records_path.name) from exc
    capture_of(data, records_path.name)
    rows, hard, not_checked = run_check(data, args)
    if hard or not_checked:
        return (rows + [outcome('refused', 'file', str(records_path), 'validation_failed', 'capture failed validation; nothing migrated')], 1)
    canonical = graph_from(data, args).data()
    remove = {records_path.name} if in_place else set()
    with build.graph_file_changes(out_dir, build.layout_files(canonical), remove):
        pass
    return ([outcome('migrated', 'file', str(out_dir), None, {'records': len(canonical['records']), 'edges': len(canonical['edges'])})], 0)

def frozen_tree(root, sources_rel, rev):
    return git_entries(git_bytes(root, 'ls-tree', '-rz', rev, '--', sources_rel))

def frozen_additions(root, sources_rel, graph_paths):
    before = frozen_tree(root, sources_rel, 'REBASE_HEAD^')
    branch = frozen_tree(root, sources_rel, 'REBASE_HEAD')
    upstream = frozen_tree(root, sources_rel, 'HEAD')
    if any(branch.get(path) != entry for path, entry in before.items()):
        raise ValueError('the stopped commit removes or changes an existing frozen copy')
    added = branch.keys() - before.keys()
    expected = upstream | {path: branch[path] for path in added}
    if any(expected[path] != entry for path, entry in upstream.items()):
        raise ValueError('the stopped commit conflicts with an upstream frozen copy')
    indexed = git_entries(git_bytes(root, 'ls-files', '--stage', '-z', '--', sources_rel))
    expected_index = {
        path: f'{mode} {oid} 0'
        for path, entry in expected.items()
        for mode, kind, oid in [entry.split()]
        if kind == 'blob' and mode in {'100644', '100755'}
    }
    if indexed != expected_index or any((root / path).resolve() != root / path for path in indexed):
        raise ValueError('frozen copies differ from HEAD and the stopped commit; resolve them first')
    autocrlf = subprocess.run(['git', '-C', str(root), 'config', '--type=bool-or-str', '--get', 'core.autocrlf'], capture_output=True, text=True)
    if autocrlf.stdout.strip() in {'true', 'input'}:
        raise ValueError('Git content conversion via core.autocrlf on graph paths')
    check_paths = sorted(graph_paths | indexed.keys())
    if check_paths:
        encoded_paths = os.fsencode('\0'.join(check_paths) + '\0')
        for scope in ((), ('--cached',)):
            results = git_bytes(
                root, 'check-attr', *scope, '-z', '--stdin',
                'ident', 'filter', 'text', 'crlf', 'eol', 'working-tree-encoding',
                stdin=encoded_paths,
            ).split(b'\0')[:-1]
            for path, attr, value in zip(results[::3], results[1::3], results[2::3], strict=True):
                if value not in {b'unspecified', b'unset'}:
                    raise ValueError(f'Git content conversion attribute {os.fsdecode(attr)} on {os.fsdecode(path)}')
    if indexed:
        raw = git_bytes(
            root, 'hash-object', '--no-filters', '--stdin-paths',
            stdin=os.fsencode(''.join(f'{path}\n' for path in indexed)),
        ).decode('utf-8').splitlines()
        if raw != [entry.split()[1] for entry in indexed.values()]:
            raise ValueError('frozen copies differ from their staged bytes; resolve them first')
    return {Path(path).name for path in added}

def replay_document(root, path):
    live = root / path
    if not live.is_file() or live.resolve() != live:
        raise ValueError(f'cited content moved or changed: {path}')
    text = build.check_unconflicted(build.read_exact_text(live, path), path, is_graph=False)
    indexed = subprocess.run(['git', '-C', str(root), 'diff', '--name-only', '--', path], capture_output=True, text=True)
    if indexed.returncode or indexed.stdout:
        raise ValueError(f'stage the resolved document before replay: {path}')
    return text

def check_replay_spans(root, sources_rel, records, edges, added, source_map=None):
    source_map = source_map or {}
    paths_by_stem = {}
    for path in os.fsdecode(git_bytes(root, 'ls-tree', '-rz', '--name-only', 'REBASE_HEAD')).split('\0'):
        if path and not path.startswith(f'{sources_rel}/'):
            paths_by_stem.setdefault(build.slug(Path(path).with_suffix('').as_posix()), []).append(path)
    line_pairs = {}
    for item in [*records, *edges]:
        ref = item['id'] if 'id' in item else edge_ref(item)
        for span in item.get('sources', []):
            name = span['path']
            if name not in line_pairs:
                stem, _, digest = name.removesuffix('.md').rpartition('-')
                candidates = [source_map[stem]] if stem in source_map else paths_by_stem.get(stem, [])
                original = build.read_exact_text(root / sources_rel / name, name)
                if name not in added:
                    candidates = [
                        p for p in candidates
                        if git_bytes(root, 'show', f'REBASE_HEAD:{p}') == original.encode('utf-8')
                    ]
                    if not candidates:
                        line_pairs[name] = None
                        continue
                if len(candidates) != 1:
                    raise ValueError(f'{ref}: cannot identify one live source for {name}')
                path = candidates[0]
                if hashlib.sha256(original.encode('utf-8')).hexdigest()[:12] != digest:
                    raise ValueError(f'{ref}: frozen copy hash does not match {name}')
                try:
                    merged = replay_document(root, path)
                except ValueError as exc:
                    raise ValueError(f'{ref}: {exc}') from exc
                line_pairs[name] = (path, build.lines_of(original), build.lines_of(merged))
            pair = line_pairs[name]
            if pair is None:
                continue
            path, original_lines, merged_lines = pair
            first, last = (span['start_line'], span['end_line'])
            if original_lines[first - 1:last] != merged_lines[first - 1:last]:
                raise ValueError(f'{ref}: cited content moved or changed: {path}:{first}-{last} ({name})')
    unused = added - line_pairs.keys()
    if unused:
        raise ValueError('stopped commit adds uncited frozen copies: ' + ', '.join(sorted(unused)))

def replay_edges(parent, upstream, records, edges):
    before = {r['id']: r for r in parent['records']}
    held = {r['id']: r for r in upstream['records']}
    new = {r['id'] for r in records}
    upstream_edges = {build.entry_sort_key(edge) for edge in upstream['edges']}
    new_edges = [edge for edge in edges if build.entry_sort_key(edge) not in upstream_edges]
    superseded = {
        edge['to'] for edge in upstream['edges']
        if edge['relation'] == 'supersedes' and edge not in parent['edges']
    }
    for edge in new_edges:
        ref = edge_ref(edge)
        for ident in (edge['from'], edge['to']):
            if ident not in new and (ident not in held or held[ident] != before.get(ident)):
                raise ValueError(f'{ref}: endpoint {ident} differs from the original parent')
        if edge['relation'] == 'supersedes' and edge['to'] in superseded:
            raise ValueError(f"{ref}: upstream already superseded {edge['to']}")
    return new_edges

def _json_rows(output):
    rows = []
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if not isinstance(row, dict):
            raise ValueError(f'expected one JSON object per line, got: {line[:120]}')
        rows.append(row)
    return rows

def _run_writer(root, arguments, *, stdin=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith('DG_')}
    return subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), *arguments],
        cwd=root, env=env, capture_output=True, text=True, encoding='utf-8', input=stdin,
    )

def write_replay(root, capture_path, sources_rel, records, edges, *, allow_uncited_structural=False):
    options = ['--records', str(capture_path), '--sources', sources_rel, '--json']
    if allow_uncited_structural:
        options.append('--allow-uncited-structural')
    replacements = {(edge['from'], edge['to']) for edge in edges if edge['relation'] == 'supersedes'}
    predecessors = {}
    for record, label in records:
        prior = {old for new, old in replacements if new == record['id']}
        prior |= {ancestor for old in prior for ancestor in predecessors.get(old, set())}
        predecessors[record['id']] = prior
        command = ['add', *options, '--stdin', f'--label={label}']
        body = json.dumps(record, ensure_ascii=False)
        done = _run_writer(root, command, stdin=body)
        if done.returncode:
            holds = [row for row in _json_rows(done.stdout) if row.get('outcome') != 'warning']
            if holds and all(
                row.get('outcome') == 'held'
                and row.get('cause') == 'near_duplicate_title'
                and row['detail']['similar_to'] in prior
                for row in holds
            ):
                done = _run_writer(root, [*command, '--force'], stdin=body)
        rows = _json_rows(done.stdout)
        if done.returncode or not any(r.get('outcome') == 'accepted' and r.get('object') == 'record' for r in rows):
            detail = '; '.join(render(r, False) for r in rows) or done.stderr.strip()
            raise ValueError(f"{record['id']}: writer refused replay: {detail}")
    for edge in edges:
        command = [
            'link', *options,
            f"--from={edge['from']}", f"--to={edge['to']}",
            f"--relation={edge['relation']}", f"--note={edge['note']}",
        ]
        if 'order' in edge:
            command.append(f"--order={edge['order']}")
        command.extend(
            f"--source={span['path']}:{span['start_line']}-{span['end_line']}"
            for span in edge['sources']
        )
        done = _run_writer(root, command)
        rows = _json_rows(done.stdout)
        if done.returncode or not any(r.get('outcome') == 'accepted' and r.get('object') == 'edge' for r in rows):
            detail = '; '.join(render(r, False) for r in rows) or done.stderr.strip()
            raise ValueError(f'{edge_ref(edge)}: writer refused replay: {detail}')

def publish_replay(root, graph_prefix, sources_rel, layout):
    prefixed_files = {f'{graph_prefix}{name}': body for name, body in layout.items()}
    graph_paths = tuple(f'{graph_prefix}{name}' for name in build.GRAPH_RELPATHS)
    graph_dir = root / graph_prefix.rstrip('/') if graph_prefix else root
    index = root / os.fsdecode(git_bytes(root, 'rev-parse', '--git-path', 'index').rstrip(b'\n'))
    lock = index.with_name(index.name + '.lock')
    try:
        lock.touch(exist_ok=False)
    except FileExistsError as exc:
        raise ValueError('Git index is busy (index.lock)') from exc
    try:
        shutil.copyfile(index, lock)
        indexed = git_entries(git_bytes(root, 'ls-files', '--stage', '-z', '--', *graph_paths, index=lock))
        existing = {
            f'{graph_prefix}{name}'
            for name in (build.worktree_graph_paths(graph_dir, prefix=graph_prefix) if graph_dir.exists() else set())
        }
        unexpected = existing - prefixed_files.keys() - indexed.keys()
        if unexpected:
            raise ValueError('untracked graph paths would be overwritten: ' + ', '.join(sorted(unexpected)))
        frozen_additions(root, sources_rel, set(prefixed_files) | indexed.keys() | existing)
        with build.graph_file_changes(root, prefixed_files, existing - prefixed_files.keys()):
            names = list(prefixed_files)
            hashes = git_bytes(
                root, 'hash-object', '-w', '--no-filters', '--stdin-paths',
                stdin=os.fsencode(''.join(f'{name}\n' for name in names)),
            )
            oids = hashes.decode('utf-8').splitlines()
            expected = dict(zip(names, oids, strict=True))
            zero_oid = '0' * len(oids[0])
            updates = [f'0 {zero_oid}\t{name}\0' for name in indexed]
            updates.extend(f'100644 {oid}\t{name}\0' for name, oid in expected.items())
            git_bytes(root, 'update-index', '-z', '--index-info', index=lock, stdin=os.fsencode(''.join(updates)))
            staged = git_entries(git_bytes(root, 'ls-files', '--stage', '-z', '--', *graph_paths, index=lock))
            if staged != {name: f'100644 {oid} 0' for name, oid in expected.items()}:
                raise ValueError('staged entries differ from the validated capture')
            for name, body in read_git_blobs(root, expected):
                if body != prefixed_files[name]:
                    raise ValueError(f'{name}: staged entry bytes differ from the validated capture')
            if any((root / name).read_bytes() != prefixed_files[name] for name in names):
                raise ValueError('worktree entries differ from the validated capture')
            lock.replace(index)
    except BaseException:
        lock.unlink(missing_ok=True)
        raise

def cmd_replay(args):
    records_path = Path(args.records).resolve()
    if args.root:
        root = Path(args.root).resolve()
    else:
        probe = records_path if records_path.is_dir() else records_path.parent
        found = subprocess.run(['git', '-C', str(probe), 'rev-parse', '--show-toplevel'], capture_output=True, text=True)
        if found.returncode != 0 or not found.stdout.strip():
            raise Refusal(outcome('refused', 'file', str(args.records), 'not_a_repo', 'pass --root or run inside a git repository'))
        root = Path(found.stdout.strip()).resolve()
    sources_path = Path(args.sources).resolve()
    try:
        graph_prefix = graph_prefix_for(root, records_path)
        sources_rel = sources_path.relative_to(root).as_posix()
    except ValueError as exc:
        raise Refusal(outcome('refused', 'file', str(args.records), 'outside_repo', 'records and sources must be inside the git repository')) from exc
    stopped = subprocess.run(['git', '-C', str(root), 'rev-parse', '--verify', '--quiet', 'REBASE_HEAD'], capture_output=True, text=True)
    if stopped.returncode:
        raise Refusal(outcome('refused', 'replay', 'REBASE_HEAD', 'no_rebase_head', 'no stopped rebase commit (REBASE_HEAD)'))
    source_map = {}
    for mapping in getattr(args, 'source_map', []) or []:
        if '=' not in mapping:
            raise Refusal(outcome('refused', 'replay', mapping, 'bad_source_map', '--source-map expects STEM=PATH'))
        stem, live = mapping.split('=', 1)
        source_map[stem] = live
    try:
        parent, branch, upstream = (
            revision_capture(root, graph_prefix, rev, validate_corrections=True)
            for rev in ('REBASE_HEAD^', 'REBASE_HEAD', 'HEAD')
        )
        if parent is None or branch is None or upstream is None:
            raise ValueError('replay needs graph captures at the stopped commit, its parent and HEAD')
        records_added, edges_added = build.append_delta(parent, branch)
        layout_only = not (records_added or edges_added)
        if layout_only and not (
            git_bytes(root, 'ls-tree', 'REBASE_HEAD^', '--', f'{graph_prefix}{build.LEGACY_CAPTURE}')
            and git_bytes(root, 'ls-tree', 'REBASE_HEAD', '--', f'{graph_prefix}{build.SCHEMA_FILE}')
        ):
            raise ValueError('the stopped commit adds no records or edges')
        held = {record['id'] for record in upstream['records']}
        collisions = [f"{r['id']} ({r['title']})" for r in records_added if r['id'] in held]
        if collisions:
            raise ValueError('label collision with HEAD: ' + ', '.join(collisions))
        graph_dir = root / graph_prefix.rstrip('/') if graph_prefix else root
        current_graph_paths = {
            f'{graph_prefix}{name}'
            for name in (build.worktree_graph_paths(graph_dir, prefix=graph_prefix) if graph_dir.exists() else set())
        }
        added_copies = frozen_additions(root, sources_rel, current_graph_paths)
        check_replay_spans(root, sources_rel, records_added, edges_added, added_copies, source_map=source_map)
        edges_added = replay_edges(parent, upstream, records_added, edges_added)
        supplied = {derive_id(label): label for label in args.labels}
        unused = supplied.keys() - {record['id'] for record in records_added}
        if unused:
            raise ValueError('supplied labels do not match stopped-commit records: ' + ', '.join(sorted(unused)))
        replaced = {}
        for edge in edges_added:
            if edge['relation'] == 'supersedes':
                replaced.setdefault(edge['from'], []).append(edge['to'])
        by_id = {record['id']: record for record in records_added}
        order = TopologicalSorter({
            ident: [old for old in replaced.get(ident, []) if old in by_id] for ident in by_id
        })
        try:
            ordered_ids = list(order.static_order())
        except CycleError as exc:
            raise ValueError('the stopped commit has a cycle in its supersession edges') from exc
        writes = []
        for ident in ordered_ids:
            if ident not in supplied:
                raise ValueError(f"{ident} ({by_id[ident]['title']}): original label required; pass it to replay")
            writes.append((by_id[ident], supplied[ident]))
        with tempfile.TemporaryDirectory(prefix='rivet-replay-') as scratch:
            staged = Path(scratch) / 'records.json'
            original = Path(scratch) / 'upstream.json'
            original.write_bytes(build.json_bytes(upstream))
            shutil.copyfile(original, staged)
            write_replay(root, staged, sources_rel, writes, edges_added, allow_uncited_structural=getattr(args, 'allow_uncited_structural', False))
            data = build.parse_capture_text(build.read_exact_text(staged, staged.name), staged.name)
            if data['schema'] != upstream['schema'] or any(
                sorted(data[group], key=build.entry_sort_key)
                != sorted([*upstream[group], *additions], key=build.entry_sort_key)
                for group, additions in (('records', records_added), ('edges', edges_added))
            ):
                raise ValueError("writer output differs from HEAD plus the stopped commit's graph writes")
            check_args = [
                'check', '--records', str(staged), '--sources', sources_rel,
                '--against', str(original), '--strict-spans', '--forbid-operator-marks',
                '--single-successor', '--json',
            ]
            if getattr(args, 'allow_uncited_structural', False):
                check_args.append('--allow-uncited-structural')
            checked = _run_writer(root, check_args)
            check_rows = _json_rows(checked.stdout) if checked.stdout.strip() else []
            if checked.returncode != 0 or not check_rows or check_rows[-1].get('outcome') != 'pass':
                failed = [r for r in check_rows if r.get('outcome') in ('fail', 'not_checked', 'refused')]
                detail = '; '.join(render(r, False) for r in failed or check_rows) or checked.stderr.strip()
                raise ValueError(f'replayed capture failed validation: {detail}')
            build.check_corrections(data)
            publish_replay(root, graph_prefix, sources_rel, build.layout_files(data))
    except ValueError as exc:
        raise Refusal(outcome('refused', 'replay', 'REBASE_HEAD', 'replay_failed', str(exc)), 1) from exc
    if layout_only:
        return ([outcome('replayed', 'replay', 'HEAD', None, 'staged the layout migration with the complete upstream capture')], 0)
    return ([outcome('replayed', 'replay', 'HEAD', None, {'records': len(records_added), 'edges': len(edges_added)})], 0)


def main(argv=None):
    env_code = [c for c in os.environ.get('DG_CODE', '').split(os.pathsep) if c]
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--sources', default=os.environ.get('DG_SOURCES'), help='source packet directory (default $DG_SOURCES)')
    common.add_argument('--code', action='append', default=None, help='code tree for `code/` citations or anchor scans (repeatable; default $DG_CODE)')
    common.add_argument('--no-code-check', action='store_true', help='do not resolve `code/` citations (reported as code_not_checked)')
    common.add_argument('--similarity', type=float, default=SIMILARITY, help=f'near-duplicate title Jaccard (default {SIMILARITY})')
    common.add_argument('--allow-uncited-structural', action='store_true', help='allow structural edges without explicit --source spans')
    common.add_argument('--json', action='store_true', help='one JSON object per outcome line')
    target = argparse.ArgumentParser(add_help=False)
    target.add_argument('--records', default=os.environ.get('DG_RECORDS'), help='records.json file or per-file capture directory (default $DG_RECORDS)')
    target.add_argument('--force', action='store_true', help='accept a HELD outcome (near-duplicate, unsupported span, second edge of a type)')
    target.add_argument('--dry-run', action='store_true', help='validate only; write nothing')
    fields = argparse.ArgumentParser(add_help=False)
    fields.add_argument('--stdin', action='store_true', help='read the record as one JSON object (may carry `label`)')
    fields.add_argument('--label', help='stable label; the id is r- + first 16 hex of sha256(label)')
    fields.add_argument('--kind')
    fields.add_argument('--topic')
    fields.add_argument('--title')
    fields.add_argument('--claim', '--notes', dest='claim')
    fields.add_argument('--actor')
    fields.add_argument('--authority')
    fields.add_argument('--state')
    fields.add_argument('--date', help='recorded_at: YYYY-MM-DD or unknown')
    fields.add_argument('--source', action='append', default=[], help='path:start-end (repeatable)')
    clause = argparse.ArgumentParser(add_help=False)
    clause.add_argument('--clause-of', help="document id: write the record as a clause of it (part_of, with --order) in the same call; a clause's claim has no 900-character cap")
    clause.add_argument('--order', help="with --clause-of: the clause's order key in the document")
    clause.add_argument('--clause-note', help="with --clause-of: the part_of edge's note (default names the document and order)")
    clause.add_argument('--clause-source', action='append', default=[], help="with --clause-of: source span(s) for the part_of edge (default: the new record's spans)")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    addp = sub.add_parser('add', parents=[common, target, fields, clause], help='create one record (--clause-of: and its part_of edge)')
    addp.add_argument('--layout', choices=('single-file', 'per-file'), help='capture layout when creating a new capture')
    addp.add_argument('--unique-label', action='store_true', help='derive a deterministic suffixed label if the base label is already taken by a different record')
    link = sub.add_parser('link', parents=[common, target], help='add one typed edge')
    link.add_argument('--from', dest='source_id')
    link.add_argument('--to', dest='target_id')
    link.add_argument('--from-label', help='derive the from-id from a label instead of --from')
    link.add_argument('--to-label', help='derive the to-id from a label instead of --to')
    link.add_argument('--type', '--relation', dest='type', required=True)
    link.add_argument('--note', required=True)
    link.add_argument('--source', action='append', default=[], help='path:start-end (repeatable); required unless --operator or --allow-uncited-structural')
    link.add_argument('--order', help="part_of only; a string whose sort order is the clause's place in the document")
    link.add_argument('--operator', action='store_true', help='a relationship the operator knows and the sources do not state; needs --why, may omit --source for any type')
    for p in (link,):
        p.add_argument('--why', help='with --operator: why the operator asserts this edge')
        p.add_argument('--by', help='with --operator: who placed it (default: operator)')
        p.add_argument('--at', help='with --operator: YYYY-MM-DD (default: today)')
    markp = sub.add_parser('mark', parents=[common, target], help='set operator_mark {why, by, at} on one record')
    markp.add_argument('id')
    markp.add_argument('--why', required=True, help='why the operator marks this record (refused if empty)')
    markp.add_argument('--by', help='who placed the mark (default: operator)')
    markp.add_argument('--at', help='YYYY-MM-DD (default: today)')
    unmarkp = sub.add_parser('unmark', parents=[common, target], help="remove a record's operator_mark")
    unmarkp.add_argument('id')
    amend = sub.add_parser('amend', parents=[common, target, fields, clause], help='new record + supersedes/qualifies/deprecates edge, old record untouched')
    which = amend.add_mutually_exclusive_group(required=True)
    which.add_argument('--supersedes', help='id of the record the new one supersedes (its text is replaced)')
    which.add_argument('--qualifies', help='id of the record the new one qualifies (its text stands)')
    which.add_argument('--deprecates', help='id of the clause the new record removes with no replacement (settle)')
    amend.add_argument('--note', required=True, help='the edge note: why the old record no longer stands as written')
    amend.add_argument('--edge-source', action='append', default=[], help="evidence for the edge (default: the new record's spans)")
    amend.add_argument('--allow-same-title', action='store_true', help='force only near_duplicate_title holds via dry-run preview; refuse any other hold')
    check = sub.add_parser('check', parents=[common], help="build.py's validations without building, by cause")
    check.add_argument('--records', default=os.environ.get('DG_RECORDS'))
    check.add_argument('--summary-only', action='store_true')
    check.add_argument('--against', help='committed capture to compare with: a path, a git ref, merge-base:<ref>, or none; default HEAD, skipped outside a checkout')
    check.add_argument('--strict', action='store_true', help='enable strict repository validation: strict spans, forbid operator marks, single successor, pinned sources, and code anchors when --code is given')
    check.add_argument('--strict-spans', action='store_true', help='fail on weak_span_support and unsupported_span findings')
    check.add_argument('--forbid-operator-marks', action='store_true', help='fail on any record or edge carrying operator_mark')
    check.add_argument('--single-successor', action='store_true', help='fail if more than one distinct record supersedes the same target')
    check.add_argument('--pinned-sources', action='store_true', help='verify content-hashed frozen source names, citation coverage, and absence of host paths or email addresses')
    check.add_argument('--check-code-anchors', action='store_true', help='verify tracked Python files under --code are readable UTF-8, anchors resolve, and report superseded anchor maintenance candidates')
    check.add_argument('--maintenance-limit', type=int, default=build.MAINTENANCE_LIMIT, help='max reference maintenance occurrences to print (0 displays all)')
    freezep = sub.add_parser('freeze', parents=[common], help='freeze a git-tracked UTF-8 file by content hash into --sources')
    freezep.add_argument('path', help='path to tracked file inside the repository')
    freezep.add_argument('--root', help='repository root (default: git toplevel)')
    freezep.add_argument('--deny-pattern', action='append', default=[], help='optional regex whose match refuses freezing without printing matched text (repeatable)')
    migratep = sub.add_parser('migrate', parents=[common], help='validate and split a single-file records.json into per-file schema.json, records/, edges/')
    migratep.add_argument('--records', default=os.environ.get('DG_RECORDS'))
    migratep.add_argument('--out', help='target directory (default: in-place in the legacy file directory)')
    migratep.add_argument('--strict-spans', action='store_true', help='fail migration on weak_span_support or unsupported_span findings')
    replayp = sub.add_parser('replay', parents=[common], help='replay stopped rebase graph additions (REBASE_HEAD^..REBASE_HEAD) onto HEAD and stage atomically')
    replayp.add_argument('labels', nargs='*', help='original labels for records added by the stopped commit')
    replayp.add_argument('--records', default=os.environ.get('DG_RECORDS'))
    replayp.add_argument('--root', help='repository root (default: git toplevel)')
    replayp.add_argument('--source-map', action='append', default=[], help='optional STEM=LIVE_PATH mapping for frozen sources with custom stems (repeatable)')
    args = parser.parse_args(argv)
    if args.code is None:
        args.code = env_code
    if args.command != 'freeze' and getattr(args, 'records', None) is None:
        parser.error('--records (or $DG_RECORDS) is required')
    if args.command == 'link' and (not ((args.source_id or args.from_label) and (args.target_id or args.to_label))):
        parser.error('link needs --from/--from-label and --to/--to-label')
    if args.command == 'link' and (not args.operator) and any((v is not None for v in (args.why, args.by, args.at))):
        parser.error('--why, --by and --at belong to link --operator')
    if args.command == 'link' and args.operator and (args.why is None):
        parser.error('link --operator needs --why')
    if args.command in ('add', 'amend') and args.clause_of is None and (args.order is not None or args.clause_note is not None or args.clause_source):
        parser.error('--order, --clause-note and --clause-source belong to --clause-of')
    spans_cited = args.command not in ('link', 'mark', 'unmark') or (args.command == 'link' and (args.source or (not args.operator and not args.allow_uncited_structural)))
    if spans_cited and (not args.sources):
        emit([outcome('not_checked', 'file', '-', 'no_sources_dir', 'give --sources (or $DG_SOURCES): a span that cannot be checked is never accepted')], args.json)
        return 2
    if args.command != 'freeze' and args.sources and (not Path(args.sources).is_dir()):
        emit([outcome('not_checked', 'file', str(args.sources), 'missing_sources_dir', 'no such sources directory')], args.json)
        return 2
    handler = {
        'add': cmd_add,
        'link': cmd_link,
        'amend': cmd_amend,
        'check': cmd_check,
        'mark': cmd_mark,
        'unmark': cmd_unmark,
        'freeze': cmd_freeze,
        'migrate': cmd_migrate,
        'replay': cmd_replay,
    }[args.command]
    try:
        rows, code = handler(args)
    except Refusal as refusal:
        rows, code = ([refusal.row], refusal.code)
    emit(rows, args.json)
    return code
if __name__ == '__main__':
    sys.exit(main())
