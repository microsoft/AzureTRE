"""Read subscription limits before creating any capacity check resources."""

from urllib.parse import quote


def _usage(response):
    return {row["name"]["value"].lower(): row for row in response["value"]}


def check_region(get, region, vm_sku, plan_count) -> tuple[list[str], list[str]]:
    """Return observations and known blockers. Only an allocation tests actual capacity."""
    observations, blockers = [], []

    def quota(rows, name, label, required=None):
        row = rows.get(name.lower(), {})
        used, limit = row.get("currentValue"), row.get("limit")
        if not isinstance(used, int) or not isinstance(limit, int) or limit < 0:
            observations.append(f"Warning: {label} quota unknown")
        elif required is None:
            observations.append(f"{label} {used}/{limit} used (advisory)")
        else:
            results = blockers if limit - used < required else observations
            results.append(f"{label} {used}/{limit} used, probe needs {required}")

    web = _usage(get(f"providers/Microsoft.Web/locations/{region}/usages?api-version=2025-05-01"))
    quota(web, "P1v2", "App Service P1v2", plan_count)
    # The aggregate can disagree with observed deployments and the per-SKU limit.
    quota(web, "*", "App Service regional total")

    locations = get("providers/Microsoft.DocumentDB/locations?api-version=2026-03-15")
    cosmos = next((row for row in locations["value"] if row["name"].lower().replace(" ", "") == region), {})
    properties = cosmos.get("properties") or {}
    access = properties.get("isSubscriptionRegionAccessAllowedForRegular")
    if access is False:
        blockers.append("Cosmos DB non-zonal access restricted")
    elif access is True:
        observations.append("Cosmos DB non-zonal access allowed")
    else:
        observations.append("Warning: Cosmos DB non-zonal access unknown")
    if properties.get("status") and properties["status"] != "Online":
        observations.append(f"Warning: Cosmos DB region status is {properties['status']}")

    location_filter = quote(f"location eq '{region}'")
    skus = get(f"providers/Microsoft.Compute/skus?api-version=2021-07-01&$filter={location_filter}")
    sku = next(
        (
            row
            for row in skus["value"]
            if row["resourceType"] == "virtualMachines" and row["name"].lower() == vm_sku.lower()
        ),
        None,
    )
    if sku is None:
        blockers.append(f"{vm_sku} is not listed in {region}")
        return observations, blockers

    observations.append(f"{vm_sku} listed")
    for restriction in sku.get("restrictions") or []:
        info = restriction.get("restrictionInfo") or {}
        locations = info.get("locations") or restriction.get("values") or []
        if locations and region not in (location.lower() for location in locations):
            continue
        if restriction["type"] == "Location":
            blockers.append(f"{vm_sku} restricted in {region}")
        elif restriction["type"] == "Zone":
            zones = ", ".join(info.get("zones") or ["unknown"])
            observations.append(f"Warning: {vm_sku} restricted in zones {zones} (the probe has no pinned zone)")

    capabilities = {item["name"]: item["value"] for item in sku.get("capabilities") or []}
    if str(capabilities.get("EncryptionAtHostSupported")).lower() == "false":
        blockers.append(f"{vm_sku} does not support encryption at host")
    cores = str(capabilities.get("vCPUs"))
    if cores.isdecimal() and int(cores) > 0:
        compute = _usage(get(f"providers/Microsoft.Compute/locations/{region}/usages?api-version=2024-11-01"))
        quota(compute, "cores", "Regional vCPUs", int(cores))
        family = sku.get("family") or "VM family"
        quota(compute, family, f"{family} vCPUs", int(cores))
    else:
        observations.append(f"Warning: {vm_sku} vCPU count unknown, skipped Compute quota checks")
    return observations, blockers
