/** Derive display metrics from saved usage when the API omits the derived field. */
export function cacheHitRate(usages: Record<string, unknown>[]): number | null {
  const count = (value: unknown): number | null =>
    typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : null
  let inputTotal = 0
  let cachedTotal = 0
  for (const usage of usages) {
    let input = count(usage.prompt_tokens)
    if (input === null) {
      input = count(usage.input_tokens)
      if (input !== null) input += (count(usage.cache_read_input_tokens) ?? 0) + (count(usage.cache_creation_input_tokens) ?? 0)
    }
    const candidates = [usage.prompt_cache_hit_tokens, usage.cache_read_input_tokens]
    for (const name of ['prompt_tokens_details', 'input_tokens_details']) {
      const details = usage[name]
      if (details && typeof details === 'object') candidates.push((details as Record<string, unknown>).cached_tokens)
    }
    const cached = candidates.map(count).find(value => value !== null) ?? null
    if (input === null || cached === null || cached > input) return null
    inputTotal += input
    cachedTotal += cached
  }
  return inputTotal ? cachedTotal / inputTotal : null
}
