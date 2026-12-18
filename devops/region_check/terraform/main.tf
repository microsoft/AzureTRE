# Use the runner so that partial deployments are also cleaned up.
terraform {
  required_version = ">= 1.9.8"
  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "= 4.57.0"
    }
  }
}

provider "azurerm" {
  features {}
  subscription_id                 = var.subscription_id
  resource_provider_registrations = "none"
}

locals {
  tags = merge({
    purpose  = "azuretre-capacity-check"
    probe_id = var.probe_id
  }, var.workflow_run == "" ? {} : { workflow_run = var.workflow_run })
}

resource "azurerm_resource_group" "probe" {
  name     = "rg-capacity-${var.probe_id}"
  location = var.location
  tags     = local.tags
}

# TRE creates separate plans even when all workers use the same SKU.
resource "azurerm_service_plan" "plan" {
  for_each = toset(var.include_workspace ? ["api", "airlock", "workspace"] : ["api", "airlock"])

  name                = "plan-${each.key}-${var.probe_id}"
  resource_group_name = azurerm_resource_group.probe.name
  location            = var.location
  os_type             = "Linux"
  sku_name            = "P1v2"
  worker_count        = 1
  tags                = local.tags
}

resource "azurerm_servicebus_namespace" "probe" {
  name                          = "sb-${var.probe_id}"
  resource_group_name           = azurerm_resource_group.probe.name
  location                      = var.location
  sku                           = "Premium"
  capacity                      = 1
  premium_messaging_partitions  = 1
  local_auth_enabled            = false
  public_network_access_enabled = false
  tags                          = local.tags
}

resource "azurerm_cosmosdb_account" "probe" {
  for_each = { state = "GlobalDocumentDB", mongo = "MongoDB" }

  name                          = "cosmos-${each.key}-${var.probe_id}"
  resource_group_name           = azurerm_resource_group.probe.name
  location                      = var.location
  offer_type                    = "Standard"
  kind                          = each.value
  mongo_server_version          = each.key == "mongo" ? "4.2" : null
  local_authentication_disabled = each.key == "state"
  public_network_access_enabled = false
  tags                          = local.tags

  capabilities {
    name = "EnableServerless"
  }

  dynamic "capabilities" {
    for_each = each.key == "mongo" ? ["EnableMongo", "DisableRateLimitingResponses", "mongoEnableDocLevelTTL"] : []
    content {
      name = capabilities.value
    }
  }

  consistency_policy {
    consistency_level       = "BoundedStaleness"
    max_interval_in_seconds = each.key == "mongo" ? 5 : 10
    max_staleness_prefix    = each.key == "mongo" ? 100 : 200
  }

  geo_location {
    location          = var.location
    failover_priority = 0
    zone_redundant    = false
  }
}

# The scale set needs a subnet but no peering, public IP, identity or workload.
resource "azurerm_network_security_group" "isolated" {
  name                = "nsg-${var.probe_id}"
  resource_group_name = azurerm_resource_group.probe.name
  location            = var.location
  tags                = local.tags

  dynamic "security_rule" {
    for_each = toset(["Inbound", "Outbound"])
    content {
      name                       = "BlockProbe${security_rule.value}"
      priority                   = 100
      direction                  = security_rule.value
      access                     = "Deny"
      protocol                   = "*"
      source_port_range          = "*"
      destination_port_range     = "*"
      source_address_prefix      = "*"
      destination_address_prefix = "*"
    }
  }
}

resource "azurerm_virtual_network" "probe" {
  name                = "vnet-${var.probe_id}"
  resource_group_name = azurerm_resource_group.probe.name
  location            = var.location
  address_space       = ["10.0.0.0/24"]
  tags                = local.tags

  subnet {
    name                            = "processor"
    address_prefixes                = ["10.0.0.0/24"]
    security_group                  = azurerm_network_security_group.isolated.id
    default_outbound_access_enabled = false
  }
}

resource "azurerm_linux_virtual_machine_scale_set" "processor" {
  name                            = "vmss-${var.probe_id}"
  resource_group_name             = azurerm_resource_group.probe.name
  location                        = var.location
  sku                             = var.vm_sku
  instances                       = 1
  secure_boot_enabled             = true
  encryption_at_host_enabled      = true
  vtpm_enabled                    = true
  admin_username                  = "adminuser"
  disable_password_authentication = true
  tags                            = local.tags

  admin_ssh_key {
    username   = "adminuser"
    public_key = var.ssh_public_key
  }

  source_image_reference {
    publisher = "Canonical"
    offer     = "0001-com-ubuntu-server-jammy"
    sku       = "22_04-lts-gen2"
    version   = "latest"
  }

  os_disk {
    storage_account_type = "Standard_LRS"
    caching              = "ReadWrite"
    disk_size_gb         = 64
  }

  network_interface {
    name    = "nic1"
    primary = true
    ip_configuration {
      name      = "internal"
      primary   = true
      subnet_id = "${azurerm_virtual_network.probe.id}/subnets/processor"
    }
  }
}
