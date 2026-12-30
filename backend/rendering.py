"""鑑賞モード — シーケンシャルレンダリング(spec §7)。

- シーン n のレンダー時、直前レンダー散文の末尾を渡して文体と場面転換を接続する
- ビートにある出来事以外を発生させない(プロンプトで厳守)
- pov_char 指定時は、そのキャラの state にある情報しか知らないものとして書く
"""

from __future__ import annotations

from typing import Any, AsyncIterator

from fold import format_relationship
import llm
import story_clock
from store import Store

RENDER_TEMPERATURE = 0.9
PREV_TAIL_CHARS = 1400  # 直前散文の受け渡し量(~800 tokens 目安)
MEMORY_LIMIT = 8
SUMMARY_SLOTS = 4  # うち「章のまとめ(要約記憶)」に確保する枠
DEFAULT_MAX_TOKENS = 4096
# 字数指定時の生成上限。日本語は Gemma のトークナイザで 1 字 ≈ 1.0〜1.5 tokens
# なので、指示より長めに書かれても途中で切れないよう 2.5 倍を取る
TOKENS_PER_CHAR = 2.5
MAX_TOKENS_CAP = 12288


def length_instruction(target_chars: int | None) -> str | None:
    """分量の指示文。目安の前後 ±25% を幅として示す(数値ぴったりは狙わせない)。"""
    if not target_chars or target_chars <= 0:
        return None
    low = max(int(target_chars * 0.75) // 50 * 50, 50)
    high = int(target_chars * 1.25) // 50 * 50
    return f"分量: 日本語で {low}〜{high} 字程度(目安。話の切れ目を優先し、無理に埋めたり削ったりしない)"


def _max_tokens(target_chars: int | None) -> int:
    if not target_chars or target_chars <= 0:
        return DEFAULT_MAX_TOKENS
    return min(max(int(target_chars * TOKENS_PER_CHAR), 1024), MAX_TOKENS_CAP)


def effective_target_chars(node: dict[str, Any], default_chars: int | None) -> int | None:
    """このシーンに効く目安の字数。ノードの個別指定が共通の設定に優先する。"""
    own = node.get("target_chars")
    if own and int(own) > 0:
        return int(own)
    return default_chars


_sse = llm.sse


def _memory_contents(store: Store, memory_ids: list[str], limit: int = MEMORY_LIMIT) -> list[str]:
    """清書に渡す記憶。**章のまとめ(要約記憶)は押し出さない**。

    従来は末尾 limit 件(時系列の新しい順)だけを渡していたため、当章の記憶が
    limit 件を超えると前章までのまとめが枠から落ちて、長い物語ほど過去が
    見えなくなっていた(2026-08-02 ユーザー指摘)。まとめは章 1 つを代表する
    骨格なので、新しい順に SUMMARY_SLOTS 件までは必ず入れ、残りの枠を生の
    記憶の新しい順で埋める。並びは時系列のまま(fold の順)。
    """
    if not memory_ids:
        return []
    summaries = store.summary_memory_ids()
    kept = [mid for mid in memory_ids if mid in summaries][-SUMMARY_SLOTS:]
    raw = [mid for mid in memory_ids if mid not in summaries]
    room = max(limit - len(kept), 0)
    chosen = set(kept) | set(raw[-room:] if room else [])
    contents = []
    for mid in memory_ids:  # 時系列の並びを保って取り出す
        if mid not in chosen:
            continue
        row = store.conn.execute("SELECT content FROM memories WHERE id = ?", (mid,)).fetchone()
        if row:
            contents.append(row["content"])
    return contents


def _state_summary(store: Store, state: dict[str, Any], cast: list[str], pov_char: str | None) -> str:
    """レンダー用の開始時点の状態要約。pov 指定時は pov キャラが知る情報のみ。

    world facts は「誰もが知っている公のこと」という規約(2026-07-29。秘密は
    知っているキャラの char fact に置く)なので、POV でも出してよい。
    """
    lines: list[str] = []
    for key, value in state["world"]["facts"].items():
        lines.append(f"世界: {key} = {value}")
    target_chars = [pov_char] if pov_char else cast
    for char_id in target_chars:
        if not char_id:
            continue
        cs = state["chars"].get(char_id)
        if cs is None:
            continue
        char = store.get_character(char_id)
        name = char["name"] if char else char_id
        facts = ", ".join(f"{k}={v}" for k, v in cs["facts"].items())
        if facts:
            lines.append(f"{name}: {facts}")
        for target, rel in cs["relationships"].items():
            target_char = store.get_character(target)
            target_name = target_char["name"] if target_char else target
            lines.append(f"{name} → {target_name}: {format_relationship(rel)}")
        for content in _memory_contents(store, cs["memories"]):
            lines.append(f"{name}の記憶: {content}")
    return "\n".join(lines) or "(状態情報なし)"


def _scene_changes_block(
    store: Store,
    node: dict[str, Any],
    before: dict[str, Any],
    after: dict[str, Any],
    cast: list[str],
    pov_char: str | None,
) -> list[str]:
    """このシーンの中で起きる状態変化(before → after の差分 + 理由・新規記憶)。

    冒頭時点ではまだ起きていない変化を「シーン開始時点の状態」から分離して渡すことで、
    終盤の発覚や関係変化を冒頭から先取りしてしまうのを防ぐ。POV 指定時は視点キャラの知る範囲に絞る。
    """
    lines: list[str] = []
    before_world = before["world"]["facts"]
    for key, value in after["world"]["facts"].items():
        if key not in before_world:
            lines.append(f"世界: {key} = {value}")
        elif before_world[key] != value:
            lines.append(f"世界: {key}: {before_world[key]} → {value}")

    rel_reasons: dict[tuple[str, str], list[str]] = {}
    new_memories: dict[str, list[str]] = {}
    for event in node.get("events") or []:
        etype = event.get("type")
        payload = event.get("payload") or {}
        if etype in ("relationship_update", "relationship_set"):
            cid, target, reason = payload.get("char"), payload.get("target"), payload.get("reason")
            if cid and target and reason:
                rel_reasons.setdefault((cid, target), []).append(str(reason))
        elif etype == "memory_add":
            cid, content = payload.get("char"), payload.get("content")
            if cid and content:
                new_memories.setdefault(cid, []).append(str(content))

    target_chars = [pov_char] if pov_char else cast
    for char_id in target_chars:
        if not char_id:
            continue
        b_cs = before["chars"].get(char_id)
        a_cs = after["chars"].get(char_id)
        if a_cs is None:
            continue
        char = store.get_character(char_id)
        name = char["name"] if char else char_id

        b_facts = (b_cs or {}).get("facts") or {}
        fact_diffs: list[str] = []
        for k, v in (a_cs.get("facts") or {}).items():
            if k not in b_facts:
                fact_diffs.append(f"{k}={v}")
            elif b_facts[k] != v:
                fact_diffs.append(f"{k}: {b_facts[k]} → {v}")
        if fact_diffs:
            lines.append(f"{name}: {', '.join(fact_diffs)}")

        b_rels = (b_cs or {}).get("relationships") or {}
        for target, a_rel in (a_cs.get("relationships") or {}).items():
            b_rel = b_rels.get(target)
            changed = (
                b_rel is None
                or float(b_rel.get("score") or 0.0) != float(a_rel.get("score") or 0.0)
                or b_rel.get("label") != a_rel.get("label")
            )
            reasons = rel_reasons.get((char_id, target))
            if not changed and not reasons:
                continue
            target_char = store.get_character(target)
            target_name = target_char["name"] if target_char else target
            reason_note = f"(理由: {' / '.join(reasons)})" if reasons else ""
            if b_rel is None:
                lines.append(f"{name} → {target_name}: {format_relationship(a_rel)}{reason_note}")
            else:
                lines.append(
                    f"{name} → {target_name}: {format_relationship(b_rel)} → {format_relationship(a_rel)}{reason_note}"
                )

        if (b_cs or {}).get("status") != "retired" and a_cs.get("status") == "retired":
            retire_note = f"({a_cs['retire_reason']})" if a_cs.get("retire_reason") else ""
            lines.append(f"{name}: このシーンで退場{retire_note}")

        for content in new_memories.get(char_id, []):
            lines.append(f"{name}がこのシーンで得る記憶: {content}")

    if not lines:
        return []
    return [
        "## このシーンで起きる変化(展開を通じて場面の中で至る結果)",
        "\n".join(lines),
        "",
    ]


def _cast_profiles(store: Store, cast: list[str]) -> str:
    lines = []
    for char_id in cast:
        c = store.get_character(char_id)
        if not c:
            continue
        parts = [f"- {c['name']}"]
        if c.get("appearance"):
            parts.append(f"  外見: {c['appearance']}")
        if c.get("voice"):
            parts.append(f"  口調: {c['voice']}")
        lines.append("\n".join(parts))
    return "\n".join(lines)


def _place_block(store: Store, node_id: str) -> list[str]:
    """実効ロケーションの固定設定(docs/design/places.md §6)。

    POV ではフィルタしない: その場にいる以上、場所の様子は見えている。
    """
    place = store.location_context(node_id)
    if place is None:
        return []
    lines = [f"- {place['name']}"]
    if place.get("description"):
        lines.append(f"  {place['description']}")
    if place.get("atmosphere"):
        lines.append(f"  雰囲気: {place['atmosphere']}")
    return ["## 場所", "\n".join(lines), ""]


def fixed_rules(pov: bool) -> list[str]:
    """清書のシステムプロンプトに必ず付く厳守事項(プリセットでは変えられない。設定画面にも出す)。"""
    return [
        "厳守事項:",
        "- シーンに書かれている出来事以外を発生させない(新しい事件・移動・関係の変化を起こさない)",
        "- 許されるのは描写・内面・会話の肉付けのみ",
        "- 「シーン開始時点の状態」と「このシーンで起きる変化」にない情報を登場人物に知らせない"
        + ("(視点キャラが知らないことは地の文にも書かない)" if pov else "")
        + "。「このシーンで起きる変化」は場面が始まる時点ではまだ起きていないので、冒頭から変化後の知識や態度を先取りせず、ビートの展開に沿って変化を描く",
        "- 直前シーンの末尾から自然に接続する(あらすじの繰り返しをしない)。"
        "ただし「前のシーンからの経過」に時間が経っていると書かれているときは、直前の続きにせず、その時間が経ったところから書き始める",
        "- 見出し・注釈・メタ情報は書かず、本文のみを出力する",
    ]


def build_render_messages(
    store: Store,
    node: dict[str, Any],
    preset: dict[str, Any],
    pov_char: str | None,
    prev_tail: str | None,
    target_chars: int | None = None,
) -> list[dict[str, str]]:
    pov_name = None
    if pov_char:
        c = store.get_character(pov_char)
        pov_name = c["name"] if c else pov_char
    person_text = (
        f"一人称({pov_name} の視点)" if preset.get("person") == "first" and pov_name
        else f"三人称({pov_name} 寄りの視点)" if pov_name
        else "三人称"
    )
    # プリセットの tone = ユーザーが編集できるシステムプロンプト全文。
    # 人称と厳守事項(アプリの整合性を守る制約)だけを末尾に自動追加する
    base_prompt = (preset.get("tone") or "").strip() or (
        "あなたはプロの小説家です。与えられたシーン(出来事の仕様書)を散文に仕上げます。"
    )
    length_text = length_instruction(target_chars)
    system = "\n".join(
        [
            base_prompt,
            "",
            f"人称: {person_text}",
            *([length_text] if length_text else []),
            "",
            *fixed_rules(bool(pov_char)),
        ]
    )
    place_name = store.place_name(store.effective_location(node["id"])[0])
    move = story_clock.transition(store, node)
    before_state = store.state_before(node["id"])
    after_state = store.get_state(node["id"])
    user_parts = [
        "## 登場人物",
        _cast_profiles(store, node["cast"]),
        "",
        *_place_block(store, node["id"]),
        "## シーン開始時点の状態",
        _state_summary(store, before_state, node["cast"], pov_char),
        "",
        *_scene_changes_block(store, node, before_state, after_state, node["cast"], pov_char),
        "## このシーンのビート",
        f"タイトル: {node['title'] or '(無題)'}",
        f"場所: {place_name or '不明'}",
        *([f"前のシーンからの経過: {move['note']}"] if move else []),
        f"感情の核: {node['emotional_core'] or '-'}",
        node["beat"],
    ]
    if prev_tail:
        heading = (
            "## 直前シーンの末尾(この続きから書く)"
            if move is None or move["continuous"]
            else "## 直前シーンの末尾(参考。続きとは限らない。「前のシーンからの経過」に従って書き始める)"
        )
        user_parts += ["", heading, prev_tail]
    user_parts += ["", "このビートを散文化してください。"]
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(user_parts)},
    ]


def _render_stats(raw: dict[str, Any]) -> dict[str, Any] | None:
    """llm.chat_stream の stats_out をチャットの meta と同じ形に整える。
    統計が取れなかったとき(サーバーが timings / usage を返さない等)は None。"""
    if not raw.get("tokens"):
        return None
    elapsed = raw.get("elapsed_sec")
    per_sec = raw.get("tokens_per_sec")
    return {
        "tokens": raw["tokens"],
        "elapsed_sec": round(elapsed, 2) if elapsed else None,
        "tokens_per_sec": round(per_sec, 1) if per_sec else None,
        "finish_reason": raw.get("finish_reason"),
        **({"model": raw["model"]} if raw.get("model") else {}),
    }


async def render_stream(
    store: Store,
    base_url: str,
    node_ids: list[str],
    preset_id: str,
    pov_char: str | None,
    target_chars: int | None = None,
) -> AsyncIterator[str]:
    """node_ids を順にレンダーする SSE ストリーム。

    target_chars は共通の設定(既定値)。シーンに個別指定があればそちらが優先する。
    """
    try:
        preset = store.get_preset(preset_id)
        if preset is None:
            yield _sse({"error": f"プリセットが見つかりません: {preset_id}"})
            return
        canon = store.canon_path()
        # 何シーン書くのかを最初に伝える(UI の進捗表示 N/M 用)
        yield _sse({"stage": "start", "total": len(node_ids)})
        for node_id in node_ids:
            node = store.get_node(node_id)
            if node is None:
                yield _sse({"error": f"ノードが見つかりません: {node_id}"})
                return
            if node.get("kind"):
                continue  # はじまり / 結末マーカーは清書しない
            # 直前シーンの散文末尾(スライディングウィンドウ)。正史ならその並び、
            # 分岐・島・非正史の章も自分の道の 1 つ前のシーンに接続する
            prev_tail = None
            if node_id in canon:
                idx = canon.index(node_id)
                prev_id = canon[idx - 1] if idx > 0 else None
            else:
                path = [n for n in store.path_to(node_id) if store._node_kind(n) is None]
                idx = path.index(node_id) if node_id in path else 0
                prev_id = path[idx - 1] if idx > 0 else None
            if prev_id:
                prev = store.latest_render(prev_id, preset_id, pov_char)
                if prev:
                    prev_tail = prev["prose"][-PREV_TAIL_CHARS:]
            yield _sse({"scene_start": node_id, "title": node["title"]})
            chars = effective_target_chars(node, target_chars)
            messages = build_render_messages(store, node, preset, pov_char, prev_tail, chars)
            prose_parts: list[str] = []
            raw_stats: dict[str, Any] = {}
            async for delta in llm.chat_stream(
                messages,
                base_url=base_url,
                temperature=RENDER_TEMPERATURE,
                max_tokens=_max_tokens(chars),
                label=f"清書: {node['title'] or '(無題)'}",
                stats_out=raw_stats,
            ):
                prose_parts.append(delta)
                yield _sse({"delta": delta})
            prose = "".join(prose_parts).strip()
            # ストリーム中(await の合間)にシーンが編集されると、mark_dirty_downstream は
            # 既存の清書行しか stale にできず、この後の保存が「編集前のビートの清書」を
            # 最新(stale=0)として上書きしてしまう。編集を検知したら stale で保存する
            current = store.get_node(node_id)
            if current is None:
                yield _sse({"error": f"清書中にシーンが削除されました: {node_id}"})
                return
            edited = current["updated_at"] != node["updated_at"] or [
                (e["type"], e["payload"]) for e in current["events"]
            ] != [(e["type"], e["payload"]) for e in node["events"]]
            # 前のシーンのイベントや人物・場所の設定が変わったときは、同じ材料から組み直すと分かる
            edited = edited or build_render_messages(store, current, preset, pov_char, prev_tail, chars) != messages
            # 統計はチャットの meta と同じ形に整えて保存する(UI の StatsLine を共用)。
            # 送った messages も控えとして丸ごと保存し、清書タブから確認できるようにする
            meta = _render_stats(raw_stats)
            render = store.save_render(
                node_id, preset_id, pov_char, prose, meta=meta, prompt_messages=messages, stale=edited
            )
            yield _sse({"scene_done": node_id, "render": render})
        yield _sse({"done": True})
    except Exception as e:  # noqa: BLE001
        # エラー時に半端な書き込みを次のリクエストへ持ち越さない(app.py の
        # ロールバックハンドラは SSE 生成器内の例外には届かない)
        store.rollback_quietly()
        yield _sse({"error": f"{type(e).__name__}: {e}"})

