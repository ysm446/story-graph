import { useState } from 'react'
import { api, voiceApi, type VoiceProfile, type VoiceProfileList } from '../api'
import type { Character } from '../types'
import VoiceProfileEditor from '../VoiceProfileEditor'
import { askConfirm } from '../ConfirmDialog'
import { notifyVoicesChanged } from '../voicesChanged'

/** 資料庫の「声」の 1 ページ(docs/design/voice.md §5)。声は作品の素材なので、画像の「メディア」と並べて資料庫に置く
 *  (2026-12-20 に設定の「読み上げの声」から移した)。語り手・相談チャットへの割り当てはこのページで、
 *  キャラクターへの割り当てはキャラクター画面で行い、ここでは誰が使っているかを見せてそこへ飛べるようにする。
 *  声の編集欄はその場で保存する(キャラクター画面の「声を直す」と同じ部品)。 */
export default function VoiceProfilePage({
  list,
  profile,
  characters,
  onListChanged,
  onProfileChanged,
  onOpenCharacter,
  onDeleted
}: {
  list: VoiceProfileList
  profile: VoiceProfile
  characters: Character[]
  /** 割り当て・削除のあと、声の一覧を読み直す */
  onListChanged: () => Promise<void>
  /** 編集欄で保存した声(一覧の名前・バッジを読み直さずに更新する) */
  onProfileChanged: (profile: VoiceProfile) => void
  onOpenCharacter: (characterId: string) => void
  onDeleted: () => void
}): React.JSX.Element {
  const [error, setError] = useState<string | null>(null)
  const users = voiceUsers(list, characters, profile.id)
  const assignedCharacters = characters.filter((c) => list.assignments[c.id] === profile.id)
  const nameOf = (id: string | null | undefined): string | null => list.profiles.find((p) => p.id === id)?.name ?? null

  const assignSetting = async (key: 'tts_narrator_profile' | 'tts_chat_profile', id: string): Promise<void> => {
    setError(null)
    try {
      await api.putSettings({ [key]: id })
      await onListChanged()
      notifyVoicesChanged()
    } catch (e) {
      setError(String(e))
    }
  }

  const handleDelete = async (): Promise<void> => {
    const usersText = users.length ? `\n使っているもの(${users.join('、')})は語り手の声で読むようになります。` : ''
    if (!(await askConfirm(`声「${profile.name}」を削除しますか?${usersText}`, '削除'))) return
    setError(null)
    try {
      await voiceApi.remove(profile.id)
      onDeleted()
      await onListChanged()
    } catch (e) {
      setError(String(e))
    }
  }

  // この声を語り手 / 相談チャットに使うかどうかのトグル。オンにすると、いま別の声が受け持っていても入れ替える
  const roleToggle = (
    key: 'tts_narrator_profile' | 'tts_chat_profile',
    label: string,
    currentId: string | null | undefined,
    offTip: string
  ): React.JSX.Element => {
    const on = currentId === profile.id
    const other = on ? null : nameOf(currentId)
    return (
      <button
        data-write-action
        onClick={() => void assignSetting(key, on ? '' : profile.id)}
        aria-pressed={on}
        className="rounded-md border px-2 py-0.5 text-[11px]"
        style={
          on
            ? { borderColor: 'var(--border-strong)', background: 'var(--accent-soft)', color: 'var(--text)' }
            : { borderColor: 'var(--border-strong)', color: 'var(--text-faint)' }
        }
        data-tip={
          on
            ? `オフにすると、${offTip}`
            : other
              ? `オンにすると、${label}の声を「${other}」からこの声に替えます`
              : `オンにすると、${label}をこの声で読みます`
        }
      >
        {on ? '☑' : '☐'} {label}
      </button>
    )
  }

  return (
    <div className="mx-auto max-w-2xl">
      <h2 className="min-w-0 text-[22px] font-semibold leading-tight [overflow-wrap:anywhere]" style={{ color: 'var(--text)' }}>
        {profile.name || '(名前なし)'}
      </h2>
      <p className="mt-1 text-[12px]" style={{ color: users.length ? 'var(--text-dim)' : 'var(--text-faint)' }}>
        {users.length ? `使っている: ${users.join('、')}` : 'まだどこにも使っていません'}
      </p>

      <div className="mt-5">
        <span className="mb-1 block text-[12px]" style={{ color: 'var(--text-dim)' }}>
          この声を使う場所
        </span>
        <div className="flex flex-wrap items-center gap-2">
          {roleToggle('tts_narrator_profile', '語り手', list.narrator_profile_id, '語り手はエンジンの既定の声で読みます')}
          {roleToggle('tts_chat_profile', '相談チャット', list.chat_profile_id, '相談チャットは語り手の声で読みます')}
          {assignedCharacters.map((c) => (
            <button
              key={c.id}
              onClick={() => onOpenCharacter(c.id)}
              className="rounded-md px-1.5 py-0.5 text-[11px] hover:bg-[var(--accent-soft)]"
              style={{ color: 'var(--text-dim)' }}
              data-tip={`${c.name}のページを開きます(声の割り当てはキャラクターのページで変えます)`}
            >
              {c.name}
            </button>
          ))}
        </div>
        <p className="mt-1 text-[11px] leading-relaxed" style={{ color: 'var(--text-faint)' }}>
          語り手は、地の文と、声を割り当てていない人物の台詞を読みます。相談チャットは、返事を読む声です(どの声にも付けなければ語り手の声で読みます)。
          キャラクターの声は、キャラクターのページの「読み上げの声」で選びます。
        </p>
        {!list.narrator_profile_id && (
          <p className="mt-1 text-[11px] leading-relaxed" style={{ color: 'var(--text-dim)' }}>
            語り手の声がまだ決まっていません(エンジンの既定の声で読みます)。
          </p>
        )}
      </div>

      <div className="mt-5">
        <VoiceProfileEditor key={profile.id} profile={profile} usedBy={users} onChanged={onProfileChanged} />
      </div>
      <p className="mt-3 text-[11px] leading-relaxed" style={{ color: 'var(--text-faint)' }}>
        試し読みには TTS サーバーを使います(止まっていれば起動します)。サーバー・エンジンの設定は、設定の「音声読み上げ」にあります。
      </p>

      <div className="mt-6 flex flex-wrap items-center gap-2 border-t pt-3" style={{ borderColor: 'var(--border)' }}>
        {error && (
          <p role="alert" className="w-full whitespace-pre-wrap text-[12px]" style={{ color: 'var(--danger-text)' }}>
            {error}
          </p>
        )}
        <button data-write-action onClick={() => void handleDelete()} className="delete-action ml-auto text-[12px]">
          この声を削除
        </button>
      </div>
    </div>
  )
}

/** この声を使っているもの(語り手・相談チャット・キャラ名)。資料庫の一覧と声のページで同じ並びにする */
export function voiceUsers(list: VoiceProfileList, characters: Character[], id: string): string[] {
  const users: string[] = []
  if (list.narrator_profile_id === id) users.push('語り手')
  if (list.chat_profile_id === id) users.push('相談チャット')
  for (const c of characters) if (list.assignments[c.id] === id) users.push(c.name)
  return users
}
