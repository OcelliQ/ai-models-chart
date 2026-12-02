#!/usr/bin/env python3
"""Refresh the chart's measured token volumes from public OpenRouter model activity."""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode

from build_hardware import atomic_write
from refresh_prices import API_BASE, HERE, LIVE_FIELDS, fetch_catalog, fetch_json, load_document

ACTIVITY_URL = "https://openrouter.ai/api/frontend/v1/public/stats/model-activity"
WINDOW_DAYS = 30
EVIDENCE_FIELDS = [
    "canonical_id", "openrouter_id", "permaslug", "variant", "status", "source_url",
    "snapshot_utc", "catalog_created_utc", "window_start", "window_end",
    "observed_days", "first_observed", "last_observed", "missing_dates_since_listing",
    "prompt_tokens", "completion_tokens", "total_tokens",
]


def variant_for(model_id):
    return model_id.partition(":")[2] or "standard"


def activity_model(row, by_id, by_slug):
    for alias in (row.get("openrouter_id"), row["canonical_id"]):
        if not alias:
            continue
        if alias in by_id:
            return by_id[alias]
        base, _, suffix = alias.partition(":")
        matches = [
            model for model in by_slug.get(base, [])
            if variant_for(model["id"]) == (suffix or "standard")
        ]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous catalog alias {alias}")
        if matches:
            return matches[0]
    return None


def eligible_variant(model):
    variant = variant_for(model["id"])
    if variant not in {"standard", "free"}:
        return None
    pricing = model.get("pricing") or {}
    try:
        rates = [float(pricing[key]) for key in ("prompt", "completion")]
    except (TypeError, ValueError, KeyError):
        return None
    if not all(math.isfinite(rate) and rate >= 0 for rate in rates):
        return None
    if variant == "free":
        return variant if not any(rates) else None
    return variant if any(rates) else None


def summarize(payload, permaslug, variant, start, end, listing, now):
    data = payload["data"]
    cached_at = data["cachedAt"]
    if type(cached_at) is not int:
        raise ValueError("Invalid cache timestamp")
    snapshot = datetime.fromtimestamp(cached_at / 1000, timezone.utc)
    # The source serves a rolling series. Even a newer cache could omit the
    # earliest days of an explicitly requested historical window.
    if snapshot > now or snapshot.date() != end + timedelta(days=1):
        raise ValueError(
            f"Snapshot {snapshot.isoformat()} cannot validate 30 days ending {end}; "
            f"expected a snapshot from {end + timedelta(days=1)} UTC"
        )

    if not isinstance(data["analytics"], list):
        raise ValueError("Invalid activity series")
    seen = set()
    observed = set()
    prompt = 0
    completion = 0
    for record in data["analytics"]:
        if record["model_permaslug"] != permaslug or record["variant"] != variant:
            raise ValueError("Activity response identifies a different model or variant")
        day = datetime.fromisoformat(record["date"]).date()
        if day in seen or day > snapshot.date():
            raise ValueError(f"Duplicate or future activity date {day}")
        seen.add(day)
        prompt_tokens = record["total_prompt_tokens"]
        completion_tokens = record["total_completion_tokens"]
        if any(type(value) is not int or value < 0 for value in (prompt_tokens, completion_tokens)):
            raise ValueError(f"Invalid token count on {day}")
        if start <= day <= end:
            observed.add(day)
            prompt += prompt_tokens
            completion += completion_tokens

    missing = []
    for offset in range(WINDOW_DAYS):
        day = start + timedelta(days=offset)
        if (listing is None or day >= listing.date()) and day not in observed:
            missing.append(day.isoformat())
    return {
        "snapshot_utc": snapshot.isoformat(),
        "observed_days": len(observed),
        "first_observed": min(observed).isoformat() if observed else "",
        "last_observed": max(observed).isoformat() if observed else "",
        "missing_dates_since_listing": " ".join(missing),
        "prompt_tokens": prompt if observed else "",
        "completion_tokens": completion if observed else "",
        "total_tokens": prompt + completion if observed else "",
        "status": "observed" if observed else "not_observed",
    }


def collect_activity(rows, models, raw_dir, end, now):
    start = end - timedelta(days=WINDOW_DAYS - 1)
    if end >= now.date():
        raise ValueError("The end date must be a completed UTC day")
    by_id = {model["id"]: model for model in models}
    by_slug = {}
    for model in models:
        if slug := model.get("canonical_slug"):
            by_slug.setdefault(slug.partition(":")[0], []).append(model)

    def collect(row):
        canonical_id = row["canonical_id"]
        model = activity_model(row, by_id, by_slug)
        evidence = {
            "canonical_id": canonical_id,
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "observed_days": 0,
            "status": "absent_catalog",
        }
        if model is None:
            return evidence
        model_id = model["id"]
        permaslug = (model.get("canonical_slug") or model_id).partition(":")[0]
        listing = datetime.fromtimestamp(model["created"], timezone.utc) if model.get("created") else None
        evidence.update(
            openrouter_id=model_id,
            permaslug=permaslug,
            variant=variant_for(model_id),
            catalog_created_utc=listing.isoformat() if listing else "",
            status="no_current_eligible_variant",
        )
        variant = eligible_variant(model)
        if variant is None:
            return evidence
        url = ACTIVITY_URL + "?" + urlencode({"permaslug": permaslug, "variant": variant})
        evidence["source_url"] = url
        try:
            if raw_dir is None:
                payload = fetch_json(url)
            else:
                path = raw_dir / (canonical_id.replace("/", "__") + ".json")
                if not path.exists() and model_id != canonical_id:
                    path = raw_dir / (model_id.replace("/", "__") + ".json")
                payload = json.loads(path.read_text())
            evidence.update(summarize(payload, permaslug, variant, start, end, listing, now))
        except (OSError, URLError, ValueError, KeyError, TypeError, OverflowError) as exc:
            raise ValueError(f"{canonical_id}: {exc}") from exc
        return evidence

    with ThreadPoolExecutor(max_workers=5) as executor:
        return list(executor.map(collect, rows))


def csv_text(fields, rows):
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def refresh(directory, models, raw_dir, end, now, catalog_source):
    live_path = directory / "openrouter_live.csv"
    meta_path = directory / "refresh_meta.json"
    with live_path.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    metadata = json.loads(meta_path.read_text())
    evidence_rows = collect_activity(rows, models, raw_dir, end, now)
    for row, evidence in zip(rows, evidence_rows, strict=True):
        observed = evidence["status"] == "observed"
        row.update(
            avg_monthly_tokens=str(evidence["total_tokens"]) if observed else "0",
            volume_status="observed" if observed else "not_observed",
            observed_days=str(evidence["observed_days"]) if observed else "",
            volume_rank="",
        )
    status_counts = Counter(evidence["status"] for evidence in evidence_rows)
    snapshots = sorted(evidence["snapshot_utc"] for evidence in evidence_rows if evidence.get("snapshot_utc"))
    metadata["activity_refresh"] = {
        "window_start": (end - timedelta(days=WINDOW_DAYS - 1)).isoformat(),
        "window_end": end.isoformat(),
        "window_days": WINDOW_DAYS,
        "first_snapshot_utc": snapshots[0] if snapshots else None,
        "last_snapshot_utc": snapshots[-1] if snapshots else None,
        "catalog_source": f"{API_BASE}/models",
        "catalog_input": catalog_source,
        "activity_source": ACTIVITY_URL,
        "activity_input": "saved_responses" if raw_dir else "live",
        "volume_method": (
            "Sum reported daily prompt and completion tokens in 30 complete UTC days. "
            "Exclude the partial snapshot day and do not extrapolate over missing dates. "
            "Use the standard price variant for priced models and the free variant for explicitly listed free models. "
            "Zero marks unobserved models when volume_status is not_observed."
        ),
        "evidence_csv": "openrouter_activity.csv",
        "status_counts": dict(status_counts),
    }
    if "rankings_volume_method" not in metadata and "volume_method" in metadata:
        metadata["rankings_volume_method"] = metadata["volume_method"]
    metadata["volume_method"] = metadata["activity_refresh"]["volume_method"]
    evidence_text = csv_text(EVIDENCE_FIELDS, evidence_rows)
    live_text = csv_text(LIVE_FIELDS, rows)
    metadata_text = json.dumps(metadata, indent=2) + "\n"
    atomic_write(directory / "openrouter_activity.csv", evidence_text)
    atomic_write(live_path, live_text)
    atomic_write(meta_path, metadata_text)
    print(f"Refreshed public activity through {end}: {dict(status_counts)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, help="Saved OpenRouter catalog JSON. Fetch live if omitted.")
    parser.add_argument("--raw-dir", type=Path, help="Use saved activity responses named author__model.json.")
    parser.add_argument("--end-date", type=date.fromisoformat, help="Last included UTC day. Defaults to yesterday.")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    end = args.end_date or now.date() - timedelta(days=1)
    if end >= now.date():
        parser.error("--end-date must be a completed UTC day")
    try:
        catalog = load_document(args.catalog) if args.catalog else fetch_catalog()
        refresh(
            HERE, catalog["data"], args.raw_dir, end, datetime.now(timezone.utc),
            "saved_catalog" if args.catalog else "live",
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Unable to refresh activity: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
