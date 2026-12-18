import { useSyncExternalStore } from 'react'
import type { ExternalActive } from './api'
import { setNodeBusy } from './tasks'

// 外部の LLM(MCP)がいま触っている対象(docs/design/mcp.md §9.1)。
// App が /external/status から受け取って入れ、ステータスバーと構造モードが読む。
// 対象がシーンなら、追う・追わないに関係なくカードの枠を光らせる(制作チャットの処理中と同じ光)。

const FOLLOW_KEY = 'externalFollowTarget'

export interface ExternalActivity {
  /** 作業が来ている間だけ入る。最後の呼び出しから 30 秒で null に戻る(sidecar 側で判定) */
  active: ExternalActive | null
  /** 対象の画面へ切り替えるか(ステータスバーのスイッチ。既定はオフ) */
  follow: boolean
}

function loadFollow(): boolean {
  try {
    return localStorage.getItem(FOLLOW_KEY) === '1'
  } catch {
    return false
  }
}

let state: ExternalActivity = { active: null, follow: loadFollow() }
let glowing: string | null = null
const listeners = new Set<() => void>()
const subscribe = (listener: () => void): (() => void) => {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}
const emit = (): void => listeners.forEach((listener) => listener())

export function setExternalActive(active: ExternalActive | null): void {
  const previous = state.active
  if ((previous?.seq ?? null) === (active?.seq ?? null) && (previous === null) === (active === null)) return
  const scene = active?.target?.kind === 'scene' ? active.target.id : null
  if (scene !== glowing) {
    setNodeBusy(glowing, false)
    setNodeBusy(scene, true)
    glowing = scene
  }
  state = { ...state, active }
  emit()
}

export function setExternalFollow(follow: boolean): void {
  if (state.follow === follow) return
  try {
    localStorage.setItem(FOLLOW_KEY, follow ? '1' : '0')
  } catch {
    // 保存できなくても切り替えはする
  }
  state = { ...state, follow }
  emit()
}

export function useExternalActivity(): ExternalActivity {
  return useSyncExternalStore(subscribe, () => state)
}
