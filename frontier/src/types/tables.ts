/** tables 类型。 */

export interface ObservationModule { id: string; label: string; order: number; traces: string[] }

export interface TableColumn {
  group?: string
  description?: string
  name: string
  type: string
  pk: boolean
  notnull: boolean
}

export interface TableSummary {
  module_id?: string
  module_order?: number
  order?: number
  group?: string
  description?: string
  name: string
  columns: TableColumn[]
}

export interface DatabaseCatalog {
  name: string
  tables: TableSummary[]
}

export interface TableCatalog {
  modules?: ObservationModule[]
  field_groups?: string[]
  databases: DatabaseCatalog[]
}

export interface TablePage {
  database: string
  table: string
  columns: TableColumn[]
  filter_options: Record<string, FilterValue[]>
  rows: Record<string, unknown>[]
  total: number
  limit: number
  offset: number
}

export type FilterValue = string | number | boolean | null
