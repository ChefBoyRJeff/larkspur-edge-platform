// Parameters for azure/receiver/main.bicep (no secrets).
using 'main.bicep'

param location = 'eastus'
param tags = {
  company: 'Larkspur Logistics (fictional)'
  costCenter: 'CC-LARK-01'
  environment: 'prod'
  owner: 'platform'
  project: 'larkspur-edge-platform'
}
param integrationStorageName = 'stlarkintcqcbbxgapai5s'
