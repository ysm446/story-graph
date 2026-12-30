/** 声(voice_profiles)やその割り当てが変わった知らせ。
 *
 *  声は資料庫の「声」とキャラクターのページ(資料庫・構造モードの詳細欄)の両方で直せて、どちらも隠れたまま残る。
 *  それぞれが持つ一覧が古いままだと、参照音声を古い一覧から保存し直して外してしまうので、変わったら読み直す。 */
const listeners = new Set<() => void>()

export function notifyVoicesChanged(): void {
  listeners.forEach((listener) => listener())
}

/** 返り値で登録を外す */
export function subscribeVoicesChanged(listener: () => void): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}
