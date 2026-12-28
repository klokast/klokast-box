# One disposable amd64 Debian machine at Vultr. `kk vps` runs this module and
# gives the API key in VULTR_API_KEY; see klokast-dev/README.md, "Disposable machines".
terraform {
  required_version = ">= 1.9"
  backend "local" {}
  required_providers {
    vultr = {
      source  = "vultr/vultr"
      version = "2.34.1"
    }
  }
}

variable "name" { type = string }
variable "size" { type = string }
variable "location" { type = string }
variable "public_key" { type = string }

# Contains the private SSH host key of the machine.
variable "user_data" {
  type      = string
  sensitive = true
}

data "vultr_os" "debian" {
  filter {
    name   = "name"
    values = ["Debian 13 x64 (trixie)"]
  }
}

resource "vultr_ssh_key" "operator" {
  name    = var.name
  ssh_key = var.public_key
}

# A firewall group drops all incoming traffic that no rule accepts.
resource "vultr_firewall_group" "ssh_only" {
  description = var.name
}

resource "vultr_firewall_rule" "ssh" {
  firewall_group_id = vultr_firewall_group.ssh_only.id
  protocol          = "tcp"
  ip_type           = "v4"
  subnet            = "0.0.0.0"
  subnet_size       = 0
  port              = "22"
}

resource "vultr_instance" "machine" {
  label             = var.name
  hostname          = var.name
  os_id             = data.vultr_os.debian.id
  plan              = var.size
  region            = var.location
  ssh_key_ids       = [vultr_ssh_key.operator.id]
  firewall_group_id = vultr_firewall_group.ssh_only.id
  user_data         = var.user_data
  enable_ipv6       = false
  activation_email  = false
}

output "address" {
  value = vultr_instance.machine.main_ip
}
