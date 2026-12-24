import { useMemo, useState } from 'react'
import { chapterSpans } from './CharacterTimeline'
import { NodeThumb } from './modes/structure/StructureNodes'
import { canonPathOf, type SceneUsageProps } from './SceneUsage'
import type { Group, StoryEvent, StoryNode } from './types'

/** 資料庫の人物のページに出す「物語の中の記憶(正史)」。
 *
 * ある時点の状態(構造モードのキャラタブ)ではなく、正史の最初から最後までに得た記憶の履歴を章 → シーンの順に並べる。
 * 章のまとめがあっても元の記憶を主にし、まとめは章の中に折りたたんで添える(同列に並べると同じ内容が二重に見える)。
 * 正史に乗っていないシーンの記憶は混ぜず、件数だけを出す。読み取り専用で、直すのは押して移った先のシーンで行う。
 */

interface MemoryLine {
  id: string
  content: string
}

interface SceneMemories {
  node: StoryNode
  lines: MemoryLine[]
}

interface MemorySection {
  key: string
  /** null = 章に入っていないシーンの続き */
  group: Group | null
  scenes: SceneMemories[]
  digest: MemoryLine[]
  count: number
}

function memoryLines(events: ReadonlyArray<Pick<StoryEvent, 'id' | 'type' | 'payload'>>, charId: string): MemoryLine[] {
  return events
    .filter((e) => (e.type === 'memory_add' || e.type === 'memory_compress') && e.payload.char === charId)
    .map((e) => ({ id: e.id, content: String(e.payload.content ?? e.payload.summary ?? '') }))
}

function buildSections(path: StoryNode[], groups: Group[], charId: string): MemorySection[] {
  const spans = chapterSpans(path, groups)
  const sections: MemorySection[] = []
  const add = (group: Group | null, start: number, end: number): void => {
    const scenes = path
      .slice(start, end)
      .map((node) => ({ node, lines: memoryLines(node.events, charId) }))
      .filter((scene) => scene.lines.length > 0)
    // 章が途中で途切れて帯が複数あるとき、まとめは最後の帯にだけ添える
    const isLastSpan = !!group && !spans.some((s) => s.group.id === group.id && s.start > start)
    const digest = group && isLastSpan ? memoryLines((group.digest_events ?? []) as StoryEvent[], charId) : []
    if (!scenes.length && !digest.length) return
    const count = scenes.reduce((sum, scene) => sum + scene.lines.length, 0)
    sections.push({ key: `${group?.id ?? 'none'}:${path[start].id}`, group, scenes, digest, count })
  }
  let cursor = 0
  for (const span of spans) {
    if (span.start > cursor) add(null, cursor, span.start)
    add(span.group, span.start, span.end)
    cursor = span.end
  }
  if (cursor < path.length) add(null, cursor, path.length)
  return sections
}

function Lines({ lines }: { lines: MemoryLine[] }): React.JSX.Element {
  return (
    <>
      {lines.map((line, i) => (
        <div
          key={line.id}
          className={`whitespace-pre-wrap break-words${i > 0 ? ' mt-1 border-t pt-1' : ''}`}
          style={i > 0 ? { borderColor: 'var(--border)' } : undefined}
        >
          {line.content}
        </div>
      ))}
    </>
  )
}

export default function CharacterMemories({
  charId,
  graph,
  groups,
  onOpenScene
}: SceneUsageProps & { charId: string }): React.JSX.Element {
  const { sections, total, offCanon } = useMemo(() => {
    const path = canonPathOf(graph)
    const onCanon = new Set(path.map((n) => n.id))
    const built = buildSections(path, groups, charId)
    return {
      sections: built,
      total: built.reduce((sum, s) => sum + s.count, 0),
      offCanon: graph.nodes
        .filter((n) => !n.kind && !onCanon.has(n.id))
        .reduce((sum, n) => sum + memoryLines(n.events, charId).length, 0)
    }
  }, [graph, groups, charId])
  // 手で開閉した章だけを覚える。触っていない章は、最新の章だけ開く
  const [toggled, setToggled] = useState<Record<string, boolean>>({})
  const latestKey = sections[sections.length - 1]?.key

  return (
    <section className="mb-5" aria-label="物語の中の記憶">
      <div className="mb-1 flex items-baseline gap-1.5">
        <span className="text-[12px]" style={{ color: 'var(--text-dim)' }}>
          物語の中の記憶(正史)
        </span>
        <span className="tabular-nums text-[11px]" style={{ color: 'var(--text-faint)' }}>
          {total}
        </span>
      </div>
      {sections.map((section) => {
        const open = toggled[section.key] ?? section.key === latestKey
        return (
          <details
            key={section.key}
            open={open}
            data-memory-chapter
            className="mb-1.5 rounded-lg border px-3 py-1.5 text-[11px]"
            style={{ borderColor: 'var(--border)', background: 'var(--bg-elevated)', color: 'var(--text-dim)' }}
          >
            <summary
              className="cursor-pointer"
              onClick={(e) => {
                // 開閉は state が持つ(ブラウザの開閉に任せると、再描画のときに食い違う)
                e.preventDefault()
                setToggled((prev) => ({ ...prev, [section.key]: !open }))
              }}
            >
              {section.group ? section.group.title : '章に入っていないシーン'}
              <span className="ml-1.5 tabular-nums" style={{ color: 'var(--text-faint)' }}>
                {section.count}
              </span>
            </summary>
            {open && (
              <div className="mt-1.5">
                {section.digest.length > 0 && (
                  <details
                    data-memory-digest
                    className="mb-1 rounded-lg border px-3 py-1.5 text-[11px]"
                    style={{ borderColor: 'var(--border)' }}
                  >
                    <summary className="cursor-pointer">
                      章のまとめ{section.group?.digest_stale ? '(要更新)' : ''}
                    </summary>
                    <div className="mt-1.5 text-[12px] leading-relaxed" style={{ color: 'var(--text)' }}>
                      <Lines lines={section.digest} />
                    </div>
                  </details>
                )}
                {section.scenes.map(({ node, lines }) => {
                  const title = node.title || '(無題)'
                  const tip = `「${title}」で得た記憶(クリックでフローチャートで開く)`
                  return (
                    <div
                      key={node.id}
                      data-memory-scene
                      className="mb-1 flex gap-2.5 rounded-lg border px-3 py-1.5 text-[12px] leading-relaxed"
                      style={{ background: 'var(--bg-elevated)', borderColor: 'var(--border)', color: 'var(--text-dim)' }}
                    >
                      {node.image_path && (
                        <button onClick={() => onOpenScene(node.id)} className="mt-1 shrink-0 self-start" aria-label={tip} data-tip={tip}>
                          <NodeThumb node={node} className="block h-10 w-16 rounded-md object-cover" />
                        </button>
                      )}
                      <div className="min-w-0 flex-1">
                        <Lines lines={lines} />
                        <button
                          onClick={() => onOpenScene(node.id)}
                          className="mt-0.5 block max-w-full truncate text-left text-[10px] hover:underline"
                          style={{ color: 'var(--text-faint)' }}
                          data-tip={tip}
                        >
                          ← {title}
                        </button>
                      </div>
                    </div>
                  )
                })}
              </div>
            )}
          </details>
        )
      })}
      <p className="mt-1 text-[11px]" style={{ color: 'var(--text-faint)' }}>
        {sections.length === 0
          ? '正史のシーンで得た記憶はまだありません。'
          : '直すときは、シーン名をクリックしてそのシーンのイベントを編集します。'}
        {offCanon > 0 && ` ほかに、正史に乗っていないシーンの記憶が ${offCanon} 件あります。`}
      </p>
    </section>
  )
}
