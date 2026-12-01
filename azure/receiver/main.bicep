// Queue receiver (Phase 2 Module 4, ADR-0014): an Azure Functions app on the Flex Consumption plan
// that reads each environment's sync queue and records the events in Table storage. It goes into
// the integration resource group, so that group's $5 budget covers it.
// Deploy with azure/receiver/deploy.ps1; the code is deployed separately (same script, -Code).
targetScope = 'resourceGroup'

@description('Azure region; Flex Consumption must be offered there')
param location string

@description('Tags for every resource')
param tags object

@description('The integration storage account that holds the sync queues (azure/integration)')
param integrationStorageName string

@description('Python version for the function app')
param pythonVersion string = '3.14'

@description('Most GB of logs Log Analytics accepts per day; data over the cap is dropped')
param logsDailyCapGb string = '0.1'

@secure()
@description('healthchecks.io ping URL for the hourly poison-queue check; empty skips the check. deploy.ps1 carries the current value forward (or takes a new one with -SetPingUrl).')
param poisonCheckPingUrl string = ''

var suffix = uniqueString(resourceGroup().id)
var queueNames = [
  'larkspur-events-dev'
  'larkspur-events-prod'
]
var tableNames = [
  'shipmentevents'
  'shipments'
]
var deploymentContainer = 'app-package'

// Built-in role definition IDs (docs: Azure built-in roles).
var roles = {
  blobDataOwner: 'b7e6dc6d-f1e8-4753-8033-0f276bb0955b'
  queueDataReader: '19e7f393-937e-4f77-808e-94535e297925'
  queueMessageProcessor: '8a0f0c08-91a1-4084-bc3d-661d67233fed'
  queueDataContributor: '974c5e8b-45b9-4653-ba55-5f855dd0fb88'
  tableDataContributor: '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
  metricsPublisher: '3913510d-42f4-4e42-8a64-420c390055eb'
}

// --- The integration account: queues (existing), poison queues and tables (new) ---

resource integration 'Microsoft.Storage/storageAccounts@2024-01-01' existing = {
  name: integrationStorageName
}

resource queueService 'Microsoft.Storage/storageAccounts/queueServices@2024-01-01' existing = {
  parent: integration
  name: 'default'
}

resource queues 'Microsoft.Storage/storageAccounts/queueServices/queues@2024-01-01' existing = [
  for name in queueNames: {
    parent: queueService
    name: name
  }
]

// Created here so the app can be given rights on exactly these queues; Azure Functions moves a
// message that failed five times to <queue>-poison.
resource poisonQueues 'Microsoft.Storage/storageAccounts/queueServices/queues@2024-01-01' = [
  for name in queueNames: {
    parent: queueService
    name: '${name}-poison'
  }
]

resource tableService 'Microsoft.Storage/storageAccounts/tableServices@2024-01-01' = {
  parent: integration
  name: 'default'
}

resource tables 'Microsoft.Storage/storageAccounts/tableServices/tables@2024-01-01' = [
  for name in tableNames: {
    parent: tableService
    name: name
  }
]

// --- The function app's own storage (runtime state and deployment package), keys turned off ---

resource hostStorage 'Microsoft.Storage/storageAccounts@2024-01-01' = {
  name: 'stlarkrx${suffix}'
  location: location
  tags: tags
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  properties: {
    accessTier: 'Hot'
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    allowCrossTenantReplication: false
  }
}

resource hostBlobs 'Microsoft.Storage/storageAccounts/blobServices@2024-01-01' = {
  parent: hostStorage
  name: 'default'
}

resource packageContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2024-01-01' = {
  parent: hostBlobs
  name: deploymentContainer
  properties: {
    publicAccess: 'None'
  }
}

// --- Logs: a capped workspace and Application Insights that accepts Entra sign-in only ---

resource workspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'log-lark-edge-receiver'
  location: location
  tags: tags
  properties: {
    sku: {
      name: 'PerGB2018'
    }
    retentionInDays: 30
    workspaceCapping: {
      dailyQuotaGb: json(logsDailyCapGb)
    }
  }
}

resource insights 'Microsoft.Insights/components@2020-02-02' = {
  name: 'appi-lark-edge-receiver'
  location: location
  tags: tags
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: workspace.id
    DisableLocalAuth: true
  }
}

// --- Flex Consumption plan and the function app ---

resource plan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: 'asp-lark-edge-receiver'
  location: location
  tags: tags
  kind: 'functionapp'
  sku: {
    name: 'FC1'
    tier: 'FlexConsumption'
  }
  properties: {
    reserved: true
  }
}

resource app 'Microsoft.Web/sites@2024-04-01' = {
  name: 'func-lark-rx-${suffix}'
  location: location
  tags: tags
  kind: 'functionapp,linux'
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    siteConfig: {
      minTlsVersion: '1.2'
      ftpsState: 'Disabled'
      appSettings: [
        // Runtime storage through the managed identity (no connection string).
        {
          name: 'AzureWebJobsStorage__accountName'
          value: hostStorage.name
        }
        {
          name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
          value: insights.properties.ConnectionString
        }
        {
          name: 'APPLICATIONINSIGHTS_AUTHENTICATION_STRING'
          value: 'Authorization=AAD'
        }
        // The queue triggers' identity-based connection (connection="EventsQueue").
        {
          name: 'EventsQueue__queueServiceUri'
          value: integration.properties.primaryEndpoints.queue
        }
        {
          name: 'EVENTS_TABLE_ENDPOINT'
          value: integration.properties.primaryEndpoints.table
        }
        // The hourly poison-queue check (check_poison).
        {
          name: 'POISON_QUEUES'
          value: join(map(queueNames, name => '${name}-poison'), ',')
        }
        {
          name: 'POISON_CHECK_PING_URL'
          value: poisonCheckPingUrl
        }
      ]
    }
    functionAppConfig: {
      deployment: {
        storage: {
          type: 'blobContainer'
          value: '${hostStorage.properties.primaryEndpoints.blob}${deploymentContainer}'
          authentication: {
            type: 'SystemAssignedIdentity'
          }
        }
      }
      scaleAndConcurrency: {
        // The smallest instance and the lowest maximum the plan allows.
        maximumInstanceCount: 40
        instanceMemoryMB: 512
      }
      runtime: {
        name: 'python'
        version: pythonVersion
      }
    }
  }
  dependsOn: [
    packageContainer
  ]
}

// No publishing with user names and passwords: deployments use Entra sign-in.
resource scmPolicy 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-04-01' = {
  parent: app
  name: 'scm'
  properties: {
    allow: false
  }
}

resource ftpPolicy 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-04-01' = {
  parent: app
  name: 'ftp'
  properties: {
    allow: false
  }
}

// --- Least-privilege role assignments for the app's managed identity ---

// Azure Functions reschedules a failed message with Update Message, which needs messages/write;
// neither Queue Data Reader nor Message Processor has it (without it a failed message waits the
// 10-minute default instead of visibilityTimeout). No built-in role has messages/write without
// also clearing or deleting queues, so this custom role holds that one data action.
resource messageUpdaterRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(resourceGroup().id, 'larkspur-receiver-queue-message-updater')
  properties: {
    roleName: 'Larkspur receiver queue message updater - ${resourceGroup().name}'
    description: 'Update (and put) messages in a queue, so Azure Functions can reschedule a failed message. Nothing else.'
    type: 'CustomRole'
    permissions: [
      {
        actions: []
        notActions: []
        dataActions: [
          'Microsoft.Storage/storageAccounts/queueServices/queues/messages/write'
        ]
        notDataActions: []
      }
    ]
    assignableScopes: [
      resourceGroup().id
    ]
  }
}

resource hostBlobOwner 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(hostStorage.id, app.id, roles.blobDataOwner)
  scope: hostStorage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.blobDataOwner)
    principalId: app.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource queueReaders 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for i in range(0, length(queueNames)): {
    name: guid(queues[i].id, app.id, roles.queueDataReader)
    scope: queues[i]
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.queueDataReader)
      principalId: app.identity.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

resource queueProcessors 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for i in range(0, length(queueNames)): {
    name: guid(queues[i].id, app.id, roles.queueMessageProcessor)
    scope: queues[i]
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.queueMessageProcessor)
      principalId: app.identity.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

resource queueUpdaters 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for i in range(0, length(queueNames)): {
    name: guid(queues[i].id, app.id, messageUpdaterRole.name)
    scope: queues[i]
    properties: {
      // The subscription-level ID, the form role assignments use for every role definition.
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', messageUpdaterRole.name)
      principalId: app.identity.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

resource poisonWriters 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for i in range(0, length(queueNames)): {
    name: guid(poisonQueues[i].id, app.id, roles.queueDataContributor)
    scope: poisonQueues[i]
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.queueDataContributor)
      principalId: app.identity.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

resource tableWriters 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for i in range(0, length(tableNames)): {
    name: guid(tables[i].id, app.id, roles.tableDataContributor)
    scope: tables[i]
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.tableDataContributor)
      principalId: app.identity.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

resource insightsPublisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(insights.id, app.id, roles.metricsPublisher)
  scope: insights
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.metricsPublisher)
    principalId: app.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

output functionAppName string = app.name
output hostStorageName string = hostStorage.name
output tableEndpoint string = integration.properties.primaryEndpoints.table
output poisonQueues array = [for i in range(0, length(queueNames)): poisonQueues[i].name]
