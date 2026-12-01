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
// Set by deploy.ps1 for the run only: the check's current URL from the app, or a new one from the
// clipboard (-SetPingUrl). Never written to a file.
param poisonCheckPingUrl = readEnvironmentVariable('LARKSPUR_POISON_PING_URL', '')
