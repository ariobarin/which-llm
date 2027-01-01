"""Cross-reference AA scrape with the OpenRouter model catalog.

Reads `artifacts/models.csv` from a fresh scrape, or the tracked enriched CSV
when re-matching only. Fetches OpenRouter on demand. Writes
`artifacts/models_enriched.csv` with three OpenRouter columns:

  openrouter_slug          primary paid OR slug we matched (e.g. anthropic/claude-opus-4.7)
  openrouter_free_slug     :free OR slug, if one exists for the same model
  openrouter_has_free      true / false

Matching is best-effort via name normalization. Mismatches are printed at
the end so the schema drift can be tracked over time.

  python enrich.py
  python enrich.py --refresh   re-fetches openrouter.json
"""
from __future__ import annotations

import argparse
import csv
import json
import io
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ART = Path(__file__).parent / "artifacts"
AA_CSV = ART / "models.csv"
OR_JSON = ART / "openrouter.json"
OUT_CSV = ART / "models_enriched.csv"
UNMATCHED_TXT = ART / "unmatched.txt"
OR_FIELDS = ["openrouter_slug", "openrouter_free_slug", "openrouter_has_free", "openrouter_data_status"]
TIMESTAMP_FIELD = "snapshot_updated_at_utc"

OR_URL = "https://openrouter.ai/api/v1/models"
UA = "Mozilla/5.0 (compatible; aa-scrape/1.0)"

# AA-only suffixes we strip from a slug to get a "base" model name.
# Order matters: longer first. Never strip tier words like "-pro".
SUFFIX_STRIPS = [
    "-non-reasoning",
    "-minimal-effort",
    "-medium-effort",
    "-xhigh-effort",
    "-high-effort",
    "-low-effort",
    "-max-effort",
    "-persistent",
    "-adaptive",
    "-reasoning",
    "-thinking",
    "-minimal",
    "-xhigh",
    "-medium",
    "-high",
    "-low",
    "-max",
    "-effort",
]
# Same idea but for matching against OR names (which use 'Reasoning'/'Non-reasoning' in display name).
NAME_NOISE = re.compile(
    r"\((?:Adaptive\s+|Non-)?[Rr]easoning(?:,\s*[A-Za-z]+(?:\s+Effort)?)?(?:,\s*[^)]*Fallback)?\)"
    r"|\(Non-[Rr]easoning\)"
    r"|\([A-Za-z]+\s+Effort\)"
    r"|\((?:[Mm]inimal|[Ll]ow|[Mm]edium|[Hh]igh|[Xx]high|[Mm]ax|[Pp]ersistent)(?:,\s*[^)]*Fallback)?\)"
)
# Parenthetical release dates in AA display names, e.g. "(May '25)", "(June 2026)".
MONTH_YEAR_PAREN_RE = re.compile(
    r"\(\s*(?:Jan|Feb|Mar|Apr|May|Jun|June|Jul|July|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*'?\s+'?\d{2,4}\s*\)",
    re.IGNORECASE,
)
# Trailing variant tags OpenRouter appends to display names, e.g. "(free)", "(batch)", "(TEE)".
OR_NAME_TAG_RE = re.compile(r"\s*\((?:free|batch|tee)\)\s*$", re.IGNORECASE)
# Explicit date markers in AA slugs/names (YYYY-MM-DD, MM-YYYY, YYMM, MMDD).
EXPLICIT_DATE_RE = re.compile(
    r"(?:^|[\s\-_(])(?:202\d[-_/]?\d{2}(?:[-_/]?\d{2})?|\d{2}-202\d|"
    r"2[3-9](?:0[1-9]|1[0-2])|(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))(?:$|[\s\-_)])"
)
TRAILING_YYMM_RE = re.compile(r"(?:^|[\s\-_])(2[4-9](?:0[1-9]|1[0-2]))$")
CANON_DATE_RE = re.compile(r"-(202\d)-?(\d{2})-?(\d{2})$")
OR_V1_SUFFIX_RE = re.compile(r"(?:-v1|\s+1\.0)$", re.IGNORECASE)
DOT_ZERO_NAME_RE = re.compile(r"\b(\d+)\.0\b")
DASH_ZERO_SLUG_RE = re.compile(r"(?<=-)(\d+)-0(?=-|$)")
HAS_PARAM_RE = re.compile(r"(?:^|[^a-z0-9])\d+(?:[.\-]\d+)?[bmt](?:$|[^a-z0-9])", re.IGNORECASE)
ISO_DATE_RE = re.compile(r"^(202\d)-(\d{2})-(\d{2})$")


@dataclass(frozen=True)
class ORIndex:
    """Multi-tier OpenRouter lookup tables, ordered from strictest to opt-in fallbacks."""

    exact: dict[str, list[dict]]
    loose: dict[str, list[dict]]
    v0: dict[str, list[dict]]
    dated: dict[str, list[dict]]
    exp: dict[str, list[dict]]


def _get_json(url: str, timeout: int = 60):
    """Fetch JSON with a small retry loop for transient upstream failures."""
    transient_status = {429, 500, 502, 503, 504, 520, 521, 522, 524}
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as response:
                payload = response.read().decode("utf-8")
            return json.loads(payload)
        except urllib.error.HTTPError as exc:
            if exc.code not in transient_status:
                raise
            last_error = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_error = exc
        if attempt < 3:
            time.sleep(2 ** attempt)
    if last_error is not None:
        raise last_error
    raise RuntimeError(f"failed to fetch {url}")


def fetch_openrouter(refresh: bool) -> list[dict]:
    if OR_JSON.exists() and not refresh:
        data = json.loads(OR_JSON.read_text(encoding="utf-8"))
    else:
        print(f"GET {OR_URL}")
        data = _get_json(OR_URL)
    models = data.get("data") if isinstance(data, dict) else data
    if not isinstance(models, list) or len(models) < 100 or not all(
        isinstance(model, dict) and isinstance(model.get("id"), str) and model["id"]
        for model in models
    ):
        raise RuntimeError("OpenRouter returned an empty or invalid model catalog")
    # Never overwrite a previously valid cache with a partial/error API response.
    if refresh or not OR_JSON.exists():
        from data import atomic_write
        atomic_write(OR_JSON, json.dumps(data, indent=2))
        print(f"  saved {OR_JSON} ({len(json.dumps(data)):,} bytes)")
    return sorted(models, key=lambda m: m["id"])


def _norm(s: str) -> str:
    """Lowercase, preserve '+' as 'plus', strip non-alphanumerics.

    'Claude-Opus-4.7' -> 'claudeopus47', 'Command A+' -> 'commandaplus' (distinct from 'Command A').
    """
    text = (s or "").lower().replace("+", "plus")
    return re.sub(r"[^a-z0-9]", "", text)


def _norm_v0(s: str, *, is_slug: bool = False) -> str:
    """Normalize after collapsing '.0' / '-0-' version decimals ('Nova 2.0 Lite' -> 'nova2lite')."""
    text = s or ""
    text = DASH_ZERO_SLUG_RE.sub(r"\1", text) if is_slug else DOT_ZERO_NAME_RE.sub(r"\1", text)
    return _norm(text)


def _norm_tokens(s: str) -> str:
    """Sort alphanumeric tokens to be word-order-insensitive.

    'llama-3.3-70b-instruct' and 'llama-3-3-instruct-70b' both become
    '3370binstructllama'. Token multisets are stable across the
    'instruct-70b' / '70b-instruct' style permutations AA and OR disagree on.
    """
    text = (s or "").lower().replace("+", " plus ")
    tokens = re.findall(r"[a-z0-9]+", text)
    return "".join(sorted(tokens))


def _aa_base_slug(slug: str) -> str:
    """Strip reasoning/effort suffixes from an AA slug to get a base model slug."""
    s = slug
    while True:
        cut = None
        for suf in SUFFIX_STRIPS:
            if s.endswith(suf) and len(s) > len(suf) + 1:
                cut = suf
                break
        if cut is None:
            return s
        s = s[: -len(cut)]


def _aa_clean_name(name: str) -> str:
    """Strip reasoning/effort parenthetical bits from a display name."""
    return re.sub(r"\s+", " ", NAME_NOISE.sub("", name or "")).strip()


def _or_iso_date(model: dict) -> str | None:
    """Extract YYYY-MM-DD release date from an OpenRouter canonical_slug, if present."""
    match = CANON_DATE_RE.search(model.get("canonical_slug") or "")
    if not match:
        return None
    return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"


def _or_yymm(model: dict) -> str | None:
    """Extract YYMM snapshot code from an OpenRouter canonical_slug, id, or name."""
    iso = _or_iso_date(model)
    if iso:
        return iso[2:4] + iso[5:7]
    clean_id = (model.get("id") or "").split(":")[0]
    for raw in (clean_id, model.get("name") or ""):
        match = TRAILING_YYMM_RE.search(raw)
        if match:
            return match.group(1)
    return None


def _format_param_num(value: str | float | int | None) -> str | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    if abs(number - round(number)) < 1e-6:
        return str(int(round(number)))
    return f"{number:g}"


def _is_unambiguous(hits: list[dict]) -> bool:
    """True iff every hit refers to the same underlying OpenRouter base model id."""
    return len({(m.get("id") or "").split(":")[0] for m in hits}) == 1


def select_or_slugs(hits: list[dict]) -> tuple[str, str]:
    """Choose primary paid slug (preferring non-:batch/:tee) and :free slug from hits."""
    paid_direct = ""
    paid_variant = ""
    free_slug = ""
    for hit in hits:
        full = hit.get("id") or ""
        if full.endswith(":free"):
            if not free_slug:
                free_slug = full
        elif ":" in full:
            if not paid_variant:
                paid_variant = full
        elif not paid_direct:
            paid_direct = full
    return paid_direct or paid_variant, free_slug


def build_or_index(or_models: list[dict]) -> ORIndex:
    """Build conservative OpenRouter lookup indexes (exact first, guarded fallbacks last).

    Rolling '~*-latest' router aliases are skipped so benchmarked snapshots
    never bind to floating endpoints. Trailing '(free)' / '(batch)' / '(TEE)'
    display tags are stripped before indexing so ':free' variants share keys
    with their paid counterpart.
    """
    exact: dict[str, list[dict]] = {}
    loose: dict[str, list[dict]] = {}
    v0: dict[str, list[dict]] = {}
    dated: dict[str, list[dict]] = {}
    exp: dict[str, list[dict]] = {}
    for m in or_models:
        full_id = m.get("id") or ""
        if full_id.startswith("~"):
            continue
        clean_id = full_id.split(":")[0]
        slash = clean_id.split("/", 1)
        model_part = slash[1] if len(slash) == 2 else clean_id
        name = m.get("name") or ""
        name_tail = name.split(":", 1)[1].strip() if ":" in name else name.strip()
        name_tail_clean = OR_NAME_TAG_RE.sub("", name_tail).strip()
        canon = m.get("canonical_slug") or ""
        canon_part = canon.split("/", 1)[1] if "/" in canon else canon

        exact_keys = {
            _norm(model_part),
            _norm(clean_id),
            _norm(canon),
            _norm(canon_part),
            _norm(name_tail_clean),
            _norm(name),
        }
        # Index canonical_slug's MMDD form (e.g. grok-4.20-20260309 -> grok4200309)
        canon_date = CANON_DATE_RE.search(canon_part)
        if canon_date:
            exact_keys.add(_norm(f"{canon_part[:canon_date.start()]}-{canon_date.group(2)}{canon_date.group(3)}"))

        loose_keys = {
            _norm_tokens(model_part),
            _norm_tokens(name_tail_clean),
        }
        for k in filter(None, exact_keys):
            exact.setdefault(k, []).append(m)
        for k in filter(None, loose_keys):
            loose.setdefault(k, []).append(m)

        v0_keys = {
            _norm_v0(model_part, is_slug=True),
            _norm_v0(name_tail_clean, is_slug=False),
        }
        if OR_V1_SUFFIX_RE.search(model_part):
            stripped = OR_V1_SUFFIX_RE.sub("", model_part)
            v0_keys.update({_norm(stripped), _norm_v0(stripped, is_slug=True)})
        if OR_V1_SUFFIX_RE.search(name_tail_clean):
            stripped = OR_V1_SUFFIX_RE.sub("", name_tail_clean)
            v0_keys.update({_norm(stripped), _norm_v0(stripped, is_slug=False)})
        for k in filter(None, v0_keys):
            v0.setdefault(k, []).append(m)

        for raw in (model_part, name_tail_clean):
            yymm_match = TRAILING_YYMM_RE.search(raw)
            if yymm_match:
                base_undated = raw[:yymm_match.start()].strip(" -_")
                if k := _norm(base_undated):
                    dated.setdefault(k, []).append(m)

        if model_part.endswith("-exp") and _or_iso_date(m):
            if k := _norm(model_part[:-4]):
                exp.setdefault(k, []).append(m)
    return ORIndex(exact=exact, loose=loose, v0=v0, dated=dated, exp=exp)


def match_aa_to_or(
    aa: dict,
    index: ORIndex | dict[str, list[dict]],
    loose_idx: dict[str, list[dict]] | None = None,
) -> list[dict]:
    """Return OR models that match this AA row (including :free variants).

    Tries exact normalization first (preferring dated display names over
    undated slugs when OR carries both), then parameter-verified exact lookup,
    token-multiset matching, unambiguous version-0 / -v1 normalization, and
    strictly release-date-verified YYMM and -exp fallbacks.
    """
    if isinstance(index, ORIndex):
        exact_idx, loose = index.exact, index.loose
        v0_idx, dated_idx, exp_idx = index.v0, index.dated, index.exp
    else:
        exact_idx, loose = index, (loose_idx or {})
        v0_idx = dated_idx = exp_idx = {}

    slug = aa.get("slug") or ""
    base_slug = _aa_base_slug(slug)
    release_slug = (aa.get("release_slug") or "").strip()
    name = aa.get("name") or ""
    clean_name = _aa_clean_name(name)
    clean_name_nodate = re.sub(r"\s+", " ", MONTH_YEAR_PAREN_RE.sub("", clean_name)).strip()
    aa_date = (aa.get("release_date") or "").strip()

    name_has_date = bool(EXPLICIT_DATE_RE.search(clean_name_nodate))
    slug_has_date = bool(EXPLICIT_DATE_RE.search(base_slug))
    if name_has_date and not slug_has_date:
        exact_candidates = [
            _norm(clean_name),
            _norm(clean_name_nodate),
            _norm(slug),
            _norm(base_slug),
            _norm(release_slug),
            _norm(name),
        ]
    else:
        exact_candidates = [
            _norm(slug),
            _norm(base_slug),
            _norm(release_slug),
            _norm(clean_name),
            _norm(clean_name_nodate),
            _norm(name),
        ]
    for key in exact_candidates:
        if key and (hits := exact_idx.get(key)) and _is_unambiguous(hits):
            return hits

    # Trailing "Instruct" symmetry when a parameter size is still present
    # (e.g. "Qwen3 Coder 480B A35B Instruct" <-> "Qwen: Qwen3 Coder 480B A35B").
    for cand in (base_slug, clean_name_nodate):
        if re.search(r"[\s\-]instruct$", cand, re.IGNORECASE):
            trimmed = re.sub(r"[\s\-]instruct$", "", cand, flags=re.IGNORECASE).strip()
            if HAS_PARAM_RE.search(trimmed):
                if key := _norm(trimmed):
                    if (hits := exact_idx.get(key)) and _is_unambiguous(hits):
                        return hits

    # Parameter-verified exact lookup when AA omits the size from its display name
    # (e.g. "Beam 1.0" with 501B/23B -> "reflection/beam-1.0-501b-a23b").
    p_tot = _format_param_num(aa.get("parameters_billions"))
    p_act = _format_param_num(aa.get("active_parameters_billions"))
    if p_tot and not HAS_PARAM_RE.search(clean_name_nodate) and not HAS_PARAM_RE.search(base_slug):
        param_suffixes = ([f"{p_tot}b a{p_act}b"] if p_act else []) + [f"{p_tot}b"]
        for base_str in (clean_name_nodate, base_slug):
            if not base_str:
                continue
            for psuf in param_suffixes:
                if (hits := exact_idx.get(_norm(f"{base_str} {psuf}"))) and _is_unambiguous(hits):
                    return hits

    loose_candidates = [_norm_tokens(base_slug), _norm_tokens(clean_name_nodate)]
    for key in loose_candidates:
        if key and (hits := loose.get(key)) and _is_unambiguous(hits):
            return hits

    v0_candidates = [
        _norm_v0(base_slug, is_slug=True),
        _norm_v0(release_slug, is_slug=True),
        _norm_v0(clean_name_nodate, is_slug=False),
    ]
    for key in v0_candidates:
        if key and (hits := v0_idx.get(key)) and _is_unambiguous(hits):
            return hits

    # Undated AA model <-> YYMM-dated OR snapshot, strictly gated on exact YYMM match.
    iso_match = ISO_DATE_RE.match(aa_date)
    if iso_match and not slug_has_date and not name_has_date:
        aa_yymm = iso_match.group(1)[2:] + iso_match.group(2)
        for key in (_norm(clean_name_nodate), _norm(base_slug)):
            if key and (hits := dated_idx.get(key)):
                matched_hits = [h for h in hits if _or_yymm(h) == aa_yymm]
                if matched_hits and _is_unambiguous(matched_hits):
                    return matched_hits

    # Exact-release-date-verified -exp match (e.g. 2026-08-21 == canonical_slug 20260821).
    if iso_match:
        for key in (_norm(base_slug), _norm(clean_name_nodate)):
            if key and (hits := exp_idx.get(key)):
                matched_hits = [h for h in hits if _or_iso_date(h) == aa_date]
                if matched_hits and _is_unambiguous(matched_hits):
                    return matched_hits

    return []


def load_aa_rows() -> list[dict]:
    source = AA_CSV if AA_CSV.exists() else OUT_CSV
    if not source.exists():
        raise FileNotFoundError(
            "No AA snapshot found. Run: python scrape.py --refresh"
        )
    rows = list(csv.DictReader(source.open(encoding="utf-8")))
    if source == OUT_CSV:
        return [
            {key: value for key, value in row.items() if key not in OR_FIELDS}
            for row in rows
        ]
    return rows


def _timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise RuntimeError(f"invalid snapshot source timestamp: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise RuntimeError(f"snapshot source timestamp must include a timezone: {value!r}")
    return parsed.astimezone(timezone.utc)


def _rows_by_slug(rows: list[dict]) -> dict[str, dict]:
    by_slug = {row.get("slug"): row for row in rows}
    if any(not row.get("slug") for row in rows) or len(by_slug) != len(rows):
        raise RuntimeError("snapshot rows must have unique slugs")
    return by_slug


def _source_timestamp(rows: list[dict]) -> tuple[str, datetime]:
    stamps = {row.get(TIMESTAMP_FIELD) or "" for row in rows}
    if len(stamps) != 1:
        raise RuntimeError("snapshot rows must carry one consistent source timestamp")
    stamp = stamps.pop()
    if not stamp:
        raise RuntimeError("snapshot source timestamp is missing")
    return stamp, _timestamp(stamp)


def enforce_snapshot_monotonicity(enriched: list[dict], previous: list[dict]) -> bool:
    """Keep a newer tracked timestamp when a stale edge returns identical data."""
    if not enriched:
        return False
    current_by_slug = _rows_by_slug(enriched)
    current_stamp, current_time = _source_timestamp(enriched)
    if not previous:
        return False
    previous_by_slug = _rows_by_slug(previous)
    previous_stamp, previous_time = _source_timestamp(previous)
    if current_time >= previous_time:
        return False

    def without_timestamp(row: dict) -> dict:
        return {key: value for key, value in row.items() if key != TIMESTAMP_FIELD}

    unchanged = (
        current_by_slug.keys() == previous_by_slug.keys()
        and all(
            without_timestamp(current_by_slug[slug])
            == without_timestamp(previous_by_slug[slug])
            for slug in current_by_slug
        )
    )
    if not unchanged:
        raise RuntimeError(
            f"refusing changed snapshot dated {current_stamp}; "
            f"tracked snapshot is newer at {previous_stamp}"
        )
    enriched[:] = [current_by_slug[row["slug"]] for row in previous]
    for current in enriched:
        current[TIMESTAMP_FIELD] = previous_stamp
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true",
                    help="Re-fetch openrouter.json before matching.")
    args = ap.parse_args()

    previous_rows = (
        list(csv.DictReader(OUT_CSV.open(encoding="utf-8")))
        if OUT_CSV.exists()
        else []
    )
    aa_rows = load_aa_rows()
    print(f"AA scrape:          {len(aa_rows)} models")

    try:
        or_models = fetch_openrouter(args.refresh)
    except (OSError, ValueError, RuntimeError) as exc:
        # The AA data is still usable. Do not erase known-good slugs due to
        # a broken optional OpenRouter feed; mark each fallback explicitly.
        if not any(row.get("openrouter_slug") or row.get("openrouter_free_slug")
                   for row in previous_rows):
            raise RuntimeError("OpenRouter unavailable and no published slug mappings exist") from exc
        print(f"WARNING: OpenRouter unavailable ({exc}); retaining cached slug mappings", file=sys.stderr)
        or_models = None
    previous_by_slug = {row["slug"]: row for row in previous_rows}
    if or_models is not None:
        print(f"OpenRouter catalog: {len(or_models)} models")
        or_index = build_or_index(or_models)
        previously_matched = [
            row for row in aa_rows
            if (old := previous_by_slug.get(row["slug"]))
            and (old.get("openrouter_slug") or old.get("openrouter_free_slug"))
        ]
        still_matched = sum(
            bool(match_aa_to_or(row, or_index))
            for row in previously_matched
        )
        if len(previously_matched) >= 20 and still_matched < len(previously_matched) * 0.8:
            print(
                f"WARNING: OpenRouter match count dropped from {len(previously_matched)} "
                f"to {still_matched}; keeping cached mappings instead",
                file=sys.stderr,
            )
            or_models = None
    if or_models is None:
        or_index = ORIndex(exact={}, loose={}, v0={}, dated={}, exp={})

    matched = 0
    free_matched = 0
    unmatched: list[str] = []
    enriched: list[dict] = []
    sample_matches: list[tuple[str, str, str]] = []

    for r in aa_rows:
        paid_slug = ""
        free_slug = ""
        if or_models is None:
            cached = previous_by_slug.get(r["slug"], {})
            paid_slug = cached.get("openrouter_slug") or ""
            free_slug = cached.get("openrouter_free_slug") or ""
            source_status = "cached" if paid_slug or free_slug else "unavailable"
        else:
            hits = match_aa_to_or(r, or_index)
            paid_slug, free_slug = select_or_slugs(hits)
            source_status = "live"

        if paid_slug or free_slug:
            matched += 1
            if free_slug:
                free_matched += 1
            if len(sample_matches) < 8:
                sample_matches.append((r["slug"], paid_slug, free_slug))
        elif (r.get("deprecated") or "").lower() != "true":
            unmatched.append(f"{r['slug']:45s}  {r['name']}")

        enriched.append({
            **r,
            "openrouter_slug": paid_slug,
            "openrouter_free_slug": free_slug,
            "openrouter_has_free": "true" if free_slug else "false",
            "openrouter_data_status": source_status,
        })

    if enforce_snapshot_monotonicity(enriched, previous_rows):
        print("  kept newer tracked source timestamp for unchanged data")

    fieldnames = list(aa_rows[0].keys()) + OR_FIELDS
    from data import atomic_write
    with io.StringIO(newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(enriched)
        atomic_write(OUT_CSV, f.getvalue())
    print(f"  wrote {OUT_CSV}")

    unmatched_sorted = sorted(unmatched)
    warning = (
        "# WARNING: OpenRouter refresh failed; cached slugs may be stale. "
        "Rows carry openrouter_data_status=cached or unavailable.\n"
        if or_models is None else ""
    )
    atomic_write(
        UNMATCHED_TXT,
        f"# Unmatched non-deprecated AA models ({len(unmatched_sorted)} total)\n"
        f"# Run: python enrich.py  (regenerates this file)\n"
        + warning + "\n".join(unmatched_sorted) + "\n",
    )

    print(f"\nMatched {matched}/{len(aa_rows)} AA models to OpenRouter "
          f"({100*matched/len(aa_rows):.1f}%)")
    print(f"  ...of which {free_matched} have a :free OR variant")
    print(f"  Unmatched (non-deprecated): {len(unmatched)}  -> {UNMATCHED_TXT.name}")
    print("\nSample matches:")
    for aa, paid, free in sample_matches:
        print(f"  {aa:45s} -> paid={paid or '-'}  free={free or '-'}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
