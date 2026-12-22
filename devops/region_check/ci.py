"""Run a manual capacity check on a GitHub-hosted runner."""

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import traceback

from region_check import Azure, CleanupError, cleanup, confirm_group_stopped, deploy, inspect_region, interrupt
from report import FAILURE_NOTES, Report
from summary import build_summary


def regions(first, more, location):
    if first == "ci-location":
        if not location:
            raise ValueError("The CICD environment has no LOCATION")
        first = location
    entries = [first if first != "none" else "", *more.split(",")]
    codes = list(dict.fromkeys(item.replace(" ", "").lower() for item in entries if item.strip(" ")))
    if not codes or not all(re.fullmatch("[a-z][a-z0-9]{1,39}", code) for code in codes):
        raise ValueError("Select a region or enter Azure region codes separated by commas")
    return codes


def prior_cleanup_confirmed(directory, selected, batch, attempt):
    # The matrix serialises batches but may schedule them in any order. Use the
    # actual completed batch steps in this attempt, and the full list for older ones.
    if attempt < 1 or not set(batch).issubset(selected):
        return False
    expected = {f"{region}-{number}" for number in range(1, attempt) for region in selected}
    confirmed = set()
    try:
        completed = set()
        for step in (directory.parent / "completed-steps").read_text().splitlines():
            if step.startswith("Check capacity batch "):
                completed.update(step.removeprefix("Check capacity batch ").split(","))
        if completed.intersection(batch) or not completed.issubset(selected):
            return False
        expected.update(f"{region}-{attempt}" for region in completed)
        started = {marker.stem for marker in directory.rglob("*.started")}
        for report in directory.rglob("*.json"):
            if json.loads(report.read_text())["cleanup"] not in ("Not needed", "Verified absent"):
                return False
            key = report.parent.name.removeprefix("capacity-")
            if key.split("-")[0] != report.stem:
                return False
            confirmed.add(key)
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return expected == started == confirmed


class Workflow(Report):
    """Keep recovery information private on this runner, separate from the public report."""

    def __init__(self, region):
        super().__init__(region, include_workspace=True)
        self.cleanup_status = "Not needed"
        run = f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
        self.owner = f"{os.environ['GITHUB_REPOSITORY_ID']}-{run}"
        self.marker = Path(os.environ["RUNNER_TEMP"]) / f"capacity-{run}-{region}.id"
        self.process = self.marker.with_suffix(".pgid")
        self.directory = Path(os.environ["RUNNER_TEMP"]) / "capacity-summary"
        self.summary = self.directory / f"{region}.json"

    def record(self, probe_id):
        with self.marker.open("x") as record:
            self.cleanup_status = "Unconfirmed"
            # A runner interrupted between Popen and recording its PID must fail closed.
            self.record_process("starting")
            record.write(probe_id)

    def record_process(self, state):
        with tempfile.NamedTemporaryFile("w", dir=self.marker.parent, delete=False) as pending:
            pending.write(str(state))
        os.replace(pending.name, self.process)

    def confirm_stopped(self):
        state = self.process.read_text()
        if state == "stopped":
            return
        if not re.fullmatch("[1-9][0-9]{0,9}", state) or not 1 < int(state) < 2**31:
            raise CleanupError("Unknown Terraform process group. Refusing deletion.")
        confirm_group_stopped(int(state))
        self.record_process("stopped")

    def confirm_cleanup(self):
        # A retry can finish publishing without attempting a second Azure deletion.
        self.record_process("cleaned")
        self.cleanup_status = "Verified absent"

    def recover(self):
        if not self.marker.exists():
            return
        probe_id = self.marker.read_text()
        if not re.fullmatch("[0-9a-f]{16}", probe_id):
            raise ValueError("Invalid recovery record")
        try:
            data = json.loads(self.summary.read_text())
            created = any(name == "Resource group" and state == "Created" for name, _, state in data["rows"])
        except (OSError, ValueError, TypeError, KeyError):
            # A failed report write must never prevent a cleanup attempt.
            data, created = None, False
        if self.process.read_text() == "cleaned":
            self.cleanup_status = "Verified absent"
        else:
            self.confirm_stopped()
            cleanup(Azure(os.environ["AZURE_SUBSCRIPTION_ID"]), probe_id, self.region, self.owner, created=created)
            self.confirm_cleanup()
        if data is not None:
            data["cleanup"] = self.cleanup_status
            self.save_report(data, success=data["outcome"] == "Allocated")
        else:
            # A hard interruption can prevent the probe from publishing any events.
            self.missing = "Unknown"
            self.publish("Interrupted or incomplete", False)

    def publish(self, outcome, success):
        # Only allowlisted labels and region codes may enter public artifacts.
        data = {
            "outcome": outcome,
            "cleanup": self.cleanup_status,
            "rows": list(self.rows()),
            "notes": sorted(self.notes),
        }
        self.save_report(data, success)

    def save_report(self, data, success):
        self.directory.mkdir(exist_ok=True)
        # Publish JSON atomically first so recovery can restore the same Markdown after interruption.
        pending = self.summary.with_suffix(".tmp")
        pending.write_text(json.dumps(data))
        pending.replace(self.summary)
        suffix = "ok" if success else "failed"
        markdown = self.directory / f"{self.region}-{suffix}.md"
        pending = markdown.with_suffix(".tmp")
        pending.write_text(self.render(**data))
        pending.replace(markdown)
        if self.cleanup_status == "Verified absent":
            self.marker.unlink(missing_ok=True)
            self.process.unlink(missing_ok=True)

    def run(self, mode):
        if mode not in ("check", "deploy"):
            raise ValueError("Choose check or deploy")
        outcome = "Preflight failed"
        success = False
        try:
            if mode == "deploy" and os.environ.get("APPROVED_ATTEMPT") != os.environ["GITHUB_RUN_ATTEMPT"]:
                outcome = "Previous cleanup unconfirmed"
                return
            outcome = "Azure session failed"
            azure = Azure(os.environ["AZURE_SUBSCRIPTION_ID"])
            outcome = "Preflight failed"
            sku = os.environ["CI_VM_SKU"]
            if not inspect_region(azure, self.region, sku, 3, self):
                outcome = "Blocked before deployment"
            elif mode == "check":
                outcome = "No known blocker found. Allocation untested."
                success = True
            else:
                outcome = "Allocation unconfirmed"
                deploy(azure, self.region, sku, True, workflow=self)
                outcome = "Allocated"
                success = True
        except CleanupError:
            # Let the recovery step retry. Never start another region on uncertain cleanup.
            raise
        except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError):
            # Only the private runner log receives the exception and its underlying ARM error.
            if self.cleanup_status == "Unconfirmed":
                raise
            traceback.print_exc()
            if outcome == "Allocation unconfirmed" and self.cleanup_status == "Not needed":
                outcome = "Deployment setup failed"
            if outcome in FAILURE_NOTES:
                self.notes.add(FAILURE_NOTES[outcome])
        finally:
            self.publish(outcome, success)


def main(command):
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        raise RuntimeError("Capacity checks require a manual workflow dispatch")
    if command == "regions":
        if os.environ.get("AZURE_ENVIRONMENT", "AzureCloud").lower() != "azurecloud":
            raise ValueError("The TRE capacity checker supports only AzureCloud.")
        selected = regions(os.environ["REGION"], os.environ.get("MORE_REGIONS", ""), os.environ.get("CI_LOCATION", ""))
        width = 2 if os.environ.get("PARALLEL") == "true" else 1
        batches = [",".join(selected[i : i + width]) for i in range(0, len(selected), width)]
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print(f"regions={json.dumps(selected)}", file=output)
            print(f"batches={json.dumps(batches)}", file=output)
        return
    if command == "batch":
        # All jobs in the previous batch have finished, including any cleanup retries.
        batch = regions("none", os.environ["BATCH_REGIONS"], "")
        if len(batch) > 2:
            raise ValueError("Expected one or two Azure region codes")
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print(f"regions={json.dumps(batch)}", file=output)
            if os.environ["MODE"] == "deploy" and prior_cleanup_confirmed(
                Path(os.environ["RUNNER_TEMP"]) / "previous-capacity",
                json.loads(os.environ["SELECTED_REGIONS"]),
                batch,
                int(os.environ["GITHUB_RUN_ATTEMPT"]),
            ):
                print(f"approved_attempt={os.environ['GITHUB_RUN_ATTEMPT']}", file=output)
        return
    region = os.environ["REGION"]
    if not re.fullmatch("[a-z][a-z0-9]{1,39}", region):
        raise ValueError("Invalid region code")
    workflow = Workflow(region)
    if command == "recover":
        workflow.recover()
    elif command == "probe":
        workflow.run(os.environ["MODE"])
    elif command == "verdict":
        markdown, passed = build_summary([region], workflow.directory)
        print(markdown)
        if not passed:
            raise SystemExit(1)
    else:
        raise ValueError("Unknown operation")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    main(sys.argv[1])
