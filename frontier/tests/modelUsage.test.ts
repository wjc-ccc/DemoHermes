import { expect, test } from 'vitest'
import { cacheHitRate } from '../src/utils/modelUsage'

test.each([
  [{ prompt_tokens: 100, prompt_cache_hit_tokens: 60 }, 0.6],
  [{ prompt_tokens: 100, prompt_tokens_details: { cached_tokens: 60 } }, 0.6],
  [{ input_tokens: 100, input_tokens_details: { cached_tokens: 60 } }, 0.6],
  [{ input_tokens: 20, cache_read_input_tokens: 60, cache_creation_input_tokens: 20 }, 0.6],
  [{ prompt_tokens: 100, prompt_cache_hit_tokens: 0 }, 0],
  [{ prompt_tokens: 100 }, null],
  [{ prompt_tokens: 0, prompt_cache_hit_tokens: 0 }, null],
  [{ prompt_tokens: 100, prompt_cache_hit_tokens: 101 }, null],
  [{ prompt_tokens: 100, prompt_cache_hit_tokens: true }, null],
])('derives reported cache usage consistently: %j', (usage, expected) => {
  expect(cacheHitRate([usage])).toBe(expected)
})

test('weights calls by input tokens and keeps incomplete usage unknown', () => {
  const usages = [{ prompt_tokens: 100, prompt_cache_hit_tokens: 0 }, { prompt_tokens: 300, prompt_cache_hit_tokens: 200 }]
  expect(cacheHitRate(usages)).toBe(0.5)
  expect(cacheHitRate([...usages, {}])).toBeNull()
  expect(cacheHitRate([])).toBeNull()
})
