import { WorkspaceContext, type ProductionTarget } from './Workspace'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, initApi } from './api'
import ComfyBar from './ComfyBar'
import TtsBar from './TtsBar'
import ModelBar from './ModelBar'
import StatusBar from './StatusBar'
import TooltipHost from './Tooltip'
import ConfirmDialogHost, { askConfirm } from './ConfirmDialog'
import NewLibraryDialog from './NewLibraryDialog'
import { notifyGraphChanged, useAnyTask, useProductionLocked } from './tasks'
import BulkUpdateHost from './BulkUpdateDialog'
import { isBulkUpdateTask, openBulkUpdate } from './bulkUpdate'
import { showStatusNotice } from './statusNotice'
import { setExternalActive } from './externalActivity'

// 画面を読み直す前に預けておく、読み直した後に出す通知(取り込みの結果)
const PENDING_NOTICE_KEY = 'pendingStatusNotice'
import { installWriteLockGuard } from './writeLock'
import StructureMode from './modes/StructureMode'
import ReaderMode from './modes/ReaderMode'
import CharactersMode from './modes/CharactersMode'
import SettingsMode from './modes/SettingsMode'
import { useModalEscape } from './useEscapeKey'

type Mode = 'structure' | 'reader' | 'characters'

const MODES: Array<{ id: Mode; label: string }> = [
  { id: 'structure', label: '構造' },
  { id: 'characters', label: '資料庫' },
  { id: 'reader', label: '鑑賞' }
]

function FolderIcon(): React.JSX.Element {
  return (
    <svg
      width="15"
      height="15"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
    </svg>
  )
}

function GearIcon(): React.JSX.Element {
  return (
    <svg
      width="17"
      height="17"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <circle cx="12" cy="12" r="3" />
      <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
    </svg>
  )
}

function normalizePath(path: string): string {
  return path.replaceAll('\\', '/').replace(/\/+$/, '').toLowerCase()
}

function baseName(path: string): string {
  return path.split(/[\\/]/).filter(Boolean).pop() ?? path
}

function LibraryMenu(): React.JSX.Element {
  const [current, setCurrent] = useState<string | null>(null)
  const [recents, setRecents] = useState<string[]>([])
  const [defaultParent, setDefaultParent] = useState('')
  const [open, setOpen] = useState(false)
  const [creating, setCreating] = useState(false)
  const menuRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    void window.storyGraph.getLibraryInfo().then((info) => {
      setCurrent(info.current)
      setRecents(info.recents)
      setDefaultParent(info.defaultParent)
    })
  }, [])

  useEffect(() => {
    if (!open) return
    const close = (e: MouseEvent): void => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setOpen(false)
    }
    window.addEventListener('mousedown', close)
    return () => window.removeEventListener('mousedown', close)
  }, [open])

  const applyRoot = async (root: string): Promise<void> => {
    try {
      await window.storyGraph.switchLibrary(root)
      await api.switchLibrary(root)
    } catch (e) {
      // 失敗を未処理の reject にすると、メニューが閉じるだけで何も起きないように見える
      showStatusNotice(`ライブラリを切り替えられませんでした: ${String(e)}`)
      return
    }
    window.location.reload()
  }

  // ライブラリの無いフォルダへ黙って切り替えると空のライブラリができ、物語が消えたように見えるので確認する
  const confirmCreateHere = (root: string, reason: string): Promise<boolean> =>
    askConfirm(`${reason}\nここに新しいライブラリを作りますか?\n${root}`, '作成')

  const handleOpen = async (): Promise<void> => {
    const picked = await window.storyGraph.chooseLibrary()
    if (!picked) return
    if (!picked.isLibrary && !(await confirmCreateHere(picked.root, `「${baseName(picked.root)}」はライブラリではありません。`))) return
    await applyRoot(picked.root)
  }

  const handleRecent = async (root: string): Promise<void> => {
    const exists = await window.storyGraph.isLibrary(root)
    if (!exists && !(await confirmCreateHere(root, `「${baseName(root)}」にライブラリが見つかりません。移動か削除をした可能性があります。`))) return
    await applyRoot(root)
  }

  return (
    <div className="relative" ref={menuRef}>
      <button
        onClick={() => setOpen((v) => !v)}
        // 右の TTS / ComfyUI(ServiceBar)と同じ大きさ・枠・文字サイズに揃える
        className="flex min-w-[150px] items-center gap-2 rounded-lg border px-3 py-1 text-[12.5px] transition-colors"
        style={{ background: 'var(--bg-elevated)', borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
        data-tip={current ?? undefined}
      >
        <span className="flex shrink-0" style={{ color: 'var(--text-faint)' }}>
          <FolderIcon />
        </span>
        <span className="min-w-0 max-w-40 flex-auto truncate text-center">{current ? baseName(current) : '…'}</span>
        {/* 左のアイコンと同じ幅にして、名前をボタンの中央に置く */}
        <span className="w-[15px] shrink-0 text-center" style={{ color: 'var(--text-faint)' }}>▾</span>
      </button>
      {open && (
        <div
          className="absolute left-0 top-8 z-50 w-72 rounded-xl border p-1.5 shadow-lg shadow-black/40"
          style={{ background: 'var(--bg-card)', borderColor: 'var(--border-strong)' }}
        >
          <div className="px-2 py-1 text-[11px] uppercase tracking-[0.14em]" style={{ color: 'var(--text-faint)' }}>
            Library
          </div>
          {recents.map((root) => {
            const isCurrent = current !== null && normalizePath(root) === normalizePath(current)
            return (
              <button
                key={root}
                onClick={() => {
                  setOpen(false)
                  if (!isCurrent) void handleRecent(root)
                }}
                className="block w-full truncate rounded-lg px-2 py-1.5 text-left text-[12px]"
                style={isCurrent ? { background: 'var(--accent-soft)', color: 'var(--text)' } : { color: 'var(--text-dim)' }}
                data-tip={root}
              >
                {baseName(root)}
                <span className="ml-1.5 text-[10px]" style={{ color: 'var(--text-faint)' }}>
                  {root}
                </span>
              </button>
            )
          })}
          <button
            onClick={() => {
              setOpen(false)
              setCreating(true)
            }}
            className="mt-1 block w-full rounded-lg border border-dashed px-2 py-1.5 text-left text-[12px]"
            style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
          >
            + 新しいライブラリ…
          </button>
          <button
            onClick={() => {
              setOpen(false)
              void handleOpen()
            }}
            className="block w-full rounded-lg px-2 py-1.5 text-left text-[12px]"
            style={{ color: 'var(--text-dim)' }}
          >
            フォルダを開く…
          </button>
        </div>
      )}
      {creating && (
        <NewLibraryDialog
          defaultParent={defaultParent}
          onCancel={() => setCreating(false)}
          onCreated={(root) => {
            setCreating(false)
            void applyRoot(root)
          }}
        />
      )}
    </div>
  )
}

export default function App(): React.JSX.Element {
  const productionLocked = useProductionLocked()
  const bulkRunning = useAnyTask(isBulkUpdateTask)
  // 制作中は「書き換えだけ」を止める(見るための操作は通す)。仕組みは writeLock.ts
  useEffect(() => installWriteLockGuard(), [])
  const [mode, setMode] = useState<Mode>('structure')
  const [chatHost, setChatHost] = useState<HTMLDivElement | null>(null)
  const [toolbarHost, setToolbarHost] = useState<HTMLDivElement | null>(null)
  const [chatOpen, setChatOpen] = useState(() => localStorage.getItem('chatDrawerOpen') === '1')
  const [chatWidth, setChatWidth] = useState(() => {
    const saved = Number(localStorage.getItem('workspaceChatWidth'))
    return saved >= 320 && saved <= 900 ? saved : 440
  })
  const [manual, setManual] = useState(false)
  const [revision, setRevision] = useState(0)
  const libraryDirty = useRef(false)
  const [productionTarget, setProductionTarget] = useState<ProductionTarget | null>(null)
  const followTarget = useCallback((target: ProductionTarget | null) => {
    if (target && libraryDirty.current) return
    // 同じ対象なら前のオブジェクトを保つ。制作の進捗イベントごとに新しいオブジェクトを
    // 入れると Context の値が変わり、全モードが描き直される
    setProductionTarget((prev) => (prev && target && prev.kind === target.kind && prev.id === target.id ? prev : target))
    if (target) setMode(target.kind === 'scene' || target.kind === 'chapter' ? 'structure' : 'characters')
  }, [])
  const [jumpTo, setJumpTo] = useState<{ id: string; seq: number } | null>(null)
  const openScene = useCallback((nodeId: string) => {
    setSelectedNodeId(nodeId)
    setJumpTo({ id: nodeId, seq: Date.now() })
    setMode('structure')
  }, [])
  const changed = useCallback(() => setRevision((value) => value + 1), [])
  const toggleChat = useCallback(() => setChatOpen((value) => {
    localStorage.setItem('chatDrawerOpen', value ? '0' : '1')
    return !value
  }), [])
  const resizeChat = (event: React.PointerEvent<HTMLDivElement>): void => {
    event.currentTarget.setPointerCapture(event.pointerId)
    event.preventDefault()
  }

  // モードをまたいで持ち回る「いま見ているシーン」。構造モードでは選択シーン、
  // 鑑賞モードでは読んでいるシーンが入り、モードを切り替えるとそこへ飛ぶ
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null)
  // 構造モードで見ていた章。鑑賞モードを開いたときのスコープになる(null = 全体)
  const [readerScopeGroupId, setReaderScopeGroupId] = useState<string | null>(null)
  // 構造モードで範囲選択している数。ステータスバーに出す(2 件以上のときだけ)
  const [selectedCount, setSelectedCount] = useState(0)
  const [settingsOpen, setSettingsOpen] = useState(false)
  // 設定ポップアップを閉じるたびに増える。設定を読んでいる画面の再取得トリガー
  const [settingsVersion, setSettingsVersion] = useState(0)
  const [backendReady, setBackendReady] = useState<boolean | null>(null)
  const [backendError, setBackendError] = useState<string | null>(null)
  // 右下の通知。path があるとクリックで保存先を開ける
  const [toast, setToast] = useState<{ title: string; detail?: string; path?: string } | null>(null)
  const toastTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  // 読み直す前に預けた通知があれば出す(ステータスバーが購読を始めてから)
  useEffect(() => {
    const message = sessionStorage.getItem(PENDING_NOTICE_KEY)
    if (!message) return
    sessionStorage.removeItem(PENDING_NOTICE_KEY)
    const timer = window.setTimeout(() => showStatusNotice(message), 600)
    return () => window.clearTimeout(timer)
  }, [])

  // 設定ポップアップを閉じるとき、設定を読んでいる画面(モデルバー・構造モード)を同期させる
  const closeSettings = (): void => {
    setSettingsOpen(false)
    setSettingsVersion((v) => v + 1)
  }
  const escRef = useModalEscape(closeSettings)

  // 外部の LLM(MCP)が書き込んだら読み直す(docs/design/mcp.md §9)。書き込みの回数を 2 秒ごとに見て、
  // 進んでいたら制作チャットの変更と同じ経路(構造 = notifyGraphChanged、資料庫 = changed)で知らせる。
  // 作業が来ている間は、いま触っている対象を遅れずに追えるよう 0.7 秒ごとに見る(§9.1)
  useEffect(() => {
    if (backendReady !== true) return
    let cancelled = false
    let seen: { story: number; library: number } | null = null
    let working = false
    let timer: ReturnType<typeof setTimeout> | undefined
    const poll = async (): Promise<void> => {
      if (document.visibilityState === 'hidden') return
      try {
        const status = await api.externalStatus()
        if (cancelled) return
        working = !!status.active
        setExternalActive(status.active ?? null)
        const previous = seen
        seen = { story: status.story, library: status.library }
        if (!previous) return // 最初の 1 回は、いまの番号を覚えるだけ
        const storyChanged = status.story !== previous.story
        const libraryChanged = status.library !== previous.library
        if (storyChanged) notifyGraphChanged()
        if (libraryChanged) changed()
        if ((storyChanged || libraryChanged) && status.last) {
          showStatusNotice(`外部から変更: ${status.last.title || '(無題)'}`)
        }
      } catch {
        // 取れなかったら次の回で見る
      }
    }
    const loop = async (): Promise<void> => {
      await poll()
      if (!cancelled) timer = setTimeout(() => void loop(), working ? 700 : 2000)
    }
    void loop()
    const onVisible = (): void => {
      if (document.visibilityState === 'visible') void poll()
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      cancelled = true
      clearTimeout(timer)
      setExternalActive(null)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [backendReady, changed])

  useEffect(() => {
    // ドロップゾーン外への誤ドロップでウィンドウがファイル表示に遷移するのを防ぐ
    const prevent = (e: DragEvent): void => e.preventDefault()
    window.addEventListener('dragover', prevent)
    window.addEventListener('drop', prevent)
    return () => {
      window.removeEventListener('dragover', prevent)
      window.removeEventListener('drop', prevent)
    }
  }, [])

  useEffect(() => {
    // F12 スクリーンショット保存の通知。クリックする余裕を持たせるため長めに出す
    const off = window.storyGraph.onScreenshotSaved((path) => {
      setToast({ title: 'スクリーンショットを保存しました', detail: baseName(path), path })
      if (toastTimer.current) clearTimeout(toastTimer.current)
      toastTimer.current = setTimeout(() => setToast(null), 6000)
    })
    return off
  }, [])

  useEffect(() => {
    return () => {
      if (toastTimer.current) clearTimeout(toastTimer.current)
    }
  }, [])

  const dismissToast = (): void => {
    if (toastTimer.current) clearTimeout(toastTimer.current)
    setToast(null)
  }

  // 通知クリック: 保存先フォルダをエクスプローラーで開き、通知を閉じる
  const openToastPath = (): void => {
    if (!toast?.path) return
    void window.storyGraph.revealInFolder(toast.path)
    dismissToast()
  }

  useEffect(() => {
    let cancelled = false
    const tryInit = async (attempt: number): Promise<void> => {
      // initApi 自体の例外(IPC 失敗など)もリトライ / エラー表示の経路に乗せる
      let baseUrl: string | null = null
      let error: string | null = null
      try {
        ;({ baseUrl, error } = await initApi())
      } catch (e) {
        error = String(e)
      }
      if (cancelled) return
      if (baseUrl) {
        // 再利用した sidecar が別のライブラリを開いている場合に備えて同期する
        try {
          const [info, lib] = await Promise.all([window.storyGraph.getLibraryInfo(), api.getLibrary()])
          if (lib.root === null || normalizePath(lib.root) !== normalizePath(info.current)) {
            await api.switchLibrary(info.current)
          }
        } catch (e) {
          console.error('library sync failed:', e)
        }
        if (cancelled) return
        setBackendReady(true)
        setBackendError(null)
        return
      }
      if (attempt < 20) {
        setTimeout(() => void tryInit(attempt + 1), 1000)
      } else {
        setBackendReady(false)
        setBackendError(error)
      }
    }
    void tryInit(0)
    return () => {
      cancelled = true
    }
  }, [])

  // Context の値は中身が変わったときだけ作り直す。毎レンダー新しいオブジェクトを渡すと、
  // シーンの選択や通知で App が再レンダーされるたびに全モードが再レンダーされる
  const workspaceValue = useMemo(
    () => ({ mode, chatHost, toolbarHost, chatOpen, toggleChat, manual, setManual, revision, changed, libraryDirty, productionTarget, followTarget, openScene }),
    [mode, chatHost, toolbarHost, chatOpen, toggleChat, manual, revision, changed, productionTarget, followTarget, openScene]
  )

  return (
    <WorkspaceContext.Provider value={workspaceValue}>
    <div className="flex h-screen flex-col" style={{ background: 'var(--bg)' }}>
      {/* 上部バー: 左=ライブラリ / 中央=モデル選択 / 右=TTS・ComfyUI 状態 + 設定 */}
      <header
        inert={productionLocked}
        className="relative z-30 flex h-10 shrink-0 items-center border-b px-3"
        style={{ background: 'var(--bg-sidebar)', borderColor: 'var(--border)' }}
      >
        <div className="absolute left-3 top-1/2 -translate-y-1/2">
          {backendReady === true && <LibraryMenu />}
        </div>
        <div className="mx-auto flex items-center">
          {backendReady === true && <ModelBar refreshKey={settingsVersion} />}
        </div>
        <div className="absolute right-3 top-1/2 flex -translate-y-1/2 items-center gap-3">
          {backendReady === true && <TtsBar />}
          {backendReady === true && <ComfyBar />}
          <button
            onClick={() => setSettingsOpen(true)}
            disabled={backendReady !== true}
            className="rounded-lg p-1.5 transition-colors disabled:opacity-40"
            style={{ color: 'var(--text-dim)' }}
            aria-label="設定"
            data-tip="設定"
          >
            <GearIcon />
          </button>
        </div>
      </header>
      {/* 下段メニューバー: モード切替 */}
      <nav
        className="flex h-9 shrink-0 items-center gap-1 border-b px-3"
        style={{ background: 'var(--bg-sidebar)', borderColor: 'var(--border)' }}
      >
        {MODES.map((m) => (
          <button
            key={m.id}
            onClick={() => setMode(m.id)}
            disabled={productionLocked && m.id === 'reader'}
            data-tip={productionLocked && m.id === 'reader' ? '制作が終わるか停止してから鑑賞できます' : undefined}
            className="rounded-lg px-3 py-1 text-[13px] transition-colors disabled:opacity-50"
            style={
              mode === m.id
                ? { background: 'var(--accent-soft)', color: 'var(--text)' }
                : { color: 'var(--text-dim)' }
            }
          >
            {m.label}
          </button>
        ))}
        {/* そのモードの操作を置く場所(構造モードはツールバーをここへ portal で出す) */}
        <div ref={setToolbarHost} className="flex h-full min-w-0 flex-1 items-center" />
        {/* まとめて更新(docs/design/bulk-update.md)。作品全体が相手なので、どのモードからも押せる */}
        <button
          onClick={openBulkUpdate}
          disabled={backendReady !== true || bulkRunning || productionLocked}
          className="mr-1 rounded-md border px-2 py-0.5 text-[11px] disabled:opacity-50"
          style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
          data-tip={
            bulkRunning
              ? 'まとめて更新を実行中です(ステータスバーから中止できます)'
              : productionLocked
                ? '制作が終わるか停止してから実行できます'
                : '古くなったイベント・章のまとめ・清書・台本を、選んで順に作り直します'
          }
        >
          まとめて更新
        </button>
        {mode !== 'reader' && <button onClick={toggleChat}
          className="ml-auto rounded-md border px-2 py-0.5 text-[11px]"
          style={{ borderColor: 'var(--border-strong)', color: chatOpen ? 'var(--text)' : 'var(--text-dim)', background: chatOpen ? 'var(--accent-soft)' : undefined }}
          aria-expanded={chatOpen} data-tip="共通チャットの表示を切り替える">チャット</button>}
      </nav>
      <div className="flex min-h-0 flex-1 overflow-hidden">
        {backendReady === false ? (
          <div className="flex h-full items-center justify-center">
            <div
              className="max-w-lg rounded-2xl border p-6 text-[13px] leading-relaxed"
              style={{ background: 'var(--bg-card)', borderColor: 'var(--border)', color: 'var(--text-dim)' }}
            >
              バックエンドの起動に失敗しました。
              <br />
              {backendError}
            </div>
          </div>
        ) : backendReady === null ? (
          <div className="flex h-full items-center justify-center text-[13px]" style={{ color: 'var(--text-faint)' }}>
            バックエンドを起動しています…
          </div>
        ) : (
          <>
            <div className="min-w-0 flex-1" style={{ display: mode === 'structure' ? 'block' : 'none' }}>
              <StructureMode
                settingsVersion={settingsVersion}
                focusNodeId={selectedNodeId}
                jumpTo={jumpTo}
                onSelectedNodeChange={setSelectedNodeId}
                onSelectionCountChange={setSelectedCount}
                onReaderScopeChange={setReaderScopeGroupId}
              />
            </div>
            {mode === 'reader' && (
              <div className="min-w-0 flex-1"><ReaderMode
                focusNodeId={selectedNodeId}
                initialGroupId={readerScopeGroupId}
                onCurrentSceneChange={setSelectedNodeId}
              /></div>
            )}
            <div className="min-w-0 flex-1" style={{ display: mode === 'characters' ? 'block' : 'none' }}
              data-write-locked={productionLocked && !manual ? 'true' : undefined}><CharactersMode /></div>
            <div className="min-h-0 shrink-0" style={{ display: chatOpen && mode !== 'reader' ? 'flex' : 'none', width: chatWidth, maxWidth: '60%' }}>
              <div role="separator" aria-label="チャットの幅" aria-orientation="vertical"
                onPointerDown={resizeChat}
                onPointerMove={(event) => {
                  if (!event.currentTarget.hasPointerCapture(event.pointerId)) return
                  const width = Math.max(320, Math.min(900, window.innerWidth * 0.6, window.innerWidth - event.clientX))
                  setChatWidth(width)
                  localStorage.setItem('workspaceChatWidth', String(width))
                }}
                className="relative w-px shrink-0 cursor-col-resize" style={{ background: 'var(--border)', touchAction: 'none' }}
                data-tip="ドラッグでチャットの幅を変更">
                <div className="absolute inset-y-0 -left-1 -right-1 z-10" />
              </div>
              <div ref={setChatHost} className="flex min-h-0 min-w-0 flex-1 flex-col" />
            </div>
          </>
        )}
      </div>
      <StatusBar backendReady={backendReady === true} selectedCount={mode === 'structure' ? selectedCount : 0} />
      {/* ツールチップの共有ホスト。アプリ全体で 1 つだけ置く(Tooltip.tsx) */}
      <TooltipHost />
      {/* window.confirm / alert の代わり。アプリ全体で 1 つだけ置く(ConfirmDialog.tsx) */}
      <ConfirmDialogHost />
      {/* まとめて更新の選ぶ画面と結果。走らせた画面を離れていても結果を出すので、ここに 1 つ置く */}
      <BulkUpdateHost />
      {/* 設定ポップアップ */}
      {settingsOpen && (
        <div
          ref={escRef}
          className="fixed inset-0 z-50 flex items-center justify-center"
          style={{ background: 'rgba(0,0,0,0.6)' }}
        >
          <div
            className="flex h-[85vh] w-[900px] max-w-[94vw] flex-col overflow-hidden rounded-2xl border shadow-xl shadow-black/50"
            style={{ background: 'var(--bg-card)', borderColor: 'var(--border-strong)' }}
            onClick={(e) => e.stopPropagation()}
          >
            <div
              className="flex shrink-0 items-center justify-between border-b px-4 py-2.5"
              style={{ borderColor: 'var(--border)' }}
            >
              <h3 className="text-[14px] font-semibold" style={{ color: 'var(--text)' }}>
                設定
              </h3>
              {/* 高さいっぱいの大きなモーダルだけ、ヘッダーの右端に ✕(スタイルガイドのモーダルの節) */}
              <button
                onClick={closeSettings}
                className="flex h-6 w-6 items-center justify-center rounded-md text-[13px] leading-none hover:bg-[var(--accent-soft)]"
                style={{ color: 'var(--text-dim)' }}
                aria-label="閉じる"
                data-tip="閉じる"
              >
                ✕
              </button>
            </div>
            <div className="min-h-0 flex-1">
              <SettingsMode
                onImported={(message) => {
                  // 取り込んだ作品を見せるために、画面ごと読み直す。データだけを読み直すと、構造の画面が
                  // 空のときの配置(「結末」が先頭の近く)を持ち続けて、取り込んだ章と並びが食い違う。
                  // 空のライブラリへの取り込みなので、失う編集中の内容は無い。結果は読み直した後に知らせる
                  sessionStorage.setItem(PENDING_NOTICE_KEY, message)
                  window.location.reload()
                }}
              />
            </div>
          </div>
        </div>
      )}
      {toast && (
        <div
          className="fixed bottom-10 right-4 z-50 flex w-[300px] items-start gap-2 rounded-xl border px-3.5 py-2.5 text-[12px] shadow-lg shadow-black/40"
          style={{ background: 'var(--bg-card)', borderColor: 'var(--border-strong)', color: 'var(--text)' }}
        >
          <button
            onClick={openToastPath}
            disabled={!toast.path}
            className="min-w-0 flex-1 text-left"
            data-tip={toast.path ?? undefined}
          >
            <div className="truncate font-medium">{toast.title}</div>
            {toast.detail && (
              <div className="truncate text-[11px]" style={{ color: 'var(--text-dim)' }}>
                {toast.detail}
              </div>
            )}
            {toast.path && (
              <div className="mt-1 text-[11px]" style={{ color: 'var(--accent)' }}>
                クリックで保存先を開く
              </div>
            )}
          </button>
          <button
            onClick={dismissToast}
            className="shrink-0 rounded-md px-1 leading-none"
            style={{ color: 'var(--text-faint)' }}
            aria-label="閉じる"
            data-tip="閉じる"
          >
            ✕
          </button>
        </div>
      )}
    </div>
    </WorkspaceContext.Provider>
  )
}
