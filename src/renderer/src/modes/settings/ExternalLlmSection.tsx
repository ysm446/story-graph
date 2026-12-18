import { useEffect, useState } from 'react'
import { api, type ExternalChange } from '../../api'

type Setup = Awaited<ReturnType<typeof api.externalSetup>>

/** 外部の LLM(MCP): Claude Code などのクライアントへ登録するときの書き方と、直近の変更(docs/design/mcp.md)。
 *  ここに保存する設定は無い。使うかどうかは、クライアントに登録するかどうかで決まる。 */
export default function ExternalLlmSection(): React.JSX.Element {
  const [setup, setSetup] = useState<Setup | null>(null)
  const [changes, setChanges] = useState<ExternalChange[]>([])
  const [problem, setProblem] = useState<string | null>(null)
  const [copied, setCopied] = useState<string | null>(null)

  const reload = async (): Promise<void> => {
    try {
      const [nextSetup, nextChanges] = await Promise.all([api.externalSetup(), api.externalChanges()])
      setSetup(nextSetup)
      setChanges([...nextChanges.changes].reverse()) // 新しいものを上に
      setProblem(null)
    } catch (e) {
      setProblem(`読み込めませんでした: ${String(e)}`)
    }
  }
  useEffect(() => {
    void reload()
  }, [])

  const copy = async (key: string, text: string): Promise<void> => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(key)
    } catch (e) {
      setProblem(`コピーできませんでした: ${String(e)}`)
    }
  }

  const snippet = (key: string, label: string, text: string, tip: string, hint: string): React.JSX.Element => (
    <div className="settings-field">
      <div className="settings-field-header">
        <span className="settings-field-label">{label}</span>
        <div className="settings-field-controls">
          <button
            onClick={() => void copy(key, text)}
            className="rounded-md border px-2 py-0.5 text-[11px]"
            style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
            data-tip={tip}
          >
            {copied === key ? 'コピーしました' : 'コピー'}
          </button>
        </div>
      </div>
      <pre
        className="inspector-scrollbar max-h-48 overflow-y-auto whitespace-pre-wrap rounded-md border p-2 font-mono text-[11px] leading-relaxed [overflow-wrap:anywhere]"
        style={{ background: 'var(--bg-input)', borderColor: 'var(--border)', color: 'var(--text-dim)' }}
      >
        {text}
      </pre>
      <p className="settings-field-hint">{hint}</p>
    </div>
  )

  return (
    <>
      <p className="settings-field-hint">
        Claude Code などの外部の LLM から、いま開いているライブラリを読み書きできます。使える操作は制作チャットと同じで、
        ローカルの LLM は使いません(イベントと章のまとめも外部の LLM が書きます)。ここに保存する設定は無く、
        下の内容をクライアントに登録すると使えるようになります。登録しなければ、今までどおりこの PC の中だけで動きます。
      </p>
      <p className="settings-field-hint">
        外部の LLM が読んだシーンや資料の内容は、その LLM の提供元へ送られます。
        最初の書き込みの前と、その後は 10 分ごとに、スナップショット(「外部 LLM の編集の前」)を自動で保存します。
        制作チャットが作業している間は、外部からの書き込みを断ります。
      </p>
      {problem && (
        <p role="alert" className="text-[12px] [overflow-wrap:anywhere]" style={{ color: 'var(--danger-text)' }}>
          {problem}
        </p>
      )}
      {setup && (
        <div className="settings-card">
          <div className="settings-field">
            <div className="settings-field-header">
              <span className="settings-field-label">書き込まれるライブラリ</span>
              <span className="min-w-0 truncate text-[12px]" style={{ color: 'var(--text-dim)' }} data-tip={setup.library.root}>
                {setup.library.name || '(名前なし)'}
              </span>
            </div>
            <p className="settings-field-hint">
              外部の LLM は、アプリでいま開いているライブラリに書きます。ライブラリを切り替えると、書き込み先も変わります。
            </p>
          </div>
          {snippet(
            'claude',
            'Claude Code に登録',
            setup.claude_code,
            'このコマンドをコピーします。ターミナルで 1 回実行すると、Claude Code から使えるようになります',
            'ターミナルで 1 回実行します。登録したあと Claude Code を開き直すと、どのフォルダで開いても story-graph のツールが使えます。' +
              '決まったフォルダで開いたときだけ使うなら、--scope user を外して、そのフォルダで実行します。'
          )}
          {snippet(
            'json',
            'ほかのクライアントに登録',
            setup.json,
            'この設定をコピーします。クライアントの MCP の設定ファイルに書き足します',
            'Claude Desktop など、設定ファイルに書くクライアント用です。story-graph を 2 つ以上同時に動かすときは、' +
              '"env" に STORY_GRAPH_MCP_PORT(ポート番号)か STORY_GRAPH_MCP_LIBRARY(ライブラリのフォルダ)を足して相手を固定します。'
          )}
        </div>
      )}
      <div className="settings-card">
        <div className="settings-field">
          <div className="settings-field-header">
            <span className="settings-field-label">外部からの直近の変更({changes.length}件)</span>
            <button
              onClick={() => void reload()}
              className="rounded-md border px-2 py-0.5 text-[11px]"
              style={{ borderColor: 'var(--border-strong)', color: 'var(--text-dim)' }}
              data-tip="一覧を読み直します"
            >
              ⟳ 更新
            </button>
          </div>
          {changes.length === 0 && (
            <p className="settings-field-hint">
              まだありません。外部の LLM が書き込むと、変えたものと理由がここに並びます(アプリを終了すると消えます)。
            </p>
          )}
          {changes.map((change, i) => (
            <div
              key={`${change.at}-${i}`}
              className="flex items-center gap-2 rounded-lg border px-3 py-1.5 text-[12px]"
              style={{ background: 'var(--bg-elevated)', borderColor: 'var(--border)' }}
              data-tip={change.reason || undefined}
            >
              <span className="shrink-0 rounded px-1 text-[10px]" style={{ background: 'var(--bg-input)', color: 'var(--text-faint)' }}>
                {change.tool}
              </span>
              <span className="shrink-0" style={{ color: 'var(--text)' }}>
                {change.title || '(無題)'}
              </span>
              <span className="min-w-0 flex-1 truncate" style={{ color: 'var(--text-dim)' }}>
                {change.reason}
              </span>
              <span className="shrink-0 tabular-nums" style={{ color: 'var(--text-faint)' }}>
                {new Date(change.at).toLocaleTimeString('ja-JP')}
              </span>
            </div>
          ))}
        </div>
      </div>
    </>
  )
}
