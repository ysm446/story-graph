import { useEffect, useRef, useState } from 'react'
import { Icon } from './icons'
import {
  api,
  isAbortError,
  ttsModelUpdateStream,
  type TtsModel,
  type TtsModelCheck,
  type TtsModels
} from './api'
import { useElapsedSeconds } from './useElapsed'
import { fmtBytes } from './modes/settings/format'
import { askConfirm } from './ConfirmDialog'

// 設定 →「音声読み上げ」の「モデルの版」。いまのエンジンが使う Hugging Face のモデルの版を見せ、
// 更新の確認・更新・前の版に戻す・使っていない版を消す(docs/design/voice.md §2.3)。
// 版は固定してあり、上流に新しい版が出ても勝手には追わない(起動のたびに取りに行って止まるのを避けるため)
export default function VoiceModelVersions({ engineId }: { engineId: string | undefined }): React.JSX.Element | null {
  const [data, setData] = useState<TtsModels | null>(null)
  const [checks, setChecks] = useState<Record<string, TtsModelCheck>>({})
  const [checking, setChecking] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [updating, setUpdating] = useState<string | null>(null)
  const [progress, setProgress] = useState<{ label: string | null; bytes: number; total: number }>({
    label: null,
    bytes: 0,
    total: 0
  })
  const [notice, setNotice] = useState<Record<string, string>>({})
  const abortRef = useRef<AbortController | null>(null)
  const checkElapsed = useElapsedSeconds(checking)
  const updateElapsed = useElapsedSeconds(updating !== null)

  const refresh = async (): Promise<void> => {
    try {
      setData(await api.ttsModels())
    } catch (e) {
      setError(String(e))
    }
  }

  useEffect(() => {
    // エンジンを切り替えたら、そのエンジンのモデルを読み直す(確認の結果は前のエンジンのものなので捨てる)
    setChecks({})
    setNotice({})
    void refresh()
  }, [engineId])

  useEffect(() => () => abortRef.current?.abort(), [])

  if (!data || data.models.length === 0) return null

  const handleCheck = async (): Promise<void> => {
    setChecking(true)
    setError(null)
    setNotice({})
    try {
      const { results } = await api.ttsModelsCheck()
      setChecks(Object.fromEntries(results.map((r) => [r.repo, r])))
    } catch (e) {
      setError(String(e))
    } finally {
      setChecking(false)
    }
  }

  const handleUpdate = async (model: TtsModel, check: TtsModelCheck): Promise<void> => {
    if (!check.latest) return
    const controller = new AbortController()
    abortRef.current = controller
    setUpdating(model.repo)
    setError(null)
    setProgress({ label: null, bytes: 0, total: check.download_bytes ?? 0 })
    let done = false
    try {
      await ttsModelUpdateStream(
        {
          repo: model.repo,
          revision: check.latest,
          changed_files: check.changed_files ?? [],
          download_bytes: check.download_bytes ?? 0
        },
        (p) => {
          if (p.phase === 'step') setProgress((prev) => ({ ...prev, label: p.label }))
          else if (p.phase === 'progress') setProgress((prev) => ({ ...prev, bytes: p.bytes, total: p.total }))
          else if (p.phase === 'done') {
            done = true
            setNotice((n) => ({ ...n, [model.repo]: `${short(p.revision)} に更新しました(${p.seconds} 秒)` }))
          } else if (p.phase === 'error') setError(p.message)
        },
        controller.signal
      )
      if (done) setChecks((c) => ({ ...c, [model.repo]: { ...check, state: 'latest', current: check.latest! } }))
    } catch (e) {
      if (isAbortError(e)) setNotice((n) => ({ ...n, [model.repo]: '中止しました(版は切り替えていません)' }))
      else setError(String(e))
    } finally {
      abortRef.current = null
      setUpdating(null)
      void refresh()
    }
  }

  const handleRevert = async (model: TtsModel): Promise<void> => {
    setError(null)
    try {
      const next = await api.ttsModelRevert(model.repo)
      setData(next)
      setChecks((c) => {
        const { [model.repo]: _, ...rest } = c
        return rest
      })
      setNotice((n) => ({
        ...n,
        [model.repo]: `${short(model.previous ?? '')} に戻しました${next.stopped ? '(動いていたサーバーを止めました)' : ''}`
      }))
    } catch (e) {
      setError(String(e))
    }
  }

  const handleCleanup = async (model: TtsModel): Promise<void> => {
    const ok = await askConfirm(
      `${model.repo} の、どのエンジンも使っていない版と途中で切れた取得の残り(${fmtBytes(model.unused_bytes)})を消しますか?\n` +
        'いまの版・前の版・定義の既定の版は残します。',
      '削除'
    )
    if (!ok) return
    setError(null)
    try {
      const next = await api.ttsModelCleanup(model.repo)
      setData(next)
      setNotice((n) => ({ ...n, [model.repo]: `${fmtBytes(next.freed_bytes)} を消しました` }))
    } catch (e) {
      setError(String(e))
    }
  }

  return (
    <div className="settings-card">
      <div className="settings-field">
        <div className="settings-field-header">
          <span className="settings-field-label">モデルの版</span>
          <div className="settings-field-controls">
            {checking && (
              <span className="text-[12px]" style={{ color: 'var(--text-dim)' }}>
                確認しています…
                <span className="ml-1 tabular-nums" style={{ color: 'var(--text-faint)' }}>
                  ({checkElapsed}s)
                </span>
              </span>
            )}
            <button
              onClick={() => void handleCheck()}
              disabled={checking || updating !== null}
              className="rounded-md border px-2 py-0.5 text-[11px] disabled:opacity-50"
              style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
              data-tip="Hugging Face に新しい版が出ているか、使うファイルが変わったかを調べます(取得はしません)"
            >
              更新を確認
            </button>
          </div>
        </div>
        {error && (
          <p className="whitespace-pre-wrap text-[12px]" style={{ color: 'var(--danger-text)' }}>
            {error}
          </p>
        )}
        <p className="settings-field-hint">
          サーバーが Hugging Face から取得するモデルの版を固定しています。上流に新しい版が出ても勝手には追わず、ここで「更新」したときだけ取得して切り替えます。
          取得が終わるまでは今の版のまま使えます。版を変えると、その版で読み上げた音声は作り直しになります。
        </p>
      </div>
      {data.models.map((m) => (
        <ModelRow
          key={m.repo}
          model={m}
          check={checks[m.repo]}
          notice={notice[m.repo]}
          updating={updating === m.repo}
          locked={updating !== null || checking || data.busy.includes(m.repo)}
          progress={progress}
          updateElapsed={updateElapsed}
          onUpdate={(c) => void handleUpdate(m, c)}
          onAbort={() => abortRef.current?.abort()}
          onRevert={() => void handleRevert(m)}
          onCleanup={() => void handleCleanup(m)}
        />
      ))}
    </div>
  )
}

function short(rev: string): string {
  return rev.slice(0, 7)
}

function day(iso: string | undefined): string {
  return iso ? iso.slice(0, 10) : ''
}

function ModelRow({
  model,
  check,
  notice,
  updating,
  locked,
  progress,
  updateElapsed,
  onUpdate,
  onAbort,
  onRevert,
  onCleanup
}: {
  model: TtsModel
  check: TtsModelCheck | undefined
  notice: string | undefined
  updating: boolean
  locked: boolean
  progress: { label: string | null; bytes: number; total: number }
  updateElapsed: number
  onUpdate: (check: TtsModelCheck) => void
  onAbort: () => void
  onRevert: () => void
  onCleanup: () => void
}): React.JSX.Element {
  const isDefault = model.revision === model.default_revision
  return (
    <div className="settings-field">
      <div className="settings-field-header">
        <span className="settings-field-label">{model.label}</span>
        <div className="settings-field-controls" role="status">
          <span
            className="inline-block h-2 w-2 rounded-full"
            style={{ background: model.cached ? 'var(--ok)' : 'var(--text-faint)' }}
          />
          <span className="text-[12px]" style={{ color: 'var(--text-dim)' }}>
            {model.cached ? '手元にあります' : '未取得(次の起動で取得します)'}
          </span>
        </div>
      </div>
      <div
        className="flex items-center gap-2 rounded-lg border px-3 py-1.5 text-[12px]"
        style={{ background: 'var(--bg-elevated)', borderColor: 'var(--border)' }}
      >
        <span className="min-w-0 flex-1 truncate" style={{ color: 'var(--text)' }} data-tip={model.repo}>
          {model.repo}
        </span>
        <span className="shrink-0 font-mono tabular-nums" style={{ color: 'var(--text-dim)' }} data-tip={model.revision}>
          {short(model.revision)}
        </span>
        <span className="shrink-0 rounded px-1 text-[10px]" style={{ background: 'var(--bg-input)', color: 'var(--text-faint)' }}>
          {isDefault ? '既定' : '更新済み'}
        </span>
      </div>

      {check && <CheckResult check={check} />}

      {updating && (
        <div className="flex items-center justify-between gap-2">
          <span className="min-w-0 truncate text-[12px]" style={{ color: 'var(--text-dim)' }}>
            {progress.label ?? '準備しています…'}
            {progress.bytes > 0 && (
              <span className="ml-1 tabular-nums">
                {fmtBytes(progress.bytes)}
                {progress.total > 0 && ` / ${fmtBytes(progress.total)}`}
              </span>
            )}
            <span className="ml-1 tabular-nums" style={{ color: 'var(--text-faint)' }}>
              ({updateElapsed}s)
            </span>
          </span>
          <button
            onClick={onAbort}
            className="shrink-0 rounded-md border px-2 py-0.5 text-[12px]"
            style={{ borderColor: 'rgba(239,68,68,0.5)', color: 'var(--danger)' }}
            data-tip="取得をやめます。版は今のままです(途中まで取ったファイルは「使っていない版を消す」で消せます)"
          >
            中止
          </button>
        </div>
      )}

      {notice && !updating && (
        <p className="text-[12px]" style={{ color: 'var(--text-dim)' }}>
          {notice}
        </p>
      )}

      {!updating && (check?.state === 'changed' || model.previous_cached || model.unused_bytes > 0) && (
        <div className="flex flex-wrap items-center gap-2">
          {check?.state === 'changed' && check.latest && (
            <button
              onClick={() => onUpdate(check)}
              disabled={locked}
              className="rounded-md border px-2 py-0.5 text-[11px] disabled:opacity-50"
              style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
              data-tip={`${short(check.latest)} を取得し、終わったら切り替えます。動いているサーバーは止めます(次の読み上げで新しい版で起動します)`}
            >
              <span className="inline-flex items-center gap-1">
                <Icon name="download" size={12} />
                {short(check.latest)} に更新
              </span>
            </button>
          )}
          {model.previous_cached && model.previous && (
            <button
              onClick={onRevert}
              disabled={locked}
              className="inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-[11px] disabled:opacity-50"
              style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
              data-tip={`前に使っていた版(${short(model.previous)})に戻します。取得はしません`}
            >
              <Icon name="rotateCcw" size={12} />
              前の版に戻す
            </button>
          )}
          {model.unused_bytes > 0 && (
            <button
              onClick={onCleanup}
              disabled={locked}
              className="delete-action rounded-md border px-2 py-0.5 text-[11px] disabled:opacity-50"
              data-tip="どのエンジンも使っていない版と、途中で切れた取得の残りを消して容量を空けます"
            >
              使っていない版を消す({fmtBytes(model.unused_bytes)})
            </button>
          )}
        </div>
      )}

      {model.shared_with.length > 0 && (
        <p className="settings-field-hint">
          {model.shared_with.map((s) => `「${s}」`).join('')}と共通です。ここで版を変えると、一緒に変わります。
        </p>
      )}
    </div>
  )
}

function CheckResult({ check }: { check: TtsModelCheck }): React.JSX.Element {
  if (check.state === 'error') {
    return (
      <p className="whitespace-pre-wrap text-[12px]" style={{ color: 'var(--danger-text)' }}>
        確認できませんでした: {check.message}
      </p>
    )
  }
  if (check.state === 'latest') {
    return (
      <p className="text-[12px]" style={{ color: 'var(--text-dim)' }}>
        最新の版です。
      </p>
    )
  }
  const latest = `${short(check.latest ?? '')}・${day(check.latest_date)}`
  return (
    <div className="flex flex-col gap-1">
      <p className="text-[12px]" style={{ color: 'var(--text-dim)' }}>
        {check.state === 'same_files'
          ? `新しい版(${latest})がありますが、使うファイルの中身は同じです。版は動かしません。`
          : `新しい版(${latest})で変わったファイル: ${(check.changed_files ?? []).join('、') || 'なし'}(取得 ${fmtBytes(check.download_bytes ?? 0)})`}
        {check.current_unknown && ' 今の版が上流の履歴に見つかりません(上流が履歴を書き換えた可能性があります)。'}
      </p>
      {(check.commits?.length ?? 0) > 0 && (
        <ul className="flex flex-col gap-0.5">
          {check.commits!.map((c) => (
            <li key={c.id} className="flex items-baseline gap-2 text-[12px]">
              <span className="w-28 shrink-0 tabular-nums" style={{ color: 'var(--text-faint)' }}>
                {day(c.date)}
              </span>
              <span className="min-w-0 truncate" style={{ color: 'var(--text-dim)' }} data-tip={c.title}>
                {c.title}
              </span>
            </li>
          ))}
          {(check.more_commits ?? 0) > 0 && (
            <li className="text-[12px]" style={{ color: 'var(--text-faint)' }}>
              ほか {check.more_commits} 件
            </li>
          )}
        </ul>
      )}
    </div>
  )
}
