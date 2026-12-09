import assert from 'node:assert/strict'
import { after, before, describe, it } from 'node:test'
import { buildMe, buildOrg, installBrowserGlobals, startViteSsr } from './helpers.mjs'

let vite
let connectionsMod
let profilesMod
let rbacMod
let trustChecksMod

before(async () => {
  installBrowserGlobals()
  vite = await startViteSsr()
  connectionsMod = await vite.load('/src/lib/connections.ts')
  profilesMod = await vite.load('/src/lib/profiles.ts')
  rbacMod = await vite.load('/src/lib/rbac.ts')
  trustChecksMod = await vite.load('/src/lib/trustChecks.ts')
})

after(async () => {
  await vite?.close()
})

describe('Connection schemas, validation, and secret-free payloads', () => {
  it('builds valid PostgreSQL parameter and DSN payloads matching extra="forbid"', () => {
    const pgDraft = connectionsMod.emptyConnectionDraft('postgres')
    pgDraft.name = 'Sales Postgres'
    pgDraft.postgres.host = 'pg.internal'
    pgDraft.postgres.port = '5433'
    pgDraft.postgres.database = 'analytics'
    pgDraft.postgres.user = 'ro_user'
    pgDraft.postgres.password = 'p@ss:word/1'
    pgDraft.postgres.sslmode = 'require'

    const { payload, errors } = connectionsMod.validateAndBuildConnection(pgDraft)
    assert.deepEqual(errors, [])
    assert.deepEqual(payload, {
      name: 'Sales Postgres',
      engine: 'postgres',
      settings: {
        dsn: 'postgresql://ro_user:p%40ss%3Aword%2F1@pg.internal:5433/analytics?sslmode=require',
      },
    })
  })

  it('validates Snowflake, BigQuery, and Databricks payloads and omits empty optional keys', () => {
    const sf = connectionsMod.emptyConnectionDraft('snowflake')
    sf.name = 'Snowflake Analytics'
    sf.snowflake.account = 'xy12345.us-east-1'
    sf.snowflake.warehouse = 'COMPUTE_WH'
    sf.snowflake.database = 'PROD_DB'
    sf.snowflake.schema = 'PUBLIC'
    sf.snowflake.user = 'VERDICT_RO'
    sf.snowflake.password = 'secret'
    sf.snowflake.role = ''
    const sfRes = connectionsMod.validateAndBuildConnection(sf)
    assert.deepEqual(sfRes.errors, [])
    assert.equal('role' in sfRes.payload.settings, false)

    const bq = connectionsMod.emptyConnectionDraft('bigquery')
    bq.name = 'BigQuery Warehouse'
    bq.bigquery.project = 'BAD PROJECT!'
    bq.bigquery.dataset = 'finance_mart'
    bq.bigquery.service_account_json = '{not json'
    const badBq = connectionsMod.validateAndBuildConnection(bq)
    assert.ok(badBq.errors.length >= 2)

    bq.bigquery.project = 'verdict-prod-01'
    bq.bigquery.service_account_json = JSON.stringify({
      type: 'service_account',
      client_email: 'sa@verdict.iam.gserviceaccount.com',
    })
    const goodBq = connectionsMod.validateAndBuildConnection(bq)
    assert.deepEqual(goodBq.errors, [])
    assert.equal(goodBq.payload.engine, 'bigquery')
    assert.equal('location' in goodBq.payload.settings, false)

    const dbx = connectionsMod.emptyConnectionDraft('databricks')
    dbx.name = 'Databricks SQL'
    dbx.databricks.server_hostname = 'dbc-123.cloud.databricks.com'
    dbx.databricks.http_path = '/sql/1.0/warehouses/abc'
    dbx.databricks.access_token = 'dapi_test_token'
    dbx.databricks.catalog = 'main'
    const dbxRes = connectionsMod.validateAndBuildConnection(dbx)
    assert.deepEqual(dbxRes.errors, [])
    assert.equal(dbxRes.payload.settings.catalog, 'main')
    assert.equal(dbxRes.payload.settings.schema, 'default')
  })
})

describe('Intelligence profile validation and lifecycle constraints', () => {
  const models = [
    { id: 'qwen', label: 'Qwen Own', kind: 'own', provider: 'local', private: true, reachable: true },
    { id: 'gpt', label: 'OpenAI GPT', kind: 'outside', provider: 'openai', private: false, reachable: true },
    { id: 'base_arena', label: 'Base Arena', kind: 'base', provider: 'local', private: true, reachable: true },
  ]

  it('rejects arena-only base models, independence collisions, and public verifier under private restriction', () => {
    const draft = profilesMod.emptyProfileDraft('usr_owner')
    draft.analyst = 'base_arena'
    draft.challenger = 'qwen'
    draft.verifier = 'gpt'
    draft.rowsToPrivateOnly = true

    const res = profilesMod.validateAndBuildProfile(draft, models)
    assert.ok(res.errors.some((e) => e.includes('Model Arena only')))
    assert.ok(res.errors.some((e) => e.includes('private verifier')))

    draft.analyst = 'qwen'
    draft.challenger = 'qwen'
    draft.verifier = 'qwen'
    draft.independence = 'challenger'
    const res2 = profilesMod.validateAndBuildProfile(draft, models)
    assert.ok(res2.errors.some((e) => e.includes('two different models')))

    draft.challenger = 'gpt'
    draft.allowedVendorsText = 'openai, anthropic'
    draft.adapterEnabled = true
    draft.adapterModelId = 'qwen'
    draft.adapterBaseModel = 'qwen'
    draft.adapterTrainingRun = 'run_01'
    draft.adapterAuthorizedBy = 'usr_owner'
    draft.adapterScope = 'Enterprise SQL evaluation'
    draft.adapterDatasetSha256 = 'a'.repeat(64)
    const res3 = profilesMod.validateAndBuildProfile(draft, models)
    assert.deepEqual(res3.errors, [])
    assert.equal(res3.config.adapter.dataset_sha256, 'a'.repeat(64))

    const roundTrip = profilesMod.draftFromProfileConfig(res3.config)
    assert.equal(roundTrip.analyst, 'qwen')
    assert.equal(roundTrip.challenger, 'gpt')
    assert.equal(roundTrip.allowedVendorsText, 'openai, anthropic')
  })
})

describe('RBAC permissions and check status normalization', () => {
  it('enforces organization role permissions and excludes people-only approvals from service accounts', () => {
    const viewerMe = buildMe({ role: 'analyst', orgRole: 'viewer' })
    const viewerOrg = buildOrg('viewer')
    assert.equal(rbacMod.hasPermission(viewerOrg, viewerMe, rbacMod.PERMS.ASK), false)
    assert.equal(rbacMod.hasPermission(viewerOrg, viewerMe, rbacMod.PERMS.READ), true)

    const approverMe = buildMe({ role: 'analyst', orgRole: 'approver' })
    const approverOrg = buildOrg('approver')
    assert.equal(rbacMod.hasPermission(approverOrg, approverMe, rbacMod.PERMS.RESOLVE_REVIEW), true)
    assert.equal(rbacMod.hasPermission(approverOrg, approverMe, rbacMod.PERMS.READ_AUDIT), true)
    assert.equal(rbacMod.hasPermission(approverOrg, approverMe, rbacMod.PERMS.MANAGE_PROFILES), false)

    const svcMe = buildMe({ role: 'analyst', orgRole: 'analyst', service: true })
    const svcOrg = buildOrg('analyst', true)
    assert.equal(rbacMod.isServiceAccount(svcMe), true)
    assert.equal(rbacMod.hasPermission(svcOrg, svcMe, rbacMod.PERMS.APPROVE_CONTRACT), false)
  })

  it('never normalizes off or skipped trust checks as passed', () => {
    const trustChecks = trustChecksMod.normalizeTrustChecks([
      { name: 'read_only_sql', category: 'policy', status: 'passed', severity: 'block', detail: 'SELECT only' },
      { name: 'contract_filters', category: 'semantic', status: 'off', severity: 'review', detail: 'No matching contract' },
      { name: 'authorized_tables', category: 'permission', status: 'failed', severity: 'block', detail: 'Restricted table' },
    ])
    assert.equal(trustChecks[0].status, 'pass')
    assert.equal(trustChecks[1].status, 'off')
    assert.equal(trustChecks[2].status, 'fail')
    assert.equal(trustChecks[2].severity, 'block')
  })
})
