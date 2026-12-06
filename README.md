# Rivet

Recorded Intent, Verification, Evidence & Traceability.

A standard-library Python toolkit for recording engineering decisions with citations, building a validated read-only store, and recalling bounded views. This is a prototype with synthetic regression examples, not a production readiness claim.

Requires Python 3.10 or newer; validation was run on Python 3.14. No install is needed for the commands below. Core capture and recall use only the Python standard library. Git is needed only for checks against Git revisions and reconstruction from commits. Optional installation uses setuptools.

## Quickstart

From this directory, use a fresh output directory for each build:

```sh
export PYTHONDONTWRITEBYTECODE=1
python3 build.py --records examples/synthetic/records.json --sources examples/synthetic/sources --out /tmp/dg-example --derive-superseded
python3 dg.py --root /tmp/dg-example context 'audit log previews' --budget 1000
python3 dg.py --root /tmp/dg-example asof --doc 'Preview Cache Policy' --date 2025-02-15 --format text
python3 recall.py --store /tmp/dg-example --query 'thumbnail preview cache' --profile reasoning
python3 bench/run.py
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests
python3 scan_export.py --json
```

The example is invented. `bench/run.py` checks search distractors, supersession, premises, dated clauses, and category recall. It is an engineering regression suite, not a benchmark for historical generalization or model quality. It writes its built store to a temporary directory and needs no network service.

## Capture and recall

Records hold requirements, decisions, judgments and evidence. Typed relationships record how they support or replace one another. Stable IDs in code comments provide entry points; a fresh build discovers their current locations. Keep the graph capture and its source evidence under version control. Build new stores separately from readers; concurrent publication is not implemented.

Keep cited UTF-8 source files under one directory. Create a record with a stable label and an exact source line span:

```sh
mkdir -p /tmp/dg-work/sources
printf 'Use a bounded queue for image jobs.\n' > /tmp/dg-work/sources/notes.md
python3 dg_write.py add --records /tmp/dg-work/records.json --sources /tmp/dg-work/sources --label queue-choice --kind decision --topic jobs --title 'Bounded image queue' --claim 'Use a bounded queue for image jobs.' --actor author --authority unspecified --state accepted --date 2025-01-01 --source notes.md:1-1
python3 dg_write.py check --records /tmp/dg-work/records.json --sources /tmp/dg-work/sources --against none
python3 build.py --records /tmp/dg-work/records.json --sources /tmp/dg-work/sources --out /tmp/dg-work/store --derive-superseded
python3 dg.py --root /tmp/dg-work/store context 'image jobs'
```

Use `dg_write.py link` for a typed relation. `amend --supersedes ID` appends a replacement decision and relation while retaining the old record. When a replacement reuses an already-taken `--label`, `amend` derives a deterministic suffixed label from the canonical record descriptor and the superseded ID (and refuses, without forcing, if that suffixed identity is also already taken). Pass `--allow-same-title` to force only a `near_duplicate_title` hold via dry-run preview while refusing any other hold. `dg.py current ID` follows that chain. `dg.py show ID --sources` returns the claim, links, and exact source excerpts. `dg.py impact --entry ID` returns recorded dependencies and premises. `dg.py asof` rebuilds dated document clauses. Pass `--fail-unavailable` to `dg.py` to exit non-zero when the top-level `status` is `unavailable` (`no_results` still exits 0). Use `--help` on each command for fields and limits.

### Per-file storage and migration

`dg_write.py` and `build.py` accept `--records` as either a single `records.json` file or a per-file capture directory:

- `schema.json`: the capture schema string as canonical JSON;
- `records/<id>.json`: one canonical JSON file per stable record ID;
- `edges/<sha256>.json`: one canonical JSON file per SHA-256 of the edge identity tuple `(from, to, relation, note)` encoded as canonical UTF-8 JSON.

Independent appends touch disjoint files, adding an edge leaves endpoint record files untouched, and per-file writes publish record files before edge files with rollback on failure. Migrate an existing single-file capture in place (or to `--out DIR`) after validation:

```sh
python3 dg_write.py migrate --records /tmp/dg-work/records.json --sources /tmp/dg-work/sources
```

Baseline comparison (`dg_write.py check --against REF|PATH|merge-base:<ref>|none`) reads either layout at the pinned commit via `git cat-file --batch`, distinguishes a genuinely absent graph at an earlier commit from a missing Git blob, and checks dangling endpoints and competing corrections at the pinned commit.

### Pinned captures (frozen sources)

To pin a Git-tracked UTF-8 file by content hash before citing it, freeze a copy into `--sources`:

```sh
python3 dg_write.py freeze notes/design.md --sources /tmp/dg-work/sources
```

Frozen copies are named `<stem>-<first-12-hex-of-sha256>.md` and are never edited. `freeze` checks before writing that the path is inside the repository, is a regular tracked file with no symlinks along its path, decodes strictly as UTF-8, holds no merge conflict markers, holds no host paths or email addresses, and matches no `--deny-pattern`. To repair a short citation against an unchanged document, amend with `--supersedes` citing a wider span of the same frozen copy (and `--allow-same-title` if the title is unchanged).

### Validation rules

All readers and writers decode numbered files strictly as UTF-8 bytes without newline translation (a lone carriage return stays on the same line) and stop cleanly on unreadable files or merge conflict markers (`<<<<<<< ` followed by `>>>>>>> ` on start-of-line boundaries; indented or single quoted lines are ignored).

- **Edges must cite lines:** `link` and `check` require explicit `--source` spans on every non-operator edge regardless of relation, checked ahead of short-text rules (pass `--allow-uncited-structural` only for legacy structural inheritance).
- **Short-claim and short-note checks:** when a current record's `title + claim` or any edge's `note` has fewer than three content words, every content word must appear in the union of its cited lines.
- **Strict repository gate (`--strict`):** promotes `weak_span_support` and `unsupported_span` to hard failures, forbids `operator_mark` (which baseline comparisons ignore), enforces at most one distinct `supersedes` successor per target record (multiple edges from that same successor remain valid), validates pinned frozen source hashes/citations/privacy (`--pinned-sources`), checks tracked `*.py` files under `--code` for UTF-8 readability, rejects unknown anchors, and prints bounded informational reference maintenance candidates (`--maintenance-limit`, `0` for all).

### Replaying graph writes during rebase

At a stopped rebase commit (`REBASE_HEAD`), resolve the cited documents first, stage them, and replay the stopped commit's graph additions (`REBASE_HEAD^..REBASE_HEAD`) onto `HEAD`:

```sh
python3 dg_write.py replay LABEL [LABEL ...] --records path/to/graph --sources path/to/sources
```

`replay` reads either single-file or per-file layouts at `REBASE_HEAD^`, `REBASE_HEAD`, and `HEAD` (including layout-only migration commits), preserves frozen copies (including copies shared with `HEAD`), refuses Git content-conversion attributes and `core.autocrlf`, checks cited spans for newly frozen copies and reused copies that matched the live file at `REBASE_HEAD` (while allowing historical reused copies), detects label collisions and upstream supersession conflicts, orders chained amends topologically, validates the replayed capture against `HEAD`, and stages the resulting per-file entries atomically under `index.lock` after verifying raw staged blob bytes and worktree bytes. After replay, run `dg_write.py check --strict` and your test suite before `git rebase --continue`.

### Checking sources and reading bounded answers

A record is a cited assertion, not proof. Read the cited lines and correction history with `rivet.py context ID --sources` before relying on a claim. For bounded `dg.py context` lookups, `no_results` means these terms matched no record, while a result list missing an expected record may have omitted it to stay within the byte budget: `topics` counts all candidates (including omitted ones) up to at most 12 topics, and `omissions.records` counts omitted records. A minimal `record_too_large` reply (when even the tally exceeds the budget) carries only `status`, `byte_budget`, and `total_candidates` without `topics` or `omissions`. Raise `--budget` or look up by exact ID before concluding no record exists.

Keep a decision claim short. Link separate judgment or evidence records when the reason needs detail; a cited decision alone is also valid. Record a premise with `depends_on_premise` and a fact that would reverse a decision with `would_overturn`. Keep authority explicit on each record: `unspecified` stays unspecified. After capture, review new decisions with no edges and add relations where the source warrants them. The tools do not install capture hooks or watch a repository.

For a code entry point, put the IDs returned by the writer on a nearby comment line,
for example `# rivet: r-d2d2f8eb63651058 r-f6340b0aad386e37`. Legacy `context:` comments
remain readable. The writer still requires a stable label (or an explicit ID through
JSON); automatic ID allocation without a label is planned.

Read the function or code region you are modifying and choose its relevant IDs. Start
with `python3 rivet.py --store /tmp/dg-example context ID` (supply several IDs as needed).
This returns claims and correction context together. The older `dg.py context` remains
an index for search/discovery.
Follow specific evidence or dependency relationships as needed. Include relevant class
or file constraints; do not gather every ID in a file by default. `context --file
path/to/file.py` remains an optional discovery/audit tool. An absent anchor is a prompt
to search, not evidence that no related decision exists. The bundled
[skill](skills/rivet/SKILL.md) describes selective recall and capture; it is not installed
by these commands. The name is provisional and package-name availability is unchecked.

## One lookup from code

```sh
python3 rivet.py --store /tmp/dg-example context r-d2d2f8eb63651058
python3 rivet.py --store /tmp/dg-example context ID1 ID2 --sources --budget 12000
python3 rivet.py --store /tmp/dg-example evidence SOURCE_ID
```

Use IDs returned by the writer or shown in code; ID1/ID2/SOURCE_ID above are placeholders.
The command returns whole current claims first, replacement history, incident context,
and corrections/affirmations of that context. It retains authority and the original
target of each approval. Forks and cycles are explicit. This is the compact-history
reader promoted into the toolkit; its selection is a bounded neighborhood, not a claim
that the whole graph or world has been covered.

`--budget` defaults to 6000 UTF-8 bytes. `--format json` returns the same structure.
Follow the printed NEXT command for additional pages. Missing IDs fail, and an oversized
record with its relationships reports required bytes instead of truncating a claim.
NEXT preserves the requested record-count limit; each new page is independently fitted
to the byte budget, so a large early record does not force all later pages to stay small.
`--sources` includes frozen excerpts; `evidence SOURCE_ID` retrieves one without a live
file lookup. Source paths remain relative to the original capture source root. A source
ID identifies a span within the built snapshot, not a code anchor or a live source file.

Use compact context for orientation. When the question already needs proof for several
linked claims, request `--sources --budget 12000` on the first lookup to reduce pagination.
For one specific evidence check, use `evidence SOURCE_ID`. The larger allowance is a cap,
not a target; relevant roots and completeness notices still matter. This guidance saved
one reasoning turn in a small synthetic comparison whose full proof view narrowly
exceeded 6000 bytes. It is not evidence that a larger budget wins for every graph size.

## Find a named receipt

```sh
python3 rivet.py --store /tmp/dg-example find-evidence 'memory pressure'
python3 rivet.py --store /tmp/dg-example find-evidence 'memory pressure' --format json
```

`find-evidence` searches captured excerpts for a case-sensitive literal substring.
It returns whole matching spans, source IDs, linked record IDs and states, and a command
for their context. Shared spans appear once. No live citation path is opened. The byte
budget defaults to 6000; follow NEXT for remaining matches. If one complete match cannot
fit, the error reports its required bytes.

This is a focused starting point for a known receipt name or exact phrase. A text match
can be historical: inspect linked context when current status or corrections matter.
Later corrections may not repeat the original phrase. No match only describes searchable
captured excerpts; unavailable spans are counted explicitly. It does not establish that
a decision or source is absent from the project.

## Category recall

`recall.py` reads the same built store. Use `--query TEXT` for lexical roots or repeat `--seed ID` for exact roots. Profiles are `all` (default), `review`, `reasoning`, and `modification`:

```sh
python3 recall.py --store /tmp/dg-example --seed r-d2d2f8eb63651058 --profile review --depth 0
python3 recall.py --store /tmp/dg-example --seed r-f6340b0aad386e37 --profile reasoning --sources
```

| Profile | Ordinary context emphasized | Important limit |
| --- | --- | --- |
| `review` | Decisions, requirements, invariants, judgments and evidence | May exclude implementation and mechanism records needed for an explanation. |
| `reasoning` | Decisions and their recorded supporting or overturning considerations | For source verification add `--sources`; a recorded assertion is not proof. |
| `modification` | Requirements, mechanisms, implementations and their constraints | May exclude proposals and supporting links; broaden if those matter. |
| `all` | All record and relationship kinds within the selected neighborhood | Depth and byte limits still apply. |

Roots are retained regardless of kind. Corrections, qualifications and premise warnings remain visible even outside the ordinary profile, subject to explicit pagination. Profile filters can block traversal through an excluded kind; a view is not a complete account of the code merely because it answered a query.

Defaults are depth 1, query root limit 10, 6000 UTF-8 bytes, and source references without excerpts. `--sources` includes excerpts. The result reports filtered kinds and relations, depth and query limits, unknown IDs, and byte-budget omissions; `complete: false` means the view is partial. Follow its `follow_up` command to widen a partial view. For warning pagination, that command preserves the profile, depth, and roots so the cursor stays in the same ordered warning set. If a focused profile or query misses a suspected record, retry `--profile all` with a broader query, or use `dg.py context` and `show` to inspect exact claims. An empty result only describes this capture and query. A profile is a presentation filter, not a separate capture or an authority judgment.

A record is a cited assertion, not proof that the world still matches it. Capture source packets with permission and review the cited spans before relying on a decision. The built store includes source excerpts, so keep private packets and stores out of any export.

## Optional installation

If packaging tools are already available, `python3 -m pip install .` provides `rivet`, `rivet-build`, `rivet-read`, `rivet-write`, and `rivet-recall` (legacy `dg-*` aliases remain) commands. Installation is optional; this candidate was validated through the direct Python entry points. No optional service or API key is required for those entry points.

## Export check

Run `python3 scan_export.py --json` before copying this directory. The scanner checks this candidate tree only, rejects unexpected file types and symlinks, and reports categories and relative paths without printing matched content. Supply an external UTF-8 list of additional literal terms with `--deny-file PATH` when needed; keep that list outside the candidate. It is a guardrail, not a complete security review. Inspect the final tree yourself. A public license has not yet been chosen; the `LICENSE` file is a placeholder.

The category reader is derived from a frozen standalone implementation. To compare it with a reference reader without copying that reader into the candidate, run `python3 tests/compat.py --reference-reader /path/to/recall.py`. This builds the invented fixture and compares three ordinary views. The candidate additionally fixes warning-page continuation so its cursor keeps the same profile and depth; the compatibility comparison excludes pagination because that difference is intentional.

## Candidate scope

Archive-specific authority normalization and external archive import are excluded.
Capture authority stays explicit; similarity to another record does not promote
its actor or approval. The license placeholder must be resolved before distribution.
