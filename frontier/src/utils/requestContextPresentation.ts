import type { PerceptionRequestContext } from '@/types/traces'
import type { TraceEvidence } from '@/types/traceReading'

export const contextKey = (iteration: number, purpose: string, attempt: number) => `context:${iteration}:${purpose}:${attempt}`
export function requestContextEvidence(result: PerceptionRequestContext): TraceEvidence {
  const context = result.context
  return { key: contextKey(result.iteration, result.purpose, result.attempt), kind: 'context', title: '完整模型上下文',
    subtitle: `iteration ${result.iteration} · ${result.purpose} · attempt ${result.attempt}`,
    content: context ? '' : '该次调用未保存完整上下文，历史记录无法完整还原。',
    original: context ? JSON.stringify(context.payload, null, 2) : '未保存上下文', technical: result,
    context: context?.payload, tabs: context ? ['reading', 'raw', 'technical'] : ['reading'],
    tabLabels: { reading: '上下文', raw: '原始请求' }, notices: context ? [
      context.format === 'anthropic_messages' ? 'Anthropic 协议发送前保存的请求内容。'
        : context.format === 'openai_chat_completions' ? 'OpenAI SDK 调用前保存的请求参数。' : '模型接口调用前保存的输入。',
      ...(context.error_text ? [`本次调用失败，保留当时输入：${context.error_text}`] : []),
    ] : [] }
}
