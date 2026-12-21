resource "azurerm_network_interface" "nexus" {
  name                = "nic-nexus-${var.tre_id}"
  location            = data.azurerm_resource_group.rg.location
  resource_group_name = local.core_resource_group_name
  tags                = local.tre_shared_service_tags

  ip_configuration {
    name                          = "primary"
    subnet_id                     = data.azurerm_subnet.shared.id
    private_ip_address_allocation = "Dynamic"
  }

  lifecycle { ignore_changes = [tags] }
}

resource "azurerm_private_dns_zone_virtual_network_link" "nexus_core_vnet" {
  name                  = "nexuslink-core"
  resource_group_name   = local.core_resource_group_name
  private_dns_zone_name = data.azurerm_private_dns_zone.nexus.name
  virtual_network_id    = data.azurerm_virtual_network.core.id
  tags                  = local.tre_shared_service_tags

  lifecycle { ignore_changes = [tags] }
}

resource "azurerm_private_dns_a_record" "nexus_vm" {
  name                = "@"
  zone_name           = data.azurerm_private_dns_zone.nexus.name
  resource_group_name = local.core_resource_group_name
  ttl                 = 300
  records             = [azurerm_linux_virtual_machine.nexus.private_ip_address]
  tags                = local.tre_shared_service_tags

  lifecycle { ignore_changes = [tags] }
}

resource "random_password" "nexus_vm_password" {
  length           = 16
  lower            = true
  min_lower        = 1
  upper            = true
  min_upper        = 1
  numeric          = true
  min_numeric      = 1
  special          = true
  min_special      = 1
  override_special = "_%@"
}

resource "random_password" "nexus_admin_password" {
  length           = 16
  lower            = true
  min_lower        = 1
  upper            = true
  min_upper        = 1
  numeric          = true
  min_numeric      = 1
  special          = true
  min_special      = 1
  override_special = "_%"
}

resource "azurerm_key_vault_secret" "nexus_vm_password" {
  name         = "nexus-vm-password"
  value        = random_password.nexus_vm_password.result
  key_vault_id = data.azurerm_key_vault.kv.id
  tags         = local.tre_shared_service_tags

  lifecycle { ignore_changes = [tags] }
}

resource "azurerm_key_vault_secret" "nexus_admin_password" {
  name         = "nexus-admin-password"
  value        = random_password.nexus_admin_password.result
  key_vault_id = data.azurerm_key_vault.kv.id
  tags         = local.tre_shared_service_tags

  lifecycle { ignore_changes = [tags] }
}

resource "azurerm_user_assigned_identity" "nexus_msi" {
  name                = "id-nexus-${var.tre_id}"
  location            = data.azurerm_resource_group.rg.location
  resource_group_name = local.core_resource_group_name
  tags                = local.tre_shared_service_tags

  lifecycle { ignore_changes = [tags] }
}

# The VM reads only the Nexus admin password and its TLS certificate, so its identity gets a role on each of them.
resource "azurerm_role_assignment" "keyvault_nexus_secret_role" {
  for_each = {
    admin_password  = azurerm_key_vault_secret.nexus_admin_password.resource_versionless_id
    ssl_certificate = "${data.azurerm_key_vault.kv.id}/secrets/${data.azurerm_key_vault_certificate.nexus_cert.name}"
  }

  scope                = each.value
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.nexus_msi.principal_id
}

resource "azurerm_role_assignment" "acr_pull_nexus_role" {
  scope                = data.azurerm_container_registry.mgmt_acr.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.nexus_msi.principal_id
}

resource "azurerm_linux_virtual_machine" "nexus" {
  name                            = "nexus-${var.tre_id}"
  resource_group_name             = local.core_resource_group_name
  location                        = data.azurerm_resource_group.rg.location
  network_interface_ids           = [azurerm_network_interface.nexus.id]
  size                            = var.vm_size
  disable_password_authentication = false
  admin_username                  = "adminuser"
  admin_password                  = random_password.nexus_vm_password.result
  tags                            = local.tre_shared_service_tags
  encryption_at_host_enabled      = true
  secure_boot_enabled             = true
  vtpm_enabled                    = true

  custom_data = data.cloudinit_config.nexus_config.rendered

  # ignore changes to secure_boot_enabled and vtpm_enabled as these are destructive
  # (may be allowed once https://github.com/hashicorp/terraform-provider-azurerm/issues/25808 is fixed)
  #
  # custom_data is ignored so that changes to the Nexus repository configuration are
  # applied to the running VM via the configure_nexus_repos run command rather than
  # by destroying and recreating the VM.
  lifecycle { ignore_changes = [tags, secure_boot_enabled, vtpm_enabled, custom_data] }

  source_image_reference {
    publisher = "Canonical"
    offer     = "0001-com-ubuntu-server-jammy"
    sku       = "22_04-lts-gen2"
    version   = "latest"
  }

  os_disk {
    name                   = "osdisk-nexus-${var.tre_id}"
    caching                = "ReadWrite"
    storage_account_type   = "Standard_LRS"
    disk_size_gb           = 64
    disk_encryption_set_id = var.enable_cmk_encryption ? azurerm_disk_encryption_set.nexus_disk_encryption[0].id : null
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.nexus_msi.id]
  }

  # Azure keeps the boot diagnostics in a managed storage account.
  boot_diagnostics {}

  depends_on = [
    azurerm_role_assignment.keyvault_nexus_secret_role
  ]

  connection {
    type     = "ssh"
    host     = azurerm_network_interface.nexus.private_ip_address
    user     = "adminuser"
    password = random_password.nexus_vm_password.result
    agent    = false
    timeout  = "10m"
  }
}

resource "azurerm_disk_encryption_set" "nexus_disk_encryption" {
  count                     = var.enable_cmk_encryption ? 1 : 0
  name                      = "disk-encryption-nexus-${var.tre_id}-${var.tre_resource_id}"
  location                  = data.azurerm_resource_group.rg.location
  resource_group_name       = data.azurerm_resource_group.rg.name
  key_vault_key_id          = data.azurerm_key_vault_key.tre_encryption_key[0].versionless_id
  encryption_type           = "EncryptionAtRestWithPlatformAndCustomerKeys"
  auto_key_rotation_enabled = true

  identity {
    type         = "UserAssigned"
    identity_ids = [data.azurerm_user_assigned_identity.tre_encryption_identity[0].id]
  }
}

data "cloudinit_config" "nexus_config" {
  gzip          = true
  base64_encode = true

  part {
    # Ref: https://cloudinit.readthedocs.io/en/latest/reference/merging.html
    # Important: merge_type must be defined on each part, contrary to what cloud-init docs say about a "stack" aproach
    merge_type   = "list(append)+dict(no_replace,recurse_list)+str()"
    content_type = "text/cloud-config"
    content      = local.nexus_bootstrapping_content
  }

  part {
    content_type = "text/cloud-config"
    merge_type   = "list(append)+dict(no_replace,recurse_list)+str()"
    content = jsonencode({
      write_files = [
        {
          content     = local.configure_nexus_ssl_content
          path        = "/etc/cron.daily/configure_nexus_ssl"
          permissions = "0755"
        },
        {
          content     = "nexus.skipDefaultRepositories=true\n"
          path        = "/etc/nexus-data/etc/nexus.properties"
          permissions = "0755"
        },
        {
          content     = file("${path.module}/../scripts/reset_nexus_password.sh")
          path        = "/etc/nexus-data/scripts/reset_nexus_password.sh"
          permissions = "0744"
        },
        {
          content     = file("${path.module}/../scripts/deploy_nexus_container.sh")
          path        = "/etc/nexus-data/scripts/deploy_nexus_container.sh"
          permissions = "0744"
        }
      ]
    })
  }
}

locals {
  nexus_bootstrapping_content = templatefile("${path.module}/cloud-config.yaml", {
    NEXUS_ADMIN_PASSWORD = random_password.nexus_admin_password.result
    MSI_ID               = azurerm_user_assigned_identity.nexus_msi.client_id
    ACR_NAME             = data.azurerm_container_registry.mgmt_acr.name
    ACR_SUFFIX           = module.terraform_azurerm_environment_configuration.acr_suffix
    NEXUS_IMAGE_TAG      = var.nexus_image_tag
  })

  configure_nexus_ssl_content = templatefile("${path.module}/../scripts/configure_nexus_ssl.sh", {
    MSI_ID        = azurerm_user_assigned_identity.nexus_msi.id
    VAULT_NAME    = data.azurerm_key_vault.kv.name
    SSL_CERT_NAME = data.azurerm_key_vault_certificate.nexus_cert.name
  })

  nexus_repos_config_dir   = "${path.module}/../scripts/nexus_repos_config"
  nexus_repos_config_files = fileset(local.nexus_repos_config_dir, "*.json")
  nexus_realms_config_file = "${path.module}/../scripts/nexus_realms_config.json"
  configure_nexus_script   = "${path.module}/../scripts/configure_nexus_repos.sh"
  deploy_nexus_script      = "${path.module}/../scripts/deploy_nexus_container.sh"

  # Re-executed by the configure_nexus_repos run command whenever this content
  # changes, applying repository and image changes to the running VM.
  configure_nexus_repos_content = templatefile("${path.module}/configure_nexus_repos_wrapper.sh", {
    VAULT_NAME         = data.azurerm_key_vault.kv.name
    KEY_VAULT_SUFFIX   = local.key_vault_suffix
    KEY_VAULT_RESOURCE = local.key_vault_resource
    ACR_NAME           = data.azurerm_container_registry.mgmt_acr.name
    ACR_SUFFIX         = module.terraform_azurerm_environment_configuration.acr_suffix
    NEXUS_IMAGE_TAG    = var.nexus_image_tag
    MSI_ID             = azurerm_user_assigned_identity.nexus_msi.client_id
    REPO_CONFIG_FILES = {
      for file in local.nexus_repos_config_files :
      file => base64encode(file("${local.nexus_repos_config_dir}/${file}"))
    }
    REALMS_CONFIG    = base64encode(file(local.nexus_realms_config_file))
    CONFIGURE_SCRIPT = base64encode(file(local.configure_nexus_script))
    DEPLOY_SCRIPT    = base64encode(file(local.deploy_nexus_script))
  })
}

resource "azurerm_virtual_machine_extension" "keyvault" {
  virtual_machine_id         = azurerm_linux_virtual_machine.nexus.id
  name                       = "${azurerm_linux_virtual_machine.nexus.name}-KeyVault"
  publisher                  = "Microsoft.Azure.KeyVault"
  type                       = "KeyVaultForLinux"
  type_handler_version       = "3.5"
  auto_upgrade_minor_version = true
  tags                       = local.tre_shared_service_tags

  settings = jsonencode({
    "secretsManagementSettings" : {
      "pollingIntervalInS" : "3600",
      "requireInitialSync" : true,
      "observedCertificates" : [
        data.azurerm_key_vault_certificate.nexus_cert.versionless_secret_id
      ]
    }
    "authenticationSettings" : {
      "msiEndpoint" : "http://169.254.169.254/metadata/identity",
      "msiClientId" : azurerm_user_assigned_identity.nexus_msi.client_id
    }
  })

  lifecycle { ignore_changes = [tags] }
}

resource "azurerm_virtual_machine_extension" "cloud_init_wait" {
  virtual_machine_id         = azurerm_linux_virtual_machine.nexus.id
  name                       = "${azurerm_linux_virtual_machine.nexus.name}-CloudInitWait"
  publisher                  = "Microsoft.Azure.Extensions"
  type                       = "CustomScript"
  type_handler_version       = "2.1"
  auto_upgrade_minor_version = true
  tags                       = local.tre_shared_service_tags

  protected_settings = jsonencode({
    "commandToExecute" : "cloud-init status --wait && cloud-init status | grep -q 'status: done' || (echo 'Cloud-init failed'; exit 1)"
  })

  depends_on = [
    azurerm_virtual_machine_extension.keyvault
  ]

  timeouts {
    create = "30m"
  }

  lifecycle { ignore_changes = [tags] }
}

resource "azurerm_virtual_machine_run_command" "configure_nexus_repos" {
  name               = "ConfigureNexusRepos"
  location           = data.azurerm_resource_group.rg.location
  virtual_machine_id = azurerm_linux_virtual_machine.nexus.id
  tags               = local.tre_shared_service_tags

  # The script embeds the repository configuration and is re-executed whenever it
  # changes, so modified/added repositories are applied to the running VM without
  # recreating it.
  source {
    script = local.configure_nexus_repos_content
  }

  depends_on = [
    azurerm_virtual_machine_extension.cloud_init_wait
  ]

  timeouts {
    create = "30m"
    update = "30m"
  }

  lifecycle { ignore_changes = [tags] }
}
