# Check Azure TRE regional capacity

Use this manual check before starting a full TRE deployment. The default mode reads Azure Resource Manager data.
Only the explicit `deploy` workflow mode or the local `--deploy` option creates resources.
A successful probe shows what Azure allocated to this subscription at that time.
It does not reserve capacity for a later deployment.

## Run manually in GitHub Actions

The [VM Size Availability workflow](../../.github/workflows/vm_size_report.yml)
runs only on manual dispatch. Its existing `report` mode remains the default.
Select the branch containing this change and the required mode.
If the web form shows only the inputs on the default branch, use the GitHub CLI with the branch name.

| Mode | Behaviour |
| --- | --- |
| `report` | Run the original VM catalogue report. |
| `check` | Validate Terraform, run the offline tests and check subscription access, SKUs and quotas. |
| `deploy` | Run the same checks, allocate the ten test resources in each eligible region and verify deletion. Charges apply. |

Set the repository and ref to the branch containing the workflow. Check multiple regions without creating resources.

```sh
repository='<owner>/<repository>'
branch='<branch name>'
gh workflow run vm_size_report.yml --repo "$repository" --ref "$branch" \
  -f mode=check -f region=uksouth -f more_regions=swedencentral,switzerlandnorth
```

**The following command creates billable resources in UK South.**

```sh
gh workflow run vm_size_report.yml --repo "$repository" --ref "$branch" \
  -f mode=deploy -f region=uksouth
```

The two capacity modes support Azure public cloud (`AzureCloud`) only. They use the `CICD` environment's federated identity, subscription and
`RESOURCE_PROCESSOR_VMSS_SKU` setting. An unset variable uses the deployment workflow's fallback size.
Use `ci-location` for the configured location or choose a specific region. Both `UK South` and `uksouth` select UK South.

Each region gets a separate job. By default, the jobs run one at a time within a dispatch.
Select **parallel** or add `-f parallel=true` to check regions in pairs.
Both regions in a pair can incur charges at the same time. Jobs for the same region cannot overlap.

The **TRE capacity results** summary lists regions that passed first. A green tick requires all ten resources,
a confirmed VM instance and verified group deletion. A read-only check cannot earn a green tick.
Expand a region for the individual resources, preflight checks and any allocation errors.
Each regional job uploads its report before setting the job status. Blocked checks and failed allocations turn red
in the Actions sidebar. The other regions continue, and the combined summary still runs.
In read-only mode, a successful job means that no known blocker was found.

Each batch contains one region or a pair of regions. Both jobs in a pair share one cleanup check before either can start.
GitHub can schedule the batches in any order. Each batch waits for the active batch to finish, including cleanup retries.
Each deployment job uploads a marker containing the region code before it can allocate resources.
The checker reads the completed batches from the GitHub jobs API.
It expects one marker and one report per region for every earlier attempt and all completed batches.
Missing evidence or unconfirmed cleanup stops the next batch from deploying.
The workflow requests 31 days of retention for markers and sanitised reports, subject to repository limits.
The workflow keeps Terraform state, raw diagnostics and subscription details out of these public reports.

If the runner survives an interruption, it signs in again and retries outstanding cleanup using its private recovery record.
A lost runner or forced cancellation can still leave resources behind.
In that case, look for the group with the `workflow_run` tag matching
`<repository ID>-<run ID>-<run attempt>` and follow the ownership checks below.
Rerun all jobs together. A single regional job cannot reuse a previous attempt's cleanup check.
If evidence has expired or been deleted, verify cleanup in Azure before starting a new dispatch.

## Check a subscription

Use Python 3.9 or later and a current Azure CLI signed into Azure public cloud.
Run the commands from the repository root. Replace the subscription placeholder with its name or ID.

```sh
subscription='<subscription name or ID>'
python3 devops/region_check/region_check.py --subscription "$subscription" --check
```

The default list covers Switzerland North, Sweden Central, UK South, France Central, Germany West Central,
Poland Central, North Europe and West Europe. Select a subset or other regions with `--region`.

```sh
python3 devops/region_check/region_check.py --subscription "$subscription" \
  --vm-sku Standard_B2s_v2 --region uksouth swedencentral francecentral
```

| Option | Effect |
| --- | --- |
| `--vm-sku SIZE` | Match the CI variable `RESOURCE_PROCESSOR_VMSS_SKU`. The local default is `Standard_B2as_v2`. |
| `--core-only` | Test the two core App Service plans. The default includes a third plan for a base workspace. |

The local command does not read GitHub variables.
It checks the requested VM size, regional and family vCPU quotas, App Service `P1v2` headroom and non-zonal Cosmos DB access.
The `sys.blockwesteurope` assignment triggers a warning. Check any exclusions or exemptions to establish whether it applies.

An App Service regional total can disagree with the individual SKU limit. Treat a low total as a warning.
A zone restriction can affect placement even though the probe requests no specific zone.
Missing quota data appears as a warning. A failed API request or known blocker skips deployment in that region.

## Test a real allocation

**This creates billable resources.** Use a development subscription where you can create and delete resource groups
and the resources below. The required resource providers must already be registered.
Use Terraform 1.14.3, as in CI, and OpenSSH `ssh-keygen` on Linux or macOS.

```sh
python3 devops/region_check/region_check.py --subscription "$subscription" \
  --vm-sku Standard_B2s_v2 --region uksouth --deploy
```

The runner checks each named region in sequence. It creates a fresh, isolated group for each eligible region.
[The Terraform file](terraform/main.tf) requests these resources together.

| Service | Allocation |
| --- | --- |
| App Service | Separate Linux `P1v2` plans for the API, Airlock and optionally a workspace, with one worker each |
| Cosmos DB | Two non-zonal serverless accounts, one for NoSQL and one for MongoDB 4.2, with public access disabled |
| Service Bus | One Premium namespace with one messaging unit and public access disabled |
| Compute | One Ubuntu VM scale set instance with host encryption, secure boot and vTPM |
| Networking | One isolated virtual network and subnet with inbound and outbound traffic denied and no public IP |

All plans share the temporary group. A real workspace uses its own group.
The probe omits application code, workspace VMs, Firewall, Application Gateway and private endpoints.
It does not test the full TRE network, workload or end-to-end deployment.

## Interpret the result and check cleanup

The runner reports `ALLOCATED` only after Terraform succeeds, Azure confirms a provisioned VM instance
and the resource group disappears. A deployment error can also indicate a policy, permission or configuration problem.
Use the first Azure error in Terraform's output to identify the service and cause.
The command returns a non-zero exit status if any region is blocked, fails or has unconfirmed cleanup.

Use the runner for deployment. Running Terraform directly bypasses the cleanup checks.
The runner uses a private temporary directory for state and deletes the SSH private key before applying.
It checks the group ID, location, purpose and run ID before requesting [resource group deletion](https://learn.microsoft.com/en-us/rest/api/resources/resource-groups/delete?view=rest-resources-2021-04-01).
This also covers partial deployments where Azure created a resource before Terraform recorded it.
The runner allows 30 minutes for the apply and 20 minutes for each cleanup attempt.
If creation was interrupted, Azure can report the group missing while the request is still in progress.
Without evidence of creation or deletion, the checker waits until the cleanup deadline and leaves cleanup unconfirmed.

A forced termination or lost credentials can leave billable resources behind.
If cleanup fails, inspect the exact subscription and group printed before the apply.

```sh
az group show --subscription "$subscription" --name 'rg-capacity-<run ID>' \
  --query '{id:id, location:location, tags:tags}'
```

Before removing any leftover group, confirm the location and subscription, `purpose=azuretre-capacity-check`,
the matching `probe_id` and the contents of the group. Never delete groups by prefix.

## Run the offline tests

```sh
python3 -m unittest discover -s devops/tests -p 'test_region*.py'
terraform -chdir=devops/region_check/terraform init -backend=false -lockfile=readonly
terraform -chdir=devops/region_check/terraform validate
TF_VAR_ssh_public_key="$(python3 devops/region_check/ssh_key.py)" terraform -chdir=devops/region_check/terraform test
```

Initialisation downloads the pinned provider if needed. The tests use mocks and require no Azure login.
AzureRM validates the VM public key even in a mocked plan. The tests and live probes use `ssh-keygen`
to generate a fresh key pair for each run. The helper deletes both files before passing the public key to Terraform.
