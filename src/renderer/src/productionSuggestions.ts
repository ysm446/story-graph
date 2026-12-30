import type { ProductionOperation, ProductionSelectedNode } from './api'

interface ContextMessage {
  role: string
  content: string
  execute?: boolean
  operation?: ProductionOperation
  snapshot?: unknown
  instruction?: unknown
}

/** 候補は押した時点でそのまま送る。execute は「制作を実行」として送るもの(作品を書き換える) */
export interface ProductionSuggestion { label: string; text: string; execute: boolean }

/** 画像の依頼(backend の production_guard.IMAGE_REQUEST_PATTERN と同じ形) */
const IMAGE_REQUEST = /(画像|イラスト|絵|アイコン|立ち絵|ポートレート|挿絵).{0,12}?(作|つく|描|生成|出し|用意)/

/** 手動編集の切り替えで会話に入る文(backend の production_plan.MANUAL_EDIT_STARTED / ENDED)。作者の依頼ではない */
const MANUAL_EDIT_NOTES = ['手動編集に切り替えました。', '手動編集を終えました。最新の本文と接続を読み直し、手動の変更を尊重して続きを進めてください。']

/** 章の因果と引きのレビューの観点。docs/storytelling.md を短くしたもの(基準を変えたら両方を直す)。
 * 「設定」などの語を入れない(応答の後の候補が、下の settings の判定で設定案の保存に切り替わる) */
const STORY_FLOW_REVIEW = `この章の出来事のつながりと、先を読みたくなる力をレビューしてください。前提の矛盾や文章表現の点検は今回の対象外です。
1. 読む道で隣り合うシーンの間を、次のどれかに分けてください。
・だから: 前の出来事が、次の行動や状況を生んだ
・しかし: 前の行動や見込みが、障害や予想外の事実にぶつかった
・そして: 時間や場所が進んだだけ
・離れたつながり: 並行する筋、または離れたシーンの伏線や回収
「だから」「しかし」は、前のシーンのどの出来事が次の誰の判断や状況を変えたかを本文から挙げられるときだけ選んでください。挙げられなければ「そして」とし、「離れたつながり」は相手のシーンを示せるときだけ選んでください。
2. 「そして」だけを理由に欠点としないでください。余韻、日常、人物への愛着、伏線などの役割も無いまま続く箇所を問題にし、そのシーンを外すと後の何が成り立たなくなるかも確かめてください。
3. 中心の人物の望みと失敗して失うもの、章の初めと終わりの変化、緊張の緩急、章の終わりの引き（最後の章なら結末の納得感）も見てください。

回答は次の順にしてください。
・つなぎの一覧: 1組1行で「前のシーン → 次のシーン: 分類（本文の根拠）」
・うまく働いているつながりを1つ
・弱い箇所を効き目の大きい順に3つまで: シーン名、本文の根拠、読者への影響、改善案。無ければ無いと書く
点数はつけず、改善案は今ある人物や出来事を生かす小さな変更を優先してください。保存内容は変更しないでください。`

/**
 * 初期版は選択・開いている章・直近の応答・確定済み操作から候補を組み立てる。
 * 選択と章のレビューは会話の起点になるので、会話が空でも出す。章は選択が章カード1つだけか、何も選んでいないときの開いている章。
 * どちらも無い(作品全体の画面で何も選んでいない)ときは作品全体のレビューを出す(2026-10-15)。
 * 「この案で進めて」は、応答に案があるときだけ・案を指して出したいので LLM の候補に任せている。
 * proceedFallback は、LLM の候補が使えないとき(設定オフ・未起動・失敗・過去の会話)に代わりを出す指定。
 * 実行として送った依頼の応答(完了報告)の後には出さない。
 * 候補は最大3件。章のレビューを出すときだけ、「因果と引き」のぶんを足して4件(ほかの候補を押し出さない)。
 */
export function productionSuggestions(messages: ContextMessage[], selection: ProductionSelectedNode[],
  chapter: { id: string; title: string } | null = null, proceedFallback = true,
  /** 選択中のシーンの清書の目安の字数(シーンの指定、無ければ共通の設定。0 = 指定なし) */
  sceneChars = 0): ProductionSuggestion[] {
  const reverseUser = [...messages].reverse().findIndex((message) => message.role === 'user' && !message.instruction && !MANUAL_EDIT_NOTES.includes(message.content))
  const lastUser = reverseUser < 0 ? -1 : messages.length - 1 - reverseUser
  const recent = messages.slice(lastUser + 1)
  const reply = [...recent].reverse().find((message) => message.role === 'assistant' && !message.operation && !message.snapshot && !message.instruction && message.content.trim())
  const changes = recent.flatMap((message) => message.operation ? [message.operation] : [])
  const result: ProductionSuggestion[] = []
  const request = messages[lastUser]?.content ?? ''
  // 相談モードで「〇〇の画像を作って」と頼んだ後は、同じ依頼を「制作を実行」で送るボタンを先頭に出す
  // (LLM の候補に任せない。画像の依頼は変更案ではないので候補にならない)
  const imageRequest = messages[lastUser]?.execute !== true && IMAGE_REQUEST.test(request)
  if (reply && imageRequest) result.push({
    label: 'この画像を制作を実行で作る', execute: true,
    text: `${request.trim()}
対象はこの依頼のとおりにし、画面の選択だけを理由に変更しないでください。generate_imagesで予約してください。`
  })
  if (reply && proceedFallback && !imageRequest && messages[lastUser]?.execute !== true) result.push({
    label: 'この案で進めて', execute: true,
    text: 'この会話の直前の回答で提示された案で進めてください。対象と作業範囲はその案に従い、画面の選択だけを理由に変更しないでください。完了済みの変更は繰り返さず、残りの作業を進めてください。複数の案があり採用案が特定できない場合は確認してください。'
  })
  const review = '保存内容は変更せず、気になる点と改善案を示してください。'
  // 章カードを1つだけ選んでいるときは、開いている章と同じ章レビューにする
  const selectedChapter = selection.length === 1 && selection[0].kind === 'chapter' ? selection[0] : null
  const reviewChapter = selectedChapter ?? (selection.length ? null : chapter)
  if (selection.length && !selectedChapter) {
    const label = selection.length === 1 ? `選択中の「${selection[0].title}」をレビュー` : `選択中の${selection.length}件をレビュー`
    result.push({ label, execute: false, text: `次の選択対象をレビューしてください。対象はこの一覧に固定し、送信時の選択が変わっていても変更しないでください。\n${selection.map((node) => `・${node.title}（${node.kind === 'chapter' ? '章ID' : 'ID'}: ${node.id}）`).join('\n')}\n${review}` })
  } else if (reviewChapter) {
    const title = reviewChapter.title || '無題'
    const target = `次の章をレビューしてください。対象はこの章に固定し、送信時の画面や選択が変わっていても変更しないでください。\n・${title}（章ID: ${reviewChapter.id}）\nまず章の構成で読む順と分岐を確認し、その順に本文を読んでください。シーンの前後は本文の並びではなく接続（prev / next）で判断`
    result.push({ label: `章「${title}」をレビュー`, execute: false, text: `${target}し、章全体の流れも見たうえで、${review}` })
    result.push({ label: `章「${title}」の因果と引きをレビュー`, execute: false, text: `${target}してください。\n\n${STORY_FLOW_REVIEW}` })
  } else {
    // 作品全体の画面で何も選んでいない: 全部を読む全体レビュー(章のまとめだけで済ませる軽い版は、作品が大きくなって遅いと感じたら足す)
    result.push({ label: '作品全体をレビュー', execute: false, text: `作品全体をレビューしてください。対象は作品全体に固定し、送信時の画面や選択が変わっていても変更しないでください。
まず章の構成で章の一覧と読む順(正史)を確認し、その順に各章のシーン本文を読んでください。シーンの前後は本文の並びではなく接続（prev / next）で判断してください。章をまたぐ流れ、伏線の回収漏れ、人物の言動と記憶・事実の一貫性を中心に見たうえで、${review}` })
  }
  if (changes.length) {
    const targets = [...new Set(changes.map((operation) => `${operation.title || '無題'}（${'entity_id' in operation ? operation.entity_type + ': ' + operation.entity_id : 'scene: ' + operation.node_id}）`))]
    result.push({ label: '今回の変更をレビュー', execute: false, text: `直前の制作で行った次の対象への変更を、会話の変更履歴と現在の内容に基づいてレビューしてください。画面の選択は対象に含めません。削除済みの対象は変更履歴を確認してください。\n${targets.join('\n')}\n${review}` })
  }
  if (reply) {
    const settings = /設定|世界観|社会情勢|制度|文化/.test((messages[lastUser]?.content ?? '') + reply.content)
    const subject = settings ? '今の設定案' : '直前の回答内容'
    result.push({ label: `${subject}をレビュー`, execute: false, text: `画面の選択ではなく、この会話の直前の回答内容をレビューしてください。前提の矛盾や不足を確認し、${review}` })
    if (!changes.length) result.push(settings
      ? { label: '今の設定案を資料庫に保存', execute: true, text: '画面の選択ではなく、この会話の直前の回答でまとめた設定案を、設定資料として保存してください。既存の同名資料があれば内容を確認し、指定外の内容を維持してください。新規資料は「構想」としてください。' }
      : { label: '直前の案の別案を考える', execute: false, text: '画面の選択ではなく、この会話の直前の回答で示した案について、別の方向性を提案してください。作品はまだ変更しないでください。' })
  }
  // シーンを1つだけ選んでいるときは、本文を整える案・肉付けする案を相談で出させる(2026-12-20)。
  // 書き換えは「この案で進めて」で反映する2段階にする。枠が余ったときだけ出るよう最後に足す
  const scene = selection.length === 1 && selection[0].kind === null ? selection[0] : null
  if (scene) {
    const target = `次のシーンの本文について、案を出してください。対象はこのシーンに固定し、送信時の選択が変わっていても変更しないでください。
・${scene.title}（ID: ${scene.id}）`
    const keep = '前後のシーン（接続 prev / next）とのつながりは保ってください。'
    const pending = '保存内容はまだ変更しないでください。'
    result.push({
      label: `「${scene.title}」の文章を整える`, execute: false,
      text: `${target}
本文を読みやすく整えてください。直すのは重複、冗長な言い回し、文の順序、読みにくい箇所に絞ってください。出来事、台詞の意味、登場人物、視点は変えず、${keep}
整えた本文の全文と、主に直した点を短く示してください。${pending}`
    })
    const length = sceneChars > 0 ? `分量は目安の${sceneChars}字を大きく超えないようにしてください。` : '分量は今の本文の1.5倍程度までにしてください。'
    result.push({
      label: `「${scene.title}」に肉付けする`, execute: false,
      text: `${target}
本文の描写を厚くしてください。足してよいのは情景や五感の描写、人物の仕草や表情、心の動き、間です。新しい出来事、筋に関わる台詞、登場人物、後の展開を先取りする情報は足さないでください。今の出来事、台詞の意味、視点は変えず、${keep}${length}
肉付けした本文の全文と、主に足した箇所を短く示してください。${pending}`
    })
  }
  return result.slice(0, reviewChapter ? 4 : 3)
}
