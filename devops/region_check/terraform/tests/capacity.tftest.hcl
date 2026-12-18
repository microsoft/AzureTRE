mock_provider "azurerm" {}

variables {
  subscription_id = "11111111-2222-3333-4444-555555555555"
  location        = "swedencentral"
  probe_id        = "0123456789abcdef"
}

run "default_with_workspace" {
  command = plan

  assert {
    condition = (
      azurerm_resource_group.probe.name == "rg-capacity-0123456789abcdef" &&
      azurerm_resource_group.probe.location == var.location &&
      azurerm_resource_group.probe.tags.purpose == "azuretre-capacity-check" &&
      azurerm_resource_group.probe.tags.probe_id == var.probe_id
    )
    error_message = "The group must match the runner's cleanup checks."
  }

  assert {
    condition = (
      toset(keys(azurerm_service_plan.plan)) == toset(["airlock", "api", "workspace"]) &&
      alltrue([for plan in azurerm_service_plan.plan :
        plan.os_type == "Linux" && plan.sku_name == "P1v2" && plan.worker_count == 1
      ])
    )
    error_message = "Expected three distinct Linux P1v2 plans with one worker each."
  }

  assert {
    condition = (
      azurerm_cosmosdb_account.probe["state"].kind == "GlobalDocumentDB" &&
      azurerm_cosmosdb_account.probe["mongo"].kind == "MongoDB" &&
      alltrue([for account in azurerm_cosmosdb_account.probe :
        !account.public_network_access_enabled && contains(account.capabilities[*].name, "EnableServerless")
      ])
    )
    error_message = "Both serverless Cosmos DB accounts must block public access."
  }

  assert {
    condition = (
      azurerm_servicebus_namespace.probe.sku == "Premium" &&
      azurerm_servicebus_namespace.probe.capacity == 1 &&
      !azurerm_servicebus_namespace.probe.public_network_access_enabled &&
      !azurerm_servicebus_namespace.probe.local_auth_enabled
    )
    error_message = "Expected one Premium Service Bus unit with public access and local authentication disabled."
  }

  assert {
    condition = (
      azurerm_linux_virtual_machine_scale_set.processor.sku == "Standard_B2as_v2" &&
      azurerm_linux_virtual_machine_scale_set.processor.instances == 1 &&
      azurerm_linux_virtual_machine_scale_set.processor.encryption_at_host_enabled &&
      azurerm_linux_virtual_machine_scale_set.processor.secure_boot_enabled &&
      azurerm_linux_virtual_machine_scale_set.processor.vtpm_enabled &&
      azurerm_linux_virtual_machine_scale_set.processor.disable_password_authentication
    )
    error_message = "Expected one secured resource processor instance using the default SKU."
  }
}

run "custom_sku_core_only" {
  command = plan
  variables {
    vm_sku            = "Standard_B2s_v2"
    include_workspace = false
    workflow_run      = "123-456-1"
  }
  assert {
    condition = (
      azurerm_resource_group.probe.tags.workflow_run == "123-456-1" &&
      toset(keys(azurerm_service_plan.plan)) == toset(["airlock", "api"]) &&
      azurerm_linux_virtual_machine_scale_set.processor.sku == "Standard_B2s_v2"
    )
    error_message = "The core-only check must use the requested SKU and omit the workspace plan."
  }
}

run "reject_unscoped_group" {
  command = plan
  variables {
    probe_id = "shared"
  }
  expect_failures = [var.probe_id]
}
