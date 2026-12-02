import { useEffect, useRef, type RefObject } from 'react'

/** Escape で閉じる。ダイアログ・拡大表示で共用する。
 *
 *  exclusive = true は、ほかの Escape の処理(下にある画面のキー操作など)より先に受け取って止める形。
 *  入力欄で変換中(IME)の Escape は閉じる合図にしない。false は window に届いた Escape でそのまま閉じる。 */
export function useEscapeKey(onEscape: () => void, exclusive = false): void {
  useEffect(() => {
    const onKey = (e: KeyboardEvent): void => {
      if (e.key !== 'Escape') return
      if (exclusive) {
        if (e.isComposing) return
        e.stopPropagation()
      }
      onEscape()
    }
    window.addEventListener('keydown', onKey, exclusive)
    return () => window.removeEventListener('keydown', onKey, exclusive)
  }, [onEscape, exclusive])
}

/** 入力欄のあるモーダルを Escape で閉じる。返す ref をモーダルの地(`fixed inset-0`)に付ける。
 *
 *  自分がいちばん手前に出ているときだけ閉じる。手前に拡大表示・確認ダイアログ・別のモーダルが
 *  あるあいだは何もしない(そちらが閉じる)。地が出ていないあいだ(ref が空)も何もしない。
 *  閉じるときは、下にある画面のキー操作へ Escape を渡さない。変換中(IME)の Escape は閉じる合図にしない。 */
export function useModalEscape(onEscape: () => void): RefObject<HTMLDivElement | null> {
  const layerRef = useRef<HTMLDivElement | null>(null)
  const handlerRef = useRef(onEscape)
  useEffect(() => {
    handlerRef.current = onEscape
  })
  useEffect(() => {
    const onKey = (e: KeyboardEvent): void => {
      if (e.key !== 'Escape' || e.isComposing) return
      const layer = layerRef.current
      if (!layer) return
      // モーダルの地はどれも画面全体を覆うので、画面の中央にあるものが属する地がいちばん手前
      const front = document.elementFromPoint(window.innerWidth / 2, window.innerHeight / 2)?.closest('.fixed.inset-0')
      if (front !== layer) return
      e.stopPropagation()
      handlerRef.current()
    }
    window.addEventListener('keydown', onKey, true)
    return () => window.removeEventListener('keydown', onKey, true)
  }, [])
  return layerRef
}
