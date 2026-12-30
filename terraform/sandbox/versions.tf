terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    # Zips the latency fixture's Lambda code (latency.tf). Local only: no API calls.
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.8"
    }
  }

  # Partial config: CI passes bucket/key/region with -backend-config.
  # State key: sandbox/terraform.tfstate (a dedicated key isolates the sandbox).
  backend "s3" {}
}
