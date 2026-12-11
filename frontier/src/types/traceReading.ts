export type TraceTab = 'reading' | 'raw' | 'technical' | 'result' | 'payload' | 'terms'
export interface DiffLine { kind: 'same' | 'removed' | 'added'; text: string }
export interface TraceEvidence {
  key: string; kind: 'run' | 'document' | 'candidate' | 'operation' | 'terms' | 'metrics' | 'call' | 'context'
  title: string; subtitle: string; content: string; original: string; technical: unknown
  tabs: TraceTab[]; tabLabels?: Partial<Record<TraceTab, string>>; notices: string[]
  fields?: Record<string, unknown>; changes?: Array<{ field: string; before: unknown; after: unknown }>; diff?: DiffLine[]
  terms?: string[]; markdown?: boolean
  context?: Record<string, unknown>
}
