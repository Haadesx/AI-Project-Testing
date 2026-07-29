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

### How much to trust the numbers in this document

Every external claim here — rate limits, vector counts, quantization losses, API behaviors — was
checked against sources rather than written from memory, and several first-draft assumptions were
wrong and have been corrected in place. But the review ran in an environment whose egress policy
blocked direct access to primary sources (`regulations.gov`, `federalregister.gov`,
`clinicaltrials.gov`, arXiv, vendor docs), so findings were triangulated from search results and
reachable third-party sources instead.

Practical reading: claims with a **⚠️** are ones where the evidence is circumstantial or the absence
of a feature could not be conclusively proven. **Phase 0 of §7 exists to close exactly those.**
Treat the specific numbers as good enough to design against and worth confirming before they become
load-bearing in code.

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
| `object_id` | text PK | regulations.gov's internal `objectId`. **Not `documentId`** — see the warning below. |
| `document_id` | text | regulations.gov `documentId`. Indexed, **not unique**. |
| `fr_doc_num` | text nullable | Federal Register document number. The 1:1 crosswalk between the two corpora. |
| `rin` | text nullable | Regulation Identifier Number — proceeding-level, shared across an NPRM and its final rule. Lives on the *docket* in the API; denormalized here. |
| `agency` | text | Normalized agency code. |
| `docket_id` | text | Groups related filings — but see §2.3, this is **not** a reliable proceeding key. |
| `doc_type` | enum | `nprm` \| `final_rule` \| `notice` \| `comment` \| `supporting`. |
| `withdrawn` | bool | Source-declared status. A withdrawn document stays indexed but is no longer live. |
| `title` | text | As of first observation; version-specific titles live on the version. |
| `first_published` | date | |

> ⚠️ **`documentId` is not a primary key.** The regulations.gov backend can hold multiple documents
> sharing one `documentId` — which is why the API's own comment filtering keys on `objectId`
> instead. Using `documentId` as a dedup key is a latent correctness bug. Identity is `object_id`;
> content-addressing (§2.2) is the second line of defence.

### 2.2 `document_version`

**Append-only. Never updated.** One row per distinct observed content hash.

This table models **in-place revision of a single document** — the "Version withdrawn and replaced
with corrected version" case, which agencies do use. It does **not** model the NPRM → final rule
relationship; that is a different relation entirely (§2.3).

| Column | Type | Notes |
|---|---|---|
| `version_id` | text PK | `{object_id}@{content_sha256[:12]}`. Content-addressed, so re-fetching identical bytes is a no-op. |
| `object_id` | text FK → `document` | |
| `retrieved_at` | timestamptz | When *we* saw it, distinct from when it was published. |
| `published_at` | date | Source-declared publication/effective date. |
| `last_modified_at` | timestamptz | Source-declared `lastModifiedDate`, **normalized to UTC on ingest** (§4.2). |
| `content_sha256` | text | Of the raw fetched bytes, pre-parse. |
| `source_url` | text | |
| `supersedes_version_id` | text FK → `document_version`, nullable | Previous content hash for **this same document**. Null for the first observed version. |

There is no version or revision number anywhere in the source API. `lastModifiedDate` is a polling
cursor, not a semantic counter. **Content hashing is the only reliable way to detect that a
re-fetched document actually changed** — it is load-bearing, not an optimization.

`published_at` and `retrieved_at` are deliberately separate. "As of March 2024" questions resolve
against `published_at`; reproducibility and cache invalidation work off `retrieved_at`.

### 2.3 `rulemaking` and `document_relation`

**The correction that matters most.** An NPRM and its final rule are *separate documents with
separate IDs* in both corpora — never two versions of one document. There is no
supersedes/derives-from pointer in either API. Worse, they are not reliably even in the same
docket: agencies sometimes open a new docket for the final rule, so "same `docket_id`" is an unsafe
proceeding heuristic.

The link therefore has to be **constructed**, from a RIN join plus the `fr_doc_num` ↔ Federal
Register `document_number` crosswalk. Model it as a graph, not a chain:

`rulemaking` — the proceeding.

| Column | Type | Notes |
|---|---|---|
| `rin` | text PK | The proceeding identifier. |
| `agency` | text | |
| `title` | text | |

`document_relation` — typed edges between documents.

| Column | Type | Notes |
|---|---|---|
| `from_object_id`, `to_object_id` | text FK → `document` | |
| `relation` | enum | `finalizes` (final rule → its NPRM) \| `corrects` \| `withdraws` \| `comments_on` \| `supports`. |
| `confidence` | float | Inferred edges are not facts. A RIN-only join is weaker than an `fr_doc_num` match; the reader surfaces this. |
| `evidence` | text | Which join produced the edge — auditable rather than magic. |

`confidence` exists because these edges are **derived, not declared**. An answer that traverses a
low-confidence edge should say so rather than presenting an inferred lineage as source-stated fact.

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

**Store choice: Qdrant.** Its Query API `prefetch` + `query` is a one-to-one match for §4.1's
two-stage design — cheap pooled/binary first stage then exact MaxSim rerank, in a single server-side
call with no orchestration code — and asymmetric binary-doc/float-query scoring is a documented,
ColPali-demonstrated pattern there. Vespa is the stronger engine at genuine scale (phased ranking is
its design center) and is the right choice if the target is billions of pages, at the cost of a
steeper operational learning curve.

> ⚠️ **Plain pgvector cannot do this.** It has no MaxSim or multi-vector operator at any version.
> Staying in Postgres requires the separate **VectorChord** extension, which is younger and
> smaller-community than the alternatives. Elasticsearch's `rank_vectors` does support late
> interaction, but its managed BBQ quantization does **not** apply to that field type — binary
> encoding there is manual. §2.7's "same store" phrasing means the relational tables and BM25 sit
> together; the multi-vector index is a separate concern and need not be the same engine.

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

**Pin the model first — the vector count is not a family constant.** ColPali resizes every page to
448×448, giving a **fixed** 32×32 = 1024 patches + 6 instruction tokens = **1030 vectors/page at 128
dims**. ColQwen2/2.5 uses native dynamic resolution: the count **varies per page**, capped at 768
(typically ~700). A storage plan built on a fixed 1030 silently breaks if the model is swapped.
**This spec targets ColPali v1.3** (MIT). If ColQwen is substituted, the tables below must be
recomputed against a per-page distribution rather than a constant.

*Licensing note:* the current ViDoRe leaders (NVIDIA Nemotron ColEmbed, llama-nemoretriever-colembed)
are **non-commercial**. The commercially usable options are ColPali v1.3 (MIT), ColQwen2-v1.0
(Apache-2.0), ColQwen2.5-v0.2 (MIT), and Ops-Colqwen3-4B (Apache-2.0).

**The problem, in numbers.**

```
float32, full   1030 × 128 × 4 bytes  = 527,360 B/page  (527 KB)
binary,  full   1030 × 128 / 8 bytes  =  16,480 B/page  (16.5 KB)    32×
binary,  pooled     38 × 128 / 8 bytes =     608 B/page  (0.6 KB)   867×
```

Totals, decimal units throughout:

| Corpus size | float32, full | binary, full | binary, pooled (38 vec) |
|---:|---:|---:|---:|
| 10k pages | 5.27 GB | 165 MB | 6.1 MB |
| 100k pages | 52.7 GB | 1.65 GB | 61 MB |
| 1M pages | 527 GB | 16.5 GB | 608 MB |

**Mechanism — binary quantization plus two-stage retrieval, from day one.**

1. **Binary quantization** at 1 bit/dim: `1030 × 128 / 8 = 16.5 KB/page`. **32× reduction.** Hamming
   distance on packed bits is a `popcount`, so first-stage scoring gets faster as well as smaller.
2. **Row-wise mean pooling** to **38 vectors/page** — mean-pool each of the 32 patch rows, keep the
   6 instruction tokens. Stored as a second `page_embedding` row with `pooling_level = 'pooled'`.
   **27× further reduction**, 867× below the float32 baseline. Published ColPali-specific result:
   **nDCG@20 0.952, Recall@20 0.917** as a first-stage generator. **Max pooling was tested and
   rejected** — it lost accuracy without a speed gain, so mean is not an arbitrary choice.
   *Fixed-grid rather than layout-block pooling on purpose:* the grid result is the one with
   production evidence behind it. Layout-aware pooling is a live research direction and a plausible
   upgrade, not a v1 prerequisite.
3. **Two-stage retrieval, asymmetric.** Pooled binary index over all in-scope pages → top-200. Full
   late-interaction (MaxSim) rerank over those 200 only → top-20. **Queries stay float; only
   documents are binarized.** The expensive representation is only ever touched for 200 pages.
4. **Float32 document vectors are never persisted.** Quantize at write time.

**Accepted cost — and the mode matters more than the number.** On the published ColPali/DocVQA
benchmark:

| Scoring mode | nDCG@5 | vs. float baseline |
|---|---:|---:|
| float query · float doc | 52.37 | — |
| float query · **binary** doc (what this spec does) | 51.64 | **−1.4%** |
| binary query · binary doc | 49.48 | −5.5% |
| binary→binary retrieve, float→binary rerank top-20 | 51.70 | −1.3% |

Symmetric binary-binary costs ~4× more quality than the asymmetric form for no storage gain on the
document side. **Never ship binary-binary scoring without a rescore stage.** Measured directly by
`retrieval_recall@k` (§5) against a float32 baseline; if loss exceeds 5 points the fix is raising
first-stage depth, not un-quantizing.

**Embedding cost is a real constraint, not a footnote.** ColPali is a 3B-parameter VLM forward pass
per page. On an NVIDIA L4, ~0.39 s/page → a 10k-page corpus embeds in **~65 minutes**. CPU-only is
very likely impractical at any real corpus size. Phase 6 (§7) therefore has a **hardware
precondition**, not just a code one — on a CPU-only host it cannot be built as specified, which is
another reason the eval harness lands first.

**Escape hatch.** `Retriever` being a protocol (§3.3) means if the visual path does not beat
`HybridTextRetriever` by enough to justify even 16.5 GB at 1M pages, it is deleted without touching
anything else.

### 4.2 regulations.gov rate limits

**The problem.** 1,000 requests/hour on a default registered GET key (confirmed). An elevated key
reaches 2,000/hr, max two per account, granted case-by-case via the help desk. Unregistered/demo
tier is far lower. A single large docket can exceed the default in one naive crawl.

> ⚠️ **The conditional-GET assumption did not survive review.** An earlier draft of this spec built
> its efficiency story on `If-None-Match` and cheap `304`s. **No evidence was found that
> regulations.gov supports conditional GET or returns ETags**, and no third-party API wrapper
> examined uses it — they all poll `lastModifiedDate` instead, which is a strong signal that
> conditional GET either doesn't work or isn't relied on by anyone building against this API. This
> was not conclusively disproven (primary docs were unreachable during review), so **test it with a
> live key in phase 1**. If it works, it is a bonus. The design below does not depend on it.

**Mechanism — treat the cache as the source of truth, the API as a delta feed.**

1. **Bulk backfill, not API crawl.** The initial historical corpus comes from **govinfo.gov bulk
   XML** (`govinfo.gov/bulkdata/FR`) — static files, no key, no rate limit, XML from 2000 onward.
   The rate-limited API is used **only for incremental deltas**. This removes the bootstrap crawl
   from the rate-limit budget entirely. (Send a proper `Accept` header when walking the bulk tree
   or it returns 406.)
2. **Single-writer fetch queue.** All outbound requests go through one process holding a token
   bucket at **0.25 req/s** (900/hr, deliberately under the ceiling). No code path bypasses it.
3. **Content-hash dedup before parse.** `content_sha256` on raw bytes; if it matches an existing
   `version_id`, the pipeline stops. Parsing and embedding never run twice on identical bytes. With
   no ETag and no version field in the source, **this is the primary change-detection mechanism**,
   not a backstop.
4. **`lastModifiedDate` cursor sync**, filtered `> last_successful_sync`. Also the documented
   workaround for the **5,000-result ceiling** (page size max 250, max depth 20 pages): page to the
   end, take the last record's `lastModifiedDate`, re-query from there, repeat.
5. **Normalize the timezone at the boundary.** The `lastModifiedDate` *filter* is interpreted in
   **US Eastern**; the value *returned* in responses is **UTC**. Feeding a returned value straight
   back as the next cursor silently skips or duplicates records across a DST boundary. Store UTC
   (`document_version.last_modified_at`), convert only when building the query string.
6. **429 backoff that works either way.** Honor `Retry-After` when present; fall back to exponential
   backoff when absent. Whether this API sends the header is unconfirmed — don't require it.
7. **Prefer the Federal Register API for rule text.** It needs **no key**, has no published rate
   limit, and exposes `raw_text_url` and `full_text_xml_url` — structured text rather than
   regulations.gov's PDF blobs. Its own cap is ~2,000 results per query, so date-partition. Use
   regulations.gov for dockets, comments, and attachments; use FR for the rule text itself.
8. **The on-disk cache is authoritative.** Re-ingest, re-parse, re-embed, and backfill all read from
   cache. Changing the parser or the embedding model costs **zero** API requests. This is the
   mechanism that matters most — it decouples iteration speed from the rate limit entirely.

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

1. **Judges pinned to explicit model IDs.** No aliases, no `-latest`. A judge change is a reviewed
   config commit.

   > **There is no revision identifier to record — the model ID *is* the pin.** For the current
   > model generation the dateless ID (`claude-opus-5`) is canonical and maps to a single fixed
   > snapshot; weights are never updated under an existing ID. The Models API returns `id`,
   > `display_name`, `created_at`, `max_input_tokens`, `max_tokens`, and `capabilities` — **no
   > revision hash, snapshot ID, or checksum anywhere**. An earlier draft of this spec had a
   > `revision:` field; it was unfillable and has been removed. Record `created_at` from the Models
   > API instead — it gives a verifiable "this is the release the ID mapped to at pin time" trail
   > without inventing a field the API doesn't expose.
   >
   > Note the limit this leaves: pinning guarantees **weight** stability, not byte-for-byte
   > determinism. Serving infrastructure — routing, safety classifiers, sampling — can change
   > independently of the ID. That is precisely why the canary below is load-bearing: it catches
   > drift the pin structurally cannot prevent.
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
  # The model ID IS the pin — there is no revision field to fill (§4.4).
  # created_at is recorded from GET /v1/models/{id} at pin time, as provenance.
  # NO temperature: it is rejected with a 400 on this model generation.
  # Determinism comes from the prompt and the canary gate, not a sampling knob.
  primary:
    model_id: claude-opus-5
    created_at: null          # populate from the Models API when pinning
  secondary:
    model_id: claude-sonnet-5
    created_at: null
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

| | regulations.gov + FR | ClinicalTrials.gov v2 | NTSB reports | Municipal budgets | **eCFR** |
|---|---|---|---|---|---|
| **Version identity** | Content hash per document; NPRM↔final is a *derived edge* (§2.3), not a version | Record versions exist — **but web-only** | Preliminary → factual → final | Proposed → adopted → amended, by FY | Point-in-time CFR section snapshots |
| **Version quality** | Moderate — in-place corrections only | **Web UI: excellent. API: none.** | Weak | Good — annual | **Best available via API** |
| **Visual complexity** | High — cost tables, rule text | Low — structured JSON | High — diagrams, tables | **Highest** — multi-column tables | Low — codified text |
| **Ingest adapter** | Bulk XML + REST delta | REST, JSON-native | Scrape + PDF render | Per-jurisdiction scrape | REST |
| **Rate profile** | 1k req/hr keyed — **tightest** | ~50 req/min | Polite crawl | Polite crawl | Unauthenticated |
| **Audio** | Yes (hearings) | No | Yes (CVR, already text) | Yes (council meetings) | No |

> ⚠️ **The ClinicalTrials.gov claim in the earlier draft was wrong.** It was listed as the
> *best* version-history corpus. The **Record History** feature is real and well-built — but it is
> **website-only and not exposed through the v2 Data API**. There is no `/studies/{nctId}/history`
> endpoint (`/version` returns the *API's* version, not a study's). Getting that history means
> scraping `?tab=history` HTML — fragile, and worth a terms-of-service check. As the
> "lowest-risk swap because it has real version history," it does not hold up.

**eCFR is the corpus that actually has API-accessible version history** — its versioner endpoint
returns point-in-time snapshots of CFR sections, unauthenticated. It is the weakest on visual
complexity, so it exercises the versioning half of the thesis and not the visual half. **No single
candidate corpus scores well on both axes at once**, which is worth stating plainly rather than
implying one does.

**Changes on swap:** the ingest adapter, the `doc_type` enum, the version-identity derivation, and
the rate-limit profile.

**Does not change:** the data model (§2), the agent graph (§3), both retrievers (§3.3), the
quantization strategy (§4.1), diff precomputation (§2.8), and the eval harness (§5) minus data files.

---

## 7. Build order

Vertical slice first. Each phase produces something measurable before the next begins.

| # | Phase | Ships | Done when |
|---|---|---|---|
| 0 | **Probe the API** | A throwaway script against a live key: does it return ETag / honor `If-None-Match`? does 429 carry `Retry-After`? is `objectId` stable? | The three open questions in §4.2 are answered from observed responses, and §4.2 is amended to match |
| 1 | **Ingest one docket** | Fetch queue + token bucket (§4.2), cache, `document` / `document_version` / `page` / `block` populated for a single docket | Re-running ingest produces zero new versions, and the second run's request count matches what phase 0 established is achievable |
| 2 | **Text retrieval** | `HybridTextRetriever`, `chunk_embedding`, BM25 | Retrieves relevant pages for hand-written queries |
| 3 | **Minimal graph** | `VersionResolver` → `Retriever` → `Reader` → `Synthesizer`, anchors enforced | End-to-end answer with working citations |
| 4 | **Eval harness** | §5 config, all four datasets, canary frozen | Real numbers on the phase-3 system; canary gate demonstrably aborts on a deliberately swapped judge |
| 5 | **`CitationVerifier`** | §3.7 | `citation_precision` measurably improves over phase 4 |
| 6 | **Multi-vector path** *(needs a GPU)* | `VisualMultiVectorRetriever`, binary quantization, 38-vector pooled first stage | `retrieval_recall@10` beats phase 2 by enough to justify the storage in §4.1's table |
| 7 | **Diff precomputation** | `diff` table, `DiffAnalyst` | `diff_completeness` ≥ 0.90 |
| 8 | *(stretch)* **Hearing audio** | `hearing_segment` ingest, degradation rule §4.3 | Diarization error rate measured on real audio, not assumed |

**Phase 4 precedes phase 6 deliberately.** The multi-vector path is the most expensive component in
the build and the one most likely to be cargo-culted. Putting the eval harness ahead of it means the
decision to build it — or to delete it per §3.3's escape hatch — is made against `retrieval_recall`
numbers from this corpus, not against benchmark results from someone else's.
