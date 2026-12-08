import type { ReactNode } from 'react'

type TextBlock =
  | { kind: 'p'; text: string }
  | { kind: 'h'; text: string }
  | { kind: 'ul'; items: string[] }
  | { kind: 'ol'; items: string[] }
  | { kind: 'table'; header: string[]; rows: string[][] }
  | { kind: 'hr' }

const TABLE_SEPARATOR = /^:?-{2,}:?$/
const FIGURE = /((?:NPR|Rs\.?)\s?[\d,]+(?:\.\d+)?)/

function parseTableRow(line: string): string[] {
  return line
    .replace(/^\|/, '')
    .replace(/\|$/, '')
    .split('|')
    .map((cell) => cell.trim())
}

function parseTextBlocks(text: string): TextBlock[] {
  const blocks: TextBlock[] = []
  let paragraph: string[] = []
  let list: { kind: 'ul' | 'ol'; items: string[] } | null = null
  let table: { header: string[]; rows: string[][] } | null = null

  const flushParagraph = () => {
    if (paragraph.length > 0) {
      blocks.push({ kind: 'p', text: paragraph.join(' ') })
      paragraph = []
    }
  }
  const flushList = () => {
    if (list) {
      blocks.push(list)
      list = null
    }
  }
  const flushTable = () => {
    if (table) {
      blocks.push({ kind: 'table', header: table.header, rows: table.rows })
      table = null
    }
  }
  const flushAll = () => {
    flushParagraph()
    flushList()
    flushTable()
  }

  for (const rawLine of text.split('\n')) {
    const line = rawLine.trim()
    if (!line) {
      flushAll()
      continue
    }
    if (/^[-*_]{3,}$/.test(line)) {
      flushAll()
      blocks.push({ kind: 'hr' })
      continue
    }
    if (line.startsWith('|') && line.endsWith('|') && line.length > 2) {
      flushParagraph()
      flushList()
      const cells = parseTableRow(line)
      if (cells.every((cell) => TABLE_SEPARATOR.test(cell))) continue
      if (!table) {
        table = { header: cells, rows: [] }
      } else {
        table.rows.push(cells)
      }
      continue
    }
    flushTable()
    const heading = line.match(/^#{1,4}\s+(.+)$/)
    const bullet = line.match(/^[-*•]\s+(.+)$/)
    const numbered = line.match(/^\d+[.)]\s+(.+)$/)
    if (heading) {
      flushParagraph()
      flushList()
      blocks.push({ kind: 'h', text: heading[1] })
    } else if (bullet || numbered) {
      flushParagraph()
      const kind = bullet ? 'ul' : 'ol'
      if (!list || list.kind !== kind) {
        flushList()
        list = { kind, items: [] }
      }
      list.items.push((bullet ?? numbered)![1])
    } else {
      flushList()
      paragraph.push(line)
    }
  }
  flushAll()
  return blocks
}

function renderInline(text: string): ReactNode[] {
  return text.split(/(\*\*[^*]+\*\*|`[^`]+`|(?:NPR|Rs\.?)\s?[\d,]+(?:\.\d+)?)/g).map((part, index) => {
    if (part.startsWith('**') && part.endsWith('**') && part.length > 4) {
      return <strong key={index}>{part.slice(2, -2)}</strong>
    }
    if (part.startsWith('`') && part.endsWith('`') && part.length > 2) {
      return <code key={index}>{part.slice(1, -1)}</code>
    }
    if (FIGURE.test(part) && /\d/.test(part)) {
      return <strong className="figure" key={index}>{part}</strong>
    }
    return part
  })
}

export function FormattedText({ text }: { text: string }) {
  const blocks = parseTextBlocks(text)
  if (blocks.length === 0) return null
  return (
    <div className="message-text message-rich">
      {blocks.map((block, index) => {
        if (block.kind === 'ul') {
          return (
            <ul key={index}>
              {block.items.map((item, itemIndex) => (
                <li key={itemIndex}>{renderInline(item)}</li>
              ))}
            </ul>
          )
        }
        if (block.kind === 'ol') {
          return (
            <ol key={index}>
              {block.items.map((item, itemIndex) => (
                <li key={itemIndex}>{renderInline(item)}</li>
              ))}
            </ol>
          )
        }
        if (block.kind === 'table') {
          return (
            <div className="table-scroll md-table-wrap" key={index}>
              <table className="md-table">
                <thead>
                  <tr>{block.header.map((cell, cellIndex) => <th key={cellIndex}>{renderInline(cell)}</th>)}</tr>
                </thead>
                <tbody>
                  {block.rows.map((row, rowIndex) => (
                    <tr key={rowIndex}>
                      {row.map((cell, cellIndex) => <td key={cellIndex}>{renderInline(cell)}</td>)}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )
        }
        if (block.kind === 'hr') {
          return <hr key={index} className="rich-rule" />
        }
        if (block.kind === 'h') {
          return (
            <p className="rich-heading" key={index}>
              {renderInline(block.text)}
            </p>
          )
        }
        return <p key={index}>{renderInline(block.text)}</p>
      })}
    </div>
  )
}
