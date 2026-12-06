<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { api } from './api'
import { compareChapters, visibleDiffRows } from './revisionDiff'

type Draft = { id: string; kind: 'ai_draft' | 'previous_version'; created_at: string | null; version_epoch?: number | null; candidate: string; source: string; issues: string[] }
type Baseline = 'current' | 'saved' | 'draft'
const props = defineProps<{ projectId: string; chapterNumber: number; currentText: string; savedText: string }>()
const emit = defineEmits<{ back: [] }>()
const drafts = ref<Draft[]>([])
const selected = ref('')
const mode = ref<'compare' | 'draft'>('compare')
const baselineMode = ref<Baseline>('current')
const baselineLabels: Record<Baseline, string> = {
  current: '当前章节', saved: '上一保存版', draft: '上个未保存修订',
}
const showAll = ref(false)
const error = ref('')
const draft = computed(() => drafts.value.find(item => item.id === selected.value))
function savedBody(text: string) {
  return text.replace(/^[^\n]*\n\s*/, '').trim()
}
function draftBody(item: Draft) {
  if (item.kind === 'previous_version') return savedBody(item.candidate)
  const currentTitle = props.savedText.split(/\r?\n/, 1)[0]?.trim()
  const first = item.candidate.split(/\r?\n/, 1)[0]?.trim()
  return currentTitle && first === currentTitle ? savedBody(item.candidate) : item.candidate.trim()
}
const ordered = computed(() => [...drafts.value].sort((a, b) => {
  const time = (item: Draft) => item.version_epoch ?? (Date.parse(item.created_at?.replace(' ', 'T') || '') / 1000 || 0)
  return time(b) - time(a) || b.id.localeCompare(a.id)
}))
const earlier = computed(() => ordered.value.slice(ordered.value.findIndex(item => item.id === selected.value) + 1))
const previousSaved = computed(() => {
  const target = draft.value
  const historical = target?.kind === 'previous_version'
  const reference = historical ? target.candidate.trim() : props.savedText.trim()
  return (historical ? earlier.value : ordered.value)
    .find(item => item.kind === 'previous_version' && item.candidate.trim() !== reference)
})
const previousDraft = computed(() => {
  const saved = new Set([savedBody(props.savedText), ...drafts.value
    .filter(item => item.kind === 'previous_version').map(draftBody)])
  return earlier.value.find(item => item.kind === 'ai_draft' && !saved.has(draftBody(item)))
})
const baselineDraft = computed(() => baselineMode.value === 'saved' ? previousSaved.value : previousDraft.value)
const baselineLabel = computed(() => baselineLabels[baselineMode.value])
const targetLabel = computed(() => draft.value?.kind === 'ai_draft' ? 'AI 修订稿' : '修改前版本')
const comparison = computed(() => {
  if (!draft.value) return []
  const before = baselineMode.value === 'current' ? savedBody(props.currentText)
    : baselineDraft.value ? draftBody(baselineDraft.value) : null
  return before === null ? [] : compareChapters(before, draftBody(draft.value))
})
const visibleRows = computed(() => visibleDiffRows(comparison.value, showAll.value))
const changes = computed(() => comparison.value.filter(row => row.kind !== 'same').length)
async function load() {
  if (!props.projectId || !props.chapterNumber) return
  const project = props.projectId
  const chapter = props.chapterNumber
  baselineMode.value = 'current'
  error.value = ''
  drafts.value = []
  selected.value = ''
  try {
    const items = await api<Draft[]>(`/api/projects/${project}/chapters/${chapter}/revisions`)
    if (project !== props.projectId || chapter !== props.chapterNumber) return
    drafts.value = items
    const params = new URLSearchParams(window.location.search)
    const requested = params.get('revision') || ''
    selected.value = requested ? drafts.value.find(item => item.id === requested)?.id || '' : ordered.value[0]?.id || ''
    mode.value = params.get('mode') === 'draft' ? 'draft' : 'compare'
    error.value = requested && !selected.value ? '指定修订稿不存在或尚未完成，没有自动切换到其他版本。' : ''
  } catch (cause) { if (project === props.projectId && chapter === props.chapterNumber) error.value = String(cause) }
}
watch(() => [props.projectId, props.chapterNumber], () => { void load() })
onMounted(() => { void load() })
</script>

<template><div class="feature-page revision-page"><button class="back-link" @click="emit('back')">← 返回小说全文</button>
  <div class="feature-head"><span class="eyebrow">第 {{ chapterNumber }} 章 · 修订稿</span><h1>逐段对照，再决定取舍。</h1>
    <p>相近段落并排对齐。红色标出从左侧基准删去的文字，绿色标出右侧版本的新增文字。</p></div>
  <p v-if="error" class="notice error" role="alert">{{ error }}</p>
  <section v-if="drafts.length" class="revision-toolbar"><label>选择修订稿<select v-model="selected">
      <option v-for="item in ordered" :key="item.id" :value="item.id">{{ item.created_at }} · {{ item.kind === 'ai_draft' ? 'AI 修订稿' : '修改前版本' }}{{ item.issues.length ? ' · 有规则提醒' : '' }}</option>
    </select></label><div class="segmented"><button :class="{ selected: mode === 'compare' }" @click="mode = 'compare'">高亮对照</button>
      <button :class="{ selected: mode === 'draft' }" @click="mode = 'draft'">只看修订稿</button></div></section>
  <p v-if="draft?.issues.length" class="issue-list">{{ draft.issues.join('；') }}</p>
  <template v-if="draft && mode === 'compare'"><div class="revision-diff-controls">
    <label>比较基准<select v-model="baselineMode">
      <option value="current">当前章节</option>
      <option value="saved">上一保存版</option>
      <option value="draft">上个未保存修订</option>
    </select></label>
    <span v-if="baselineMode === 'current' || baselineDraft">{{ changes }} 处变动 · {{ baselineLabel }} → {{ targetLabel }}</span>
    <label class="check"><input v-model="showAll" type="checkbox">显示未改动段落</label></div>
    <p v-if="baselineMode !== 'current' && !baselineDraft" class="notice">{{ baselineMode === 'saved' ? '没有可用的上一保存版。' : '所选版本之前没有可用的未保存修订稿。' }}</p>
    <p v-else-if="!changes" class="notice success">两个版本的正文没有差异。</p>
    <div v-else class="revision-comparison"><div class="revision-column-head">{{ baselineLabel }}<template v-if="baselineMode !== 'current' && baselineDraft"> · {{ baselineDraft.created_at }}</template></div><div class="revision-column-head">{{ targetLabel }} · {{ draft.created_at }}</div>
      <template v-for="(row, index) in visibleRows" :key="index">
        <div v-if="row.kind === 'collapsed'" class="revision-collapsed">已收起 {{ row.count }} 段未改动内容 <button @click="showAll = true">展开全文</button></div>
        <template v-else><div class="revision-cell" :class="row.kind"><span v-for="(part, partIndex) in row.beforeParts" :key="partIndex" :class="{ 'diff-removed': part.changed }">{{ part.text }}</span></div>
          <div class="revision-cell" :class="row.kind"><span v-for="(part, partIndex) in row.afterParts" :key="partIndex" :class="{ 'diff-added': part.changed }">{{ part.text }}</span></div></template>
      </template></div></template>
  <article v-else-if="draft" class="panel revision-full-text">{{ draft.candidate }}</article>
  <section v-else class="panel"><p>本章暂无保存的 AI 整章修订稿。可在“审校与修订”生成建议后回来查看。</p></section>
</div></template>

<style scoped>
.revision-diff-controls { flex-wrap: wrap; }
.revision-diff-controls label { display: flex; align-items: center; gap: 7px; }
</style>
