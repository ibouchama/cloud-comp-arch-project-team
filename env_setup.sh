#!/bin/bash



# Set KOPS state store
export KOPS_STATE_STORE="gs://cca-ta-2026/"

# Set your GCP project
export PROJECT=$(gcloud config get-value project)
