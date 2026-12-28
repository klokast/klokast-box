# One disposable amd64 Debian machine at Hetzner. `kk vps` runs this module and
# gives the API token in HCLOUD_TOKEN; see klokast-dev/README.md, "Disposable machines".
terraform {
  required_version = ">= 1.9"
  backend "local" {}
  required_providers {
    hcloud = {
      source  = "hetznercloud/hcloud"
      version = "1.72.0"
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

resource "hcloud_ssh_key" "operator" {
  name       = var.name
  public_key = var.public_key
}

# A firewall with a rule for one port drops all other incoming traffic.
resource "hcloud_firewall" "ssh_only" {
  name = var.name
  rule {
    direction  = "in"
    protocol   = "tcp"
    port       = "22"
    source_ips = ["0.0.0.0/0"]
  }
}

resource "hcloud_server" "machine" {
  name         = var.name
  image        = "debian-13"
  server_type  = var.size
  location     = var.location
  ssh_keys     = [hcloud_ssh_key.operator.id]
  firewall_ids = [hcloud_firewall.ssh_only.id]
  user_data    = var.user_data
  public_net {
    ipv4_enabled = true
    ipv6_enabled = false
  }
}

output "address" {
  value = hcloud_server.machine.ipv4_address
}
