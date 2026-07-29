# BUILD_SPEC — Versioned Document Intelligence

A retrieval and reasoning system over **versioned, visually complex documents where citations
matter**. The reference corpus is US federal rulemaking (regulations.gov + Federal Register), but
that combination of three properties — not the corpus — is what the architecture is built around.
See §6 for the swap.

---

## 1. Problem statement and non-goals

### What it answers

The system exists to answer questions that require knowing *which version* of a document said
*what*, and *where exactly* it said it:

- "What changed between the NPRM and the final rule on the emissions reporting threshold?"
- "As of March 2024, what recordkeeping period did this rule require?"
- "Which comments in the docket argued against the phase-in schedule, and did the agency respond?"
- "Show me the compliance cost table from the final rule, with the page it appears on."

Every answer is a set of claims, each bound to a citation anchor that resolves to a rectangle on a
specific page of a specific *version*. An unanchored sentence does not survive to output.

### Non-goals for v1

| Not doing | Why |
|---|---|
| Legal advice or compliance determinations | The system reports what documents say; it does not tell you what to do. Output is framed as sourced findings, not conclusions. |
| Cross-agency synthesis | Requires reconciling incompatible document taxonomies. v2. |
| Realtime ingest | Nightly incremental sync is sufficient for a corpus that moves on a publication schedule. Also the only thing the rate limits permit (§4.2). |
| Hearing audio | Deferred. The schema seam exists (§2.9), the pipeline does not (§4.3). |
| Generative drafting | No producing comment letters or rule text. Retrieval and attribution only. |

### The invariant

> **Citations bind to a version, never to a document.**

In a versioned corpus, a document-level citation is silently wrong the moment the document is
amended — it keeps resolving, keeps looking correct, and points at text that no longer exists. This
constraint shapes the schema (§2), forces `VersionResolver` to the front of the graph (§3), and
gets its own eval metric (§5). It is the single assumption most worth protecting.

---

## 2. Data model

Append-only and version-first. Nothing that has been observed is ever updated in place; corrections
arrive as new versions. This makes the store reproducible — any past answer can be re-derived
against the exact bytes that produced it.

```
document ──< document_version ──< page ──< block ──< citation_anchor
                    │                 │
                    │                 └──< page_embedding
                    │                 └──< chunk_embedding
                    └──< diff (from_version_id, to_version_id)

hearing_segment  ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─  (v2 seam, §2.9)
```

### 2.1 `document`

Stable identity across every version. One row per logical document, created once.

| Column | Type | Notes |
|---|---|---|
| `document_id` | text PK | Federal Register document number, or regulations.gov `documentId`. |
| `agency` | text | Normalized agency code. |
| `docket_id` | text | Groups NPRM, final rule, comments, supporting material. |
| `doc_type` | enum | `nprm` \| `final_rule` \| `notice` \| `comment` \| `supporting`. |
| `title` | text | As of first observation; version-specific titles live on the version. |
| `first_published` | date | |

### 2.2 `document_version`

**Append-only. Never updated.** One row per distinct observed content hash.

| Column | Type | Notes |
|---|---|---|
| `version_id` | text PK | `{document_id}@{content_sha256[:12]}`. Content-addressed, so re-fetching identical bytes is a no-op. |
| `document_id` | text FK → `document` | |
| `retrieved_at` | timestamptz | When *we* saw it, distinct from when it was published. |
| `published_at` | date | Source-declared publication/effective date. |
| `content_sha256` | text | Of the raw fetched bytes, pre-parse. |
| `source_url` | text | |
| `etag` | text nullable | Stored for conditional GET (§4.2). |
| `supersedes_version_id` | text FK → `document_version`, nullable | Forms the version chain. Null for the first observed version. |

`published_at` and `retrieved_at` are deliberately separate. "As of March 2024" questions resolve
against `published_at`; reproducibility and cache invalidation work off `retrieved_at`.

### 2.3 `page`

| Column | Type | Notes |
|---|---|---|
| `page_id` | text PK | `{version_id}#p{page_number}`. |
| `version_id` | text FK → `document_version` | |
| `page_number` | int | 1-indexed, as printed where available. |
| `image_uri` | text | Rendered page raster. Required — the visual retrieval path and the citation UI both need it. |
| `width`, `height` | int | Pixels of the rendered raster. Bounding boxes are in this coordinate space. |
| `text` | text | Extracted plain text. |
| `extraction_method` | enum | `native_pdf` \| `ocr` \| `html`. |
| `extraction_confidence` | float | 0–1. Drives the fallback in §4.1 — low-confidence pages lean on the visual path. |

### 2.4 `block`

The structural unit within a page. This is what makes a citation resolve to a **rectangle** rather
than a whole page — the difference between a usable citation and a gesture at one.

| Column | Type | Notes |
|---|---|---|
| `block_id` | text PK | |
| `page_id` | text FK → `page` | |
| `block_type` | enum | `heading` \| `paragraph` \| `table` \| `figure` \| `footnote` \| `caption`. |
| `bbox` | float[4] | `[x0, y0, x1, y1]` in the page raster's pixel space. |
| `reading_order` | int | Position in the linearized flow. Multi-column layouts make this non-obvious and worth storing rather than recomputing. |
| `text` | text | |
| `parent_block_id` | text FK → `block`, nullable | Section nesting; lets a citation carry its heading context. |

### 2.5 `citation_anchor`

What a claim points at.

| Column | Type | Notes |
|---|---|---|
| `anchor_id` | text PK | |
| `version_id` | text FK → `document_version` | **Denormalized on purpose.** Reachable via `block → page → version`, but storing it directly means the version invariant is enforceable with a single not-null constraint rather than a join. |
| `block_id` | text FK → `block` | |
| `char_span` | int[2] nullable | Offsets within `block.text` for sub-block precision. |
| `quoted_text` | text | The exact substring, snapshotted. If a later re-parse shifts offsets, the quote still verifies. |

### 2.6 `page_embedding` — visual path

| Column | Type | Notes |
|---|---|---|
| `page_id` | text FK → `page` | |
| `pooling_level` | enum | `full` (~1030 vectors) \| `pooled` (~32 vectors). Both rows exist per page; see §4.1. |
| `vectors` | bytea | Binary-quantized, 1 bit/dim, packed. |
| `n_vectors` | int | |
| `model_id` | text | |
| `model_revision` | text | Pinned revision hash. Embeddings from different revisions are never mixed in one index. |

### 2.7 `chunk_embedding` — text path

| Column | Type | Notes |
|---|---|---|
| `chunk_id` | text PK | |
| `page_id` | text FK → `page` | |
| `block_ids` | text[] | Chunks are built from whole blocks so every chunk maps back to bounding boxes. |
| `text` | text | |
| `vector` | vector(1024) | Dense. |
| `model_id`, `model_revision` | text | |

BM25 runs over `chunk_embedding.text` in the same store.

### 2.8 `diff`

Precomputed at ingest whenever a new version supersedes an existing one. This makes "what changed"
a table lookup rather than a reasoning task — the LLM explains a diff it is handed, it does not
compute one by reading two documents.

| Column | Type | Notes |
|---|---|---|
| `diff_id` | text PK | |
| `from_version_id`, `to_version_id` | text FK → `document_version` | |
| `from_block_id`, `to_block_id` | text FK → `block`, nullable | One side null for pure add/remove. |
| `change_type` | enum | `added` \| `removed` \| `modified` \| `moved` \| `unchanged`. |
| `similarity` | float | Alignment score; `modified` vs `moved` is a threshold on this. |

Block alignment uses text similarity plus `reading_order` proximity. `unchanged` rows are stored,
not discarded — completeness of the diff is an eval metric (§5), and that requires knowing the
denominator.

### 2.9 `hearing_segment` — v2 seam, not built

Defined now so promoting audio later is purely additive. No ingest writes to this table in v1.

| Column | Type | Notes |
|---|---|---|
| `segment_id` | text PK | |
| `docket_id` | text FK → `document.docket_id` | Attaches to the docket, not to a document version — hearings are not versioned artifacts. |
| `media_uri` | text | |
| `start_ms`, `end_ms` | int | |
| `speaker_label` | text nullable | |
| `speaker_confidence` | float nullable | |
| `text` | text | |

`speaker_confidence` exists so that low-quality diarization **degrades to a segment-level citation
without attribution**, rather than producing a confident and wrong "Commissioner X said". The
degradation rule is stated in §4.3.

---

## 3. Agent graph

Deterministic orchestration with model calls at the leaves. The control flow is code; the nodes are
where the model works. A free-form swarm would make citation discipline unenforceable — there would
be no single point where the anchor-or-drop rule applies.

```
              query
                │
                ▼
       ┌─────────────────┐
       │ VersionResolver │  pins version_id set   ← runs FIRST, always
       └────────┬────────┘
                ▼
       ┌─────────────────┐
       │     Planner     │  → sub-questions, scoped
       └────────┬────────┘
                ▼
       ┌─────────────────┐
       │    Retriever    │  protocol, not an agent
       │  visual ⊕ text  │  → RRF fusion → candidate pages
       └────────┬────────┘
                ▼
       ┌─────────────────┐
       │  Reader (×N)    │  fan-out → {claim, anchor}[]
       └────────┬────────┘
                │
                ├──── cross-version query? ──→ ┌──────────────┐
                │                              │  DiffAnalyst │
                │  ◄───────────────────────────└──────────────┘
                ▼
       ┌─────────────────┐
       │   Synthesizer   │  unanchored sentence → dropped
       └────────┬────────┘
                ▼
       ┌──────────────────┐
       │ CitationVerifier │  adversarial; 1 retry → drop
       └────────┬─────────┘
                ▼
             answer
```

### 3.1 `VersionResolver`

**Runs first, before any retrieval.** Classifies the query's temporal scope and pins an explicit
`version_id` set.

- **In:** query text, current UTC date.
- **Out:** `{mode: current | as_of | across, version_ids: [...], resolved_date?}`.
- **Failure mode:** ambiguous temporal scope. Does *not* guess — returns `mode: ambiguous` with the
  candidate readings, and the system asks rather than silently answering about the wrong version.

Putting this first is the whole point. Retrieve-then-filter lets a stale version win on relevance
and get cited; the eval metric for this is `version_correctness` (§5).

### 3.2 `Planner`

- **In:** query, pinned version set.
- **Out:** 1–5 sub-questions, each carrying its own version scope.
- **Failure mode:** over-decomposition. Capped at 5; single-fact queries pass through untouched.

### 3.3 `Retriever` — protocol, not an agent

No model call. One interface, two implementations, fused.

```python
class Retriever(Protocol):
    def retrieve(
        self, query: str, version_ids: list[str], k: int
    ) -> list[Candidate]: ...
```

- **`VisualMultiVectorRetriever`** — two-stage, per §4.1. Pooled first stage over all in-scope
  pages, full late-interaction rerank on top-k only.
- **`HybridTextRetriever`** — BM25 ⊕ dense over `chunk_embedding`, fused by RRF.

Both are filtered to the pinned `version_ids` **at the index level**, not post-hoc. Final ordering is
RRF across both retrievers, `k = 60`.

Keeping this a protocol means §7's build order can ship the text path first and let the eval decide
whether the multi-vector path earns its storage cost, rather than that being a design bet.

### 3.4 `Reader` (fan-out)

- **In:** one candidate page (raster + blocks), one sub-question.
- **Out:** `{claim: str, anchor: CitationAnchor}[]` — **structured, never prose.**
- **Failure mode:** page does not support any claim → returns `[]`. Empty is a valid, expected,
  non-penalized answer.

Reader sees the page image and the block structure together, so a claim about a table cell can
anchor to that table's bbox.

### 3.5 `DiffAnalyst`

Engaged only when `VersionResolver` returned `mode: across`.

- **In:** precomputed `diff` rows between the pinned versions, plus the underlying pages.
- **Out:** `{change_description, from_anchor, to_anchor}[]`.
- **Failure mode:** diff rows exist but no semantic change — reports "editorial only" rather than
  manufacturing significance.

### 3.6 `Synthesizer`

- **In:** all claims with anchors, the original query.
- **Out:** prose answer where **every sentence carries ≥1 anchor**.
- **Failure mode:** wants to write a connective sentence with no support. Those are dropped, not
  softened. If dropping leaves nothing, the answer is an honest "the retrieved documents don't
  address this."

### 3.7 `CitationVerifier`

A **separate, adversarial call** — different prompt, different context, no visibility into the
Synthesizer's reasoning. Given a claim and only the cited span: does the span support the claim?

- **Out:** `{supported: bool, reason: str}` per claim.
- **On `false`:** one retry back to `Reader` for a better anchor, then the claim is dropped.

This node is what makes "citations matter" a property rather than a hope. Without an independent
check, citation quality is exactly as good as the Synthesizer's self-assessment, which is to say
unmeasured. Its output feeds `citation_precision` (§5).

---

## 4. Risk answers

### 4.1 Multi-vector storage blowup

**The problem, in numbers.** A ColPali-style page encoder emits ~1030 patch vectors per page at 128
dims. At float32:

```
float32, full   1030 × 128 × 4 bytes  = 527,360 B/page  (527 KB)
binary,  full   1030 × 128 / 8 bytes  =  16,480 B/page  (16.5 KB)   32×
binary,  pooled   32 × 128 / 8 bytes  =     512 B/page  (0.5 KB)  1030×
```

Totals, decimal units throughout:

| Corpus size | float32, full | binary, full | binary, pooled (32 vec) |
|---:|---:|---:|---:|
| 10k pages | 5.3 GB | 165 MB | 5.1 MB |
| 100k pages | 52.7 GB | 1.65 GB | 51 MB |
| 1M pages | 527 GB | 16.5 GB | 512 MB |

**Mechanism — binary quantization plus two-stage retrieval, from day one.**

1. **Binary quantization** at 1 bit/dim: `1030 × 128 / 8 = 16.5 KB/page`. **32× reduction.** Hamming
   distance on packed bits is a `popcount`, so first-stage scoring gets faster as well as smaller.
2. **Hierarchical mean-pooling** to ~32 vectors/page (pool by block region, falling back to a 4×8
   grid where block detection fails). Stored as a second `page_embedding` row with
   `pooling_level = 'pooled'`. **~32× further reduction** for the first-stage index, and ~1030×
   below the float32 baseline.
3. **Two-stage retrieval.** Pooled binary index over all in-scope pages → top-200. Full binary
   multi-vector late-interaction (MaxSim) rerank over those 200 only → top-20. The expensive
   representation is only ever touched for 200 pages, never the corpus.
4. **Float32 is never persisted.** Quantize at write time. There is no "we'll optimize later" state
   where the store is 30× too large.

**Accepted cost.** Binary quantization loses roughly 2–5% nDCG@10 versus float32 in published
ColBERT-family results; the pooled first stage adds recall loss bounded by the 200-candidate depth.
Both are measured directly by `retrieval_recall@k` (§5) against the float32 baseline on the
eval set — if the loss exceeds 5 points, the fix is raising first-stage depth, not un-quantizing.

**Escape hatch.** `Retriever` being a protocol (§3.3) means if the visual path does not beat
`HybridTextRetriever` by enough to justify even 16.5 GB at 1M pages, it is deleted without touching
anything else.

### 4.2 regulations.gov rate limits

**The problem.** ~1,000 requests/hour on a keyed account. A single large docket can exceed that in
one naive crawl, and a 429 storm gets the key throttled harder.

**Mechanism — treat the cache as the source of truth, the API as a delta feed.**

1. **Single-writer fetch queue.** All outbound requests go through one process holding a token
   bucket at **0.25 req/s** (900/hr, deliberately under the ceiling). No parallel fetchers. There is
   no code path that bypasses the queue.
2. **Conditional GET.** Every request carries `If-None-Match` from the stored
   `document_version.etag`. A `304` costs a request but zero parse, zero embed, zero storage — and
   is the common case on re-sync.
3. **Content-hash dedup before parse.** `content_sha256` is computed on raw bytes; if it matches an
   existing `version_id`, the pipeline stops there. Parsing and embedding are the expensive steps
   and they never run twice on identical bytes.
4. **`Retry-After` honored exactly.** On 429, the queue drains and sleeps for the full advertised
   interval. No exponential-backoff guessing, no retry storm.
5. **Nightly incremental sync** filtered by `lastModifiedDate > last_successful_sync`, never a full
   crawl. Full crawls happen once per corpus, at bootstrap, over as many nights as needed.
6. **The on-disk cache keyed by `(url, etag)` is authoritative.** Re-ingest, re-parse, re-embed, and
   backfill all read from cache. Changing the parser or the embedding model costs **zero** API
   requests. This is the mechanism that matters most: it decouples iteration speed from the rate
   limit entirely.

### 4.3 Diarization quality on hearing audio

**Deferred.** Public hearing audio is far-field, cross-talk-heavy, and frequently lacks a speaker
roster. Speaker attribution on it is unreliable enough that a wrong-but-confident "Commissioner X
said" is worse than no transcript at all.

**What v1 ships:** the `hearing_segment` schema seam (§2.9) and nothing else.

**The degradation rule, stated now so v2 cannot skip it:**

| `speaker_confidence` | Citation rendered as |
|---|---|
| ≥ 0.85 | `Speaker (hh:mm:ss)` — attributed, timecoded |
| 0.60 – 0.85 | `Unattributed speaker (hh:mm:ss)` — timecoded only |
| < 0.60 or null | `Hearing transcript, {docket_id}` — segment-level, no timecode, no speaker |

Timecode-anchored attributed citations remain a **stretch goal**, gated on measuring diarization
error rate against a hand-labeled sample of the actual audio — not on vendor benchmarks recorded in
better conditions.

### 4.4 LLM judge drift

**The problem.** A judge model updated underneath a fixed eval config makes every historical score
incomparable, and the failure presents as a *system* regression — you spend a week debugging
retrieval before discovering the judge moved.

**Mechanism — pin, and canary the pin.**

1. **Judges pinned to explicit dated model IDs with revision strings.** No aliases, no `-latest`. A
   judge version bump is a reviewed config commit.
2. **Frozen canary set.** 50 `(answer, human_label)` pairs, labeled once, never regenerated. Every
   eval run re-scores all 50 **before** scoring anything else.
3. **Canary failure is an infrastructure error, not a result.** If judge/human agreement on the
   canary falls below **0.90** (Cohen's κ ≥ 0.75), the run **aborts and reports "judge drift
   detected"**. It does not emit metrics. This is the whole trick: drift surfaces as a broken
   pipeline, which gets investigated, instead of a score dip, which gets rationalized.
4. **Two judges, disagreement escalation.** Independent judges score each item; on disagreement the
   item is queued for human adjudication rather than averaged. Averaging two disagreeing judges
   manufactures a number with no referent.
5. **Judge model IDs are recorded in every result row**, so any historical comparison can verify it
   is comparing like with like.

---

## 5. Eval config

Lands **before** the multi-vector work (§7), so that investment is justified by measurement rather
than by argument.

```yaml
# eval/config.yaml
version: 1

judges:
  # Pinned to dated IDs with revisions. NEVER an alias — see §4.4.
  # The revision strings below are PLACEHOLDERS. Replace with the actual
  # revision returned by the provider at pin time; do not ship these values.
  primary:
    model_id: claude-opus-5
    revision: "REPLACE_ME"
    temperature: 0.0
  secondary:
    model_id: claude-sonnet-5
    revision: "REPLACE_ME"
    temperature: 0.0
  on_disagreement: escalate_to_human   # never: average

canary:
  # Frozen at creation. Regenerating this file invalidates all history.
  path: eval/canary/frozen_50.jsonl
  min_agreement: 0.90
  min_kappa: 0.75
  on_failure: abort_run                # emits "judge drift detected", no metrics

datasets:
  - name: retrieval_gold
    path: eval/data/retrieval_gold.jsonl      # 200 query→relevant_page_id pairs
  - name: qa_versioned
    path: eval/data/qa_versioned.jsonl        # 150 Q&A, each pinned to a version_id
  - name: diff_gold
    path: eval/data/diff_gold.jsonl           # 40 version pairs, hand-enumerated changes
  - name: unanswerable
    path: eval/data/unanswerable.jsonl        # 50 questions the corpus cannot answer

metrics:
  - name: retrieval_recall_at_k
    scoring: deterministic                    # label match — immune to judge drift
    dataset: retrieval_gold
    k: [5, 10, 20]
    baseline: float32_full                    # binary+pooled must stay within 5 pts (§4.1)
    threshold: 0.85

  - name: version_correctness
    scoring: deterministic                    # cited version_id == expected version_id
    dataset: qa_versioned
    threshold: 0.98                           # near-zero tolerance — this is the §1 invariant

  - name: citation_precision
    scoring: judge                            # does the cited span support the claim?
    dataset: qa_versioned
    threshold: 0.92
    note: mirrors CitationVerifier (§3.7) but scored independently, post-hoc

  - name: diff_completeness
    scoring: deterministic                    # recall over hand-enumerated changes
    dataset: diff_gold
    threshold: 0.90

  - name: answer_faithfulness
    scoring: judge
    dataset: qa_versioned
    threshold: 0.90

  - name: refusal_rate
    scoring: deterministic                    # non-refusal on unanswerable == failure
    dataset: unanswerable
    threshold: 0.95

reporting:
  record_judge_ids: true                      # per-row provenance (§4.4.5)
  fail_run_on_threshold_breach: true
```

**Deterministic vs judge-scored is called out per metric on purpose.** Four of the six metrics are
label-matching and structurally immune to §4.4. Only `citation_precision` and
`answer_faithfulness` are exposed to drift, and the canary gate runs before either of them executes.

---

## 6. Domain portability

The claim is that the architecture transfers unchanged across corpora with the versioned +
visually-complex + citations-matter combination. What follows is what makes that checkable.

| | regulations.gov | ClinicalTrials.gov v2 | NTSB reports | Municipal budgets |
|---|---|---|---|---|
| **Version identity** | FR doc number + content hash | `versionHolder` + study record version (genuine history) | Preliminary → factual → final report | Proposed → adopted → amended, by fiscal year |
| **Version quality** | Good — NPRM/final chain is explicit | **Best** — real per-field version history | Weak — few versions per accident | Good — annual, with mid-year amendments |
| **Visual complexity** | High — cost tables, regulatory text | Low-moderate — mostly structured JSON | High — diagrams, factual tables | **Highest** — dense multi-column tables |
| **Ingest adapter** | REST + PDF render | REST, JSON-native | Scrape + PDF render | Per-jurisdiction scrape (no uniform API) |
| **Rate profile** | ~1k req/hr — **tightest** | Generous | Polite crawl | Polite crawl, per-site |
| **Audio available** | Yes (hearings) | No | Yes (CVR transcripts, already text) | Yes (council meetings) |

**Changes on swap:** the ingest adapter, the `document.doc_type` enum values, the version-identity
derivation, and the rate-limit profile. One module, one enum, two constants.

**Does not change:** the entire data model (§2), the full agent graph (§3), both retrievers (§3.3),
the quantization strategy (§4.1), the diff precomputation (§2.8), and the whole eval harness (§5)
minus its data files.

ClinicalTrials.gov v2 is the lowest-risk swap — real version history and no rate-limit pressure — at
the cost of the visual-complexity dimension, which weakens the case for the §4.1 machinery.
Municipal budgets are the inverse: the strongest visual case, the worst ingest story.

---

## 7. Build order

Vertical slice first. Each phase produces something measurable before the next begins.

| # | Phase | Ships | Done when |
|---|---|---|---|
| 1 | **Ingest one docket** | Fetch queue + token bucket (§4.2), cache, `document` / `document_version` / `page` / `block` populated for a single docket | Re-running ingest makes zero API calls and produces zero new versions |
| 2 | **Text retrieval** | `HybridTextRetriever`, `chunk_embedding`, BM25 | Retrieves relevant pages for hand-written queries |
| 3 | **Minimal graph** | `VersionResolver` → `Retriever` → `Reader` → `Synthesizer`, anchors enforced | End-to-end answer with working citations |
| 4 | **Eval harness** | §5 config, all four datasets, canary frozen | Real numbers on the phase-3 system; canary gate demonstrably aborts on a deliberately swapped judge |
| 5 | **`CitationVerifier`** | §3.7 | `citation_precision` measurably improves over phase 4 |
| 6 | **Multi-vector path** | `VisualMultiVectorRetriever`, binary quantization, pooled first stage | `retrieval_recall@10` beats phase 2 by enough to justify the storage in §4.1's table |
| 7 | **Diff precomputation** | `diff` table, `DiffAnalyst` | `diff_completeness` ≥ 0.90 |
| 8 | *(stretch)* **Hearing audio** | `hearing_segment` ingest, degradation rule §4.3 | Diarization error rate measured on real audio, not assumed |

**Phase 4 precedes phase 6 deliberately.** The multi-vector path is the most expensive component in
the build and the one most likely to be cargo-culted. Putting the eval harness ahead of it means the
decision to build it — or to delete it per §3.3's escape hatch — is made against `retrieval_recall`
numbers from this corpus, not against benchmark results from someone else's.
