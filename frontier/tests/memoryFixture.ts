import type { MemoryStep, MemoryTraceDetail } from '../src/types/traces'

export function memoryStep(name: string, id: string, inputs = {}, outputs = {}, parent: string | null = null): MemoryStep {
  return { step_id: id, name, parent_step_id: parent, status: 'succeeded', started_at: 1, finished_at: 2, duration_ms: 1, inputs, outputs, source_refs: [], turn_ids: [], error: null }
}

export function memoryFixture(): MemoryTraceDetail {
  return {
    trace: { trace_id: 'tr1', turn_id: 't1', session_id: 's1', scope_key: 'scope', created_at: '1792473558190', duration_ms: 5570, status: 'ok', turn_status: 'completed' },
    summary: { document_count: 2, candidate_count: 3, matched_count: 1, selected_count: 1, tool_call_count: 3, tool_error_count: 0,
      injected_source_count: 1, memory_chars: 30, request_chars: 100, char_ratio: .3, main_usage: { call_count: 1, input_token_count: 30, output_token_count: 5, incomplete: false }, foreground_available: true },
    runs: [{ run_id: 'front', name: 'memory.turn', status: 'succeeded', started_at: 1, finished_at: 10, duration_ms: 9, job_ids: [], turn_ids: ['t1'], shared: false, error: null }],
    steps: [
      memoryStep('memory.freeze', 'freeze'),
      { ...memoryStep('markdown.read', 'project', { source: 'project:PROJECT.md', layer: 'project', path: 'D:/PROJECT.md' }, { source_ref: 'document:d1', source_version: 'sensitive-hash-version', content: '## 项目约定\n\n- 保留正文版本。\n\n```python\nprint("original")\n```\n' }, 'freeze'), status: 'loaded' },
      { ...memoryStep('markdown.read', 'manual', { source: 'user:MEMORY.md', layer: 'user' }, { content: '# 个人资料\n\n- 原始个人手册正文。\n', source_version: 'v2' }, 'freeze'), status: 'loaded' },
      { ...memoryStep('markdown.read', 'empty', { source: 'policy:POLICY.md', layer: 'policy' }, { content: '', reason: 'empty_content' }, 'freeze'), status: 'skipped' },
      memoryStep('memory.recall', 'recall', { query: '我的记忆包含什么东西', limit: 3 }, { terms: ['比比', '蜡笔', '记忆'], candidates: [
        { source_ref: 'card:c1', source_version: '1', rank: 1, score: .4899992110190195, base_score: .4, selected: true },
        { source_ref: 'card:c2', source_version: '2', rank: null, score: 0, selected: false, content: '条件：Windows 环境\n动作：补齐脚本文件\n结果：下载成功\n限制：仅执行一次', content_origin: 'current_same_revision', exclusion_reason: 'no_keyword_match' },
        { source_ref: 'card:c3', source_version: '1', rank: null, score: 0, selected: false, content: null, content_origin: 'not_recorded', exclusion_reason: 'no_keyword_match' },
      ], selected: [{ source_ref: 'card:c1', source_version: '1', content: '[card:c1; BM25关键词与正文匹配]\n卡片：c1\n类别：reusable_experience\n版本：1\n对象：测试项目\n正文：\n条件：Windows 下运行测试\n动作：使用项目解释器\n结果：测试通过\n限制：只验证一次\n结果类型：success\n引用：tool:original-evidence' }] }, 'freeze'),
      memoryStep('model.request', 'request', {}, { injections: [{ content: '重复注入正文' }] }),
      memoryStep('memory_edit', 'tool-manual', { arguments: { operation: 'manual_get' }, source_ref: 'tool:manual' }, { result: { content: '# 个人资料\n\n- 原始个人手册正文。\n', hash: 'sensitive-manual-hash', revision: 2 }, source_ref: 'tool:manual' }),
      memoryStep('memory_search', 'tool-search-one', { arguments: { query: '示例用户', source: 'card' }, source_ref: 'tool:s1' }, { terms: ['示例用户'], result: { hits: [{ reference: 'card:profile', revision: 1, snippet: '用户姓名为示例用户。', score: 4.060138158980017 }], next_offset: null }, candidates: [{ source_ref: 'card:profile', source_version: '1', content: '用户姓名为示例用户。', content_origin: 'execution_snapshot', selected: true, rank: 1, score: 4.060138158980017 }] }),
      memoryStep('memory_search', 'tool-search-two', { arguments: { query: '东南大学 研究生', source: 'card' }, source_ref: 'tool:s2' }, { terms: ['东南大学', '研究生'], result: { hits: [{ reference: 'card:education', revision: 1, snippet: '用户是东南大学研究生。', score: 11.8 }], next_offset: null } }),
    ],
  }
}
