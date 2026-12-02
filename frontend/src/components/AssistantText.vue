<script setup lang="ts">
const props = defineProps<{ text: string }>()

interface TextPart {
  text: string
  bold: boolean
}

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
  return value.replace(/\\\*/g, '*')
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
  return parts
}
</script>

<template>
  <span><template v-for="(part, index) in textParts(props.text)" :key="index"><strong v-if="part.bold">{{ part.text }}</strong><template v-else>{{ part.text }}</template></template></span>
</template>
