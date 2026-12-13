<script setup lang="ts">
const props = defineProps<{ text: string; tableLabel?: string }>()

interface TextPart {
  text: string
  bold: boolean
}
interface ParagraphBlock { type: 'paragraph'; parts: TextPart[] }
interface ListBlock { type: 'list'; ordered: boolean; items: { parts: TextPart[]; ordinal?: number }[] }
interface TableBlock { type: 'table'; headers: TextPart[][]; rows: TextPart[][][] }
type TextBlock = ParagraphBlock | ListBlock | TableBlock

function isEscaped(value: string, index: number): boolean {
  let backslashes = 0
  for (let cursor = index - 1; cursor >= 0 && value[cursor] === '\\'; cursor--) backslashes++
  return backslashes % 2 === 1
}

function nextDelimiter(value: string, from: number): number {
  let index = value.indexOf('**', from)
  while (index !== -1 && isEscaped(value, index)) index = value.indexOf('**', index + 2)
  return index
}

function unescapeDelimiters(value: string): string {
  return value.replace(/\\\*/g, '*').replace(/\\\|/g, '|')
}

function textParts(value: string): TextPart[] {
  const parts: TextPart[] = []
  let cursor = 0
  while (cursor < value.length) {
    const opening = nextDelimiter(value, cursor)
    if (opening === -1) {
      parts.push({ text: unescapeDelimiters(value.slice(cursor)), bold: false })
      break
    }

    const closing = nextDelimiter(value, opening + 2)
    if (closing === -1 || closing === opening + 2) {
      parts.push({ text: unescapeDelimiters(value.slice(cursor, opening + 2)), bold: false })
      cursor = opening + 2
      continue
    }

    if (opening > cursor) parts.push({ text: unescapeDelimiters(value.slice(cursor, opening)), bold: false })
    parts.push({ text: unescapeDelimiters(value.slice(opening + 2, closing)), bold: true })
    cursor = closing + 2
  }
  if (!parts.length) parts.push({ text: '', bold: false })
  return parts
}

function splitRow(line: string): string[] {
  const value = line.trim()
  const cells: string[] = []
  let cell = ''
  for (let index = 0; index < value.length; index++) {
    const character = value[index]!
    if (character === '|' && !isEscaped(value, index)) {
      cells.push(cell.trim())
      cell = ''
    } else cell += character
  }
  cells.push(cell.trim())
  if (value.startsWith('|')) cells.shift()
  if (value.endsWith('|') && !isEscaped(value, value.length - 1)) cells.pop()
  return cells
}

function isTableSeparator(line: string, columns: number): boolean {
  const cells = splitRow(line)
  return cells.length === columns && cells.every(cell => /^:?-{3,}:?$/.test(cell))
}

function listItem(line: string): { ordered: boolean; text: string; ordinal?: number } | null {
  const match = line.match(/^\s*(?:(\d{1,9})\.|[-+*])\s+(.+)$/)
  return match ? { ordered: !!match[1], text: match[2]!, ordinal: match[1] ? Number(match[1]) : undefined } : null
}

function parseBlocks(value: string): TextBlock[] {
  const lines = value.replace(/\r\n?/g, '\n').split('\n')
  const blocks: TextBlock[] = []
  let index = 0
  while (index < lines.length) {
    if (!lines[index]!.trim()) { index++; continue }

    const header = splitRow(lines[index]!)
    if (index + 1 < lines.length && header.length > 1 && isTableSeparator(lines[index + 1]!, header.length)) {
      let end = index + 2
      const rows: string[][] = []
      while (end < lines.length && lines[end]!.trim() && lines[end]!.includes('|')) {
        const row = splitRow(lines[end]!)
        if (row.length !== header.length) break
        rows.push(row)
        end++
      }
      blocks.push({ type: 'table', headers: header.map(textParts), rows: rows.map(row => row.map(textParts)) })
      index = end
      continue
    }

    const firstItem = listItem(lines[index]!)
    if (firstItem) {
      const items: ListBlock['items'] = []
      const ordered = firstItem.ordered
      while (index < lines.length) {
        const item = listItem(lines[index]!)
        if (!item || item.ordered !== ordered) break
        items.push({ parts: textParts(item.text), ordinal: item.ordinal })
        index++
      }
      blocks.push({ type: 'list', ordered, items })
      continue
    }

    const paragraph = [lines[index]!]
    index++
    while (index < lines.length && lines[index]!.trim() && !listItem(lines[index]!)) {
      const candidate = splitRow(lines[index]!)
      if (index + 1 < lines.length && candidate.length > 1 && isTableSeparator(lines[index + 1]!, candidate.length)) break
      paragraph.push(lines[index]!)
      index++
    }
    blocks.push({ type: 'paragraph', parts: textParts(paragraph.join('\n')) })
  }
  return blocks
}
</script>

<template>
  <div class="assistant-text">
    <template v-for="(block, index) in parseBlocks(props.text)" :key="index">
      <p v-if="block.type === 'paragraph'" class="assistant-paragraph"><template v-for="(part, partIndex) in block.parts" :key="partIndex"><strong v-if="part.bold">{{ part.text }}</strong><template v-else>{{ part.text }}</template></template></p>
      <ul v-else-if="block.type === 'list' && !block.ordered" class="assistant-list"><li v-for="(item, itemIndex) in block.items" :key="itemIndex"><template v-for="(part, partIndex) in item.parts" :key="partIndex"><strong v-if="part.bold">{{ part.text }}</strong><template v-else>{{ part.text }}</template></template></li></ul>
      <ol v-else-if="block.type === 'list'" class="assistant-list"><li v-for="(item, itemIndex) in block.items" :key="itemIndex" :value="item.ordinal"><template v-for="(part, partIndex) in item.parts" :key="partIndex"><strong v-if="part.bold">{{ part.text }}</strong><template v-else>{{ part.text }}</template></template></li></ol>
      <div v-else class="assistant-table-scroll" role="region" tabindex="0" :aria-label="props.tableLabel ?? 'Table'">
        <table class="assistant-table"><thead><tr><th v-for="(cell, cellIndex) in block.headers" :key="cellIndex" scope="col"><template v-for="(part, partIndex) in cell" :key="partIndex"><strong v-if="part.bold">{{ part.text }}</strong><template v-else>{{ part.text }}</template></template></th></tr></thead><tbody><tr v-for="(row, rowIndex) in block.rows" :key="rowIndex"><td v-for="(cell, cellIndex) in row" :key="cellIndex"><template v-for="(part, partIndex) in cell" :key="partIndex"><strong v-if="part.bold">{{ part.text }}</strong><template v-else>{{ part.text }}</template></template></td></tr></tbody></table>
      </div>
    </template>
  </div>
</template>

<style scoped>
.assistant-text { min-width: 0; max-width: 100%; }
.assistant-paragraph { white-space: pre-wrap; line-height: 1.7; margin: 0 0 .65rem; }
.assistant-paragraph:last-child { margin-bottom: 0; }
.assistant-list { margin: .35rem 0 .65rem; padding-inline-start: 1.35rem; line-height: 1.65; }
.assistant-list:last-child { margin-bottom: 0; }
.assistant-table-scroll { max-width: 100%; overflow-x: auto; overscroll-behavior-inline: contain; margin: .65rem 0; }
.assistant-table { width: 100%; border-collapse: collapse; font-size: .9em; line-height: 1.5; }
.assistant-table th, .assistant-table td { min-width: 6rem; padding: .45rem .6rem; border: 1px solid var(--border); text-align: start; vertical-align: top; overflow-wrap: anywhere; }
.assistant-table th { background: var(--surface-soft); font-weight: 650; }
.assistant-table-scroll:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
</style>
