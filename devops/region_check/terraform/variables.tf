variable "subscription_id" {
  type = string
  validation {
    condition     = can(regex("^[a-fA-F0-9]{8}(-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}$", var.subscription_id))
    error_message = "Specify the target Azure subscription UUID."
  }
}

variable "location" {
  type = string
}

variable "probe_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9a-f]{16}$", var.probe_id))
    error_message = "The probe ID must contain 16 lower-case hexadecimal characters."
  }
}

variable "ssh_public_key" {
  type = string
}

variable "vm_sku" {
  type    = string
  default = "Standard_B2as_v2"
}

variable "include_workspace" {
  type    = bool
  default = true
}

variable "workflow_run" {
  description = "GitHub repository ID, run ID and attempt for finding a group after runner loss."
  type        = string
  default     = ""
}
