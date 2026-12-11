import MarkdownIt from 'markdown-it'

const markdown = new MarkdownIt({ html: false, linkify: false, typographer: false })
const validateLink = markdown.validateLink.bind(markdown)
markdown.validateLink = value => validateLink(value) && /^(https?:|mailto:|#)/i.test(value)
markdown.renderer.rules.image = (tokens, index) => `<span class="markdown-image">[图片：${markdown.utils.escapeHtml(tokens[index]?.content || '')}]</span>`
const linkOpen = markdown.renderer.rules.link_open || ((tokens, index, options, _env, self) => self.renderToken(tokens, index, options))
markdown.renderer.rules.link_open = (tokens, index, options, env, self) => {
  tokens[index]?.attrSet('target', '_blank')
  tokens[index]?.attrSet('rel', 'noopener noreferrer')
  return linkOpen(tokens, index, options, env, self)
}

/** 文档只在本地排版；不执行 HTML，也不请求正文中的图片。 */
export function renderMemoryMarkdown(content: string) { return markdown.render(content) }
