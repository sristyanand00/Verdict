// Pure validation and payload construction for enterprise warehouse connections.
// Matches verdict/connectors/registry.py and verdict/connectors/warehouse.py (extra="forbid").

import type {
  BigQuerySettings,
  ConnectionEngine,
  ConnectionSettings,
  CreateConnectionRequest,
  DatabricksSettings,
  PostgresSettings,
  SnowflakeSettings,
} from './types'

export const CONNECTION_NAME_RE = /^[A-Za-z0-9 ._-]+$/
export const BIGQUERY_PROJECT_RE = /^[a-z][a-z0-9-]{4,28}[a-z0-9]$/
export const BIGQUERY_DATASET_RE = /^[A-Za-z0-9_]{1,1024}$/

export const ENGINE_META: Record<
  ConnectionEngine,
  { label: string; badge: string; notes: string; readOnlyTip: string }
> = {
  postgres: {
    label: 'PostgreSQL',
    badge: 'Postgres',
    notes: 'Remote PostgreSQL hosts require TLS (sslmode=require, verify-ca, or verify-full).',
    readOnlyTip: 'Grant only CONNECT, USAGE, and SELECT on approved tables to a dedicated read-only role.',
  },
  snowflake: {
    label: 'Snowflake',
    badge: 'Snowflake',
    notes: 'Supports password or PKCS#8 PEM private key authentication.',
    readOnlyTip: 'Use a read-only role and dedicated analytics warehouse with query timeout controls.',
  },
  bigquery: {
    label: 'Google BigQuery',
    badge: 'BigQuery',
    notes: 'Enforces job timeout and maximum_bytes_billed ceiling per query.',
    readOnlyTip: 'Use a service account with BigQuery Data Viewer + Job User scoped to this project/dataset.',
  },
  databricks: {
    label: 'Databricks SQL',
    badge: 'Databricks',
    notes: 'Connects via Databricks SQL warehouse HTTP path and Unity Catalog.',
    readOnlyTip: 'Use a personal access token or service principal token limited to SELECT on the target catalog.',
  },
}

export type PostgresFormState = {
  mode: 'dsn' | 'fields'
  dsn: string
  host: string
  port: string
  database: string
  user: string
  password: string
  sslmode: 'require' | 'verify-ca' | 'verify-full' | 'prefer' | 'disable'
}

export type SnowflakeFormState = {
  account: string
  user: string
  authKind: 'password' | 'private_key_pem'
  password: string
  private_key_pem: string
  warehouse: string
  database: string
  schema: string
  role: string
}

export type BigQueryFormState = {
  project: string
  dataset: string
  service_account_json: string
  location: string
  maxGib: string
}

export type DatabricksFormState = {
  server_hostname: string
  http_path: string
  access_token: string
  catalog: string
  schema: string
}

export type ConnectionDraft = {
  name: string
  engine: ConnectionEngine
  postgres: PostgresFormState
  snowflake: SnowflakeFormState
  bigquery: BigQueryFormState
  databricks: DatabricksFormState
}

export function emptyConnectionDraft(engine: ConnectionEngine = 'postgres'): ConnectionDraft {
  return {
    name: '',
    engine,
    postgres: {
      mode: 'fields',
      dsn: '',
      host: '',
      port: '5432',
      database: '',
      user: '',
      password: '',
      sslmode: 'require',
    },
    snowflake: {
      account: '',
      user: '',
      authKind: 'password',
      password: '',
      private_key_pem: '',
      warehouse: '',
      database: '',
      schema: 'PUBLIC',
      role: '',
    },
    bigquery: {
      project: '',
      dataset: '',
      service_account_json: '',
      location: '',
      maxGib: '10',
    },
    databricks: {
      server_hostname: '',
      http_path: '',
      access_token: '',
      catalog: '',
      schema: 'default',
    },
  }
}

export function buildPostgresDsn(pg: PostgresFormState): string {
  if (pg.mode === 'dsn') return pg.dsn.trim()
  const host = pg.host.trim()
  const port = pg.port.trim() || '5432'
  const db = pg.database.trim()
  const user = encodeURIComponent(pg.user.trim())
  const auth = pg.password ? `${user}:${encodeURIComponent(pg.password)}` : user
  const ssl = pg.sslmode ? `?sslmode=${encodeURIComponent(pg.sslmode)}` : ''
  return `postgresql://${auth}@${host}:${port}/${encodeURIComponent(db)}${ssl}`
}

export function validateAndBuildConnection(
  draft: ConnectionDraft,
): { payload: CreateConnectionRequest; errors: string[] } {
  const errors: string[] = []
  const name = draft.name.trim()
  if (!name) errors.push('Connection name is required.')
  else if (name.length > 100) errors.push('Connection name must be at most 100 characters.')
  else if (!CONNECTION_NAME_RE.test(name)) {
    errors.push('Connection name may contain only letters, digits, spaces, dots, underscores, and hyphens.')
  }

  let settings: ConnectionSettings

  if (draft.engine === 'postgres') {
    if (draft.postgres.mode === 'dsn') {
      const dsn = draft.postgres.dsn.trim()
      if (!dsn) errors.push('PostgreSQL DSN is required.')
      else if (!/^(postgresql|postgres):\/\//i.test(dsn) && !/(host|dbname)=/i.test(dsn)) {
        errors.push('Enter a postgresql:// connection string or libpq key=value parameters.')
      }
      settings = { dsn } satisfies PostgresSettings
    } else {
      if (!draft.postgres.host.trim()) errors.push('Host is required.')
      if (!draft.postgres.database.trim()) errors.push('Database name is required.')
      if (!draft.postgres.user.trim()) errors.push('User is required.')
      const p = draft.postgres.port.trim()
      if (p && (!/^\d+$/.test(p) || Number(p) < 1 || Number(p) > 65535)) {
        errors.push('Port must be a number between 1 and 65535.')
      }
      settings = { dsn: buildPostgresDsn(draft.postgres) } satisfies PostgresSettings
    }
  } else if (draft.engine === 'snowflake') {
    const sf = draft.snowflake
    if (sf.account.trim().length < 3) errors.push('Snowflake account must be at least 3 characters.')
    if (!sf.user.trim()) errors.push('Snowflake user is required.')
    if (!sf.warehouse.trim()) errors.push('Snowflake warehouse is required.')
    if (!sf.database.trim()) errors.push('Snowflake database is required.')
    if (!sf.schema.trim()) errors.push('Snowflake schema is required.')
    if (sf.authKind === 'password' && !sf.password) errors.push('Snowflake password is required.')
    if (sf.authKind === 'private_key_pem' && !sf.private_key_pem.trim()) {
      errors.push('Snowflake private key (PEM) is required.')
    }
    const built: SnowflakeSettings = {
      account: sf.account.trim(),
      user: sf.user.trim(),
      warehouse: sf.warehouse.trim(),
      database: sf.database.trim(),
      schema: sf.schema.trim() || 'PUBLIC',
      ...(sf.authKind === 'password' ? { password: sf.password } : { private_key_pem: sf.private_key_pem.trim() }),
      ...(sf.role.trim() ? { role: sf.role.trim() } : {}),
    }
    settings = built
  } else if (draft.engine === 'bigquery') {
    const bq = draft.bigquery
    const project = bq.project.trim()
    const dataset = bq.dataset.trim()
    if (!BIGQUERY_PROJECT_RE.test(project)) {
      errors.push('GCP project ID must be 6-30 lowercase letters, digits, or hyphens (starting with a letter).')
    }
    if (!BIGQUERY_DATASET_RE.test(dataset)) {
      errors.push('BigQuery dataset must contain only letters, digits, or underscores.')
    }
    const rawJson = bq.service_account_json.trim()
    if (!rawJson) {
      errors.push('Service account JSON is required.')
    } else {
      try {
        const parsed = JSON.parse(rawJson)
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          errors.push('Service account JSON must be a JSON object.')
        }
      } catch {
        errors.push('Service account JSON is not valid JSON.')
      }
    }
    const gib = Number(bq.maxGib)
    const minBytes = 10 * 1024 * 1024
    const maxBytes = 10 * 1024 ** 4
    const bytes = Number.isFinite(gib) && bq.maxGib.trim() !== '' ? Math.round(gib * 1024 ** 3) : 10 * 1024 ** 3
    if (bytes < minBytes || bytes > maxBytes) {
      errors.push('Maximum bytes billed must be between 0.01 GiB (10 MiB) and 10,240 GiB (10 TiB).')
    }
    const built: BigQuerySettings = {
      project,
      dataset,
      service_account_json: rawJson,
      maximum_bytes_billed: bytes,
      ...(bq.location.trim() ? { location: bq.location.trim() } : {}),
    }
    settings = built
  } else {
    const dbx = draft.databricks
    if (dbx.server_hostname.trim().length < 3) errors.push('Databricks server hostname is required.')
    if (dbx.http_path.trim().length < 3) errors.push('Databricks SQL warehouse HTTP path is required.')
    if (!dbx.access_token.trim()) errors.push('Databricks access token is required.')
    if (!dbx.catalog.trim()) errors.push('Databricks catalog is required.')
    if (!dbx.schema.trim()) errors.push('Databricks schema is required.')
    const built: DatabricksSettings = {
      server_hostname: dbx.server_hostname.trim(),
      http_path: dbx.http_path.trim(),
      access_token: dbx.access_token.trim(),
      catalog: dbx.catalog.trim(),
      schema: dbx.schema.trim() || 'default',
    }
    settings = built
  }

  return {
    payload: {
      name,
      engine: draft.engine,
      settings,
    },
    errors,
  }
}
