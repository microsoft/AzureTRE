"""Put region recommendations before the detailed resource reports."""

import json
import os
from pathlib import Path
import re

from report import FAILURE_NOTES, POLICY_ADVISORY, RESOURCES


def describe(data):
    """A green tick requires evidence of allocation, VM provisioning and cleanup."""
    outcome, cleanup, rows = data["outcome"], data["cleanup"], data["rows"]
    expected = {name for name, _ in RESOURCES.values()}
    created = {name for name, _, status in rows if status == "Created"}
    count = f"{len(created)}/{len(expected)}"
    if cleanup == "Unconfirmed":
        return "⚠️", "Check cleanup", count, "Resources may still be billable"
    if outcome == "Previous cleanup unconfirmed":
        return "⚠️", "Paused for cleanup", "Skipped", "Check the earlier region before retrying"
    if outcome in FAILURE_NOTES:
        return "⚠️", outcome, "Skipped", FAILURE_NOTES[outcome]
    if outcome == "Allocated" and cleanup == "Verified absent" and created == expected and len(rows) == len(expected):
        return "✅", "Ready to try", count, "All tested resources allocated"
    if outcome == "No known blocker found. Allocation untested." and cleanup == "Not needed" and not created:
        reason = POLICY_ADVISORY if POLICY_ADVISORY in data["notes"] else "Run deploy to confirm capacity"
        return "🟡", "Preflight only", "Untested", reason
    if outcome == "Blocked before deployment":
        reasons = []
        for name, check, _ in rows:
            if check in ("Quota insufficient", "Access restricted", "SKU unavailable"):
                service = "P1v2" if "App Service" in name else "Cosmos DB" if "Cosmos DB" in name else "VM"
                reasons.append(f"{service} {check.lower()}")
        if POLICY_ADVISORY in data["notes"]:
            reasons.append(POLICY_ADVISORY)
        return "⛔", "Blocked", "Skipped", " · ".join(dict.fromkeys(reasons)) or "Preflight blocked deployment"
    errors = [
        f"{name} · {status}"
        for name, _, status in rows
        if status not in ("Created", "Not attempted", "Unknown", "Unconfirmed")
    ]
    if errors:
        return "❌", "Allocation failed", count, "<br>".join(errors)
    return "⚠️", "Unconfirmed", count, "Review the job and resource details"


def build_summary(regions, directory):
    entries = []
    passed = True
    for region in regions:
        if not re.fullmatch("[a-z][a-z0-9]{1,39}", region):
            raise ValueError("Invalid region code")
        successful = directory / f"{region}-ok.md"
        failed = directory / f"{region}-failed.md"
        try:
            data = json.loads((directory / f"{region}.json").read_text())
            icon, verdict, count, reason = describe(data)
            cleanup = data["cleanup"]
            detail = (failed if failed.exists() else successful).read_text()
            if failed.exists() and icon in ("✅", "🟡"):
                raise ValueError("Conflicting result")
        except (OSError, KeyError, TypeError, ValueError):
            icon, verdict, count, cleanup = "⚠️", "No result", "Unknown", "Unknown"
            reason, detail = "Check the job and cleanup status", ""
        if icon not in ("✅", "🟡"):
            passed = False
        entries.append((icon, region, verdict, count, cleanup, reason, detail))

    entries.sort(key=lambda entry: entry[0] != "✅")
    ready = [f"`{region}`" for icon, region, *_ in entries if icon == "✅"]
    if ready:
        headline = "✅ **Ready to try** · " + ", ".join(ready)
    elif any(entry[0] == "🟡" for entry in entries):
        headline = "🟡 **Preflight only.** Run in `deploy` mode to test actual capacity."
    else:
        headline = "**No region has a confirmed allocation and cleanup.**"
    lines = [
        "## TRE capacity results",
        "",
        headline,
        "",
        "| Region | Result | Created | Cleanup | Evidence |",
        "| --- | --- | --- | --- | --- |",
    ]
    for icon, region, verdict, count, cleanup, reason, _ in entries:
        lines.append(f"| {icon} **`{region}`** | {verdict} | {count} | {cleanup} | {reason} |")
    lines.extend(
        ["", "Capacity can change. A pass covers the tested resources in this subscription at the time of the run.", ""]
    )
    for icon, region, verdict, _, _, _, detail in entries:
        if not detail:
            continue
        if len(entries) == 1:
            lines.append(detail)
        else:
            lines.extend([f"<details><summary>{icon} {region} · {verdict}</summary>", "", detail, "</details>", ""])
    return "\n".join(lines), passed


if __name__ == "__main__":
    markdown, passed = build_summary(json.loads(os.environ["REGIONS"]), Path("results"))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(markdown, file=summary)
    raise SystemExit(0 if passed else 1)
