import type {
  BackupConfig,
  BackupInfo,
  BackupResult,
  BulkUpdatePlan,
  Character,
  CharacterCardSummary,
  ElapsedUnit,
  EventInput,
  GraphEdge,
  Group,
  MediaEntry,
  MediaItem,
  Place,
  SettingDocument,
  RenderResult,
  SceneEntry,
  Snapshot,
  StateSnapshot,
  StoryEvent,
  StoryGraph,
  StoryNode,
  StylePreset
} from './types'
import { notifyVoicesChanged } from './voicesChanged'

let baseUrl: string | null = null

export interface NodeClipboard {
  library_root: string | null
  nodes: StoryNode[]
  edges: GraphEdge[]
}

export async function initApi(): Promise<{ baseUrl: string | null; error: string | null }> {
  const result = await window.storyGraph.bootstrap()
  baseUrl = result.apiBaseUrl
  return { baseUrl, error: result.error }
}

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  if (!baseUrl) throw new Error('backend not ready')
  // Content-Type は本文のあるときだけ付ける。本文の無い GET に付けると「単純リクエスト」でなくなり、
  // 初めての URL(シーンごとの /nodes/{id}/validate など)のたびに確認の OPTIONS が 1 往復増える
  const res = await fetch(`${baseUrl}${path}`, {
    headers: options?.body != null ? { 'Content-Type': 'application/json' } : undefined,
    ...options
  })
  if (!res.ok) {
    const body = await res.text()
    throw new Error(`${res.status} ${path}: ${body}`)
  }
  return res.json() as Promise<T>
}

/** 外部の LLM(MCP)による変更 1 件 */
export interface ExternalChange {
  at: string
  tool: string
  title: string
  reason: string
}

/** 外部の LLM がいま触っている対象(対象が 1 つに決まらない呼び出しでは target が null) */
export interface ExternalActive {
  /** 対象かツールが変わるたびに進む */
  seq: number
  tool: string
  target: { kind: 'scene' | 'chapter' | 'character' | 'place' | 'setting_document'; id: string; title: string } | null
}

export interface ExternalStatus {
  /** シーン・イベント・章・資料庫のどれかが書かれるたびに進む */
  story: number
  /** 資料庫(キャラクター・場所・設定資料)が書かれるたびに進む */
  library: number
  last: ExternalChange | null
  /** 最後の呼び出しから 30 秒以内だけ入る */
  active: ExternalActive | null
}

export const api = {
  listSettingDocuments: () => request<SettingDocument[]>('/setting-documents'),
  createSettingDocument: (title: string) => request<SettingDocument>('/setting-documents', {
    method: 'POST', body: JSON.stringify({ title })
  }),
  updateSettingDocument: (document: SettingDocument) => request<SettingDocument>(`/setting-documents/${document.id}`, {
    method: 'PUT', body: JSON.stringify({ title: document.title, category: document.category, body: document.body,
      status: document.status, scope: document.scope, ai_mode: document.ai_mode, revision: document.revision })
  }),
  deleteSettingDocument: (id: string, revision: number) => request<unknown>(`/setting-documents/${id}?revision=${revision}`, { method: 'DELETE' }),
  getLibrary: () => request<{ root: string | null }>('/library'),
  switchLibrary: (root: string) =>
    request<{ root: string }>('/library/switch', { method: 'POST', body: JSON.stringify({ root }) }),

  listCharacters: () => request<Character[]>('/characters'),
  createCharacter: (data: Partial<Character> & { name: string }) =>
    request<Character>('/characters', { method: 'POST', body: JSON.stringify(data) }),
  updateCharacter: (id: string, data: Partial<Character>) =>
    request<Character>(`/characters/${id}`, { method: 'PATCH', body: JSON.stringify(data) }),
  deleteCharacter: (id: string) => request<unknown>(`/characters/${id}`, { method: 'DELETE' }),
  // キャラクターカードの書き出し(docs/design/character-card.md)。anchor が null なら正史の末尾
  previewCharacterCard: (id: string, anchor: string | null) =>
    request<CharacterCardSummary>(
      `/characters/${id}/card/preview${anchor ? `?anchor=${encodeURIComponent(anchor)}` : ''}`
    ),
  exportCharacterCard: (id: string, anchor: string | null, path: string, label: string) =>
    request<CharacterCardSummary & { path: string; size: number }>(`/characters/${id}/card/export`, {
      method: 'POST',
      body: JSON.stringify({ anchor, path, label })
    }),

  listPlaces: () => request<Place[]>('/places'),
  createPlace: (data: Partial<Place> & { name: string }) =>
    request<Place>('/places', { method: 'POST', body: JSON.stringify(data) }),
  updatePlace: (id: string, data: Partial<Place>) =>
    request<Place>(`/places/${id}`, { method: 'PATCH', body: JSON.stringify(data) }),
  deletePlace: (id: string) => request<unknown>(`/places/${id}`, { method: 'DELETE' }),

  getGraph: () => request<StoryGraph>('/graph'),
  getNode: (id: string) => request<StoryNode>(`/nodes/${id}`),
  pasteNodes: (clipboard: NodeClipboard, groupId: string | null, x: number, y: number) =>
    request<{ node_ids: string[] }>('/nodes/paste', {
      method: 'POST',
      body: JSON.stringify({ ...clipboard, group_id: groupId, x, y })
    }),
  makeCanon: (nodeId: string) =>
    request<{ canon_path: string[] }>(`/nodes/${nodeId}/make_canon`, { method: 'POST' }),
  // このシーンの先に新しい結末を作る(既定でアクティブ化 = 正史がここまでになる)
  createEnding: (nodeId: string, title?: string) =>
    request<StoryNode>(`/nodes/${nodeId}/ending`, {
      method: 'POST',
      body: JSON.stringify({ title: title ?? null })
    }),
  // どこにも繋がない結末(あとでシーンからドラッグしてつなぐ)
  createFloatingEnding: (title?: string) =>
    request<StoryNode>('/endings', { method: 'POST', body: JSON.stringify({ title: title ?? null }) }),
  // 親エッジを切って、このシーン以下を独立した島にする
  detachNode: (nodeId: string) =>
    request<{ detached: boolean; canon_path: string[] }>(`/nodes/${nodeId}/detach`, {
      method: 'POST'
    }),
  // 繋いだ後の整合取り(LLM 不要): 上流で登場済みのキャラへの char_introduce を消し、
  // 残る矛盾は警告として返す
  normalizeChain: (nodeId: string) =>
    request<{
      removed: number
      changed_nodes: string[]
      warnings: Array<{ node_id: string; title: string; errors: string[] }>
    }>(`/nodes/${nodeId}/normalize_chain`, { method: 'POST' }),
  // シーンを他のシーンの子として繋ぐ(既定は draft)。
  // replaceParent = 繋ぎ先に既に親がいたら、その親エッジを切ってから繋ぐ(つなぎ替え)
  connectNodes: (parentId: string, childId: string, canon = false, replaceParent = false) =>
    request<{ canon_path: string[] }>('/edges', {
      method: 'POST',
      body: JSON.stringify({
        parent_id: parentId,
        child_id: childId,
        canon,
        replace_parent: replaceParent
      })
    }),
  createNode: (data: {
    title?: string
    beat: string
    emotional_core?: string
    cast?: string[]
    location?: string
    parent_id?: string
    draft?: boolean
    detached?: boolean // どこにも繋がない独立シーン(島の起点)
    events?: EventInput[]
  }) => request<StoryNode>('/nodes', { method: 'POST', body: JSON.stringify(data) }),
  insertNodeAfter: (nodeId: string, data: { title?: string; beat: string; cast?: string[] }) =>
    request<StoryNode>(`/nodes/${nodeId}/insert_after`, { method: 'POST', body: JSON.stringify(data) }),
  updateNode: (id: string, data: Partial<Omit<StoryNode, 'id' | 'events'>>) =>
    request<StoryNode>(`/nodes/${id}`, { method: 'PATCH', body: JSON.stringify(data) }),
  deleteNode: (id: string) => request<unknown>(`/nodes/${id}`, { method: 'DELETE' }),
  deleteSelection: (nodeIds: string[], groupIds: string[]) =>
    request<{ node_ids: string[]; group_ids: string[] }>('/nodes/delete-selection', {
      method: 'POST', body: JSON.stringify({ node_ids: nodeIds, group_ids: groupIds })
    }),
  setNodePosition: (id: string, x: number, y: number) =>
    request<unknown>(`/nodes/${id}/position`, { method: 'POST', body: JSON.stringify({ x, y }) }),
  // 複数ノードの配置をまとめて保存する(自動レイアウトの結果を焼き付けるのに使う)
  setNodePositions: (positions: Array<{ id: string; x: number; y: number }>) =>
    request<{ updated: number }>('/layout/positions', {
      method: 'POST',
      body: JSON.stringify({ positions })
    }),
  setNodeImage: (id: string, imagePath: string | null) =>
    request<unknown>(`/nodes/${id}/image`, { method: 'POST', body: JSON.stringify({ image_path: imagePath }) }),
  // このシーンだけの清書の目安の字数(null / 0 で共通の設定に従う)。
  // signal は清書タスクの中止用(保存待ちで固まらないように)
  setNodeTargetChars: (id: string, targetChars: number | null, signal?: AbortSignal) =>
    request<unknown>(`/nodes/${id}/target_chars`, {
      method: 'POST',
      body: JSON.stringify({ target_chars: targetChars }),
      signal
    }),
  // 挿絵のサムネイル(thumbs.ts が生成して保存する。動画は先頭フレーム、静止画は縮小版)
  setNodeThumb: (id: string, thumbPath: string | null) =>
    request<unknown>(`/nodes/${id}/thumb`, { method: 'POST', body: JSON.stringify({ thumb_path: thumbPath }) }),

  // ---- 挿絵・参照画像のストック(docs/design/image-gen.md §7) ----
  /** 持ち主のストック(新しい順)と、いま選択中のファイル名 */
  listMedia: (ownerType: MediaItem['owner_type'], ownerId: string) =>
    request<{ items: MediaItem[]; selected: string | null }>(`/media/${ownerType}/${ownerId}`),
  /** ストックに足す。手持ちの画像 / 動画(uploadAsset 済み。set は省略)と、生成ウインドウの「決定」
   *  (生成に使ったセット = GeneratedImage をそのまま渡す)の両方。select で同時に現在の画像にする */
  addMedia: (
    ownerType: MediaItem['owner_type'],
    ownerId: string,
    path: string,
    select = true,
    set?: Pick<GeneratedImage, 'prompt' | 'instructions' | 'seed' | 'ref_chars' | 'workflow' | 'source_path'>
  ) =>
    request<MediaItem>('/media', {
      method: 'POST',
      body: JSON.stringify({ owner_type: ownerType, owner_id: ownerId, path, select, ...(set ?? {}) })
    }),
  /** ストックの 1 枚を現在の画像にする(生成物なら生成ウインドウの保存状態もそのセットに戻る) */
  selectMedia: (id: string) => request<MediaItem>(`/media/${id}/select`, { method: 'POST' }),
  /** ストックから外す(選択中の 1 枚は 400) */
  deleteMedia: (id: string) => request<{ ok: boolean }>(`/media/${id}`, { method: 'DELETE' }),
  deleteUnselectedMedia: (ownerType: MediaItem['owner_type'], ownerId: string) =>
    request<{ deleted: number }>(`/media/${ownerType}/${ownerId}/unselected`, { method: 'DELETE' }),
  /** 作品全体のストック(新しい順。資料庫のメディアページと「作品全体から選ぶ」) */
  listAllMedia: () => request<{ items: MediaEntry[] }>('/media'),
  /** ファイルを作品全体のストックから外す(使っている持ち主があれば画像を外してから。メディアページの削除) */
  deleteMediaFile: (path: string) =>
    request<{ deleted: number; unset: number }>('/media/files/delete', { method: 'POST', body: JSON.stringify({ path }) }),
  /** どの持ち主も選んでいないファイルを、作品全体のストックからまとめて外す */
  deleteUnusedMedia: () => request<{ deleted: number }>('/media/unused/delete', { method: 'POST' }),
  /** ほかの持ち主のストックの 1 枚をこの持ち主のストックへ写す(ファイルは共有)。select で現在の画像にする */
  reuseMedia: (id: string, ownerType: MediaItem['owner_type'], ownerId: string, select = true) =>
    request<MediaItem>(`/media/${id}/reuse`, {
      method: 'POST',
      body: JSON.stringify({ owner_type: ownerType, owner_id: ownerId, select })
    }),
  resetLayout: () => request<unknown>('/layout/reset', { method: 'POST' }),
  putEvents: (nodeId: string, events: EventInput[]) =>
    request<{ events: StoryEvent[]; validation: string[] }>(`/nodes/${nodeId}/events`, {
      method: 'PUT',
      body: JSON.stringify({ events })
    }),
  /** 「このままでよい」: イベントを変えずに、本文との食い違いの印だけ消す(docs/design/event-staleness.md) */
  confirmEvents: (nodeId: string) => request<StoryNode>(`/nodes/${nodeId}/events/confirm`, { method: 'POST' }),
  getState: (nodeId: string) => request<StateSnapshot>(`/nodes/${nodeId}/state`),
  /** そのシーンに入る直前の状態(関係が「どこからどこへ」動いたかを出すため) */
  getStateBefore: (nodeId: string) => request<StateSnapshot>(`/nodes/${nodeId}/state_before`),
  validateNode: (nodeId: string) => request<{ errors: string[] }>(`/nodes/${nodeId}/validate`),

  // ---- 章グループ(docs/design/chapters.md) ----
  listGroups: () => request<Group[]>('/groups'),
  createGroup: (title: string, nodeIds: string[]) =>
    request<Group>('/groups', { method: 'POST', body: JSON.stringify({ title, node_ids: nodeIds }) }),
  updateGroup: (
    groupId: string,
    // cover_node_id: null を渡すと表紙の指定を外して自動導出に戻す
    data: { title?: string; color?: string; cover_node_id?: string | null }
  ) => request<Group>(`/groups/${groupId}`, { method: 'PATCH', body: JSON.stringify(data) }),
  // 章の複製: 元の章と同じ親から生える別の章になる(後ろの章にはつながない)。at は章カードの位置
  duplicateGroup: (groupId: string, title: string, at?: { x: number; y: number }) =>
    request<Group>(`/groups/${groupId}/duplicate`, {
      method: 'POST',
      body: JSON.stringify({ title, x: at?.x ?? null, y: at?.y ?? null })
    }),
  // 章の解除(シーンは残る)
  deleteGroup: (groupId: string) => request<unknown>(`/groups/${groupId}`, { method: 'DELETE' }),
  // 章ビューでの章カードの配置(並べ替えではなく表示位置)
  setGroupPosition: (groupId: string, x: number, y: number) =>
    request<unknown>(`/groups/${groupId}/position`, { method: 'POST', body: JSON.stringify({ x, y }) }),
  // 章の並べ替え: 別の章の後ろへつなぎ替える(after=null は先頭へ)
  moveGroup: (groupId: string, after: string | null) =>
    request<Group[]>(`/groups/${groupId}/move`, { method: 'POST', body: JSON.stringify({ after }) }),
  // 章の読む道を、このシーンを通る道にする(出口をその枝の端へ繋ぎ替える)
  setGroupRoute: (groupId: string, nodeId: string) =>
    request<{ group: Group; groups: Group[] }>(`/groups/${groupId}/route/${nodeId}`, {
      method: 'POST'
    }),
  // シーンを章に入れる(章の端に隣接しているときのみ。後続の一続きも一緒に入る)
  addNodeToGroup: (groupId: string, nodeId: string) =>
    request<{ group: Group; groups: Group[] }>(`/groups/${groupId}/nodes/${nodeId}`, {
      method: 'POST'
    }),
  // シーンを章から外す(端のシーンのみ)
  removeNodeFromGroup: (groupId: string, nodeId: string) =>
    request<{ groups: Group[] }>(`/groups/${groupId}/nodes/${nodeId}`, { method: 'DELETE' }),
  // 章じまいのまとめ(digest)。無ければ digest_events は null
  getGroupDigest: (groupId: string) =>
    request<{ digest_events: EventInput[] | null; digest_stale: number }>(`/groups/${groupId}/digest`),
  // LLM でまとめを生成してそのまま保存する(あとから編集できる)
  generateGroupDigest: (groupId: string, signal?: AbortSignal) =>
    request<Group>(`/groups/${groupId}/digest/generate`, { method: 'POST', signal }),
  // まとめて更新(docs/design/bulk-update.md)。対象を数える / 始める前の状態を保存する /
  // 章のまとめを 1 件作り直す(保存は始めるときに済んでいるので、章ごとの自動保存はしない)
  bulkUpdatePlan: (includeBranches: boolean) =>
    request<BulkUpdatePlan>(`/bulk-update/plan?include_branches=${includeBranches ? 'true' : 'false'}`),
  bulkUpdateStart: () => request<{ snapshot: Snapshot }>('/bulk-update/start', { method: 'POST' }),
  bulkUpdateDigest: (groupId: string, signal?: AbortSignal) =>
    request<Group>(`/groups/${groupId}/digest/generate?snapshot=false`, { method: 'POST', signal }),
  putGroupDigest: (groupId: string, events: EventInput[]) =>
    request<Group>(`/groups/${groupId}/digest`, { method: 'PUT', body: JSON.stringify({ events }) }),
  deleteGroupDigest: (groupId: string) =>
    request<Group>(`/groups/${groupId}/digest`, { method: 'DELETE' }),

  getSettings: () => request<Record<string, string>>('/settings'),
  /** 外部の LLM(MCP)が書き込んだ回数と最後の変更。番号が変わっていたら画面を読み直す(docs/design/mcp.md §9) */
  externalStatus: () => request<ExternalStatus>('/external/status'),
  /** 外部の LLM による直近の変更(理由つき。バックエンドを再起動すると消える) */
  externalChanges: () => request<{ changes: ExternalChange[] }>('/external/changes'),
  /** 外部のクライアントへ登録するときに書く内容 */
  externalSetup: () =>
    request<{ command: string; args: string[]; claude_code: string; json: string; library: { name: string; root: string } }>(
      '/external/setup'
    ),
  /** 埋め込みモデル(記憶・設定資料のベクトル検索)の状態。読み込みは始めない */
  embeddingStatus: () => request<{ state: 'ready' | 'loading' | 'failed' | 'idle'; model: string }>('/embedding/status'),
  putSettings: (values: Record<string, string>) =>
    request<Record<string, string>>('/settings', { method: 'PUT', body: JSON.stringify({ values }) }),

  listPresets: () => request<StylePreset[]>('/presets'),
  upsertPreset: (data: { id?: string; name: string; person: string; tone: string }) =>
    request<StylePreset>('/presets', { method: 'POST', body: JSON.stringify(data) }),
  deletePreset: (presetId: string) => request<unknown>(`/presets/${presetId}`, { method: 'DELETE' }),
  // groupId を渡すとその章のシーンだけ(鑑賞モードのスコープ。島・分岐の章でも読める)
  listRenders: (presetId: string, povChar: string | null, groupId?: string | null) =>
    request<SceneEntry[]>(
      `/renders?preset_id=${encodeURIComponent(presetId)}${
        povChar ? `&pov_char=${encodeURIComponent(povChar)}` : ''
      }${groupId ? `&group_id=${encodeURIComponent(groupId)}` : ''}`
    ),
  // 単一シーンの最新清書(構造モードの清書タブ。分岐・島のシーンも取れる)
  getRender: (nodeId: string, presetId: string, povChar: string | null) =>
    request<{ render: RenderResult | null }>(
      `/renders/${nodeId}?preset_id=${encodeURIComponent(presetId)}${
        povChar ? `&pov_char=${encodeURIComponent(povChar)}` : ''
      }`
    ),
  listProofreadPresets: () => request<Array<{ id: string; name: string; prompt: string }>>('/proofread/presets'),
  suggestSceneMeta: (beat: string, field: 'title' | 'emotional_core') =>
    request<{ value: string }>('/suggest/scene_meta', {
      method: 'POST',
      body: JSON.stringify({ beat, field })
    }),
  /** シーンの経過 / 場所を本文から推測する(保存はしない)。found=false は「本文からは分からない」 */
  suggestSceneSetting: (nodeId: string, field: 'elapsed' | 'location', beat: string) =>
    request<{
      found: boolean
      evidence: string
      label: string | null
      elapsed_unit?: ElapsedUnit | null
      elapsed_count?: number | null
      location?: string | null
    }>(`/nodes/${nodeId}/suggest_setting`, { method: 'POST', body: JSON.stringify({ field, beat }) }),
  // スナップショット(ライブラリ全体のバックアップ。docs/design/snapshots.md)
  listSnapshots: () => request<{ snapshots: Snapshot[] }>('/snapshots'),
  createSnapshot: (label: string) =>
    request<Snapshot>('/snapshots', { method: 'POST', body: JSON.stringify({ label }) }),
  restoreSnapshot: (id: string) =>
    request<{ restored: string }>(`/snapshots/${id}/restore`, { method: 'POST' }),
  deleteSnapshot: (id: string) =>
    request<{ status: string }>(`/snapshots/${id}`, { method: 'DELETE' }),
  // 外部バックアップ(zip 書き出し。docs/design/backup.md)
  getBackupConfig: () => request<BackupConfig>('/backup/config'),
  putBackupConfig: (values: {
    enabled?: boolean
    dir?: string
    keep?: number
    inside?: boolean
  }) =>
    request<BackupConfig>('/backup/config', { method: 'PUT', body: JSON.stringify(values) }),
  suggestedBackupName: () => request<{ name: string }>('/backup/suggested_name'),
  exportBackup: (path: string, includeSnapshots: boolean) =>
    request<BackupResult>('/backup/export', {
      method: 'POST',
      body: JSON.stringify({ path, include_snapshots: includeSnapshots })
    }),
  runAutoBackup: () =>
    request<{ skipped: boolean; path?: string; removed?: string[] } & Partial<BackupResult>>(
      '/backup/auto?force=true',
      { method: 'POST' }
    ),
  inspectBackup: (path: string) =>
    request<BackupInfo>('/backup/inspect', { method: 'POST', body: JSON.stringify({ path }) }),
  restoreBackup: (path: string, destRoot: string) =>
    request<{ root: string; extracted: number }>('/backup/restore', {
      method: 'POST',
      body: JSON.stringify({ path, dest_root: destRoot })
    }),
  debugPrompts: () =>
    request<
      Array<{
        id: number
        time: string
        label: string
        messages: Array<{ role: string; content: string }>
        temperature: number
        max_tokens: number
        response: string | null
        finish_reason: string | null
        usage: { prompt_tokens?: number; completion_tokens?: number } | null
        error: string | null
      }>
    >('/debug/prompts'),
  getGenerationPrompt: () =>
    request<{ default: string; rules: string; current: string }>('/generation_prompt'),
  /** 画像生成の英語プロンプトを書かせる指示の既定と、機械的に付く接尾辞(設定画面の「画像生成プロンプト」) */
  getImagePrompts: () =>
    request<{ keys: Record<string, string>; defaults: Record<string, string>; fixed: Record<string, string> }>('/image_prompts'),
  /** 設定では変えられず、システムプロンプトに必ず付く部分(設定画面の読み取り専用表示用) */
  getFixedPrompts: () =>
    request<{ generation: string; rendering: string; production_execute: string; production_consult: string }>('/prompts/fixed'),

  systemResources: () =>
    request<{
      cpu_usage: number
      ram_used: number
      ram_total: number
      gpu_usage: number | null
      vram_used: number | null
      vram_total: number | null
    }>('/system/resources'),
  listModels: () =>
    request<{
      models: Array<{ name: string; path: string; size: number }>
      current: string
      /** GGUF を探しているフォルダ(設定が空なら既定の models/) */
      models_dir: string
      default_models_dir: string
      models_dir_exists: boolean
    }>('/models'),

  /** 設定の Context Length の横に出す VRAM の目安(バイト)。ctx ごとに 1 件。model を省くと次に起動するモデル */
  vramEstimate: (ctx: readonly number[], model?: string) =>
    request<{
      model: string
      architecture: string
      /** モデルが扱える最大のコンテキスト長(0 = 不明) */
      context_length: number
      estimates: Array<{ ctx: number; weights: number; kv: number; compute: number; total: number }>
      vram_total: number | null
    }>(`/llm/vram_estimate?ctx=${ctx.join(',')}${model ? `&model=${encodeURIComponent(model)}` : ''}`),

  llmStatus: () =>
    request<{
      base_url: string
      healthy: boolean
      /** spawn 済みだがまだ応答しない = モデルの読み込み中(生成の自動ロードを含む) */
      loading: boolean
      spawned: boolean
      model_path: string | null
    }>('/llm/status'),
  llmStart: () => request<{ base_url: string; healthy: boolean }>('/llm/start', { method: 'POST' }),
  llmStop: () => request<{ stopped: boolean }>('/llm/stop', { method: 'POST' }),
  llmLoad: () =>
    request<{ base_url: string; healthy: boolean; model_path: string | null }>('/llm/load', { method: 'POST' }),
  llamaReleases: () => request<{ releases: LlamaRelease[] }>('/llama/releases'),
  llamaServerStatus: () => request<LlamaServerStatus>('/llama/server_status'),
  llamaUninstall: (installDir: string) =>
    request<LlamaServerStatus & { removed_dir: string; freed_bytes: number }>('/llama/uninstall', {
      method: 'POST',
      body: JSON.stringify({ install_dir: installDir })
    }),
  // ---- ComfyUI(画像生成) ----
  comfyStatus: () => request<ComfyStatus>('/comfy/status'),
  comfyStart: () => request<{ base_url: string; healthy: boolean }>('/comfy/start', { method: 'POST' }),
  comfyStop: () => request<{ stopped: boolean }>('/comfy/stop', { method: 'POST' }),
  comfyReleases: () => request<{ releases: ComfyRelease[] }>('/comfy/releases'),
  /** 生成ウインドウで選べるワークフローの組(workflows/variants.json)と、設定の既定の組の id。
   *  check = true なら組ごとに使うモデルと、ComfyUI に見つからないモデルを添える */
  comfyWorkflows: (check = false) =>
    request<{ variants: WorkflowVariant[]; default: string }>(`/comfy/workflows${check ? '?check=true' : ''}`),
  comfyUninstall: () => request<ComfyStatus>('/comfy/uninstall', { method: 'POST' }),

  // ---- TTS(清書の読み上げ。docs/design/voice.md) ----
  ttsStatus: () => request<TtsStatus>('/tts/status'),
  ttsStart: () => request<{ base_url: string; healthy: boolean }>('/tts/start', { method: 'POST' }),
  ttsStop: () => request<{ stopped: boolean }>('/tts/stop', { method: 'POST' }),
  ttsUninstall: () => request<TtsStatus>('/tts/uninstall', { method: 'POST' }),
  ttsClearCache: () => request<{ removed: number; files: number; bytes: number }>('/tts/cache/clear', { method: 'POST' }),
  /** いまのエンジンが使う Hugging Face のモデルの版(docs/design/voice.md §2.3) */
  ttsModels: () => request<TtsModels>('/tts/models'),
  /** 上流の最新の版と、使うファイルが変わったか(ネットワーク) */
  ttsModelsCheck: () => request<{ results: TtsModelCheck[] }>('/tts/models/check', { method: 'POST' }),
  ttsModelRevert: (repo: string) =>
    request<TtsModels & { stopped: boolean }>('/tts/models/revert', { method: 'POST', body: JSON.stringify({ repo }) }),
  ttsModelCleanup: (repo: string) =>
    request<TtsModels & { freed_bytes: number }>('/tts/models/cleanup', { method: 'POST', body: JSON.stringify({ repo }) }),
  /** 読み上げに使う朗読台本。保存が無ければ規則ベースで作り、前の清書の台本から同じ文の行を引き継ぐ */
  voiceScript: (renderId: string) => request<VoiceScript>(`/renders/${encodeURIComponent(renderId)}/voice_script`),
  /** 作者が直した台本を保存する */
  saveVoiceScript: (renderId: string, lines: VoiceLine[]) =>
    request<VoiceScript>(`/renders/${encodeURIComponent(renderId)}/voice_script`, {
      method: 'PUT',
      body: JSON.stringify({ lines })
    }),
  /** 清書から規則ベースで作り直して保存する(話者・感情・手直しを捨てる) */
  resetVoiceScript: (renderId: string) =>
    request<VoiceScript>(`/renders/${encodeURIComponent(renderId)}/voice_script/reset`, { method: 'POST' }),
  /** LLM で台詞の話者と各行の感情を付けて保存する(手で直した行には触らない)。lines は画面の直しかけ */
  annotateVoiceScript: (renderId: string, lines: VoiceLine[] | null, signal?: AbortSignal) =>
    request<VoiceScript>(`/renders/${encodeURIComponent(renderId)}/voice_script/annotate`, {
      method: 'POST',
      body: JSON.stringify({ lines }),
      signal
    }),

  /** ComfyUI で参照画像を生成し、候補として保存する(ストックにもキャラにも入れない。採用は addMedia)。
   *  使ったプロンプト・追加指示・seed はキャラの保存状態に 1 セットで書かれ、戻り値にも入る。
   *  数十秒〜。初回はモデル読み込みで更に待つ。seed 省略でランダム */
  characterRefImageGenerate: (
    id: string,
    prompt: string,
    instructions: string | null,
    seed: number | null,
    workflow: string | null,
    signal?: AbortSignal
  ) =>
    request<GeneratedImage>(`/characters/${id}/ref_image/generate`, {
      method: 'POST',
      body: JSON.stringify({ prompt, instructions, seed, workflow }),
      signal
    }),
  /** ComfyUI で場所の画像(人物なしの横長の全景)を生成し、候補として保存する(採用は addMedia)。
   *  使ったプロンプト・追加指示・seed は場所の保存状態に 1 セットで書かれ、戻り値にも入る */
  placeImageGenerate: (
    id: string,
    prompt: string,
    instructions: string | null,
    seed: number | null,
    workflow: string | null,
    signal?: AbortSignal
  ) =>
    request<GeneratedImage>(`/places/${id}/image/generate`, {
      method: 'POST',
      body: JSON.stringify({ prompt, instructions, seed, workflow }),
      signal
    }),
  /** ComfyUI で場面の挿絵を生成し、候補として保存する(ストックにも挿絵にも入れない。採用は addMedia)。
   *  使ったプロンプト・追加指示・seed・参照キャラはシーンの保存状態に 1 セットで書かれ、戻り値にも入る */
  nodeImageGenerate: (
    nodeId: string,
    prompt: string,
    charIds: string[],
    instructions: string | null,
    seed: number | null,
    workflow: string | null,
    signal?: AbortSignal
  ) =>
    request<GeneratedImage>(`/nodes/${nodeId}/image/generate`, {
      method: 'POST',
      body: JSON.stringify({ prompt, char_ids: charIds, instructions, seed, workflow }),
      signal
    }),
  /** できた画像を指示どおりに加工し(鉛筆画にする など)、候補として保存する(採用は addMedia)。
   *  指示は日本語のまま渡す。生成ウインドウの保存状態には書かない */
  imageEffect: (
    ownerType: MediaItem['owner_type'],
    ownerId: string,
    sourcePath: string,
    prompt: string,
    seed: number | null,
    workflow: string | null,
    signal?: AbortSignal
  ) =>
    request<GeneratedImage>('/images/effect', {
      method: 'POST',
      body: JSON.stringify({ owner_type: ownerType, owner_id: ownerId, source_path: sourcePath, prompt, seed, workflow }),
      signal
    }),
  // signal はキュー(tasks.ts)からの中止用
  extractEvents: (nodeId: string, signal?: AbortSignal) =>
    request<{ events: StoryEvent[]; validation: string[] }>(`/nodes/${nodeId}/extract_events`, {
      method: 'POST',
      signal
    })
}

export interface ProofreadStreamEvent {
  delta?: string
  done?: boolean
  value?: string
  error?: string
}

export async function proofreadStream(
  body: { text: string; preset_id: string; context_before: string; context_after: string },
  onEvent: (data: ProofreadStreamEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  return postSse('/proofread/stream', body, onEvent, signal)
}

export interface ReextractStreamEvent {
  stage?: 'start' | 'node' | 'done'
  index?: number
  total?: number
  title?: string
  node_id?: string
  failed?: Array<{ node_id: string; title: string; error: string }>
  /** only_stale のときだけ。待っている間に本文やイベントが変わって、書かなかったシーン */
  skipped?: Array<{ node_id: string; title: string; reason: string }>
}

/** 選択した複数シーンのイベントを抽出し直す(親から順に逐次、SSE) */
export async function reextractNodesStream(
  // only_stale: イベントが古い・未作成のシーンだけを、検証してから書く(制作の後追い・まとめて更新)
  // snapshot: false で、呼ぶたびの自動保存を積まない(まとめて更新は始める前に 1 回保存している)
  body: { node_ids: string[]; include_downstream?: boolean; only_stale?: boolean; snapshot?: boolean },
  onEvent: (data: ReextractStreamEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  return reextractStream('/nodes/reextract', body, onEvent, signal)
}

async function reextractStream(
  path: string,
  body: unknown,
  onEvent: (data: ReextractStreamEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  return postSse(path, body, onEvent, signal)
}

export interface RenderStreamEvent {
  stage?: 'start'
  total?: number // 清書するシーン数(最初に一度だけ来る)
  scene_start?: string
  title?: string | null
  delta?: string
  scene_done?: string
  render?: import('./types').RenderResult
  done?: boolean
  error?: string
}

/** 清書が 1 シーン書き上がったことを知らせる購読口(戻り値を呼ぶと解除)。
 *
 * 清書はモードをまたいで残るタスクキュー(tasks.ts)で走るので、**走らせた画面と
 * 読んでいる画面が違うことがある**(構造モードで一括清書 → 鑑賞モードへ移動、など)。
 * 誰が走らせても届くよう、HTTP の窓口である renderStream から配る。
 */
type RenderSavedListener = (nodeId: string) => void

const renderSavedListeners = new Set<RenderSavedListener>()

export function onRenderSaved(listener: RenderSavedListener): () => void {
  renderSavedListeners.add(listener)
  return () => {
    renderSavedListeners.delete(listener)
  }
}

function emitRenderSaved(nodeId: string): void {
  for (const listener of [...renderSavedListeners]) {
    try {
      listener(nodeId)
    } catch {
      // 購読側の失敗で清書のストリームを止めない
    }
  }
}

/** 例外を画面に出す文にする(先頭の「Error: 」を外す) */
export function errorText(error: unknown): string {
  return String(error).replace(/^Error:\s*/, '')
}

export function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError'
}

export function assetUrl(path: string | null | undefined): string | null {
  if (!path || !baseUrl) return null
  return `${baseUrl}/assets/${encodeURIComponent(path)}`
}

// ---- llama.cpp インストール ----------------------------------------

export interface LlamaReleaseVariant {
  key: string
  label: string
  family: 'cuda' | 'cpu' | 'vulkan' | 'hip' | 'sycl' | 'other'
  /** CUDA のメジャーバージョン("13" など)。CUDA 以外は null */
  cuda_version: string | null
  asset_name: string
  asset_url: string
  size_bytes: number
  cudart_name: string | null
  cudart_url: string | null
  cudart_size_bytes: number | null
}

export interface LlamaRelease {
  tag: string
  name: string
  published_at: string | null
  html_url: string
  variants: LlamaReleaseVariant[]
}

export interface LlamaServerInstall {
  build: string | null
  dir: string
  path: string
  /** runtime/ 配下に自動インストールしたもの = アプリから削除してよい */
  removable: boolean
  /** フォルダの占有サイズ。/llama/server_status からのみ付く */
  size_bytes?: number
  /** CUDA ビルドか。以下 2 つは /llama/server_status からのみ付く */
  is_cuda?: boolean
  /** CUDA ランタイム DLL が同居しているか(無い場合はシステム側の CUDA 頼り) */
  has_cudart?: boolean
  cuda_version?: string | null
}

export interface LlamaServerStatus {
  installed: boolean
  build: string | null
  path: string | null
  install_dir: string | null
  runtime_dir: string
  installs: LlamaServerInstall[]
  total_size_bytes: number
  /** PATH 上に見つかった CUDA ランタイムのメジャーバージョン(["13"] など) */
  system_cudart: string[]
}

export type LlamaInstallProgress =
  | { phase: 'download'; file_label: string; received: number; total: number | null; percent: number | null }
  | { phase: 'extract'; file_label: string }
  | { phase: 'done'; build: string | null; path: string }
  | { phase: 'error'; message: string }

export interface LlamaInstallOptions {
  /** CUDA ランタイム DLL を本体と一緒に落とすか(既定 true) */
  includeCudart?: boolean
  /** 本体は落とさず、既存インストールに CUDA ランタイム DLL だけ足す */
  cudartOnly?: boolean
}

/** llama.cpp のインストールを開始し、進捗イベントを逐次受け取る。abort でキャンセル。 */
export async function llamaInstallStream(
  variant: LlamaReleaseVariant,
  onProgress: (p: LlamaInstallProgress) => void,
  signal?: AbortSignal,
  options: LlamaInstallOptions = {}
): Promise<void> {
  await installStream(
    '/llama/install',
    { variant, include_cudart: options.includeCudart ?? true, cudart_only: options.cudartOnly ?? false },
    onProgress,
    signal
  )
}

// ---- ComfyUI(画像生成) ----------------------------------------------

export interface ComfyReleaseVariant {
  key: string
  backend: string
  label: string
  asset_name: string
  asset_url: string
  size_bytes: number
}

export interface ComfyRelease {
  tag: string
  name: string
  published_at: string | null
  html_url: string
  variants: ComfyReleaseVariant[]
}

/** 生成した画像の候補。assets に保存済みだが、ストックにも現在の画像にも入っていない。
 *  「決定」で addMedia(path, select, セット) に渡す。決定しなければ gc_assets が回収する */
export interface GeneratedImage {
  image_path: string
  /** 使った seed。同じ seed + 同じプロンプトで同じ絵になる */
  seed: number
  /** 生成に使ったセット(欄をあとで手直ししても、ストックに入るのはこちら) */
  prompt: string
  instructions: string | null
  ref_chars: string[] | null
  /** 使ったワークフローの組(variants.json の id) */
  workflow: string
  /** 加工した画像のときだけ: 元の画像(prompt は加工の指示) */
  source_path?: string | null
}

/** 生成ウインドウで選べるワークフローの組(workflows/variants.json) */
export interface WorkflowVariant {
  id: string
  label: string
  /** できた画像の加工に使える組か(variants.json の effect) */
  effect: boolean
  /** 使うモデルファイル(check = true のときだけ。name が空 = variants.json に書かれていない) */
  models?: WorkflowModel[]
  /** ComfyUI のモデルフォルダに見つからないモデル(check = true のときだけ。null = ComfyUI が止まっていて確かめられない) */
  missing?: WorkflowModel[] | null
}

export interface WorkflowModel {
  /** テンプレートの {{key}}(checkpoint / unet / clip / vae / lora …) */
  key: string
  /** ComfyUI のモデルフォルダ(checkpoints / diffusion_models / text_encoders / vae / loras) */
  folder: string
  name: string
}

/** 場面プロンプト生成の冒頭で届く情報(どのキャラが image1.. になるか) */
export interface SceneImagePromptMeta {
  suffix: string
  /** 参照画像として渡すキャラ(image1.. のラベル順) */
  refs: Array<{ char_id: string; name: string; label: string }>
  /** cast 全員と参照画像の有無 */
  cast: Array<{ char_id: string; name: string; has_ref: boolean }>
}

/** 画像プロンプト生成の SSE イベント({meta} → {delta}… → {done, prompt} / {error}) */
export interface ImagePromptStreamEvent<M = { suffix: string }> {
  meta?: M
  delta?: string
  done?: boolean
  prompt?: string
  error?: string
}

/** POST して SSE(`data: {...}` 行)を逐次 onEvent に渡す共通部。abort で中断。
 * body が undefined なら本文なしで送る。onEvent が Promise を返すときはそれを待ってから次へ進む */
async function postSse<E>(
  path: string,
  body: unknown,
  onEvent: (e: E) => void | Promise<void>,
  signal?: AbortSignal
): Promise<void> {
  if (!baseUrl) throw new Error('backend not ready')
  const res = await fetch(`${baseUrl}${path}`, {
    method: 'POST',
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal
  })
  if (!res.ok || !res.body) throw new Error(`${res.status} ${path}: ${await res.text()}`)
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      const parts = buffer.split('\n\n')
      buffer = parts.pop() ?? ''
      for (const part of parts) {
        const line = part.trim()
        if (!line.startsWith('data: ')) continue
        const result = onEvent(JSON.parse(line.slice(6)) as E)
        if (result) await result
      }
    }
  } finally {
    // 中断時もストリームを閉じて、接続とリーダーのロックを残さない
    void reader.cancel().catch(() => undefined)
  }
}

/** 外見・プロフィール(+ 追加指示)から参照画像の英語プロンプトをストリーミングで作る。保存はしない */
export function characterRefImagePromptStream(
  id: string,
  instructions: string | null,
  onEvent: (e: ImagePromptStreamEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  return postSse(`/characters/${id}/ref_image/prompt`, { instructions }, onEvent, signal)
}

/** 場所の説明・雰囲気(+ 追加指示)から場所の画像の英語プロンプトをストリーミングで作る。保存はしない */
export function placeImagePromptStream(
  id: string,
  instructions: string | null,
  onEvent: (e: ImagePromptStreamEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  return postSse(`/places/${id}/image/prompt`, { instructions }, onEvent, signal)
}

/** ビート・場所・cast(+ 追加指示)から場面の英語プロンプトをストリーミングで作る。保存はしない。
 *  charIds 省略(null)で参照画像のあるキャラを自動選択 */
export function nodeImagePromptStream(
  nodeId: string,
  charIds: string[] | null,
  instructions: string | null,
  onEvent: (e: ImagePromptStreamEvent<SceneImagePromptMeta>) => void,
  signal?: AbortSignal
): Promise<void> {
  return postSse(`/nodes/${nodeId}/image/prompt`, { char_ids: charIds, instructions }, onEvent, signal)
}

export interface ComfyStatus {
  base_url: string
  healthy: boolean
  /** spawn 済みだがまだ応答しない = 起動中 */
  loading: boolean
  spawned: boolean
  /** 実際に使うモデルフォルダ(設定が空なら既定。既定も無ければ '' = 同梱の models/) */
  models_dir: string
  default_models_dir: string
  installed: boolean
  install: { dir: string; root: string; python: string; main: string; version: string | null; backend: string | null } | null
  install_dir: string
  runtime_dir: string
  size_bytes: number
}

// ---- TTS(清書の読み上げ) --------------------------------------------

/** 朗読台本の 1 行(docs/design/voice.md §4.2)。エンジンに依存しない形 */
export interface VoiceLine {
  speaker: string
  kind: 'narration' | 'dialogue'
  text: string
  /** 清書から切り出したときの文(text を直しても変わらない。作り直した清書への引き継ぎに使う) */
  source_text?: string
  emotion: string
  intensity: number
  pause_after_ms: number
  edited: boolean
  /** この行を読む声を名指しする(チャットの相談相手の声)。無ければ話者から決まる */
  profile_id?: string | null
  /** 効果音の行(言葉ではなく音として鳴らす。gasp = 息を呑む音)。鳴らせないエンジンでは間になる */
  effect?: string
  /** 清書の本文のどこにあたるか [開始, 終了)。鑑賞モードの強調とページ送りに使う。見つからなければ null */
  span?: [number, number] | null
}

export interface VoiceScript {
  render_id: string
  lines: VoiceLine[]
  /** 'llm' = 話者・感情を LLM で付けた / 'rule' = 規則ベースのまま */
  source: 'rule' | 'llm'
  /** 保存済みか(false = 規則ベースで作っただけ) */
  saved: boolean
  /** 前の清書の台本から引き継いだ行数 */
  carried: number
}

/** 台本の感情タグ(backend/tts.py の EMOTIONS と同じ並び)と画面の呼び名 */
export const VOICE_EMOTIONS: Array<{ id: string; label: string }> = [
  { id: 'neutral', label: 'ふつう' },
  { id: 'joy', label: '喜び' },
  { id: 'sad', label: '悲しみ' },
  { id: 'anger', label: '怒り' },
  { id: 'fear', label: 'おびえ' },
  { id: 'surprise', label: '驚き' },
  { id: 'whisper', label: 'ささやき' },
  { id: 'shout', label: '叫び' },
  { id: 'laugh', label: '笑い' },
  { id: 'cry', label: '泣き' }
]

export interface TtsStatus {
  engine: { id: string; label: string; description: string | null; voice_modes: string[] }
  engines: Array<{ id: string; label: string }>
  base_url: string
  healthy: boolean
  /** spawn 済みだがまだ応答しない = 起動中(初回はモデル取得で数分) */
  loading: boolean
  spawned: boolean
  /** 応答しているが自分で起動していない = 外部で起動済み(止めない) */
  external: boolean
  installed: boolean
  /** フォルダはあるが最後まで入らなかった(やり直しが要る) */
  incomplete: boolean
  install: { engine: string; repo: string; ref: string | null; commit: string | null; installed_at: string } | null
  install_dir: string
  /** サーバー本体を持つエンジンの ID(置き場の設定キー tts_server_dir_<これ>)。別のエンジンと共用しなければ engine.id と同じ */
  server_engine: string
  /** 既定の置き場(runtime/tts/<engine>/) */
  default_install_dir: string
  /** 設定 tts_server_dir_<engine> で外の場所を指している(アプリからは消さない) */
  install_external: boolean
  /** 外の置き場に中身があるので、そこへは入れ直せない */
  install_blocked: boolean
  runtime_dir: string
  size_bytes: number
  models_dir: string
  default_models_dir: string
  cache: { files: number; bytes: number }
}

export type TtsInstallProgress =
  | { phase: 'step'; label: string }
  | { phase: 'log'; line: string }
  | { phase: 'done'; path: string; seconds: number }
  | { phase: 'error'; message: string }

export interface TtsModel {
  repo: string
  label: string
  revision: string
  default_revision: string
  /** その版の使うファイルが手元にそろっているか */
  cached: boolean
  previous: string | null
  previous_cached: boolean
  /** 同じモデルを使うほかのエンジン(版はリポジトリごとなので、変えると一緒に変わる) */
  shared_with: string[]
  /** どのエンジンも使わない版と、途中で切れた取得の残りの大きさ */
  unused_bytes: number
}

export interface TtsModels {
  engine: string
  models: TtsModel[]
  cache_dir: string
  /** 取得中のリポジトリ */
  busy: string[]
}

export interface TtsModelCheck {
  repo: string
  current: string
  /** latest = 最新 / same_files = 新しい版はあるが使うファイルは同じ / changed = 使うファイルが変わった */
  state: 'latest' | 'same_files' | 'changed' | 'error'
  message?: string
  latest?: string
  latest_date?: string
  commits?: { id: string; title: string; date: string }[]
  more_commits?: number
  current_unknown?: boolean
  changed_files?: string[]
  download_bytes?: number
}

export type TtsModelUpdateProgress =
  | { phase: 'step'; label: string }
  | { phase: 'progress'; bytes: number; total: number }
  | { phase: 'done'; revision: string; previous: string; seconds: number }
  | { phase: 'error'; message: string }

/** モデルの新しい版を取得し、終わったら切り替える。abort で中止(版は切り替えない) */
export function ttsModelUpdateStream(
  body: { repo: string; revision: string; changed_files: string[]; download_bytes: number },
  onProgress: (p: TtsModelUpdateProgress) => void,
  signal?: AbortSignal
): Promise<void> {
  return postSse('/tts/models/update', body, onProgress, signal)
}

/** TTS サーバーのインストール(git clone + uv sync)。進捗を逐次受け取る。abort でキャンセル */
export function ttsInstallStream(onProgress: (p: TtsInstallProgress) => void, signal?: AbortSignal): Promise<void> {
  return postSse('/tts/install', {}, onProgress, signal)
}

/** 読み上げの声(docs/design/voice.md §5) */
export interface VoiceProfile {
  id: string
  name: string
  /** 声の説明(ボイスデザイン) */
  caption: string | null
  /** 参照音声(ライブラリの assets/voices 内のファイル名) */
  ref_paths: string[]
  /** false = 参照音声を登録したまま使わない(説明と seed だけで声を作る) */
  ref_enabled: boolean
  /** null = 既定の seed */
  seed: number | null
  preset: string | null
  /** この声だけ /v1/audio/speech に重ねるパラメータ */
  params: Record<string, unknown> | null
  created_at: string
  updated_at: string
}

export interface VoiceProfileList {
  profiles: VoiceProfile[]
  /** 語り手の声(null = 未設定) */
  narrator_profile_id: string | null
  /** 相談チャットの声(null = 語り手の声) */
  chat_profile_id: string | null
  /** キャラ ID → 声 ID(声を割り当てたキャラだけ) */
  assignments: Record<string, string>
}

export type VoiceProfilePatch = Partial<Pick<VoiceProfile, 'name' | 'caption' | 'seed' | 'preset' | 'params' | 'ref_paths' | 'ref_enabled'>>

/** 声を書き換える API の結果をそのまま返しつつ、声の一覧を持つ画面へ知らせる */
const voicesWritten = <T>(result: T): T => {
  notifyVoicesChanged()
  return result
}

export const voiceApi = {
  list: () => request<VoiceProfileList>('/voice_profiles'),
  create: (data: VoiceProfilePatch) =>
    request<VoiceProfile>('/voice_profiles', { method: 'POST', body: JSON.stringify(data) }).then(voicesWritten),
  update: (id: string, data: VoiceProfilePatch) =>
    request<VoiceProfile>(`/voice_profiles/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(data) }).then(voicesWritten),
  remove: (id: string) =>
    request<{ status: string }>(`/voice_profiles/${encodeURIComponent(id)}`, { method: 'DELETE' }).then(voicesWritten),
  /** チャットの返答(の一部)を読み上げの行にする(Markdown を外し、会話の種類で声を割り当てる) */
  chatLines: (text: string, charId: string | null, mode: 'interview' | 'roleplay' | null, signal?: AbortSignal) =>
    request<{ lines: VoiceLine[] }>('/tts/chat_lines', {
      method: 'POST',
      body: JSON.stringify({ text, char_id: charId, mode }),
      signal
    }),
  /** いまの声で試し読みした文を、同じ条件で合成し直してその声の参照音声にする(声色を固定する) */
  refFromSample: (id: string, text: string, kind: 'narration' | 'dialogue') =>
    request<VoiceProfile>(`/voice_profiles/${encodeURIComponent(id)}/refs/from_sample`, {
      method: 'POST',
      body: JSON.stringify({ text, kind })
    }).then(voicesWritten),
  /** キャラの資料から声の説明の下書きを LLM で作る(保存はしない) */
  draftCaption: (charId: string, signal?: AbortSignal) =>
    request<{ caption: string }>(`/characters/${encodeURIComponent(charId)}/voice_caption`, { method: 'POST', signal }),
  /** 書きかけの声の説明を、TTS に渡す形に LLM で整える(保存はしない) */
  polishCaption: (text: string, signal?: AbortSignal) =>
    request<{ caption: string }>('/voice_caption/polish', { method: 'POST', body: JSON.stringify({ text }), signal })
}

/** 失敗した応答の本文から FastAPI の detail を取り出す(JSON でなければ本文のまま) */
async function errorDetail(res: Response): Promise<string> {
  const body = await res.text()
  try {
    return (JSON.parse(body) as { detail?: string }).detail ?? body
  } catch {
    return body
  }
}

/** 参照音声を取り込んで声の末尾に足す */
export async function uploadVoiceRef(profileId: string, file: File): Promise<VoiceProfile> {
  if (!baseUrl) throw new Error('backend not ready')
  const form = new FormData()
  form.append('file', file)
  const res = await fetch(`${baseUrl}/voice_profiles/${encodeURIComponent(profileId)}/refs`, { method: 'POST', body: form })
  if (!res.ok) throw new Error(await errorDetail(res))
  return voicesWritten((await res.json()) as VoiceProfile)
}

export function voiceFileUrl(name: string): string | null {
  return baseUrl ? `${baseUrl}/voices/${encodeURIComponent(name)}` : null
}

/** 台本の 1 行を合成して音声(Blob)を返す。TTS サーバーが止まっていれば起動する。
 *  profileId を渡すとその声で読む(声の試し読み)。省略時は話者から決まる。
 *  エンジンが鳴らせない効果音の行は null(鳴らさずに間だけ置く) */
export async function ttsSpeak(line: VoiceLine, signal?: AbortSignal, profileId?: string): Promise<Blob | null> {
  if (!baseUrl) throw new Error('backend not ready')
  const res = await fetch(`${baseUrl}/tts/speak`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      text: line.text,
      kind: line.kind,
      speaker: line.speaker,
      emotion: line.emotion,
      intensity: line.intensity,
      profile_id: profileId ?? line.profile_id ?? null,
      effect: line.effect ?? null
    }),
    signal
  })
  if (!res.ok) throw new Error(await errorDetail(res))
  if (res.status === 204) return null
  return res.blob()
}

/** ComfyUI(portable 版)のインストールを開始し、進捗イベントを逐次受け取る。abort でキャンセル。 */
export async function comfyInstallStream(
  variant: ComfyReleaseVariant,
  onProgress: (p: LlamaInstallProgress) => void,
  signal?: AbortSignal
): Promise<void> {
  await installStream('/comfy/install', { variant }, onProgress, signal)
}

/** インストール系 SSE(`data: {...}` 行)を読み、進捗を逐次渡す共通部 */
async function installStream(
  path: string,
  body: unknown,
  onProgress: (p: LlamaInstallProgress) => void,
  signal?: AbortSignal
): Promise<void> {
  return postSse(path, body, onProgress, signal)
}

const VIDEO_EXTS = ['.mp4', '.webm']

/** 添付アセットが動画かどうか(拡張子で判定) */
export function isVideoAsset(path: string | null | undefined): boolean {
  if (!path) return false
  const lower = path.toLowerCase()
  return VIDEO_EXTS.some((ext) => lower.endsWith(ext))
}

export async function uploadAsset(file: File): Promise<{ path: string }> {
  if (!baseUrl) throw new Error('backend not ready')
  const form = new FormData()
  form.append('file', file)
  const res = await fetch(`${baseUrl}/assets/upload`, { method: 'POST', body: form })
  if (!res.ok) throw new Error(`${res.status} /assets/upload: ${await res.text()}`)
  return res.json() as Promise<{ path: string }>
}

export async function renderStream(
  body: {
    preset_id: string
    pov_char: string | null
    from_node?: string | null
    mode?: 'single' | 'to_end'
    node_ids?: string[] // 構造モードの一括清書(指定するとこのシーンだけが対象)
    skip_existing?: boolean // 清書済み(stale でない)シーンを飛ばす
    target_chars?: number | null // 1 シーンあたりの目安の字数(0 / 未指定でおまかせ)
  },
  onEvent: (data: RenderStreamEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  return postSse<RenderStreamEvent>(
    '/render',
    body,
    (data) => {
      onEvent(data)
      // 保存が済んだシーンは、走らせた画面以外にも知らせる(鑑賞モードの読み直し)
      if (data.scene_done) emitRenderSaved(data.scene_done)
    },
    signal
  )
}

export interface ChatSummary {
  id: string
  anchor_node: string | null
  anchor_title: string | null
  scope: string
  char_id: string | null
  char_name: string | null
  mode: string | null
  /** キャラ同士の会話室(mode='room')の参加者。それ以外は null */
  participants: string[] | null
  participant_names: string[] | null
  title: string | null // null なら snippet を見出しに使う
  snippet: string
  updated_at: string
}

export interface ChatRecord {
  id: string
  anchor_node: string | null
  scope: string
  char_id: string | null
  mode: string | null
  participants: string[] | null
  messages: Array<Record<string, unknown>>
}

/** 1 回の生成の統計(llama-server の timings / usage 由来)。
 *  チャットの返事と清書で共用する。steps はツールループのあるチャットのみ */
export interface ChatStats {
  tokens: number
  elapsed_sec: number | null
  tokens_per_sec: number | null
  finish_reason: string | null
  steps?: number
  /** 書いたモデル(llama-server の --alias = GGUF の stem)。列追加以前の記録には無い */
  model?: string | null
}

export interface ChatStreamEvent {
  chat_id?: string
  stage?: string
  delta?: string
  stats?: ChatStats | null
  tool_call?: { name: string; args: Record<string, unknown> }
  tool_result?: { name: string; is_error: boolean }
  answer?: string
  error?: string
  // ---- キャラ同士の会話室(/chat/room/send)だけが使う ----
  /** いま話しているキャラ。turn 付きのイベントが発言の始まり */
  speaker?: string
  turn?: number
  /** 発言 1 つの確定。index は保存済み履歴での位置 */
  utterance?: { speaker: string; text: string; stats: ChatStats | null; index: number }
  done?: boolean
}

export const chatApi = {
  list: () => request<ChatSummary[]>('/chats'),
  get: (chatId: string) => request<ChatRecord>(`/chats/${chatId}`),
  delete: (chatId: string) => request<unknown>(`/chats/${chatId}`, { method: 'DELETE' }),
  // 会話名の変更(空文字で既定の見出しに戻る)
  rename: (chatId: string, title: string) =>
    request<ChatRecord>(`/chats/${chatId}`, { method: 'PATCH', body: JSON.stringify({ title }) }),
  // 1 往復の削除。keepUser=true なら返事だけ消して発言を残す
  deleteTurn: (chatId: string, index: number, keepUser: boolean) =>
    request<ChatRecord>(`/chats/${chatId}/turn/${index}?keep_user=${keepUser}`, { method: 'DELETE' }),
  // 履歴の 1 件だけを削除(会話室の発言 / 演出指示。往復の区切りが無いので 1 件単位)
  deleteMessage: (chatId: string, index: number) =>
    request<ChatRecord>(`/chats/${chatId}/message/${index}`, { method: 'DELETE' }),
  /** 作者の発言 1 件の本文を書き換える(返事はそのまま。作り直しは再生成で別に) */
  updateMessage: (chatId: string, index: number, content: string) =>
    request<ChatRecord>(`/chats/${chatId}/message/${index}`, {
      method: 'PATCH',
      body: JSON.stringify({ content })
    }),
  /** 履歴をその位置まで複製した新しい会話を作る(元の会話は残る)。
   *  wholeTurn は index の往復の終わり(返事・ツール行)まで含めるとき */
  branch: (chatId: string, index: number, wholeTurn: boolean) =>
    request<ChatRecord>(`/chats/${chatId}/branch`, {
      method: 'POST',
      body: JSON.stringify({ index, whole_turn: wholeTurn })
    }),
  // 内容ベースの候補(相談は質問、キャラとの会話は質問か台詞・行動、会話室は演出の指示)。
  // 設定オフ・LLM 未起動・生成失敗はすべて空配列で返る
  suggestQuestions: (body: { chat_id: string | null; anchor_node: string | null; scope: string }) =>
    request<{ questions: string[] }>('/chat/suggest_questions', {
      method: 'POST',
      body: JSON.stringify(body)
    }),
  // コンテキスト使用量(会話トークン / ctx_size)。estimated は概算フォールバック
  tokenUsage: (body: {
    chat_id: string | null
    anchor_node: string | null
    scope: string
    char_id?: string | null
    mode?: string
    participants?: string[] | null // 会話室の新規チャット
  }) =>
    request<{ token_count: number; ctx_size: number; estimated: boolean }>('/chat/token_usage', {
      method: 'POST',
      body: JSON.stringify(body)
    })
}

export function chatSendStream(
  body: {
    chat_id: string | null
    anchor_node: string | null
    scope: string
    message: string
    char_id?: string | null // 設定時は「キャラクターと話す」モード
    mode?: string // interview | roleplay
    replace_from?: number | null // 巻き戻し: この位置まで履歴を捨ててから送る(いまの UI では未使用)
    replace_turn?: number | null // 再生成: この発言の返事だけ作り直す(以降は残る)
  },
  onEvent: (data: ChatStreamEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  return chatSse('/chat/send', body, onEvent, signal)
}

/** キャラ同士の会話室(docs/design/chat.md §8)。作者は参加せず演出の指示だけ出し、
 *  speaker を指名しなければ前の話者の次から turns 人ぶん続けて話させる */
export function roomSendStream(
  body: {
    chat_id: string | null
    anchor_node: string | null
    participants: string[] | null
    instruction: string | null
    speaker: string | null
    turns: number
    replace_from?: number | null // 演出指示の編集・作り直し: この位置まで履歴を巻き戻す
  },
  onEvent: (data: ChatStreamEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  return chatSse('/chat/room/send', body, onEvent, signal)
}

async function chatSse<T = ChatStreamEvent>(
  path: string,
  body: unknown,
  onEvent: (data: T) => void | Promise<void>,
  signal?: AbortSignal
): Promise<void> {
  return postSse<T>(path, body, onEvent, signal)
}

export interface ProductionPolicy {
  allowed_ids: string[] | null
  protected_ids: string[]
  group_id: string | null
}

interface ProductionOperationBase {
  title: string | null
  reason: string
}

export type ProductionOperation = ProductionOperationBase & ({
  connection?: { mode: 'scene' | 'branch'; old_parent_id: string | null; parent_id: string;
    old_parent_title: string | null; parent_title: string | null; affected_ids: string[] }
  action: 'insert_scene' | 'branch_scene' | 'update_scene' | 'delete_scene' | 'reconnect_scene'
  node_id: string
  /** 確定した後のシーン(削除以外)。制作チャットで、確定した本文を折りたたんで見せるのに使う */
  scene?: { id: string; title: string | null; beat: string | null; cast: string[]; location: string | null }
  /** 追加のときに LLM が指定しなかった経過・場所を、本文から推測して入れた分(根拠付き) */
  inferred?: { elapsed?: { label: string | null; evidence: string }; location?: { label: string | null; evidence: string } }
} | {
  action: 'create_character' | 'update_character' | 'delete_character' | 'create_place' | 'update_place' | 'delete_place' | 'create_setting_document' | 'update_setting_document' | 'create_chapter' | 'rename_chapter' | 'add_scenes_to_chapter' | 'remove_scenes_from_chapter' | 'delete_chapter'
  entity_type: 'character' | 'place' | 'setting_document' | 'chapter'
  entity_id: string
  before: Record<string, string | null> | null
  after: Record<string, string | null> | null
  node_id?: never
  connection?: never
})

export interface ProductionInstruction {
  selected_nodes?: ProductionSelectedNode[]
  view?: ProductionView
  created_at?: string
  role: string
  content: string
  instruction: { id: string; status: 'accepted' | 'reflected' | 'unapplied'; run_id: string }
}

export interface ProductionMemory {
  /** 作業メモを制作に使うか(作品ごとの設定 production_memory_enabled。既定はオフ) */
  enabled?: boolean
  reviewed_at?: string | null
  review_error?: string | null
  needs_review?: boolean
  revision: number
  content: string
  reason: string
  source: string
  created_at: string | null
  checkpoint?: { request: string; status: string; report: string; updated_at: string; changes: ProductionOperation[] } | null
}

export interface ProductionEvent {
  timestamp?: string
  preview?: { node_id: string | null; beat: string } | null
  usage?: { token_count: number; ctx_size: number; estimated: boolean }
  memory?: ProductionMemory
  manual_edit_ready?: boolean
  run_id?: string
  accepting_instructions?: boolean
  instruction?: ProductionInstruction
  chat_id?: string
  delta?: string
  response_end?: boolean
  stage?: string
  active_node?: string | null
  active_library?: { kind: 'character' | 'place' | 'setting_document'; id: string }
  /** 制作で描いた画像(人物の参照画像・プロフィール画像、場所の画像)が入った。資料を読み直す */
  image_changed?: { kind: 'character' | 'place' | 'scene'; id: string }
  changed?: ProductionOperation
  snapshot?: Snapshot
  error?: string
  tool_error?: string
  /** 記録用。ツール名と対象 ID だけ(本文は含まない) */
  tool_call?: { name: string; target?: string | null }
  step?: ProductionStep
  done?: boolean
  /** done に付く終了理由と要約(実行時のみ)。completed / limit / stalled / empty / truncated */
  outcome?: string
  summary?: string | null
  /** 作業の終わりに付く「元に戻せる」情報(実行で変更があったときだけ) */
  undo?: ProductionUndo
  /** 実行の前に決めた手順(小さい依頼では付かない) */
  plan?: ProductionPlan
  /** undo に添える案内文(履歴の項目の本文) */
  notice?: string
}

export interface ProductionUndo { snapshot_id: string; changes: number; undone: boolean }
export interface ProductionPlan { steps: { summary: string; target_ids: string[] }[]; note: string }

/** 読み取りの手順の記録(制作チャットの時系列に出す)。本文は含まない */
export interface ProductionStep {
  name: string
  label: string
  detail: string
  repeated?: boolean
  error?: string
}

export interface ProductionSelectedNode {
  id: string
  title: string
  /** 章カードは 'chapter'(id は章ID) */
  kind: string | null
}

/** 送信時に作者が見ていた階層(送る形)。chapter_id が null なら作品全体。構造モード以外では送らない */
export interface ProductionViewRequest { chapter_id: string | null }
/** 発言に保存された階層 */
export type ProductionView = { level: 'work' } | { level: 'chapter'; chapter_id: string; title: string }

export const productionApi = {
  tokenUsage: (body: { chat_id: string | null; message: string; execute: boolean; policy: ProductionPolicy; selected_node_ids?: string[]; view?: ProductionViewRequest | null }) =>
    request<{ token_count: number; ctx_size: number; estimated: boolean }>('/production/token_usage', {
      method: 'POST', body: JSON.stringify(body)
    }),
  memory: () => request<ProductionMemory>('/production/memory'),
  resetMemory: (revision: number) => request<ProductionMemory>(`/production/memory?revision=${revision}`, { method: 'DELETE' }),
  memoryHistory: () => request<ProductionMemory[]>('/production/memory/history'),
  saveMemory: (content: string, revision: number) => request<ProductionMemory>('/production/memory', {
    method: 'PUT', body: JSON.stringify({ content, revision })
  }),
  pause: (run_id: string, paused: boolean) => request<{ paused: boolean }>(
    '/production/pause', { method: 'POST', body: JSON.stringify({ run_id, paused }) }
  ),
  instruct: (run_id: string, instruction_id: string, message: string, selected_node_ids: string[] = [], view: ProductionViewRequest | null = null) => request<ProductionInstruction>(
    '/production/instruction', { method: 'POST', body: JSON.stringify({ run_id, instruction_id, message, selected_node_ids, view }) }
  ),
  list: () => request<ChatSummary[]>('/production/chats'),
  status: () => request<{ active: boolean }>('/production/status'),
  /** 制作の 1 回の作業を作業前のスナップショットへ戻す(ライブラリ全体の復元。成功したらリロードする) */
  undo: (chat_id: string, snapshot_id: string) => request<{ restored: string; chat_id: string }>(
    '/production/undo', { method: 'POST', body: JSON.stringify({ chat_id, snapshot_id }) }
  ),
  /** 直前の応答に合わせた依頼候補(LLM が作る)。設定オフ・未起動・失敗・打ち切りは空配列で generated が false */
  suggest: (chat_id: string, signal?: AbortSignal) => request<{ suggestions: { label: string; text: string; execute: boolean }[]; generated: boolean }>(
    '/production/suggest', { method: 'POST', body: JSON.stringify({ chat_id }), signal }
  ),
  send: (
    body: { chat_id: string | null; message: string; execute: boolean; policy: ProductionPolicy; selected_node_ids?: string[]; view?: ProductionViewRequest | null },
    onEvent: (event: ProductionEvent) => void | Promise<void>,
    signal: AbortSignal
  ) => chatSse<ProductionEvent>('/production/send', body, onEvent, signal)
}

export interface GenerationEvent {
  stage?: 'generating' | 'validating' | 'retry'
  attempt?: number
  errors?: string[]
  done?: boolean
  node?: StoryNode
  validation?: string[]
  error?: string
}

export async function generateBeatStream(
  instruction: string | null,
  onEvent: (data: GenerationEvent) => void,
  parentId: string | null = null,
  signal?: AbortSignal,
  // 指定するとそのノードの直後へ割り込ませる(章の中への追加。章の出口の手前に入る)
  afterId: string | null = null
): Promise<void> {
  return postSse('/generate/beat', { instruction, parent_id: parentId, after_id: afterId }, onEvent, signal)
}
