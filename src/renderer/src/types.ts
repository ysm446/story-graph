export interface Character {
  id: string
  name: string
  profile: string | null
  appearance: string | null
  voice: string | null
  color: string | null
  graph_x: number | null
  graph_y: number | null
  portrait_path: string | null
  portrait_source_path: string | null
  portrait_crop: string | null
  /** 参照画像(全身の立ち絵)。場面画像の編集モデルへ渡す入力。生成でも手持ち画像でもよい */
  ref_image_path: string | null
  /** 参照画像の生成に使った英語プロンプト(人物描写のみ。作り直し用) */
  ref_image_prompt: string | null
  /** 参照画像の生成ウインドウの追加指示(日本語可)と最後の seed(null = ランダム)。次に開いたとき復元 */
  ref_image_instructions: string | null
  ref_image_seed: number | null
  /** 生成に使ったワークフローの組(workflows/variants.json の id。null = 既定) */
  ref_image_workflow?: string | null
  /** 読み上げの声(voice_profiles.id)。null = 語り手の声で読む */
  voice_profile_id?: string | null
  /** 名前の読み(ひらがな)。読み上げで名前をこの読みに置き換える */
  reading?: string | null
  created_at: string
}

/** 挿絵・参照画像のストックの 1 枚(docs/design/image-gen.md §7)。
 *  持ち主(シーン / キャラ / 場所)ごとに溜め、その中の 1 枚が nodes.image_path / characters.ref_image_path /
 *  places.image_path に
 *  「選択中」として写される。生成物はプロンプト・追加指示・seed(・参照キャラ)を 1 セットで持つ。
 *  手持ちの画像(ドロップ / ファイル選択)はどれも null */
export interface MediaItem {
  id: string
  owner_type: 'node' | 'character' | 'place'
  owner_id: string
  path: string
  /** 動画のサムネイル(nodes.thumb_path と同じもの) */
  thumb_path: string | null
  prompt: string | null
  instructions: string | null
  seed: number | null
  ref_chars: string[] | null
  /** 生成に使ったワークフローの組(workflows/variants.json の id。null = 既定 / 手持ち) */
  workflow: string | null
  /** 加工した画像の元の画像(null = 生成物か手持ち)。このとき prompt は加工の指示 */
  source_path: string | null
  /** ほかの持ち主のストックから使い回したときの元の media.id(null = 自分の生成物か手持ち)。
   *  選んでも生成ウインドウの設定は戻らない */
  reused_from: string | null
  created_at: string
}

/** 作品全体のストックの 1 枚(GET /media)。持ち主の名前と、持ち主がいま選んでいるかを添える */
export interface MediaEntry extends MediaItem {
  owner_name: string | null
  selected: boolean
}

/** 場所。キャラクターと同型の登録制エンティティ(docs/design/places.md)。
 *  シーンは 1 つだけ参照し、空欄なら親から引き継ぐ。 */
export interface SettingDocument {
  id: string
  title: string
  category: string
  body: string
  status: 'confirmed' | 'draft' | 'reference'
  scope: string
  ai_mode: 'search' | 'always' | 'never'
  revision: number
  created_at: string
  updated_at: string
}

export interface Place {
  id: string
  name: string
  description: string | null
  atmosphere: string | null
  color: string | null
  image_path: string | null
  /** 名前の読み(ひらがな)。読み上げで名前をこの読みに置き換える */
  reading?: string | null
  /** 画像の生成ウインドウの保存状態(キャラの ref_image_* と同じ。生成したときに 1 セットで書かれる) */
  image_prompt?: string | null
  image_instructions?: string | null
  image_seed?: number | null
  image_workflow?: string | null
  created_at: string
}

export interface StoryEvent {
  id: string
  node_id: string
  seq: number
  type: string
  /** llm = アプリの中の LLM、user = 作者、external = 外部の LLM(MCP) */
  source: 'llm' | 'user' | 'external'
  payload: Record<string, unknown>
  created_at: string
}

export interface EventInput {
  /** 既存イベントの編集時は id を引き継ぐ(参照(replaces / reasons)を壊さない)。新規は省略 */
  id?: string
  type: string
  payload: Record<string, unknown>
  source?: 'llm' | 'user' | 'external'
}

export type ElapsedUnit = 'immediate' | 'same_day' | 'hour' | 'day' | 'week' | 'month' | 'year'

/** stale = 本文・登場人物・場所を変えたあとイベントを書いていない、missing = 本文はあるがイベントを一度も書いていない */
export type EventsStatus = 'stale' | 'missing'

export interface StoryNode {
  id: string
  title: string | null
  beat: string
  emotional_core: string | null
  cast: string[]
  location: string | null
  /** 前のシーンからの経過(backend/story_clock.py)。null = 未設定(「直後」とは区別する) */
  elapsed_unit: ElapsedUnit | null
  /** 時間後・日後・週間後・か月後・年後のときの数(それ以外は null) */
  elapsed_count: number | null
  status: 'canon' | 'draft'
  pos_x: number | null
  pos_y: number | null
  image_path: string | null
  /** 挿絵が動画のときのサムネイル画像(構造モードのカード用。無ければ描画時に生成される) */
  thumb_path: string | null
  /** 場面の挿絵の生成ウインドウの状態(docs/design/image-gen.md §6)。次に開いたとき復元する */
  image_prompt?: string | null
  image_instructions?: string | null
  image_seed?: number | null
  /** 参照画像を渡すキャラ ID(image1.. の順) */
  image_ref_chars?: string[] | null
  /** 生成に使ったワークフローの組(workflows/variants.json の id。null = 既定) */
  image_workflow?: string | null
  /** このシーンだけの清書の目安の字数(null / 0 = 共通の設定に従う) */
  target_chars: number | null
  /** 章グループ(null = 未分類。docs/design/chapters.md) */
  group_id: string | null
  /** マーカーノード(null = 通常シーン)。start / ending は docs/design/endings.md、
   *  chapter_in / chapter_out は章の入口・出口(docs/design/chapters.md §9) */
  kind: 'start' | 'ending' | 'chapter_in' | 'chapter_out' | null
  created_at: string
  updated_at: string
  events: StoryEvent[]
  /** 本文とイベントの食い違い(docs/design/event-staleness.md)。null = 最新、または印の対象外 */
  events_status?: EventsStatus | null
  validation?: string[]
}

/** 章グループ。正史パス上の連続区間へのラベル(実体ノードではない) */
export interface Group {
  id: string
  title: string
  color: string | null
  /** 章内が編集されてまとめが古い(要更新バッジ) */
  digest_stale: number
  /** 章じまいのまとめ(digest)が保存されているか */
  has_digest: boolean
  /** まとめの中身(memory_compress / fact_set)。**ノードの events には居ない**ので、
   *  記憶の本文を引くときはここも見る(docs/design/chapters.md §4) */
  digest_events: Array<{ id: string; type: string; payload: Record<string, unknown> }> | null
  /** 章の前提が崩れているときの警告(鎖が途切れている)。null = 正常 */
  warning: string | null
  /** 正史ルート上の章か(false = 島・分岐の章。並べ替え・鑑賞の見出し対象外) */
  on_canon: boolean
  /** 章ビューでの章カードの手動配置(null = 導出位置) */
  pos_x: number | null
  pos_y: number | null
  /** 章カードの表紙にするシーン(null = 自動。章内で最初に挿絵があるシーンを使う) */
  cover_node_id: string | null
  /** 章の入口 / 出口マーカー(ノードグループの Input / Output と同じ役割)。
   *  章の外との接続はここを通る(docs/design/chapters.md §9) */
  in_id: string | null
  out_id: string | null
  /** 章の中の「読む道」。メンバーのうち正史に乗っているもの(無ければ島の一続き)。
   *  鑑賞モード・まとめ・並べ替え・章カードのピンはこちらを見る */
  route: string[]
  /** メンバーのシーン ID(ルート → それ以外の順)。**一続きとは限らない**:
   *  章の中の分岐も、まだ繋いでいない島も入る(docs/design/chapters.md §9) */
  node_ids: string[]
}

export interface Relationship {
  score: number
  target_type: 'char'
  reasons: string[]
  label?: string
}

export interface CharState {
  status: 'introduced' | 'retired'
  retire_reason: string | null
  facts: Record<string, unknown>
  relationships: Record<string, Relationship>
  memories: string[]
}

export interface StateSnapshot {
  world: { facts: Record<string, unknown> }
  chars: Record<string, CharState>
}

export interface GraphEdge {
  id: string
  from_node: string
  to_node: string
  is_canon: number
}

export interface StoryGraph {
  nodes: StoryNode[]
  edges: GraphEdge[]
}

export interface StylePreset {
  id: string
  name: string
  person: 'first' | 'third'
  tone: string
  params: string
  builtin: boolean
}

export interface RenderResult {
  id: string
  node_id: string
  preset_id: string
  pov_char: string | null
  prose: string
  stale: number
  created_at: string
  /** 生成統計(api.ts の ChatStats と同形)。列追加(2026-07-31)以前の清書は null */
  meta?: { tokens: number; elapsed_sec: number | null; tokens_per_sec: number | null; finish_reason: string | null } | null
  /** 生成時に LLM へ送った messages の控え。列追加以前の清書は null */
  prompt_messages?: Array<Record<string, unknown>> | null
}

export interface SceneEntry {
  node: StoryNode
  render: RenderResult | null
}


// ライブラリ全体のスナップショット(docs/design/snapshots.md)
export interface Snapshot {
  id: string
  label: string
  kind: 'auto' | 'manual'
  created_at: string
  size: number
}

// 外部バックアップ(zip 書き出し。docs/design/backup.md)
export interface BackupEntry {
  name: string
  path: string
  size: number
  modified_at: string
  kind: 'auto' | 'manual'
}

export interface BackupConfig {
  enabled: boolean
  /** true でライブラリの中(<root>/backups/)に置く。false なら outside_dir */
  inside: boolean
  /** 実際に使われる保存先(inside なら <root>/backups/) */
  dir: string
  /** 外に置くときのパス(inside の間も覚えておく) */
  outside_dir: string
  keep: number
  last_at: string | null
  last_path: string | null
  library_name: string
  entries: BackupEntry[]
}

/** まとめて更新の対象(docs/design/bulk-update.md)。どれも実行する順に並んでいる */
export interface BulkUpdatePlan {
  /** 清書の対象にする文体プリセット(鑑賞モードでいま選んでいるもの)。1 つも無ければ null */
  preset: { id: string; name: string } | null
  /** 視点のキャラクター。null = 視点なし */
  pov: { id: string; name: string } | null
  target_chars: number
  include_branches: boolean
  /** イベントを作り直すシーン(物語の順)。stale = 本文を変えたあと作り直していない、missing = まだ作っていない */
  events: Array<{ id: string; title: string; status: 'stale' | 'missing' }>
  /** まとめが要更新の章 */
  digests: Array<{ id: string; title: string }>
  /** 清書し直すシーン。stale = 要更新、missing = まだ清書していない */
  renders: Array<{ id: string; title: string; status: 'stale' | 'missing' }>
  /** 朗読台本に LLM で話者と感情を付けるシーン(相手はいまの組の最新の清書)。
   *  stale = 前の清書には付けてあった(清書を作り直した)、missing = まだ付けていない */
  scripts: Array<{ id: string; title: string; render_id: string; status: 'stale' | 'missing' }>
}

/** キャラクターカードに入るものの内訳(docs/design/character-card.md)。確認ダイアログと書き出しの結果で使う */
export interface CharacterCardSummary {
  name: string
  /** 時点の呼び名(既定は「シーンのタイトル」の直後) */
  label: string
  suggested_name: string
  counts: {
    situation: number
    world: number
    relationships: number
    memories: number
    images: number
    voice_refs: number
  }
  has_voice: boolean
  /** 作者に知らせること(声が無い、ファイルが見つからないなど) */
  notes: string[]
}

export interface BackupResult {
  path: string
  size: number
  assets: number
  created_at: string
  includes_snapshots: boolean
  kind: 'auto' | 'manual'
}

export interface BackupInfo {
  path: string
  size: number
  has_db: boolean
  assets: number
  snapshots: number
  created_at: string | null
  library_name: string | null
  kind: string | null
  format: number | null
}
