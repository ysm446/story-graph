import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { api, assetUrl, isAbortError, isVideoAsset, onRenderSaved, renderStream } from '../api'
import { CrossfadeLoopVideo, DEFAULT_VIDEO_CROSSFADE_SECONDS } from '../CrossfadeLoopVideo'
import { downloadBlob } from '../downloadBlob'
import { Icon } from '../icons'
import { FONT_OPTIONS, FONT_SIZES, RenderStyleControls, saveReaderSettings, useRenderStyle } from '../RenderStyle'
import { cancelTask, enqueueTask, useAnyTask, type Task } from '../tasks'
import { ElapsedLabel } from '../ElapsedLabel'
import { useReadAloud } from '../useReadAloud'
import VoiceRateSelect from '../VoiceRateSelect'
import VoiceScriptModal from '../VoiceScriptModal'
import type { Group, SceneEntry } from '../types'

type ViewMode = 'scroll' | 'split' | 'page'

/** 章の肩書き。number=0 は正史ルート上にない章(島・分岐の章を単独で読むとき) */
const chapterLabel = (number: number): string => (number > 0 ? `第${number}章` : '別ルートの章')

const VIEW_MODES: Array<{ id: ViewMode; label: string; title: string }> = [
  { id: 'scroll', label: '縦読み', title: 'ウェブ風の縦スクロール' },
  { id: 'split', label: '挿絵分割', title: '挿絵を左に固定し、右で文章をスクロール' },
  { id: 'page', label: 'ページ', title: '1シーンずつ、めくって読む' }
]

// ページモードで文字が流れる速さ(文字/秒)。cps=0 は演出なしで即座に全文表示
const TYPING_TICK_MS = 16
// 清書タスクがキューにあるか(useAnyTask 用。モジュールレベルで固定)
const isRenderTask = (t: Task): boolean => t.label === '清書'
const TYPING_SPEEDS = [
  { id: 'instant', label: '一気に表示', cps: 0 },
  { id: 'fast', label: '速い', cps: 500 },
  { id: 'normal', label: '標準', cps: 250 },
  { id: 'slow', label: 'ゆっくり', cps: 110 },
  { id: 'slowest', label: 'とてもゆっくり', cps: 45 }
] as const

type TypingSpeedId = (typeof TYPING_SPEEDS)[number]['id']
const DEFAULT_TYPING_SPEED: TypingSpeedId = 'normal'

/** ページモードの1ページ。text=null は未清書シーンのプレースホルダ */
interface PageChunk {
  sceneIndex: number
  text: string | null
  /** text が清書の本文の何文字目から始まるか(読み上げの強調・ページ送りに使う) */
  start?: number
  /** 章の扉ページ(タイトルのみ)。設定時は text を使わない */
  chapter?: { id: string; title: string; number: number }
}

/** 本文を、fits(先頭からの文字列)が収まる分ずつに区切る。きりの良い位置(改行 or 句点)で切る */
function splitProse(prose: string, fits: (text: string) => boolean): { text: string; start: number }[] {
  const chunks: { text: string; start: number }[] = []
  let pos = 0
  while (pos < prose.length) {
    // 前のページを改行で区切った名残で、ページの先頭が改行だけになることがある。
    // そのまま出すと 1 行ぶん空いてしまうので詰める(字下げの全角空白は残す)
    while (pos < prose.length && (prose[pos] === '\n' || prose[pos] === '\r')) pos += 1
    if (pos >= prose.length) break
    let lo = pos + 1
    let hi = prose.length
    let fit = pos + 1
    while (lo <= hi) {
      const mid = Math.floor((lo + hi) / 2)
      if (fits(prose.slice(pos, mid))) {
        fit = mid
        lo = mid + 1
      } else {
        hi = mid - 1
      }
    }
    let end = fit
    if (end < prose.length) {
      // きりの良い位置(改行 or 句点)まで戻す。戻りすぎは避ける
      const slice = prose.slice(pos, end)
      const breakAt = Math.max(slice.lastIndexOf('\n'), slice.lastIndexOf('。') + 1 || -1)
      if (breakAt > slice.length * 0.5) end = pos + breakAt
    }
    chunks.push({ text: prose.slice(pos, end), start: pos })
    pos = end
  }
  return chunks
}

// memo: App の再レンダー(通知・タスク進捗)で朗読中の本文を描き直さない
export default memo(ReaderMode)

function ReaderMode({
  focusNodeId,
  initialGroupId,
  onCurrentSceneChange
}: {
  /** 構造モードで選んでいたシーン。開いたときにここへ飛ぶ */
  focusNodeId?: string | null
  /** 構造モードで見ていた章。開いたときのスコープになる(null = 全体) */
  initialGroupId?: string | null
  /** いま読んでいるシーンを親に伝える(構造モードに戻ったときにそこへ寄せるため) */
  onCurrentSceneChange?: (nodeId: string) => void
} = {}): React.JSX.Element {
  // スタイルプリセット / POV / 本文フォントは構造モードの清書タブと共有する
  const style = useRenderStyle()
  const { presetId, povChar, fontSize, proseFont } = style
  const [scenes, setScenes] = useState<SceneEntry[]>([])
  const [groups, setGroups] = useState<Group[]>([])
  // 読む範囲。null = 全体(正史)。章を選ぶとその章だけを流す(島・分岐の章でも可)。
  // モードを離れるとこのコンポーネントは破棄されるので、初期値は構造モードの
  // スコープをそのまま受ける
  const [scopeGroupId, setScopeGroupId] = useState<string | null>(initialGroupId ?? null)
  const [rendering, setRendering] = useState(false)
  const [liveNodeId, setLiveNodeId] = useState<string | null>(null)
  const [liveText, setLiveText] = useState('')
  const [status, setStatus] = useState<string | null>(null)
  const [viewMode, setViewMode] = useState<ViewMode>('scroll')
  const [videoFade, setVideoFade] = useState<number>(DEFAULT_VIDEO_CROSSFADE_SECONDS)
  const [typingSpeed, setTypingSpeed] = useState<TypingSpeedId>(DEFAULT_TYPING_SPEED)
  const [pageIndex, setPageIndex] = useState(0)
  const [typedLen, setTypedLen] = useState(0)
  const [pages, setPages] = useState<PageChunk[]>([])
  const [pageBoxSize, setPageBoxSize] = useState({ width: 0, height: 0 })
  const containerRef = useRef<HTMLDivElement | null>(null)
  const renderTaskIdRef = useRef<string | null>(null) // 清書タスクの ID(中止ボタン用)
  const pageAreaRef = useRef<HTMLDivElement | null>(null) // 本文エリア全体(挿絵の有無に依らず全高・全幅)
  const measurerRef = useRef<HTMLDivElement | null>(null)
  // 測り終えた本文の区切り。キーは枠の大きさ・文字の大きさ・書体・本文
  const measuredRef = useRef(new Map<string, { text: string; start: number }[]>())
  const typingTimerRef = useRef<ReturnType<typeof setInterval> | null>(null)
  // 読み上げ(docs/design/voice.md §6)。読んでいる行を本文の中で強調し、ページ・スクロールを追従させる
  const readAloud = useReadAloud()
  const reading = readAloud.state.nodeId !== null
  // 自分でページをめくったとき(ボタン・スライダー・矢印キー・目次)。読み上げ中なら、読み上げも
  // そのページの頭から続ける。読み上げが自動でめくるときは setPageIndex を直接使うので、ここは通らない
  const seekToOffset = readAloud.seekToOffset
  const goToPage = useCallback(
    (target: number): void => {
      const index = Math.max(0, Math.min(target, pages.length - 1))
      setPageIndex(index)
      const chunk = pages[index]
      const scene = chunk && scenes[chunk.sceneIndex]
      if (reading && scene) seekToOffset(scene, chunk.chapter || chunk.text === null ? 0 : (chunk.start ?? 0))
    },
    [pages, scenes, reading, seekToOffset]
  )
  const pageIndexRef = useRef(0)
  useEffect(() => {
    pageIndexRef.current = pageIndex
  }, [pageIndex])

  // キューに清書タスクが残っている間は多重投入させない
  // (rendering は実行が始まるまで立たないので、待機中はキューから引く)
  const renderQueued = useAnyTask(isRenderTask)

  // 表示設定の復元が済んだか(scroll / page が確定する前にフォーカスを当てると、
  // 直後のモード切替でフォーカスが失われる)
  const [viewReady, setViewReady] = useState(false)
  // 鑑賞モードだけの表示設定(共有しないもの)
  useEffect(() => {
    void api
      .getSettings()
      .then((settings) => {
        if (settings.reader_view === 'split' || settings.reader_view === 'page') {
          setViewMode(settings.reader_view)
        }
        const savedFade = Number(settings.video_crossfade_seconds)
        if (Number.isFinite(savedFade) && savedFade >= 0) setVideoFade(Math.min(savedFade, 5))
        const savedSpeed = settings.reader_typing_speed
        if (TYPING_SPEEDS.some((s) => s.id === savedSpeed)) {
          setTypingSpeed(savedSpeed as TypingSpeedId)
        }
      })
      .catch(() => {
        /* 取れなければ既定の表示設定のまま */
      })
      .finally(() => setViewReady(true))
  }, [])

  // ---- ページモード: 画面に収まる分量でページ分割する ----------------
  // 本文エリア全体のサイズを監視(挿絵の有無に依らず安定した基準になる)
  // シーンが空の間は本文エリア自体が描画されないため、シーン到着後に再実行する
  const hasScenes = scenes.length > 0
  useEffect(() => {
    if (viewMode !== 'page') return
    const area = pageAreaRef.current
    if (!area) return
    const update = (): void =>
      setPageBoxSize((prev) => {
        const next = { width: area.clientWidth, height: area.clientHeight }
        return prev.width === next.width && prev.height === next.height ? prev : next
      })
    update()
    const observer = new ResizeObserver(update)
    observer.observe(area)
    return () => observer.disconnect()
  }, [viewMode, hasScenes])

  // ページ分割の計算: 実測(隠し要素)で「高さに収まる最大文字数」を二分探索し、
  // 句点・改行のきりの良い位置で区切る。挿絵ありシーンは上部 42% を挿絵に
  // 使うため、本文の高さがその分小さくなる
  // 章の見出し(扉ページ)も分割結果に混ざるので、章とスコープの変化も署名に含める
  const scenesSig =
    scenes.map((s) => `${s.render?.id ?? 'x'}-${s.node.image_path ?? ''}`).join(',') +
    '|' +
    groups.map((g) => `${g.id}:${g.title}:${g.route[0]}`).join(',') +
    `|${scopeGroupId ?? ''}`
  useEffect(() => {
    if (viewMode !== 'page') return
    const measurer = measurerRef.current
    const areaWidth = pageBoxSize.width
    const areaHeight = pageBoxSize.height
    if (!measurer || areaHeight < 60 || areaWidth < 60) return
    measurer.style.width = `${Math.floor(areaWidth)}px`
    const result: PageChunk[] = []
    const measured: typeof measuredRef.current = new Map()
    for (let si = 0; si < scenes.length; si += 1) {
      // 章の先頭シーンの前に扉ページ(章タイトルのみ)を差し込む
      const chapter = chapterByFirstScene.get(scenes[si].node.id)
      if (chapter) result.push({ sceneIndex: si, text: null, chapter })
      const prose = scenes[si].render?.prose
      if (!prose) {
        result.push({ sceneIndex: si, text: null })
        continue
      }
      const hasImage = !!scenes[si].node.image_path
      const maxHeight = hasImage ? areaHeight - Math.floor(areaHeight * 0.42) - 16 : areaHeight
      // 本文と置く枠が前と同じシーンは、前に測った区切りを使う(1 シーン清書するたびに全シーンを測り直さない)
      const layout = `${Math.floor(areaWidth)}x${maxHeight}|${fontSize}|${proseFont}|${prose}`
      let split = measuredRef.current.get(layout)
      if (!split) {
        split = splitProse(prose, (text) => {
          measurer.textContent = text
          return measurer.scrollHeight <= maxHeight
        })
      }
      measured.set(layout, split)
      for (const chunk of split) result.push({ sceneIndex: si, ...chunk })
      // 改行だけの清書でもシーンは 1 ページ持たせる(挿絵とシーン移動のため)
      if (split.length === 0) result.push({ sceneIndex: si, text: '' })
    }
    measurer.textContent = ''
    measuredRef.current = measured // いま使った分だけ残す
    setPages(result)
    setPageIndex((i) => Math.min(i, Math.max(result.length - 1, 0)))
  }, [viewMode, scenesSig, proseFont, fontSize, pageBoxSize])

  // タイプライター表示(ページ単位)。リセットを描画前に行わないと、
  // ページ切替の瞬間に前ページの typedLen 分だけ次ページの文章が見えてしまう
  const currentChunk = viewMode === 'page' ? pages[Math.min(pageIndex, Math.max(pages.length - 1, 0))] : undefined
  const currentChunkText = currentChunk?.text ?? null
  // 読み上げ中はタイプライター演出を止めて全文を出す(読んでいる所の強調と表示がずれないように)
  const readingNow = reading
  useLayoutEffect(() => {
    if (viewMode !== 'page' || !currentChunkText) {
      setTypedLen(0)
      return
    }
    const cps = TYPING_SPEEDS.find((s) => s.id === typingSpeed)?.cps ?? 250
    if (cps <= 0 || readingNow) {
      setTypedLen(currentChunkText.length) // 「一気に表示」は演出なし
      return
    }
    setTypedLen(0)
    // 遅い設定では 1 tick あたり 1 文字未満になるので、端数を持ち越して数える
    let count = 0
    const perTick = (cps * TYPING_TICK_MS) / 1000
    const timer = setInterval(() => {
      count += perTick
      setTypedLen(Math.floor(count))
      if (count >= currentChunkText.length) {
        clearInterval(timer)
        typingTimerRef.current = null
      }
    }, TYPING_TICK_MS)
    typingTimerRef.current = timer
    return () => {
      clearInterval(timer)
      typingTimerRef.current = null
    }
  }, [viewMode, pageIndex, currentChunkText, typingSpeed, readingNow])

  // クリックで全文表示。タイマーを止めないと次の tick で途中まで戻ってしまう
  const skipTyping = useCallback((fullLength: number): void => {
    if (typingTimerRef.current) {
      clearInterval(typingTimerRef.current)
      typingTimerRef.current = null
    }
    setTypedLen(fullLength)
  }, [])

  // 矢印キーでページ移動
  useEffect(() => {
    if (viewMode !== 'page') return
    const onKey = (e: KeyboardEvent): void => {
      const target = e.target as HTMLElement | null
      if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT')) return
      if (e.key === 'ArrowRight') goToPage(pageIndexRef.current + 1)
      if (e.key === 'ArrowLeft') goToPage(pageIndexRef.current - 1)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [viewMode, goToPage])

  // 読み直しが重なったとき(清書が連続で書き上がる等)、遅れて届いた古い結果で
  // 新しい結果を上書きしないよう、最後に始めたものだけを採る
  const reloadSeqRef = useRef(0)
  const reloadScenes = useCallback(async (): Promise<void> => {
    if (!presetId) return
    const seq = ++reloadSeqRef.current
    try {
      const [sceneList, groupList] = await Promise.all([
        api.listRenders(presetId, povChar, scopeGroupId),
        api.listGroups()
      ])
      if (seq !== reloadSeqRef.current) return
      setScenes(sceneList)
      setGroups(groupList)
      // 章を解除された等でスコープの章が無くなっていたら全体に戻す
      if (scopeGroupId && !groupList.some((g) => g.id === scopeGroupId)) setScopeGroupId(null)
    } catch (e) {
      setStatus(`シーン一覧の取得に失敗しました: ${String(e)}`)
    }
  }, [presetId, povChar, scopeGroupId])

  /** いま読んでいる章(スコープ)。null = 全体 */
  const scopeGroup = useMemo(
    () => (scopeGroupId ? (groups.find((g) => g.id === scopeGroupId) ?? null) : null),
    [groups, scopeGroupId]
  )

  // 見出し・目次・扉ページの対象になる章。
  // 全体では正史ルート上の章だけ(島・分岐の章は正史に出てこない)、
  // 章スコープではその章そのもの(島の章でも見出しは出す)
  const headingGroups = useMemo(
    () => (scopeGroup ? [scopeGroup] : groups.filter((g) => g.on_canon)),
    [groups, scopeGroup]
  )

  // 章の先頭シーン → 章情報。縦読みの見出し・ページモードの扉・エクスポートに使う。
  // 章番号は全体の並び(正史章の順)で数えるので、章スコープでも第N章がずれない
  const chapterByFirstScene = useMemo(() => {
    const canonOrder = groups.filter((g) => g.on_canon)
    const map = new Map<string, { id: string; title: string; number: number }>()
    headingGroups.forEach((g) => {
      if (g.route.length === 0) return
      const index = canonOrder.findIndex((c) => c.id === g.id)
      // 見出しは「ルートの先頭シーン」の前に出す(章に入れてある島の前ではない)
      map.set(g.route[0], { id: g.id, title: g.title, number: index >= 0 ? index + 1 : 0 })
    })
    return map
  }, [groups, headingGroups])

  useEffect(() => {
    void reloadScenes()
  }, [reloadScenes])

  // タスクキューの runner はエンキュー時の closure を掴んだまま走るので、
  // 実行中にプリセット / POV / スコープが変わっても最新の条件で読み直せるよう
  // ref 経由で呼ぶ(古い closure の reloadScenes は古い条件の結果で上書きする)
  const reloadScenesRef = useRef(reloadScenes)
  useEffect(() => {
    reloadScenesRef.current = reloadScenes
  }, [reloadScenes])

  // 清書が書き上がったら、その場で読み直す。
  // 清書はモードをまたぐタスクキューで走るので、**構造モードで走らせた清書が
  // 読んでいる最中に届く**ことがある(自分で走らせた分もここで拾う)。
  // 読んでいる位置(スクロール・ページ)は動かさない
  useEffect(() => onRenderSaved(() => void reloadScenes()), [reloadScenes])

  // 構造モードで選んでいたシーンへ移動する(開いた直後の一度だけ)。
  // ページモードはそのシーンを含む最初のページへ、それ以外はスクロール
  const focusedOnceRef = useRef(false)
  // フォーカスを当て終わったか(いま読んでいるシーンの通知はこれを待つ)
  const [focusApplied, setFocusApplied] = useState(false)
  useEffect(() => {
    if (focusedOnceRef.current || !focusNodeId || scenes.length === 0 || !viewReady) return
    const index = scenes.findIndex((s) => s.node.id === focusNodeId)
    if (index < 0) {
      // 正史外(分岐や島)のシーンは清書一覧に出ない。一度きりの機会は使い切った
      // ことにする(この後の「いま読んでいるシーン」の通知が focusNodeId として
      // 戻ってきたとき、読んでいる位置へ飛び直さないため)
      focusedOnceRef.current = true
      setFocusApplied(true)
      return
    }
    focusedOnceRef.current = true
    if (viewMode === 'page') {
      // ページ分割の計算が終わるまで待ってから該当ページへ
      if (pages.length === 0) {
        focusedOnceRef.current = false
        return
      }
      const page = pages.findIndex((p) => p.sceneIndex === index)
      if (page >= 0) setPageIndex(page)
      setFocusApplied(true)
      return
    }
    // レイアウトが落ち着いてからスクロールする
    requestAnimationFrame(() => {
      document.getElementById(`reader-scene-${focusNodeId}`)?.scrollIntoView({ block: 'start' })
      setFocusApplied(true)
    })
  }, [focusNodeId, scenes, viewMode, pages, viewReady])

  // いま読んでいるシーンを親に伝える(構造モードに戻ったときにそこへ寄せる)。
  // 開いた直後のフォーカスが済むまでは黙っている(先頭シーンで上書きしないため)
  const readyToReport = focusApplied || !focusNodeId

  // ページモード: そのページが属するシーン
  useEffect(() => {
    if (viewMode !== 'page' || !readyToReport) return
    const scene = currentChunk ? scenes[currentChunk.sceneIndex] : undefined
    if (scene) onCurrentSceneChange?.(scene.node.id)
  }, [viewMode, readyToReport, currentChunk, scenes, onCurrentSceneChange])

  // 縦読み・挿絵分割: 画面の上端にあるシーン。スクロールのたびに更新する
  useEffect(() => {
    if (viewMode === 'page' || !readyToReport) return
    const container = containerRef.current
    if (!container) return
    let frame = 0
    const update = (): void => {
      frame = 0
      const top = container.getBoundingClientRect().top
      let current: string | null = null
      for (const scene of scenes) {
        const section = document.getElementById(`reader-scene-${scene.node.id}`)
        if (!section) continue
        // 上端を少し過ぎたところで「そのシーンを読んでいる」と見なす
        if (section.getBoundingClientRect().top > top + 80) break
        current = scene.node.id
      }
      if (current) onCurrentSceneChange?.(current)
    }
    const onScroll = (): void => {
      if (!frame) frame = requestAnimationFrame(update)
    }
    container.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      container.removeEventListener('scroll', onScroll)
      if (frame) cancelAnimationFrame(frame)
    }
  }, [viewMode, readyToReport, scenes, onCurrentSceneChange])

  // 清書はキューに積む(llama-server は 1 件ずつしか処理できない)。
  // 実行はステータスバーから見えて中止もできるので、ページを離れても平気
  const runRender = (fromNode: string | null, mode: 'single' | 'to_end'): void => {
    if (!presetId) return
    const preset = presetId
    const pov = povChar
    const chars = style.targetChars
    // 章スコープでは from_node + mode を使えない(サーバー側は正史パスを歩くので、
    // 島の章だと 404 になる)。読んでいる範囲のシーン ID を明示して渡す
    const scopedIds = ((): string[] | null => {
      if (!scopeGroup) return null
      const ids = scenes.map((s) => s.node.id)
      if (!fromNode) return ids
      if (mode === 'single') return [fromNode]
      const from = ids.indexOf(fromNode)
      return from >= 0 ? ids.slice(from) : ids
    })()
    const taskId = enqueueTask({
      label: '清書',
      detail: mode === 'single' ? 'このシーンのみ' : scopeGroup ? scopeGroup.title : 'ここから最後まで',
      runner: async ({ update, signal }) => {
        setRendering(true)
        setStatus('LLM 準備中…')
        let doneCount = 0
        // ストリームの本文は 1 フレームに 1 回だけ state に反映する(トークンごとに
        // setState すると鑑賞画面全体がその回数だけ描き直される)
        let liveBuffer = ''
        let liveFrame = 0
        const flushLive = (): void => {
          if (liveFrame) cancelAnimationFrame(liveFrame)
          liveFrame = 0
          if (liveBuffer) {
            const chunk = liveBuffer
            liveBuffer = ''
            setLiveText((t) => t + chunk)
          }
        }
        try {
          await renderStream(
            scopedIds
              ? { preset_id: preset, pov_char: pov, node_ids: scopedIds, target_chars: chars }
              : { preset_id: preset, pov_char: pov, from_node: fromNode, mode, target_chars: chars },
            (e) => {
              if (e.stage === 'start') {
                // 何シーン書くかはサーバー側で決まる(未清書のみ等の絞り込み後)
                update({ total: e.total })
              } else if (e.scene_start) {
                // 前のシーンの書きかけが残っていても持ち越さない
                if (liveFrame) cancelAnimationFrame(liveFrame)
                liveFrame = 0
                liveBuffer = ''
                setLiveNodeId(e.scene_start)
                setLiveText('')
                setStatus(`清書中: ${e.title || '(無題)'}`)
                // 進捗は「いま何件目か」で数える(0/N から始まらないように)
                update({ detail: e.title || '(無題)', done: doneCount + 1 })
              } else if (e.delta) {
                liveBuffer += e.delta
                if (liveFrame === 0) liveFrame = requestAnimationFrame(flushLive)
              } else if (e.scene_done) {
                flushLive()
                setLiveNodeId(null)
                setLiveText('')
                doneCount += 1
                // 読み直しは onRenderSaved の購読が拾う(走らせた画面を問わないため)
              } else if (e.error) {
                setStatus(`エラー: ${e.error}`)
              } else if (e.done) {
                setStatus(null)
              }
            },
            signal
          )
        } catch (err) {
          setStatus(isAbortError(err) ? 'キャンセルしました(書きかけのシーンは保存されません)' : String(err))
        } finally {
          setRendering(false)
          setLiveNodeId(null)
          void reloadScenesRef.current()
        }
      }
    })
    renderTaskIdRef.current = taskId // ページ内の「■ 清書を中止」用
  }

  const exportMarkdown = (): void => {
    // 章に属すシーンは `# 章 / ## シーン` の階層で書き出す(未分類は ## のまま)。
    // 見出しは章の先頭シーンに付くが、そのシーンが未清書でも見出しは落とさず、
    // 同じ章の次の清書済みシーンの前に出す
    const parts: string[] = []
    let pending: { id: string; title: string; number: number } | null = null
    for (const s of scenes) {
      const chapter = chapterByFirstScene.get(s.node.id)
      if (chapter) pending = chapter
      if (!s.render) continue
      const head =
        pending && s.node.group_id === pending.id
          ? `# ${chapterLabel(pending.number)} ${pending.title}\n\n`
          : ''
      pending = null
      parts.push(`${head}## ${s.node.title || '(無題)'}\n\n${s.render.prose}`)
    }
    const blob = new Blob([parts.join('\n\n---\n\n')], { type: 'text/markdown;charset=utf-8' })
    downloadBlob('story.md', blob)
  }

  // 朗読台本のモーダルを開いているシーン
  const [scriptNodeId, setScriptNodeId] = useState<string | null>(null)
  const scriptScene = scriptNodeId ? scenes.find((s) => s.node.id === scriptNodeId && s.render) : undefined

  // 読み上げの追従。ページモードは読んでいる行のあるページへ送り、縦読み・挿絵分割は強調が画面から
  // 外れたときだけスクロールする(読んでいる途中で勝手に動かしすぎない)。行の位置が分からなければシーンの頭へ
  const readingNodeId = readAloud.state.nodeId
  // 行の位置は読んでいる清書の中のもの。画面が別の清書(途中で文体を変えたなど)なら当てはめない
  const readingShown = scenes.some((s) => s.render?.id === readAloud.state.renderId)
  const readingSpanStart = readingShown ? (readAloud.state.span?.[0] ?? null) : null
  useEffect(() => {
    if (!readingNodeId) return
    const index = scenes.findIndex((s) => s.node.id === readingNodeId)
    if (index < 0) return
    if (viewMode === 'page') {
      const page = pages.findIndex(
        (p) =>
          p.sceneIndex === index &&
          !p.chapter &&
          p.text !== null &&
          (readingSpanStart === null ||
            ((p.start ?? 0) <= readingSpanStart && readingSpanStart < (p.start ?? 0) + p.text.length))
      )
      if (page >= 0) setPageIndex(page)
      return
    }
    const frame = requestAnimationFrame(() => {
      const mark = document.getElementById('reader-reading-mark')
      const container = containerRef.current
      if (mark && container) {
        const r = mark.getBoundingClientRect()
        const c = container.getBoundingClientRect()
        if (r.top < c.top + 40 || r.bottom > c.bottom - 40) mark.scrollIntoView({ block: 'center', behavior: 'smooth' })
      } else {
        document.getElementById(`reader-scene-${readingNodeId}`)?.scrollIntoView({ block: 'start', behavior: 'smooth' })
      }
    })
    return () => cancelAnimationFrame(frame)
  }, [readingNodeId, readingSpanStart, viewMode, pages, scenes])

  const hasAnyRender = scenes.some((s) => s.render)
  const selectStyle = { background: 'var(--bg-input)', borderColor: 'var(--border)' }

  const renderSceneHeader = (scene: SceneEntry): React.JSX.Element => {
    const stale = scene.render?.stale === 1
    const readingThis = readAloud.state.nodeId === scene.node.id
    return (
      <div className="mb-3 flex items-center gap-2">
        <h2 className="text-[16px] font-semibold" style={{ color: 'var(--text)' }}>
          {scene.node.title || '(無題)'}
        </h2>
        {stale && (
          <span
            className="rounded px-1.5 py-px text-[10px]"
            style={{ background: 'rgba(239,68,68,0.12)', color: 'var(--danger-text)' }}
            data-tip="このシーンか上流が編集されたので、清書が古くなっています"
          >
            要更新
          </span>
        )}
        <div className="ml-auto flex gap-1.5">
          <button
            onClick={() =>
              readingThis ? readAloud.stop() : readAloud.play(scenes, scenes.findIndex((s) => s.node.id === scene.node.id))
            }
            disabled={!scene.render}
            className="inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-[11px] disabled:opacity-40"
            style={
              readingThis
                ? { borderColor: 'var(--accent-border)', background: 'var(--accent-soft)', color: 'var(--text)' }
                : { borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }
            }
            aria-label={readingThis ? '読み上げを止める' : 'ここから読み上げる'}
            data-tip={
              !scene.render
                ? '清書してから読み上げられます'
                : readingThis
                  ? '読み上げを止める'
                  : 'このシーンから、清書済みのシーンを順に読み上げます'
            }
          >
            <Icon name={readingThis ? 'stop' : 'speaker'} size={11} />
            {readingThis ? '停止' : '読み上げ'}
          </button>
          <button
            onClick={() => setScriptNodeId(scene.node.id)}
            disabled={!scene.render}
            className="rounded-md border px-2 py-0.5 text-[11px] disabled:opacity-40"
            style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
            data-tip={
              scene.render
                ? '読み上げ用の台本を開きます(話者・感情・読みの手直し、行を選んで読み上げ)'
                : '清書してから台本を作れます'
            }
          >
            台本
          </button>
          <button
            onClick={() => void runRender(scene.node.id, 'single')}
            disabled={!presetId || renderQueued}
            className="rounded-md border px-2 py-0.5 text-[11px] disabled:opacity-40"
            style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
          >
            このシーンのみ
          </button>
          <button
            onClick={() => void runRender(scene.node.id, 'to_end')}
            disabled={!presetId || renderQueued}
            className="rounded-md border px-2 py-0.5 text-[11px] disabled:opacity-40"
            style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
          >
            ここから最後まで
          </button>
        </div>
      </div>
    )
  }

  // 読み上げ中の行を本文の中で強調する。offset = text が清書の本文の何文字目から始まるか(ページモードの分割)
  const withReadingMark = (scene: SceneEntry, text: string, offset: number): React.ReactNode => {
    const span = scene.render && readAloud.state.renderId === scene.render.id ? readAloud.state.span : null
    if (!span) return text
    const start = Math.max(0, span[0] - offset)
    const end = Math.min(text.length, span[1] - offset)
    if (end <= 0 || start >= text.length || start >= end) return text
    return (
      <>
        {text.slice(0, start)}
        <mark
          id="reader-reading-mark"
          className="rounded-[3px] transition-colors"
          style={{ background: 'var(--accent-soft)', color: 'inherit', boxShadow: '0 1px 0 var(--accent-border-bright)' }}
        >
          {text.slice(start, end)}
        </mark>
        {text.slice(end)}
      </>
    )
  }

  const renderProse = (scene: SceneEntry, textOverride?: string, typing = false, offset = 0): React.JSX.Element => {
    const isLive = liveNodeId === scene.node.id
    const stale = scene.render?.stale === 1
    const proseStyle = { color: 'var(--text)', fontFamily: proseFont, fontSize, lineHeight: 1.9 }
    if (isLive) {
      return (
        <div className="whitespace-pre-wrap" style={proseStyle}>
          {liveText}
          <span
            className="node-generating-border ml-0.5 inline-block h-4 w-1.5 align-middle"
            style={{ background: 'var(--accent)' }}
          />
        </div>
      )
    }
    if (scene.render) {
      return (
        <div className="whitespace-pre-wrap" style={{ ...proseStyle, opacity: stale ? 0.6 : 1 }}>
          {typing ? (textOverride ?? scene.render.prose) : withReadingMark(scene, textOverride ?? scene.render.prose, offset)}
          {typing && (
            <span className="ml-0.5 inline-block h-4 w-1.5 align-middle" style={{ background: 'var(--text-faint)' }} />
          )}
        </div>
      )
    }
    return (
      <div
        className="rounded-xl border border-dashed px-4 py-6 text-center text-[12px]"
        style={{ borderColor: 'var(--border-strong)', color: 'var(--text-faint)' }}
      >
        未清書
        <div className="mt-1 text-[11px]">{scene.node.beat}</div>
      </div>
    )
  }

  return (
    <div className="flex h-full flex-col">
      {scriptScene && (
        <VoiceScriptModal
          scene={scriptScene}
          onClose={() => setScriptNodeId(null)}
          onPlayFrom={(line) => {
            setScriptNodeId(null)
            readAloud.play(scenes, scenes.indexOf(scriptScene), line)
          }}
        />
      )}
      {/* コントロールバー */}
      <div
        className="flex shrink-0 flex-wrap items-center gap-2 border-b px-4 py-2"
        style={{ background: 'var(--bg-sidebar)', borderColor: 'var(--border)' }}
      >
        {/* スタイルプリセット / POV(構造モードの清書タブと共通) */}
        <RenderStyleControls style={style} />
        {rendering ? (
          <button
            onClick={() => renderTaskIdRef.current && cancelTask(renderTaskIdRef.current)}
            className="rounded-lg border px-3 py-1 text-[12px] font-medium"
            style={{ borderColor: 'rgba(239,68,68,0.5)', color: 'var(--danger)' }}
          >
            ■ 清書を中止
          </button>
        ) : (
          <button
            onClick={() => void runRender(null, 'to_end')}
            disabled={!presetId || renderQueued}
            className="rounded-md px-3 py-1 text-[12px] font-medium text-white disabled:opacity-50"
            style={{ background: 'var(--accent)' }}
          >
            {scopeGroup ? '▶ この章を清書' : '▶ 全編を清書'}
          </button>
        )}
        <button
          onClick={exportMarkdown}
          disabled={!hasAnyRender}
          className="inline-flex items-center gap-1 rounded-lg border px-3 py-1 text-[12px] disabled:opacity-40"
          style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
        >
          <Icon name="download" size={12} /> Markdown
        </button>
        {reading && (
          <div
            className="flex items-center gap-2 rounded-lg border px-2.5 py-1 text-[12px]"
            style={{ background: 'var(--accent-soft)', borderColor: 'var(--accent-border)' }}
          >
            <span className="shrink-0" style={{ color: 'var(--accent)' }}>
              <Icon name="speaker" size={13} />
            </span>
            <span className="max-w-[220px] truncate" style={{ color: 'var(--text)' }} data-tip={readAloud.state.title}>
              {readAloud.state.title}
            </span>
            <span className="shrink-0 tabular-nums" style={{ color: 'var(--text-faint)' }}>
              {readAloud.state.lineCount > 0 && `${readAloud.state.lineIndex + 1} / ${readAloud.state.lineCount}`}
              {readAloud.state.paused
                ? ' 一時停止中'
                : readAloud.state.phase === 'synth' && <> 合成しています…<ElapsedLabel active /></>}
            </span>
            <button
              onClick={readAloud.prev}
              className="shrink-0 rounded-md border px-1.5 py-1 text-[11px]"
              style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
              aria-label="前の行へ"
              data-tip="前の行へ戻る(シーンの頭なら前のシーンの最後の行)"
            >
              <Icon name="skipBack" size={11} />
            </button>
            <button
              onClick={readAloud.state.paused ? readAloud.resume : readAloud.pause}
              className="inline-flex shrink-0 items-center gap-1 rounded-md border px-2 py-0.5 text-[11px]"
              style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
              data-tip={readAloud.state.paused ? '続きから読みます' : 'いまの行で止めます(続きから再開できます)'}
            >
              <Icon name={readAloud.state.paused ? 'play' : 'pause'} size={11} />
              {readAloud.state.paused ? '再開' : '一時停止'}
            </button>
            <button
              onClick={readAloud.next}
              className="shrink-0 rounded-md border px-1.5 py-1 text-[11px]"
              style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
              aria-label="次の行へ"
              data-tip="いまの行を飛ばして次の行へ(シーンの終わりなら次のシーンへ)"
            >
              <Icon name="skipForward" size={11} />
            </button>
            <VoiceRateSelect className="shrink-0" />
            <button
              onClick={readAloud.stop}
              className="shrink-0 rounded-md border px-2 py-0.5 text-[11px]"
              style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
              data-tip="読み上げを止める"
            >
              ■ 停止
            </button>
          </div>
        )}
        {readAloud.state.error && (
          <span className="text-[12px]" style={{ color: 'var(--danger-text)' }} data-tip={readAloud.state.error}>
            読み上げに失敗しました: {readAloud.state.error.slice(0, 120)}
          </span>
        )}
        <div className="flex overflow-hidden rounded-lg border" style={{ borderColor: 'var(--border-strong)' }}>
          {VIEW_MODES.map((v) => (
            <button
              key={v.id}
              onClick={() => {
                setViewMode(v.id)
                saveReaderSettings({ reader_view: v.id })
              }}
              className="px-2.5 py-1 text-[12px]"
              style={
                viewMode === v.id
                  ? { background: 'var(--accent-soft)', color: 'var(--text)' }
                  : { color: 'var(--text-faint)' }
              }
              data-tip={v.title}
            >
              {v.label}
            </button>
          ))}
        </div>
        <select
          value={style.fontId}
          onChange={(e) => style.setFontId(e.target.value)}
          className="rounded-lg border px-2 py-1 text-[12px]"
          style={selectStyle}
          data-tip="本文フォント(ローカルにインストールされているものが使われます)"
        >
          {FONT_OPTIONS.map((f) => (
            <option key={f.id} value={f.id}>
              {f.label}
            </option>
          ))}
        </select>
        <select
          value={fontSize}
          onChange={(e) => style.setFontSize(Number(e.target.value))}
          className="rounded-lg border px-2 py-1 text-[12px]"
          style={selectStyle}
          data-tip="本文の文字サイズ"
        >
          {FONT_SIZES.map((s) => (
            <option key={s.value} value={s.value}>
              {s.label}({s.value}px)
            </option>
          ))}
        </select>
        {/* 読む範囲: 全体(正史)か、章ひとつ。島・分岐の章も単独で読める */}
        {groups.length > 0 && (
          <select
            value={scopeGroupId ?? ''}
            onChange={(e) => {
              setScopeGroupId(e.target.value || null)
              setPageIndex(0)
            }}
            className="rounded-lg border px-2 py-1 text-[12px]"
            style={selectStyle}
            data-tip="読む範囲。章を選ぶとその章だけを流します(別ルートの章も読めます)"
          >
            <option value="">全体(正史)</option>
            {groups.map((g) => {
              const index = groups.filter((x) => x.on_canon).findIndex((x) => x.id === g.id)
              return (
                <option key={g.id} value={g.id}>
                  {g.on_canon ? `第${index + 1}章 ${g.title}` : `別ルート: ${g.title}`}
                </option>
              )
            })}
          </select>
        )}
        {/* 目次: 全体を読んでいて章があるときだけ。選ぶとその章の先頭へ移動 */}
        {!scopeGroup && headingGroups.length > 0 && (
          <select
            value=""
            onChange={(e) => {
              const groupId = e.target.value
              if (!groupId) return
              if (viewMode === 'page') {
                const page = pages.findIndex((p) => p.chapter?.id === groupId)
                if (page >= 0) goToPage(page)
              } else {
                document.getElementById(`reader-chapter-${groupId}`)?.scrollIntoView({ block: 'start' })
              }
            }}
            className="rounded-lg border px-2 py-1 text-[12px]"
            style={selectStyle}
            data-tip="章の先頭へ移動"
          >
            <option value="">目次</option>
            {headingGroups.map((g, i) => (
              <option key={g.id} value={g.id}>
                第{i + 1}章 {g.title}
              </option>
            ))}
          </select>
        )}
        {/* 文字送りはページモードの演出なので、そのときだけ出す */}
        {viewMode === 'page' && (
          <select
            value={typingSpeed}
            onChange={(e) => {
              const id = e.target.value as TypingSpeedId
              setTypingSpeed(id)
              saveReaderSettings({ reader_typing_speed: id })
            }}
            className="rounded-lg border px-2 py-1 text-[12px]"
            style={selectStyle}
            data-tip="ページを開いたときに文字が流れる速さ。クリックすればいつでも全文表示できます"
          >
            {TYPING_SPEEDS.map((s) => (
              <option key={s.id} value={s.id}>
                文字送り: {s.label}
              </option>
            ))}
          </select>
        )}
        {status && (
          <span className="text-[12px]" style={{ color: 'var(--text-dim)' }}>
            {status}
            {rendering && (
              <span className="ml-1 tabular-nums" style={{ color: 'var(--text-faint)' }}>
                <ElapsedLabel active={rendering} />
              </span>
            )}
          </span>
        )}
      </div>

      {/* 本文ビュー(縦読み / 挿絵分割: スクロール、ページ: 固定) */}
      {viewMode === 'page' ? (
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
          {scenes.length === 0 ? (
            <div className="pt-16 text-center text-[13px]" style={{ color: 'var(--text-faint)' }}>
              正史にシーンがありません。構造モードで物語を作成してください。
            </div>
          ) : (
            (() => {
              const chunk = pages[Math.min(pageIndex, Math.max(pages.length - 1, 0))]
              const scene = scenes[chunk?.sceneIndex ?? 0]
              if (!scene) return null
              const img = assetUrl(scene.node.image_path)
              const isLive = liveNodeId === scene.node.id
              const text = chunk?.text ?? null
              const typing = !isLive && text !== null && typedLen < text.length
              return (
                <>
                  <div className="mx-auto flex min-h-0 w-full max-w-5xl flex-1 flex-col overflow-hidden px-8 pt-6">
                    {/* 扉ページでも見出し行の高さを保つ(消すと本文エリアの実測が
                        ページごとに変わり、ページ分割が揺れてしまう) */}
                    {chunk?.chapter ? (
                      <div aria-hidden style={{ visibility: 'hidden' }}>
                        {renderSceneHeader(scene)}
                      </div>
                    ) : (
                      renderSceneHeader(scene)
                    )}
                    <div ref={pageAreaRef} className="relative flex min-h-0 flex-1 flex-col overflow-hidden">
                      {/* ページ分割の実測用(不可視。扉ページの間も測れるよう常時マウント) */}
                      <div
                        ref={measurerRef}
                        aria-hidden
                        className="invisible absolute left-0 top-0 whitespace-pre-wrap"
                        style={{ fontFamily: proseFont, fontSize, lineHeight: 1.9 }}
                      />
                      {chunk?.chapter ? (
                        // 章の扉ページ(タイトルのみ)
                        <div className="flex min-h-0 flex-1 flex-col items-center justify-center pb-16">
                          <div className="text-[12px] uppercase tracking-[0.35em]" style={{ color: 'var(--text-faint)' }}>
                            {chapterLabel(chunk.chapter.number)}
                          </div>
                          <h1
                            className="mt-3 text-center text-[26px] font-semibold"
                            style={{ color: 'var(--text)', fontFamily: proseFont }}
                          >
                            {chunk.chapter.title}
                          </h1>
                        </div>
                      ) : (
                        <>
                          {img && (
                            <div className="mb-4 flex min-h-0 shrink-0 justify-center" style={{ flexBasis: '42%' }}>
                              {isVideoAsset(scene.node.image_path) ? (
                                <CrossfadeLoopVideo src={img} fadeSeconds={videoFade} fill videoClassName="rounded-2xl" />
                              ) : (
                                <img src={img} decoding="async" className="max-h-full max-w-full rounded-2xl object-contain" />
                              )}
                            </div>
                          )}
                          <div
                            className={`relative min-h-0 flex-1 overflow-hidden ${isLive ? 'overflow-y-auto' : ''}`}
                            onClick={() => typing && text && skipTyping(text.length)}
                            data-tip={typing ? 'クリックで全文表示' : undefined}
                            style={typing ? { cursor: 'pointer' } : undefined}
                          >
                            {isLive || text === null
                              ? renderProse(scene)
                              : renderProse(scene, typing ? text.slice(0, typedLen) : text, typing, chunk?.start ?? 0)}
                          </div>
                        </>
                      )}
                    </div>
                  </div>
                  {/* ページ送り + シークバー */}
                  <div
                    className="shrink-0 border-t px-8 py-2.5"
                    style={{ background: 'var(--bg-sidebar)', borderColor: 'var(--border)' }}
                  >
                    <div className="mx-auto flex max-w-5xl items-center gap-3">
                      <button
                        onClick={() => goToPage(pageIndex - 1)}
                        disabled={pageIndex === 0}
                        className="shrink-0 rounded-lg border px-3 py-1 text-[12px] disabled:opacity-30"
                        style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
                      >
                        ◀ 前へ
                      </button>
                      <input
                        type="range"
                        min={0}
                        max={Math.max(pages.length - 1, 0)}
                        value={Math.min(pageIndex, Math.max(pages.length - 1, 0))}
                        onChange={(e) => goToPage(Number(e.target.value))}
                        className="settings-slider active min-w-0 flex-1"
                        data-tip="ドラッグで任意のページへジャンプ"
                      />
                      <span className="shrink-0 tabular-nums text-[12px]" style={{ color: 'var(--text-faint)' }}>
                        {Math.min(pageIndex, Math.max(pages.length - 1, 0)) + 1} / {Math.max(pages.length, 1)}
                      </span>
                      <button
                        onClick={() => goToPage(pageIndex + 1)}
                        disabled={pageIndex >= pages.length - 1}
                        className="shrink-0 rounded-md px-3 py-1 text-[12px] font-medium text-white disabled:opacity-40"
                        style={{ background: 'var(--accent)' }}
                      >
                        次へ ▶
                      </button>
                    </div>
                  </div>
                </>
              )
            })()
          )}
        </div>
      ) : (
      <div ref={containerRef} className="inspector-scrollbar min-h-0 flex-1 overflow-y-auto">
        <div className={`mx-auto px-6 py-8 ${viewMode === 'scroll' ? 'max-w-2xl' : 'max-w-5xl'}`}>
          {scenes.length === 0 && (
            <div className="pt-16 text-center text-[13px]" style={{ color: 'var(--text-faint)' }}>
              {scopeGroup
                ? `「${scopeGroup.title}」にシーンがありません。`
                : '正史にシーンがありません。構造モードで物語を作成してください。'}
            </div>
          )}
          {scenes.map((scene) => {
                const img = assetUrl(scene.node.image_path)
                const split = viewMode === 'split' && img
                const chapter = chapterByFirstScene.get(scene.node.id)
                return (
                  <div key={scene.node.id}>
                  {/* 章の先頭シーンの前に章見出しを挟む */}
                  {chapter && (
                    <div id={`reader-chapter-${chapter.id}`} className="mb-10 pt-2 text-center">
                      <div className="text-[11px] uppercase tracking-[0.35em]" style={{ color: 'var(--text-faint)' }}>
                        {chapterLabel(chapter.number)}
                      </div>
                      <h1
                        className="mt-1.5 text-[22px] font-semibold"
                        style={{ color: 'var(--text)', fontFamily: proseFont }}
                      >
                        {chapter.title}
                      </h1>
                    </div>
                  )}
                  <section id={`reader-scene-${scene.node.id}`} className="mb-12">
                    {renderSceneHeader(scene)}
                    {split ? (
                      <div className="gap-8 md:grid md:grid-cols-[minmax(0,5fr)_minmax(0,7fr)]">
                        <div className="mb-4 md:mb-0">
                          {/* 同じシーン内では左の挿絵が固定され、右の文章だけがスクロールする */}
                          {isVideoAsset(scene.node.image_path) ? (
                            <CrossfadeLoopVideo
                              src={img!}
                              fadeSeconds={videoFade}
                              className="mx-auto w-fit md:sticky md:top-4"
                              videoClassName="max-h-[70vh] rounded-2xl"
                            />
                          ) : (
                            <img src={img!} loading="lazy" decoding="async" className="mx-auto max-h-[70vh] max-w-full rounded-2xl md:sticky md:top-4" />
                          )}
                        </div>
                        <div>{renderProse(scene)}</div>
                      </div>
                    ) : (
                      <>
                        {img &&
                          (isVideoAsset(scene.node.image_path) ? (
                            <CrossfadeLoopVideo
                              src={img}
                              fadeSeconds={videoFade}
                              className="mx-auto mb-4 w-fit"
                              videoClassName="max-h-96 rounded-2xl"
                            />
                          ) : (
                            <img src={img} loading="lazy" decoding="async" className="mx-auto mb-4 max-h-96 max-w-full rounded-2xl" />
                          ))}
                        {renderProse(scene)}
                      </>
                    )}
                  </section>
                  </div>
                )
              })}
        </div>
      </div>
      )}
    </div>
  )
}
