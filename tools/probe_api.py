#!/usr/bin/env python3
"""Phase 0 probe (BUILD_SPEC.md §7) — answer the open questions in §4.2 against a live API.

Three assumptions in the spec are marked as unverified because the review environment
could not reach primary sources. This script settles them from observed responses:

  1. Does regulations.gov return an ETag, and does If-None-Match yield a 304?
     §4.2 no longer depends on this. If it works, conditional GET goes back in.
  2. Does a 429 carry Retry-After?
     Determines whether backoff can honor the header or must always guess.
  3. Is objectId stable across fetches, and does documentId actually collide?
     §2.1 switched identity to object_id on the strength of this claim.

Stdlib only — no install step. Reads the key from REGULATIONS_GOV_API_KEY.

    export REGULATIONS_GOV_API_KEY=...
    python3 tools/probe_api.py

Writes findings to stdout and, with --json, a machine-readable summary to probe_results.json.
Never prints the key.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.regulations.gov/v4"
UA = "build-spec-phase0-probe/1.0"
TIMEOUT = 30


class Probe:
    def __init__(self, key: str) -> None:
        self.key = key
        self.findings: dict[str, object] = {}

    def get(self, path: str, params: dict[str, str] | None = None,
            extra_headers: dict[str, str] | None = None):
        """Return (status, headers, body_or_None). Does not raise on HTTP errors."""
        url = f"{API}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url)
        req.add_header("X-Api-Key", self.key)
        req.add_header("User-Agent", UA)
        for k, v in (extra_headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            # 304 and 429 arrive here; they are results, not failures.
            return e.code, dict(e.headers), (e.read() or None)

    # -- Q1 -----------------------------------------------------------------

    def q1_conditional_get(self) -> None:
        print("\n[Q1] ETag / conditional GET")
        status, headers, _ = self.get("/documents", {"page[size]": "5"})
        if status != 200:
            print(f"  ! unexpected status {status}; skipping")
            self.findings["etag"] = {"supported": None, "note": f"status {status}"}
            return

        etag = headers.get("ETag")
        last_mod = headers.get("Last-Modified")
        print(f"  ETag:          {etag or '(absent)'}")
        print(f"  Last-Modified: {last_mod or '(absent)'}")

        if not etag and not last_mod:
            print("  -> No validators. Conditional GET is not available.")
            print("     §4.2 is correct to rely on content hashing. No change needed.")
            self.findings["etag"] = {"supported": False, "validators": []}
            return

        result: dict[str, object] = {"etag": etag, "last_modified": last_mod}
        if etag:
            s2, _, _ = self.get("/documents", {"page[size]": "5"},
                                {"If-None-Match": etag})
            print(f"  If-None-Match replay -> {s2}")
            result["if_none_match_304"] = (s2 == 304)
        if last_mod:
            s3, _, _ = self.get("/documents", {"page[size]": "5"},
                                {"If-Modified-Since": last_mod})
            print(f"  If-Modified-Since replay -> {s3}")
            result["if_modified_since_304"] = (s3 == 304)

        if result.get("if_none_match_304") or result.get("if_modified_since_304"):
            print("  -> Conditional GET WORKS. Put it back in §4.2 as a cheap")
            print("     pre-check ahead of content hashing.")
        else:
            print("  -> Validators present but replay was not 304. Treat as unusable.")
        self.findings["etag"] = result

    # -- Q2 -----------------------------------------------------------------

    def q2_retry_after(self, max_calls: int) -> None:
        print(f"\n[Q2] 429 / Retry-After  (up to {max_calls} rapid calls)")
        print("  NOTE: this deliberately burns quota to trigger a 429.")
        seen = None
        for i in range(1, max_calls + 1):
            status, headers, _ = self.get("/documents", {"page[size]": "5"})
            if i == 1:
                rl = {k: v for k, v in headers.items()
                      if k.lower().startswith("x-ratelimit")}
                print(f"  rate-limit headers: {rl or '(none)'}")
                self.findings["ratelimit_headers"] = rl
            if status == 429:
                ra = headers.get("Retry-After")
                print(f"  429 after {i} calls. Retry-After: {ra or '(absent)'}")
                seen = {"triggered": True, "after_n_calls": i, "retry_after": ra}
                if ra:
                    print("  -> Honor the header; exponential backoff is the fallback.")
                else:
                    print("  -> No header. Backoff must always guess. §4.2 already assumes this.")
                break
            if i % 25 == 0:
                print(f"    ... {i} calls, still {status}")
        if seen is None:
            print(f"  No 429 within {max_calls} calls — inconclusive.")
            print("  Re-run with a higher --max-calls, or accept the safe default.")
            seen = {"triggered": False, "after_n_calls": max_calls}
        self.findings["retry_after"] = seen

    # -- Q3 -----------------------------------------------------------------

    def q3_identity(self) -> None:
        print("\n[Q3] objectId stability and documentId collisions")
        status, _, body = self.get("/documents", {"page[size]": "250"})
        if status != 200 or not body:
            print(f"  ! status {status}; skipping")
            self.findings["identity"] = {"note": f"status {status}"}
            return

        items = json.loads(body).get("data", [])
        doc_ids, obj_ids = [], []
        for it in items:
            attrs = it.get("attributes", {})
            doc_ids.append(it.get("id"))
            obj_ids.append(attrs.get("objectId"))

        present = sum(1 for o in obj_ids if o)
        dupes = len(doc_ids) - len(set(filter(None, doc_ids)))
        print(f"  sampled:              {len(items)}")
        print(f"  objectId present on:  {present}/{len(items)}")
        print(f"  duplicate documentId: {dupes}")

        if present == 0:
            print("  -> objectId NOT exposed on this endpoint. §2.1 needs rework:")
            print("     identity would have to fall back to (documentId, content_sha256).")
        elif present < len(items):
            print("  -> objectId only sometimes present. §2.1 needs a documented fallback.")
        else:
            print("  -> objectId present throughout. §2.1's identity choice holds.")

        # Stability: re-fetch one document and compare.
        stable = None
        if items:
            first = items[0].get("id")
            s2, _, b2 = self.get(f"/documents/{first}")
            if s2 == 200 and b2:
                again = json.loads(b2).get("data", {}).get("attributes", {}).get("objectId")
                stable = (again == obj_ids[0]) if (again and obj_ids[0]) else None
                print(f"  objectId stable on re-fetch: {stable}")

        self.findings["identity"] = {
            "sampled": len(items),
            "object_id_present": present,
            "duplicate_document_ids": dupes,
            "object_id_stable_on_refetch": stable,
        }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--skip-429", action="store_true",
                    help="skip Q2 (it intentionally consumes hourly quota)")
    ap.add_argument("--max-calls", type=int, default=120,
                    help="max rapid calls when probing for 429 (default 120)")
    ap.add_argument("--json", action="store_true",
                    help="also write probe_results.json")
    args = ap.parse_args()

    key = os.environ.get("REGULATIONS_GOV_API_KEY")
    if not key:
        print("REGULATIONS_GOV_API_KEY is not set.", file=sys.stderr)
        print("  export REGULATIONS_GOV_API_KEY=...  (get one at api.data.gov/signup)",
              file=sys.stderr)
        return 2

    print("Phase 0 probe — BUILD_SPEC.md §7")
    print(f"target: {API}")

    p = Probe(key)
    try:
        p.q1_conditional_get()
        p.q3_identity()
        if args.skip_429:
            print("\n[Q2] skipped (--skip-429)")
        else:
            p.q2_retry_after(args.max_calls)
    except urllib.error.URLError as e:
        print(f"\nNetwork error: {e.reason}", file=sys.stderr)
        print("If this is a proxy CONNECT rejection, the host is blocked by the",
              file=sys.stderr)
        print("environment's network policy — a valid key will not help until that changes.",
              file=sys.stderr)
        return 1

    print("\n" + "=" * 68)
    print("Apply these to BUILD_SPEC.md §4.2 / §2.1, then delete the ⚠️ markers")
    print("on whichever claims are now settled.")

    if args.json:
        with open("probe_results.json", "w") as f:
            json.dump(p.findings, f, indent=2)
        print("wrote probe_results.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
