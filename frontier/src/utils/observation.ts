import type { TableColumn, TableSummary } from '@/types/tables'

/** Display the canonical API/database field verbatim in every table and detail view. */
export function fieldLabel(name: string) { return name }

export function orderedColumns<T extends Pick<TableColumn, 'name' | 'group'>>(columns: T[], groups: string[]): T[] {
  const rank = (group?: string) => { const index = groups.indexOf(group || ''); return index < 0 ? groups.length : index }
  return [...columns].sort((a, b) => rank(a.group) - rank(b.group))
}

export function tableKey(database: string, table: Pick<TableSummary, 'name'>) { return `${database}:${table.name}` }
