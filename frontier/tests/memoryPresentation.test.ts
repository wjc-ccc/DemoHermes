import { expect, test } from 'vitest'
import { buildMemoryPresentation, lineDiff, memoryBody } from '../src/utils/memoryPresentation'
import { renderMemoryMarkdown } from '../src/utils/markdown'
import { memoryFixture, memoryStep } from './memoryFixture'

test('the pasted turn becomes a short fact-based note, with no duplicate calls or search results', () => {
  const detail = memoryFixture(), model = buildMemoryPresentation(detail)
  expect(model.summary).toBe('加载了 2 份文档，从 3 张经验中选中 1 张。')
  expect(model.toolsSummary).toBe('工具读取个人手册1次、搜索记忆2次。')
  expect(model.changeSummary).toBe('未记录到修改。')
  expect(model.documents.map(row => row.name)).toEqual(['PROJECT.md', 'MEMORY.md', 'POLICY.md'])
  expect(model.documents[2]!.state).toBe('已跳过：空内容')
  expect(model.recalls[0]!.rows).toHaveLength(3)
  expect(model.recalls[0]!.rows[0]!.preview).toMatch(/^条件：Windows/)
  expect(model.recalls[0]!.rows[0]!.score).toBe('0.4900')
  expect(model.recalls[0]!.rows[1]!.reason).toBe('没有匹配词')
  expect(model.recalls[0]!.rows[1]!.provenance).toBe('v2 · 同版本正文')
  expect(model.recalls[0]!.rows[2]!.preview).toBe('未保存该版本正文')
  const card = model.evidence.get(model.recalls[0]!.rows[0]!.key)!
  expect(card.original).toContain('引用：tool:original-evidence')
  expect(card.content).not.toMatch(/卡片：|结果类型：|引用：/)
  expect(model.operations.map(operation => operation.title)).toEqual(['读取个人手册', '搜索记忆', '搜索记忆'])
  expect(model.operations[1]!.hits).toHaveLength(1)
  expect(model.operations[1]!.hits[0]!.state).toBe('命中')
  expect(model.operations[1]!.description).toContain('返回 1 条')
  expect(JSON.stringify(detail)).toContain('sensitive-hash-version')
})

test('card commit must match the actual tool reference, not position or time', () => {
  const detail = memoryFixture()
  const call = memoryStep('memory_edit', 'edit', { arguments: { operation: 'card_update', card_id: 'c1', expected_revision: 1 }, source_ref: 'tool:edit' }, { pending_mutation: { operation: 'update' } })
  const receipt = { ...memoryStep('memory.edit_commit', 'commit', { previous: { payload: { content: 'old' }, revision: 1, status: 'active' } }, { saved: { payload: { content: 'new' }, revision: 2, status: 'active' } }), source_refs: ['tool:edit', 'card:c1'] }
  detail.steps = [call, receipt]
  let model = buildMemoryPresentation(detail)
  expect(model.operations).toHaveLength(1)
  expect(model.operations[0]!.state).toBe('已提交')
  expect(model.operations[0]!.confirmed).toBe(true)
  expect(model.evidence.get('edit')!.diff?.map(line => line.kind)).toEqual(['removed', 'added'])
  receipt.source_refs = ['tool:another', 'card:c1']
  model = buildMemoryPresentation(detail)
  expect(model.operations.find(row => row.key === 'edit')!.state).toBe('已暂存，未确认提交')
  expect(model.operations.find(row => row.key === 'edit')!.confirmed).toBe(false)
  expect(model.operations.filter(row => row.isTool)).toHaveLength(1)
  expect(model.operations.find(row => row.key === 'commit')!.isTool).toBe(false)
})

test('manual edits, deletes, failure, fallback, unknown operations and paging retain real outcomes', () => {
  const detail = memoryFixture()
  const edit = memoryStep('memory_edit', 'manual-edit', { arguments: { operation: 'manual_restore', revision: 1, reason: '恢复' } })
  const changed = memoryStep('markdown.restore', 'restore', { content: 'before' }, { content: 'after' }, 'manual-edit')
  detail.steps.push(edit, changed)
  let model = buildMemoryPresentation(detail)
  expect(model.operations.find(row => row.key === 'manual-edit')!.state).toBe('已生效')
  expect(model.operations.filter(row => row.isTool)).toHaveLength(4)
  expect(model.evidence.get('manual-edit')!.diff).toContainEqual({ kind: 'added', text: 'after' })
  detail.steps.push({ ...memoryStep('memory_search', 'failed-search', { arguments: { query: 'missing' } }), status: 'failed', error: 'query failed' })
  detail.steps.push(memoryStep('memory_future', 'future', { arguments: { unknown: 1 } }, { unknown_result: 2 }))
  detail.steps.push(memoryStep('memory_read', 'read', { arguments: { reference: 'card:page' } }, { result: { content: 'slice', total_chars: 100, next_offset: 5 } }))
  const doc = detail.steps.find(row => row.step_id === 'project')!
  doc.outputs.fallback = 'last_valid_content'; doc.outputs.diagnostics = [{ code: 'unreadable', message: '磁盘读取失败' }]
  model = buildMemoryPresentation(detail)
  expect(model.documents[0]!.state).toContain('回退有效版本')
  expect(model.documents[0]!.notice).toBe('磁盘读取失败')
  expect(model.operations.find(row => row.key === 'failed-search')!.notice).toContain('query failed')
  expect(model.operations.find(row => row.key === 'failed-search')!.description).toContain('未取得返回结果')
  expect(model.evidence.get('failed-search')!.content).toBe('未取得返回结果。')
  expect(model.operations.find(row => row.key === 'future')!.title).toBe('memory_future')
  expect(model.operations.find(row => row.key === 'read')!.description).toContain('还有后续内容')
})

test('delete is only committed by an exact receipt; failed manual writes never become successful changes', () => {
  const detail = memoryFixture()
  const deletion = memoryStep('memory_edit', 'delete', { arguments: { operation: 'card_delete', card_id: 'c1' }, source_ref: 'tool:delete' }, { pending_mutation: { operation: 'delete' } })
  detail.steps = [deletion]
  let model = buildMemoryPresentation(detail)
  expect(model.operations[0]!.state).toBe('已暂存，未确认提交')
  expect(model.changeSummary).toContain('未记录到已提交修改')
  detail.steps.push({ ...memoryStep('memory.edit_commit', 'delete-commit', { previous: { payload: { content: 'kept evidence' }, status: 'active', revision: 1 } }, { saved: { payload: { content: 'kept evidence' }, status: 'deleted', revision: 1 } }), source_refs: ['tool:delete'] })
  model = buildMemoryPresentation(detail)
  expect(model.operations).toHaveLength(1)
  expect(model.operations[0]!.state).toBe('已提交')
  expect(model.evidence.get('delete')!.changes).toContainEqual({ field: 'status', before: 'active', after: 'deleted' })
  detail.steps = [{ ...memoryStep('memory_edit', 'failed-write', { arguments: { operation: 'manual_replace' } }), status: 'failed', error: '版本冲突' }]
  model = buildMemoryPresentation(detail)
  expect(model.operations[0]!.confirmed).toBe(false)
  expect(model.operations[0]!.notice).toContain('版本冲突')
  expect(model.changeSummary).not.toContain('已生效修改')
})

test('Markdown renders headings, tables and code without active HTML, images or script links', () => {
  const host = document.createElement('div')
  host.innerHTML = renderMemoryMarkdown('# Title\n\n- Item\n\n> Quote\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```js\n<unsafe>\n```\n\n<script>alert(1)</script>\n\n<img src="https://evil.test/image">\n\n![remote](https://evil.test/pixel)\n\n[unsafe](javascript:alert(1))\n\n[safe](https://example.com)')
  expect(host.querySelector('h1')?.textContent).toBe('Title')
  expect(host.querySelector('li')?.textContent).toBe('Item')
  expect(host.querySelector('blockquote')).toBeTruthy()
  expect(host.querySelector('table')).toBeTruthy()
  expect(host.querySelector('pre code')?.textContent).toBe('<unsafe>\n')
  expect(host.querySelectorAll('img,script,iframe')).toHaveLength(0)
  expect(host.querySelector('a[href^="javascript:"]')).toBeNull()
  expect(host.querySelector('a')?.getAttribute('rel')).toContain('noopener')
})

test('body normalization is only a reading transform, and line diff stays bounded by actual changes', () => {
  const original = memoryFixture().steps.find(step => step.step_id === 'recall')!.outputs.selected as Array<Record<string, string>>
  expect(memoryBody(original[0]!.content!)).toContain('动作：使用项目解释器')
  expect(original[0]!.content).toContain('引用：tool:original-evidence')
  expect(memoryBody('普通正文：不应被清除\n引用：这仍是普通正文')).toBe('普通正文：不应被清除\n引用：这仍是普通正文')
  expect(lineDiff('same', 'same')).toEqual([])
})
