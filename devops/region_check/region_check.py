"""Check TRE regional availability. Only --deploy creates billable resources."""

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

from preflight import check_region
from ssh_key import generate_public_key


TERRAFORM = Path(__file__).resolve().parent / "terraform"
REGIONS = (
    "switzerlandnorth",
    "swedencentral",
    "uksouth",
    "francecentral",
    "germanywestcentral",
    "polandcentral",
    "northeurope",
    "westeurope",
)
ARM = "https://management.azure.com/"
GROUP_API = "?api-version=2021-04-01"


class TransientError(RuntimeError):
    """An Azure operation may succeed on retry."""


class Azure:
    """Keep all requests, including pagination and deletion, in the chosen subscription."""

    def __init__(self, subscription):
        self.context = ssl.create_default_context(cafile=os.environ.get("REQUESTS_CA_BUNDLE"))
        self.login(subscription)
        self.root = f"{ARM}subscriptions/{self.subscription}/"

    def login(self, subscription):
        result = subprocess.run(
            ["az", "account", "get-access-token", "--subscription", subscription, "--resource", ARM, "-o", "json"],
            check=True,
            capture_output=True,
            timeout=60,
        )
        credentials = json.loads(result.stdout)
        self.subscription = str(UUID(credentials["subscription"]))
        self.tenant = str(UUID(credentials["tenant"]))
        self.token = credentials["accessToken"]
        self.refresh = int(credentials["expires_on"]) - 120

    def request(self, route, method="GET"):
        if not route.startswith(("providers/", "resourceGroups/")) or ".." in route.split("/"):
            raise ValueError("Expected a subscription-relative Azure Resource Manager path")
        if time.time() >= self.refresh:
            self.login(self.subscription)
        request = Request(self.root + route, method=method)
        request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            with urlopen(request, context=self.context, timeout=60) as response:  # nosec B310 - fixed HTTPS ARM origin
                return json.load(response) if method == "GET" else None
        except HTTPError as error:
            try:
                code = json.load(error).get("error", {}).get("code")
            except ValueError:
                code = error.reason
            if error.code == 404 and code == "ResourceGroupNotFound" and route.endswith(GROUP_API):
                return None
            failure = TransientError if error.code in (408, 409, 429) or error.code >= 500 else RuntimeError
            raise failure(f"{method} {route.split('?')[0]} returned HTTP {error.code} ({code})") from error

    def get(self, route):
        data = page = self.request(route)
        while page and page.get("nextLink"):
            link = page["nextLink"]
            if not link.lower().startswith(self.root):
                raise RuntimeError("Azure returned a page outside the selected subscription")
            page = self.request(link[len(self.root) :])
            data["value"].extend(page["value"])
        return data


def inspect_region(azure, region, vm_sku, plan_count, report=None):
    observations, blockers = check_region(azure.get, region, vm_sku, plan_count)
    if region == "westeurope":
        assignments = azure.get(
            "providers/Microsoft.Authorization/policyAssignments?api-version=2023-04-01&$filter=atScope()"
        )
        for policy in assignments["value"]:
            settings = policy["properties"]
            if policy["name"].lower() == "sys.blockwesteurope" and settings.get("enforcementMode") != "DoNotEnforce":
                observations.append(
                    "Warning: sys.blockwesteurope policy assignment found. Check for exclusions and exemptions."
                )
    if report is not None:
        report.preflight(observations, blockers)
        return not blockers
    for line in observations:
        print(f"  {line}")
    for line in blockers:
        print(f"  BLOCKED  {line}")
    return not blockers


class CleanupError(RuntimeError):
    """No further deployments are safe until the operator checks the named group."""


def verify_owner(azure, group, probe_id, region, workflow_run):
    tags = group.get("tags") or {}
    expected = f"/subscriptions/{azure.subscription}/resourceGroups/rg-capacity-{probe_id}"
    if (
        group["id"].lower() != expected.lower()
        or group["location"].lower().replace(" ", "") != region
        or tags.get("purpose") != "azuretre-capacity-check"
        or tags.get("probe_id") != probe_id
        or tags.get("workflow_run") != workflow_run
    ):
        raise RuntimeError("Group identity, location or ownership tags do not match. Refusing deletion.")


def cleanup(azure, probe_id, region, workflow_run=None, *, created=False):
    # Azure may finish a create after Terraform exits without recording it in state.
    route = f"resourceGroups/rg-capacity-{probe_id}{GROUP_API}"
    deleting = False
    missing = retries = 0
    deadline = time.monotonic() + 1200
    while time.monotonic() < deadline:
        try:
            group = azure.get(route)
            if group is None:
                # Repeated 404s alone cannot rule out a create still in flight.
                missing += 1
                if deleting or (created and missing >= 4):
                    return
            elif not deleting:
                missing = 0
                verify_owner(azure, group, probe_id, region, workflow_run)
                if group.get("properties", {}).get("provisioningState") != "Deleting":
                    print(f"  Deleting rg-capacity-{probe_id} and waiting for removal", flush=True)
                    azure.request(route, method="DELETE")
                deleting = True
            retries = 0
        except (TransientError, URLError, TimeoutError, ConnectionError) as error:
            retries += 1
            if retries > 4:
                raise
            print(f"  Retrying cleanup after {error}", flush=True)
        time.sleep(10)
    raise RuntimeError("Azure did not confirm deletion within 20 minutes")


def only_zombies(group):
    # A container's PID 1 may not reap an orphaned provider. A zombie cannot execute.
    found = False
    if sys.platform == "linux":
        for entry in Path("/proc").glob("[0-9]*"):
            try:
                if os.getpgid(int(entry.name)) != group:
                    continue
                fields = (entry / "stat").read_text(errors="replace").rsplit(")", 1)
            except (FileNotFoundError, ProcessLookupError):
                continue
            if len(fields) != 2 or not fields[1].startswith(" Z "):
                return False
            found = True
    return found


def stop_apply(process):
    # Let Terraform stop its providers gracefully before forcing any stragglers to exit.
    try:
        process.send_signal(signal.SIGINT)
        process.wait(timeout=90)
    except (KeyboardInterrupt, subprocess.TimeoutExpired):
        pass

    # A provider can outlive the CLI, even if the CLI handled SIGINT promptly.
    try:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
    except ProcessLookupError:
        return


def group_stopped(group):
    # Signal zero only checks existence. A recorded group ID may have been reused.
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # macOS can report EPERM while the last member exits. Require a positive check.
        return False
    return only_zombies(group)


def confirm_group_stopped(group):
    try:
        for _ in range(100):
            if group_stopped(group):
                return
            time.sleep(0.05)
    except (OSError, KeyboardInterrupt) as error:
        raise CleanupError("Could not check the Terraform process group") from error
    raise CleanupError("Could not confirm that all Terraform processes stopped")


def apply(directory, env, output=None, *, workflow=None):
    # Keep Terraform and its provider together so Ctrl+C can stop both before cleanup.
    command = ["terraform", "apply", "-input=false", "-auto-approve", "-no-color", "-compact-warnings"]
    if output is not None:
        command.append("-json")
    with subprocess.Popen(command, cwd=directory, env=env, stdout=output, start_new_session=True) as process:
        try:
            if workflow is not None:
                workflow.record_process(process.pid)
            if process.wait(timeout=1800):
                raise RuntimeError("Terraform apply failed. See the Azure error above.")
        except (KeyboardInterrupt, subprocess.TimeoutExpired, OSError):
            try:
                stop_apply(process)
            except (OSError, KeyboardInterrupt, subprocess.TimeoutExpired) as error:
                raise CleanupError("Could not stop Terraform") from error
            raise
        finally:
            if workflow is None:
                confirm_group_stopped(process.pid)


def deploy(azure, region, vm_sku, include_workspace, *, workflow=None):
    probe_id = secrets.token_hex(8)
    group = f"rg-capacity-{probe_id}"
    with tempfile.TemporaryDirectory(prefix="tre-capacity-") as tmp:
        directory = Path(tmp)
        for filename in ("main.tf", "variables.tf", "outputs.tf", ".terraform.lock.hcl"):
            shutil.copyfile(TERRAFORM / filename, directory / filename)
        # Ignore ambient state, workspace, command overrides and service principal settings.
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TF_", "ARM_"))}
        env["ARM_TENANT_ID"] = azure.tenant
        if workflow is not None:
            env.update(
                ARM_CLIENT_ID=os.environ["AZURE_CLIENT_ID"],
                ARM_SUBSCRIPTION_ID=azure.subscription,
                ARM_USE_OIDC="true",
                ARM_USE_CLI="false",
            )
        subprocess.run(
            ["terraform", "init", "-input=false", "-backend=false", "-lockfile=readonly", "-no-color"],
            cwd=directory,
            env=env,
            check=True,
            timeout=300,
        )
        variables = {
            "subscription_id": azure.subscription,
            "probe_id": probe_id,
            "location": region,
            "vm_sku": vm_sku,
            "include_workspace": include_workspace,
            "ssh_public_key": generate_public_key(),
        }
        if workflow is not None:
            variables["workflow_run"] = workflow.owner
        (directory / "terraform.tfvars.json").write_text(json.dumps(variables))
        if azure.get(f"resourceGroups/{group}{GROUP_API}") is not None:
            raise RuntimeError(f"Refusing to reuse existing group {group}")
        if workflow is not None:
            workflow.record(probe_id)
        else:
            print(f"  Starting billable probe in {azure.subscription} / {region} / {group}", flush=True)
        applied = False
        safe_to_delete = True
        try:
            if workflow is None:
                apply(directory, env)
            else:
                events = directory / "events.jsonl"
                with events.open("w+b") as output:
                    try:
                        apply(directory, env, output, workflow=workflow)
                    finally:
                        # The probe redirects stderr to a private log on the runner.
                        output.seek(0)
                        for line in output:
                            sys.stderr.write(line.decode("utf-8", errors="replace"))
                        workflow.read_events(events)
            applied = True
            instances = azure.get(
                f"resourceGroups/{group}/providers/Microsoft.Compute/virtualMachineScaleSets/"
                f"vmss-{probe_id}/virtualMachines?api-version=2026-04-01"
            )["value"]
            if len(instances) != 1 or instances[0]["properties"].get("provisioningState") != "Succeeded":
                raise RuntimeError("Azure did not confirm the VM scale set instance was provisioned")
        except CleanupError as error:
            safe_to_delete = False
            raise CleanupError(f"Check {azure.subscription} / {group} for billable resources. {error}") from error
        finally:
            if safe_to_delete:
                try:
                    if workflow is not None:
                        workflow.confirm_stopped()
                    created = applied or (
                        workflow is not None and workflow.results.get("azurerm_resource_group.probe") == "Created"
                    )
                    cleanup(azure, probe_id, region, variables.get("workflow_run"), created=created)
                    if workflow is not None:
                        workflow.confirm_cleanup()
                    print(f"  Verified {group} is absent")
                except (Exception, KeyboardInterrupt) as error:
                    raise CleanupError(
                        f"Check {azure.subscription} / {group} for billable resources. {error}"
                    ) from error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--subscription", required=True, help="Azure CLI subscription name or ID")
    parser.add_argument("--region", nargs="+", type=str.lower, help="Azure region codes separated by spaces")
    parser.add_argument("--vm-sku", default="Standard_B2as_v2", help="Processor VM size (default Standard_B2as_v2)")
    parser.add_argument("--core-only", action="store_true", help="Skip the third P1v2 plan for the base workspace")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Read subscription data only (default)")
    mode.add_argument("--deploy", action="store_true", help="Allocate billable resources and delete each test group")
    args = parser.parse_args(argv)
    if args.deploy and not args.region:
        parser.error("Specify at least one --region for a billable deployment")
    regions = list(dict.fromkeys(args.region or REGIONS))
    if not all(re.fullmatch("[a-z][a-z0-9]+", region) for region in regions):
        parser.error("Use Azure region codes such as uksouth")
    vm_sku = args.vm_sku
    plans = 2 if args.core_only else 3
    azure = Azure(args.subscription)
    print(f"Subscription {azure.subscription} | {vm_sku} | {plans} Linux P1v2 plans", flush=True)
    failed = False
    for region in regions:
        print(f"\n{region}", flush=True)
        try:
            if not inspect_region(azure, region, vm_sku, plans):
                failed = True
            elif args.deploy:
                deploy(azure, region, vm_sku, not args.core_only)
                print("  ALLOCATED and cleaned up")
            else:
                print("  No known blocker found. Allocation untested.")
        except CleanupError:
            raise
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
            print(f"  FAILED  {error}", file=sys.stderr)
            failed = True
    return int(failed)


def interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
        sys.exit(f"Stopped. {error}")
