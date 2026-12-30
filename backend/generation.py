"""生成パイプライン(spec §6)。

- ビート生成: コンテキスト構築 → JSON schema 制約で 1 パス構造化出力
  (ビート + イベント同時) → ルール検証 → NG なら指摘を添えて最大 2 回リトライ
  → それでも NG なら警告付きで採用(ユーザー判断で削除可能)
- イベント抽出: 手動記入されたビートからイベント列のみを抽出する単独パス

LLM が発行できるイベント型は memory_add / relationship_update / fact_set(scope=char)
の 3 種だけ(`_event_schemas`)。char_introduce / char_retire は 2026-07-26 に外し、
relationship_set / manual_override は手動の領分。memory_compress も LLM のシーン生成
では出させないが、**章のまとめ(digest)だけは別枠でこのモジュールが生成する**
(`generate_group_digest`。docs/design/chapters.md §3)。
"""

from __future__ import annotations

import json
from typing import Any, AsyncIterator

import db
import fold as fold_mod
from fold import format_relationship
import llm
import retrieval
import story_clock
from generated_text import normalize_scene_text
from store import Store
from validation import validate_node

GENERATION_TEMPERATURE = 0.8
EXTRACTION_TEMPERATURE = 0.2
MAX_RETRIES = 2
RECENT_BEATS = 3


# ---- JSON schema -----------------------------------------------------

def _event_schemas(char_ids: list[str]) -> list[dict[str, Any]]:
    char_ref = {"type": "string", "enum": char_ids}
    value_ref = {"type": ["string", "number", "boolean"]}

    def event(type_name: str, payload_props: dict[str, Any], required: list[str]) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "type": {"const": type_name},
                "payload": {
                    "type": "object",
                    "properties": payload_props,
                    "required": required,
                },
            },
            "required": ["type", "payload"],
        }

    return [
        event(
            "memory_add",
            {
                "char": char_ref,
                "content": {"type": "string"},
                "emotion": {"type": "number", "minimum": -1.0, "maximum": 1.0},
                "importance": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "refs": {"type": "array", "items": char_ref},
            },
            ["char", "content", "emotion", "importance"],
        ),
        event(
            "relationship_update",
            {
                "char": char_ref,
                "target_type": {"const": "char"},
                "target": char_ref,
                "delta": {"type": "number", "minimum": -1.0, "maximum": 1.0},
                "reason": {"type": "string"},
                "label": {"type": "string", "description": "関係を一言で(例: 幼なじみ、ライバル視、想いを寄せる)"},
            },
            ["char", "target", "delta", "reason", "label"],
        ),
        # fact_set は scope=char のみ LLM に出させる(char を必須にできる形。
        # JSON schema の条件付き required は llama.cpp のグラマー変換が扱えない)。
        # scope=world は「誰もが知っている公のこと」専用で、作者が手動イベントで
        # 置く(2026-07-29)。LLM に開放すると秘密(真犯人 等)を world に落とし、
        # キャラチャットや POV 清書で「知らないはずのことを知っている」が起きる
        event(
            "fact_set",
            {
                "scope": {"const": "char"},
                "char": char_ref,
                "key": {"type": "string"},
                "value": value_ref,
            },
            ["scope", "char", "key", "value"],
        ),
        # char_introduce / char_retire は LLM に出させない(2026-07-26):
        # 登場は cast から導出でき、退場は「死亡か、その場を去っただけか」の
        # 意味判断なので作者が UI で決める。スキーマの枝が減るぶん、文法制約付き
        # 生成も安定する。手動イベントとしては引き続き有効。
    ]


def beat_schema(char_ids: list[str], place_ids: list[str] | None = None) -> dict[str, Any]:
    """place_ids を渡すと location は登録済み場所の enum になる(表記ゆれ防止)。

    場所が 1 つも登録されていないときは location をスキーマから外す。
    自由テキストを許すと ID 参照との混在データが生まれるため(docs/design/places.md §6)。
    """
    properties: dict[str, Any] = {
        "title": {"type": "string"},
        "beat": {"type": "string"},
        "emotional_core": {"type": "string"},
        "cast": {"type": "array", "items": {"type": "string", "enum": char_ids}},
    }
    required = ["title", "beat", "emotional_core", "cast"]
    if place_ids:
        properties["location"] = {"type": "string", "enum": place_ids}
        required.append("location")
    # 前のシーンからの経過(story_clock.py)。任意。出さなければ未設定のまま
    properties["elapsed_unit"] = {"type": "string", "enum": list(story_clock.UNITS)}
    properties["elapsed_count"] = {"type": "integer"}
    properties["events"] = {"type": "array", "items": {"anyOf": _event_schemas(char_ids)}}
    required.append("events")
    return {"type": "object", "properties": properties, "required": required}


def _elapsed_from(result: dict[str, Any]) -> dict[str, Any]:
    """LLM の出力から経過を取り出す。形が崩れていたら未設定にする(経過のせいで生成を落とさない)。"""
    try:
        unit, count = story_clock.normalize(result.get("elapsed_unit"), result.get("elapsed_count"))
    except ValueError:
        unit, count = None, None
    return {"elapsed_unit": unit, "elapsed_count": count}


def events_schema(char_ids: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "events": {"type": "array", "items": {"anyOf": _event_schemas(char_ids)}},
        },
        "required": ["events"],
    }


# ---- コンテキスト構築(spec §6.1。記憶 retrieval は Phase 2) ----------

def _format_characters(store: Store) -> str:
    lines = []
    for c in store.list_characters():
        parts = [f"- {c['id']}: {c['name']}"]
        if c.get("profile"):
            parts.append(f"  性格: {c['profile']}")
        if c.get("voice"):
            parts.append(f"  口調: {c['voice']}")
        lines.append("\n".join(parts))
    return "\n".join(lines)


def _format_state(state: dict[str, Any] | None) -> str:
    """fold 済みの状態の一覧。None = 物語の始まりより前"""
    if state is None:
        return "(物語はまだ始まっていない)"
    lines = []
    for key, value in state["world"]["facts"].items():
        lines.append(f"世界: {key} = {value}")
    for char_id, cs in state["chars"].items():
        if cs["status"] == "retired":
            lines.append(f"{char_id}: 退場済み({cs['retire_reason']})")
            continue
        facts = ", ".join(f"{k}={v}" for k, v in cs["facts"].items())
        if facts:
            lines.append(f"{char_id}: {facts}")
        for target, rel in cs["relationships"].items():
            lines.append(f"{char_id} → {target}: {format_relationship(rel)}")
    return "\n".join(lines) or "(まだ状態がない)"


def _format_recent_beats(store: Store, path: list[str]) -> str:
    recent = path[-RECENT_BEATS:]
    lines = []
    for nid in recent:
        node = store.get_node(nid)
        if node is None:
            continue
        cast = ", ".join(node["cast"])
        place = store.place_name(store.effective_location(nid)[0])
        # 経過は設定されているものだけ出す(未設定を毎回書くと、時間が飛んだ場面が埋もれる)
        elapsed = story_clock.label(node.get("elapsed_unit"), node.get("elapsed_count"))
        when = f" / 前のシーンから{elapsed}" if elapsed and nid != path[0] else ""
        lines.append(f"[{node['title'] or '無題'}] ({cast} @ {place or '?'}{when})\n{node['beat']}")
    return "\n\n".join(lines) or "(まだビートがない)"


def _format_places(store: Store) -> str:
    """登録済みの場所一覧(location の enum に対応する ID → 名前の対応表)。"""
    lines = []
    for p in store.list_places():
        parts = [f"- {p['id']}: {p['name']}"]
        if p.get("description"):
            parts.append(f"  {p['description']}")
        lines.append("\n".join(parts))
    return "\n".join(lines)


def _format_current_place(store: Store, path: list[str]) -> str:
    """直近シーンの実効ロケーション(場所が変わらない限り、次もここが舞台)。"""
    if not path:
        return ""
    place = store.location_context(path[-1])
    if place is None:
        return ""
    parts = [place["name"]]
    if place.get("atmosphere"):
        parts.append(f"({place['atmosphere']})")
    return " ".join(parts)


def _format_retrieved_memories(
    store: Store, path: list[str], instruction: str | None, state: dict[str, Any] | None
) -> str:
    """直近ビートの cast 各キャラについて、fold 済み state(直近ビート適用後)の記憶参照から
    ハイブリッド検索で上位 5 件を想起する(spec §6.1-2)。"""
    if not path or state is None:
        return ""
    tail = store.get_node(path[-1])
    if tail is None or not tail["cast"]:
        return ""
    query = " ".join(filter(None, [tail["beat"], instruction])).strip()
    if not query:
        return ""
    current_order = len(path) - 1
    half_life = retrieval.half_life(store.get_settings())
    lines: list[str] = []
    for char_id in tail["cast"]:
        char_state = state["chars"].get(char_id)
        if not char_state or not char_state["memories"]:
            continue
        hits = retrieval.search_memories(
            store.conn,
            query,
            set(char_state["memories"]),
            current_order,
            top_k=5,
            half_life=half_life,
            path=path,
        )
        for hit in hits:
            lines.append(f"- {char_id}: {hit['content']}")
    return "\n".join(lines)


# シーン生成のシステムプロンプトは「編集可能な本文 + 自動追加ルール」の 2 層
# (docs/design/system-prompts.md)。本文は settings の generation_system_prompt。
DEFAULT_GENERATION_PROMPT = """あなたは物語のビート(出来事の仕様書)を設計する構成作家です。
ビートは散文ではなく、そのシーンで起きる出来事を数文で記述した仕様書です。
起伏と因果を意識し、キャラクターの感情が動く出来事を設計してください。"""

EVENT_RULES = """イベント発行のルール:
- 心に残る出来事は memory_add(そのキャラ視点の一人称的内容で)
  - 行動した本人だけでなく、その場に居合わせて心が動いたキャラにも出す。
    見た・聞いた・気づいた、も記憶になる(「〜するのを見た」「〜と聞かされた」のように書く)
  - 人から聞いた話は、見たことと区別できる書き方にする(誰から聞いたかを含める)
  - importance の目安: 人生を変える出来事 0.8〜1.0 / 当事者の重要な体験 0.5〜0.7 /
    目撃・伝聞 0.3〜0.5 / 些細なこと 0.1〜0.2
- 関係が動いたら relationship_update(delta は -0.3〜+0.3 程度の小さな変化。±1.0 は人生を変える出来事のみ。reason 必須)
  - label にはその時点の関係を一言で(例: 幼なじみ、ライバル視、想いを寄せる、犯人と疑う)。相関図の矢印に表示される
- 事実の変化は fact_set(scope="char" + char にキャラ ID。goal, items, 怪我 等)。
  そのキャラだけが知る秘密も、知っているキャラの事実として書く(例: 知っていること=真犯人は執事)
  - 誰がどこにいるかはシーンの location と cast で決まる。fact_set で場所を書かないこと"""

GENERATION_RULES = f"""出力は必ず指定の JSON 形式に従ってください。

ルール:
- beat は出来事の記述に徹する(描写・台詞の肉付けはしない)
- events はビートで起きた出来事による状態変化を漏れなく列挙する
- cast はそのシーンに登場するキャラ ID のみ
- 退場済みキャラは登場させない
- location は「場所一覧」にある ID から選ぶ(場所が変わらないなら直前と同じ ID)
- elapsed_unit は直前のビートからの経過({story_clock.UNIT_HELP})。
  hour 以降は elapsed_count に数を入れる。指示やビートから経過が分かるときだけ出し、分からなければ省略する

{EVENT_RULES}"""


def generation_system_prompt(store: Store) -> str:
    base = (store.get_settings().get("generation_system_prompt") or "").strip()
    return f"{base or DEFAULT_GENERATION_PROMPT}\n\n{GENERATION_RULES}"


def _scene_path(store: Store, node_id: str) -> list[str]:
    """そのノードまでの道のうち、**シーンだけ**を返す。

    `path_to` ははじまり / 結末 / 章の入口・出口のマーカーも含む。これをそのまま
    文脈にすると「直近のビート」がマーカー(beat が空)で埋まり、章の境界の近くで
    生成すると実質 1 ビートしか見えなくなる(2026-08-02 発見)。記憶の想起で使う
    `current_order` も、マーカーの分だけ story_order とずれて減衰が狂う。
    """
    return [n for n in store.path_to(node_id) if store._node_kind(n) is None]


def next_scene_after(store: Store, node_id: str) -> dict[str, Any] | None:
    """after_id で割り込んだとき、新ノードの直後に来る「次のシーン」。

    子の選び方は `insert_node_after` の chain_edge と同じ規則(canon の子 →
    同じ章の出口 → 唯一の子)。マーカー(章の入口 / 出口)は読み飛ばして
    最初のシーンを返す。結末に当たった・分岐して決められないときは None
    (= 次のシーンは無い。従来どおりの末尾追加の文脈になる)。
    """
    cur = node_id
    seen = {cur}
    while True:
        rows = store.conn.execute(
            """SELECT e.to_node, e.is_canon, n.kind, n.group_id
               FROM edges e JOIN nodes n ON n.id = e.to_node
               WHERE e.from_node = ?""",
            (cur,),
        ).fetchall()
        if not rows:
            return None
        nxt = next((r for r in rows if r["is_canon"]), None)
        if nxt is None:
            cur_group_row = store.conn.execute(
                "SELECT group_id FROM nodes WHERE id = ?", (cur,)
            ).fetchone()
            cur_group = cur_group_row["group_id"] if cur_group_row else None
            nxt = next(
                (r for r in rows if r["kind"] == "chapter_out" and r["group_id"] == cur_group),
                None,
            )
        if nxt is None and len(rows) == 1:
            nxt = rows[0]
        if nxt is None or nxt["to_node"] in seen:
            return None
        if nxt["kind"] is None:
            return store.get_node(nxt["to_node"])
        if nxt["kind"] == "ending":
            return None
        cur = nxt["to_node"]  # 章の入口 / 出口 / はじまりは読み飛ばす
        seen.add(cur)


def _format_next_scene(store: Store, node: dict[str, Any]) -> str:
    """補間生成の「## 次のシーン」ブロック(直近のビートと同じ体裁)。"""
    cast = ", ".join(node["cast"])
    place = store.place_name(store.effective_location(node["id"])[0])
    # 直近のビートと同じく、次のシーンまでの経過も出す(間を埋めるビートが時間の幅を守れるように)
    elapsed = story_clock.label(node.get("elapsed_unit"), node.get("elapsed_count"))
    when = f" / 前のシーンから{elapsed}" if elapsed else ""
    return f"[{node['title'] or '無題'}] ({cast} @ {place or '?'}{when})\n{node['beat']}"


def _build_messages(store: Store, instruction: str | None, path: list[str],
                    state: dict[str, Any] | None,
                    branching: bool = False,
                    next_scene: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """state は path の末尾を適用した後の状態(path が空なら None)"""
    if branching:
        default_instruction = "直前のビートの時点から分岐する、もう一つの展開(what-if)を 1 つ設計してください。"
    elif next_scene is not None:
        default_instruction = "直前のビートと次のシーンの間に起こった出来事を 1 つ設計してください。"
    else:
        default_instruction = "物語の流れに沿って、次のビートを 1 つ設計してください。"
    # 補間(間に挟む)のときは、ユーザー指示があっても橋渡しの制約を必ず付ける
    bridge_note = (
        ""
        if next_scene is None
        else (
            "\n\n制約: これは既にある「次のシーン」の直前に挟むビートです。"
            "次のシーンの出来事を先取りしたり、矛盾したりしないでください。"
            "このビートの終わりの状況(場所・居合わせる顔ぶれ)が、"
            "次のシーンの冒頭へ自然につながるようにしてください。"
        )
    )
    memories_text = _format_retrieved_memories(store, path, instruction, state)
    places_text = _format_places(store)
    current_place = _format_current_place(store, path)
    user_parts = [
        "## キャラクター一覧",
        _format_characters(store),
        "",
        *(["## 場所一覧(location にはこの ID を使う)", places_text, ""] if places_text else []),
        *(["## 現在の場所", current_place, ""] if current_place else []),
        "## 現在の状態(直近ビート適用後)",
        _format_state(state),
        "",
        *(["## 各キャラが想起している記憶", memories_text, ""] if memories_text else []),
        "## 直近のビート",
        _format_recent_beats(store, path),
        "",
        *(
            ["## 次のシーン(この後に起こること)", _format_next_scene(store, next_scene), ""]
            if next_scene is not None
            else []
        ),
        "## 指示",
        (instruction or default_instruction) + bridge_note,
    ]
    return [
        {"role": "system", "content": generation_system_prompt(store)},
        {"role": "user", "content": "\n".join(user_parts)},
    ]


def _incoming_state(store: Store, anchor_id: str | None, path: list[str]) -> dict[str, Any] | None:
    """新しく作るシーンの直前の状態。章の出口(まとめ境界)の直後に続く場合はまとめも反映する。"""
    if not path:
        return None
    if anchor_id is not None:
        state = store.get_state(anchor_id)
        digest = store._digest_by_tail().get(anchor_id)
        return fold_mod.fold(state, digest) if digest else state
    ending = store.active_ending()
    return store.state_before(ending) if ending else store.get_state(path[-1])

_sse = llm.sse


def _clamp(value: Any, low: float, high: float) -> Any:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(low, min(high, float(value)))
    return value


def normalize_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """llama.cpp のグラマー変換は数値の minimum/maximum を無視するため、
    範囲付き数値フィールドをここで clamp する。"""
    for event in events:
        payload = event.get("payload", {})
        if event.get("type") == "memory_add":
            payload["emotion"] = _clamp(payload.get("emotion"), -1.0, 1.0)
            payload["importance"] = _clamp(payload.get("importance"), 0.0, 1.0)
        elif event.get("type") == "relationship_update":
            payload["delta"] = _clamp(payload.get("delta"), -1.0, 1.0)
    return events


async def generate_beat_stream(
    store: Store,
    base_url: str,
    instruction: str | None,
    parent_id: str | None = None,
    after_id: str | None = None,
) -> AsyncIterator[str]:
    """SSE イベント列を返す。最後に done(node + validation) または error。

    - parent_id 指定時はそのノードからのブランチ生成(コンテキストは分岐元パス)
    - after_id 指定時はそのノードの直後へ割り込ませる(章の中への追加と、
      間のシーンの補間生成。docs/design/interpolation.md)。後続シーンが
      あればそれをプロンプトに入れ、橋渡しの制約を付ける
    - どちらも無ければ正史の末尾に足す

    生成器の途中で例外が漏れると StreamingResponse が接続を切ってしまうため、
    必ず error イベントに変換する。
    """
    try:
        async for chunk in _generate_beat_impl(store, base_url, instruction, parent_id, after_id):
            yield chunk
    except Exception as e:  # noqa: BLE001
        # エラー時に半端な書き込みを次のリクエストへ持ち越さない(app.py の
        # ロールバックハンドラは SSE 生成器内の例外には届かない)
        store.rollback_quietly()
        yield _sse({"error": f"{type(e).__name__}: {e}"})


async def _generate_beat_impl(
    store: Store,
    base_url: str,
    instruction: str | None,
    parent_id: str | None = None,
    after_id: str | None = None,
) -> AsyncIterator[str]:
    char_ids = sorted(store.known_char_ids())
    if not char_ids:
        yield _sse({"error": "キャラクターが未登録です。先にキャラクター庫で登録してください。"})
        return
    if parent_id and after_id:
        yield _sse({"error": "parent_id と after_id は同時に指定できません"})
        return
    if parent_id is not None and store.get_node(parent_id) is None:
        yield _sse({"error": f"分岐元ノードが見つかりません: {parent_id}"})
        return
    if after_id is not None and store.get_node(after_id) is None:
        yield _sse({"error": f"挿入位置のノードが見つかりません: {after_id}"})
        return

    if parent_id:
        path = _scene_path(store, parent_id)  # 分岐生成: その枝までの道が文脈
    elif after_id:
        path = _scene_path(store, after_id)  # 割り込み: そのノードまでの道
    else:
        path = store.canon_path()
    # 割り込みで後続シーンがあるなら、補間(間に起こったことの推測)として生成する。
    # 次のシーンをプロンプトに入れないと、後続と矛盾するシーンが平気で出る
    next_scene = next_scene_after(store, after_id) if after_id else None
    schema = beat_schema(char_ids, sorted(store.known_place_ids()))
    # 状態の導出は道の長さぶん DB を読むので 1 回だけ求め、プロンプトと検証で使い回す
    state_before = _incoming_state(store, parent_id or after_id, path)
    messages = _build_messages(
        store, instruction, path, state_before, branching=parent_id is not None, next_scene=next_scene
    )

    result: dict[str, Any] | None = None
    errors: list[str] = []
    for attempt in range(MAX_RETRIES + 1):
        yield _sse({"stage": "generating", "attempt": attempt + 1})
        try:
            result = await llm.chat_json(
                messages,
                base_url=base_url,
                schema=schema,
                temperature=GENERATION_TEMPERATURE if attempt == 0 else 0.4,
                max_tokens=3072,
                label=f"シーン生成({attempt + 1}回目)" if attempt else "シーン生成",
            )
        except RuntimeError as e:
            # JSON 打ち切り・パース失敗もリトライ対象(温度を下げて引き直す)
            if attempt < MAX_RETRIES:
                yield _sse({"stage": "retry", "errors": [str(e)]})
                continue
            if result is not None:
                break  # 前の試行で読めた結果がある。検証の警告(errors)を付けて使う
            yield _sse({"error": str(e)})
            return
        yield _sse({"stage": "validating"})
        normalize_events(result.get("events", []))
        candidate_events = [
            {"type": e["type"], "payload": e["payload"]} for e in result.get("events", [])
        ]
        errors = validate_node(
            state_before if state_before is not None else {"chars": {}, "world": {"facts": {}}},
            result.get("cast", []),
            candidate_events,
            set(char_ids),
        )
        if not errors:
            break
        if attempt < MAX_RETRIES:
            yield _sse({"stage": "retry", "errors": errors})
            messages = messages + [
                {"role": "assistant", "content": json.dumps(result, ensure_ascii=False)},
                {
                    "role": "user",
                    "content": "検証エラーがあります。修正して出し直してください:\n- "
                    + "\n- ".join(errors),
                },
            ]

    assert result is not None
    data = {
        "title": result.get("title"),
        "beat": normalize_scene_text(result["beat"]),
        "emotional_core": result.get("emotional_core"),
        "cast": result.get("cast", []),
        "location": result.get("location"),
        **_elapsed_from(result),
    }
    events = [
        {"type": e["type"], "payload": e["payload"], "source": "llm"} for e in result.get("events", [])
    ]
    if after_id:
        # 章の中への追加: そのノードの直後(章の出口の手前)へ割り込ませる。
        # 章の引き継ぎは insert_node_after に任せる(前後が同じ章なので入る)
        node = store.insert_node_after(after_id, data, events, source="llm")
    else:
        node = store.append_node(data, events, source="llm", parent_id=parent_id)
    yield _sse({"done": True, "node": node, "validation": errors})


# ---- シーンメタ情報の提案(タイトル / 感情の核) ----------------------

# シーン生成で実績のある「意味を持つプロパティ名のスキーマ」に合わせる
# ({"value": string} のような極小スキーマは空白ループに嵌まりやすかった)
SUGGEST_SYSTEM_PROMPT = """あなたは物語のビート(出来事の仕様書)を整える構成作家です。
与えられたビート本文にふさわしい title と emotional_core を生成してください。
出力は必ず指定の JSON 形式に従ってください。

- title: シーンの短いタイトル。6〜14文字程度。体言止めか短い句で、内容を説明しすぎず余韻を残す
- emotional_core: シーンの感情的な核。40字前後(長くなるときは2文まで)。出来事の説明ではなく、
  シーンを貫く感情の質を突く言葉で(例: 「怒りより深い、静かな失望」)"""

# maxLength は暴走ループ対策として入れていたが、原因は思考モード(reasoning)
# だったことが分かったので(全呼び出しで無効化済み)、余裕のある上限に戻した。
# 上限自体は保険として残す。
_SUGGEST_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "minLength": 1, "maxLength": 40},
        "emotional_core": {"type": "string", "minLength": 1, "maxLength": 160},
    },
    "required": ["title", "emotional_core"],
}

_SUGGEST_LABELS = {"title": "タイトル生成", "emotional_core": "感情の核生成"}


def _cleanup_suggestion(text: str) -> str:
    """出力から1行の提案を取り出す(引用符・記号・前置きの除去)。"""
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    line = line.strip('「」"\'`* 　')
    for sep in (":", ":"):
        if sep in line and len(line.split(sep, 1)[0]) <= 12:
            line = line.split(sep, 1)[1].strip().strip('「」"\'` 　')
    return line[:60]


async def suggest_field(base_url: str, beat: str, field: str) -> str:
    if field not in _SUGGEST_LABELS:
        raise ValueError(f"unknown field: {field}")
    messages = [
        {"role": "system", "content": SUGGEST_SYSTEM_PROMPT},
        {"role": "user", "content": beat},
    ]
    last_error: RuntimeError | None = None
    for temperature in (0.7, 0.4):
        try:
            result = await llm.chat_json(
                messages,
                base_url=base_url,
                schema=_SUGGEST_SCHEMA,
                temperature=temperature,
                max_tokens=512,
                label=_SUGGEST_LABELS[field],
            )
            value = _cleanup_suggestion(str(result.get(field, "")))
            if value:
                return value
        except RuntimeError as e:
            last_error = e
    # 最終フォールバック: グラマーなしの自由テキスト(原理的にループしない)
    try:
        result = await llm.chat(
            messages,
            base_url=base_url,
            temperature=0.7,
            max_tokens=128,
            label=f"{_SUGGEST_LABELS[field]}(fallback)",
        )
        value = _cleanup_suggestion(result["content"])
        if value:
            return value
    except RuntimeError as e:
        last_error = e
    raise last_error or RuntimeError("提案を生成できませんでした(空の応答)")


# ---- シーンの設定の推測(前のシーンからの経過 / 場所) ----------------
#
# 本文に書いてあることを読み取るだけで、新しく作らない。手がかりが無ければ「分からない」と
# 返させ、画面の値は変えない(経過を推測で「直後」にすると、未設定と区別した意味が無くなる)。
# 根拠(evidence)を先に書かせ、空なら値が出ていても採用しない。

_SETTING_LABELS = {"elapsed": "経過の推測", "location": "場所の推測"}
PREV_BEAT_CHARS = 1200  # 前のシーンは末尾だけ渡す(つながり方は終わり際に出る)

ELAPSED_SUGGEST_PROMPT = f"""あなたは物語の構成を点検する編集者です。
「前のシーン」の終わりから「このシーン」の始まりまでに、物語の中でどれだけ時間が経ったかを、本文から読み取ってください。
出力は必ず指定の JSON 形式に従ってください。

- evidence: 判断の根拠にした本文の言葉を短く抜き出す(例: 「三日後の朝」「そのまま廊下へ出た」)。根拠が無ければ空文字
- elapsed_unit: {story_clock.UNIT_HELP} / unknown=本文からは分からない
- elapsed_count: hour 以降(hour・day・week・month・year)のときの数(それ以外は 1)

ルール:
- 本文に書かれていることだけで判断する。雰囲気や一般的な流れから推測しない
- 根拠が見つからなければ必ず unknown にする。分からないものを immediate や same_day にしない
- immediate は、同じ場面・同じやりとりがそのまま続いていると本文から分かるときだけ
- 「数日後」のように数がはっきりしないときは、もっとも近い数にする(数時間=3、数日=3、数週間=3、数か月=3、数年=3)"""

LOCATION_SUGGEST_PROMPT = """あなたは物語の構成を点検する編集者です。
「このシーン」の舞台が、登録済みの「場所一覧」のどれに当たるかを、本文から読み取ってください。
出力は必ず指定の JSON 形式に従ってください。

- evidence: 判断の根拠にした本文の言葉を短く抜き出す。根拠が無ければ空文字
- location: 場所一覧の ID。一覧のどれにも当たらない、または本文からは分からないときは unknown

ルール:
- 本文に書かれていることだけで判断する。一覧に無い場所を、似ている場所に当てはめない
- シーンの途中で移動するときは、シーンの大半を過ごす場所を選ぶ
- 本文に場所の手がかりが無いときは unknown にする(前のシーンの場所をそのまま答えない)"""


async def suggest_scene_setting(
    store: Store, base_url: str, node_id: str, beat: str, field: str
) -> dict[str, Any]:
    """シーンの経過 / 場所を本文から推測する。保存はしない(画面の下書きに入れるだけ)。

    返り値は {found, evidence} に、経過なら elapsed_unit / elapsed_count、場所なら location を足したもの。
    found=False は「本文からは分からない」で、値は None。
    """
    if field not in _SETTING_LABELS:
        raise ValueError(f"unknown field: {field}")
    node = store.get_node(node_id)
    if node is None:
        raise KeyError(node_id)
    if field == "elapsed":
        prev_id = story_clock.previous_scene(store, node_id)
        prev = store.get_node(prev_id) if prev_id else None
        if prev is None:
            raise ValueError("前のシーンがありません(最初のシーンには経過を設定しません)")
        system = ELAPSED_SUGGEST_PROMPT
        user = "\n".join([
            f"## 前のシーン「{prev['title'] or '無題'}」の終わり",
            (prev["beat"] or "")[-PREV_BEAT_CHARS:],
            "",
            f"## このシーン「{node['title'] or '無題'}」",
            beat,
        ])
        schema = {
            "type": "object",
            "properties": {
                "evidence": {"type": "string", "maxLength": 120},
                "elapsed_unit": {"type": "string", "enum": [*story_clock.UNITS, "unknown"]},
                "elapsed_count": {"type": "integer"},
            },
            "required": ["evidence", "elapsed_unit", "elapsed_count"],
        }
    else:
        places = store.list_places()
        if not places:
            raise ValueError("場所が登録されていません。資料庫で場所を登録してから推測できます")
        system = LOCATION_SUGGEST_PROMPT
        user = "\n".join([
            "## 場所一覧",
            _format_places(store),
            "",
            f"## このシーン「{node['title'] or '無題'}」",
            beat,
        ])
        schema = {
            "type": "object",
            "properties": {
                "evidence": {"type": "string", "maxLength": 120},
                "location": {"type": "string", "enum": [*sorted(p["id"] for p in places), "unknown"]},
            },
            "required": ["evidence", "location"],
        }
    result = await llm.chat_json(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        base_url=base_url,
        schema=schema,
        temperature=0.2,
        max_tokens=256,
        label=_SETTING_LABELS[field],
    )
    evidence = str(result.get("evidence") or "").strip()
    if field == "elapsed":
        elapsed = _elapsed_from({
            "elapsed_unit": None if result.get("elapsed_unit") == "unknown" else result.get("elapsed_unit"),
            # llama.cpp のグラマーは minimum を見ないので、0 以下は 1 に寄せる
            "elapsed_count": max(1, min(story_clock.MAX_COUNT, result["elapsed_count"]))
            if isinstance(result.get("elapsed_count"), int) and not isinstance(result.get("elapsed_count"), bool) else None,
        })
        if not evidence:
            elapsed = {"elapsed_unit": None, "elapsed_count": None}
        return {"found": elapsed["elapsed_unit"] is not None, "evidence": evidence, **elapsed,
                "label": story_clock.label(elapsed["elapsed_unit"], elapsed["elapsed_count"])}
    location = result.get("location")
    if not evidence or location not in store.known_place_ids():
        location = None
    return {"found": location is not None, "evidence": evidence, "location": location,
            "label": store.place_name(location) if location else None}


# ---- 校正(シーン本文。lm-graph の 3 段階プリセットを踏襲) -----------

PROOFREAD_PRESETS = [
    {
        "id": "light",
        "name": "軽く(誤字脱字のみ)",
        "prompt": "あなたは日本語の校正者です。元の意味と文体をできるだけ保ちながら、誤字脱字、表記ゆれ、"
                  "不自然な言い回しだけを最小限に修正してください。説明は付けず、修正後の文章だけを返してください。",
    },
    {
        "id": "standard",
        "name": "標準(自然に整える)",
        "prompt": "あなたは優秀な日本語エディタです。文章の意味と筆者の意図を保ったまま、より自然で読みやすい"
                  "日本語に整えてください。必要に応じて語順や表現を調整し、不自然な言い回し、冗長さ、重複を"
                  "改善してください。説明は付けず、修正後の文章だけを返してください。Markdown は使わないでください。",
    },
    {
        "id": "aggressive",
        "name": "積極的(書き直し)",
        "prompt": "あなたはプロの編集者です。元の意図を保ちながら、文章をより明快で洗練された日本語に書き直して"
                  "ください。冗長な表現は簡潔にし、曖昧な箇所は自然な範囲で補い、全体の流れが良くなるように整えて"
                  "ください。説明は不要です。完成した文章だけを返してください。Markdown は使わないでください。",
    },
]


def proofread_presets(store: Store) -> list[dict[str, str]]:
    presets = [dict(p) for p in PROOFREAD_PRESETS]
    custom = (store.get_settings().get("proofread_custom_prompt") or "").strip()
    if custom:
        presets.append({"id": "custom", "name": "カスタム", "prompt": custom})
    return presets


def _proofread_messages(
    store: Store, text: str, preset_id: str, context_before: str, context_after: str
) -> tuple[list[dict[str, str]], str]:
    """校正のメッセージとログ用ラベルを組み立てる。

    context_before/after があれば「選択範囲のみの校正」モード:
    前後の文脈を参考として渡し、校正対象部分だけを返させる。"""
    preset = next((p for p in proofread_presets(store) if p["id"] == preset_id), None)
    if preset is None:
        raise ValueError(f"unknown proofread preset: {preset_id}")
    if context_before or context_after:
        user_content = "\n".join(
            [
                "次の【校正対象】の部分だけを校正してください。前後の文脈は参考情報です"
                "(文脈と自然につながるようにしてください)。",
                "修正後の【校正対象】部分の文章だけを返してください。",
                "",
                "## 前の文脈",
                context_before or "(なし)",
                "",
                "## 校正対象",
                text,
                "",
                "## 後の文脈",
                context_after or "(なし)",
            ]
        )
        label = f"校正・選択範囲({preset['name']})"
    else:
        user_content = text
        label = f"校正({preset['name']})"
    messages = [
        {"role": "system", "content": preset["prompt"]},
        {"role": "user", "content": user_content},
    ]
    return messages, label


# 校正は元の文章とほぼ同じ長さを書き直す。出力の上限を固定の 2048 にしていたので、2500〜2900 字を超える文章は
# 結果が途中で切れていた(2026-12-20。日本語 1 字は 0.7〜1.5 トークン)。元の長さに合わせ、清書と同じ上限で頭打ちにする
PROOFREAD_MIN_TOKENS = 2048
PROOFREAD_TOKENS_PER_CHAR = 2.0
PROOFREAD_MAX_TOKENS = 12288


def proofread_max_tokens(text: str) -> int:
    return min(max(PROOFREAD_MIN_TOKENS, int(len(text) * PROOFREAD_TOKENS_PER_CHAR) + 256), PROOFREAD_MAX_TOKENS)


async def proofread_stream(
    store: Store,
    base_url: str,
    text: str,
    preset_id: str,
    context_before: str = "",
    context_after: str = "",
) -> AsyncIterator[str]:
    """校正の SSE ストリーム({delta} … {done, value})。"""
    try:
        messages, label = _proofread_messages(store, text, preset_id, context_before, context_after)
        parts: list[str] = []
        stats: dict[str, Any] = {}
        async for delta in llm.chat_stream(
            messages, base_url=base_url, temperature=0.3, max_tokens=proofread_max_tokens(text), label=label, stats_out=stats
        ):
            parts.append(delta)
            yield _sse({"delta": delta})
        if stats.get("finish_reason") == "length":
            # 途中で切れた結果を「校正後」として出すと、適用したときに元の文章の末尾が消える
            yield _sse({"error": "校正結果が出力の上限で途切れました。範囲を選んで、分けて校正してください"})
            return
        yield _sse({"done": True, "value": "".join(parts).strip()})
    except Exception as e:  # noqa: BLE001
        yield _sse({"error": f"{type(e).__name__}: {e}"})


# ---- イベント抽出(手動ビート用) -------------------------------------

EXTRACTION_PROMPT = f"""あなたは物語のビート(出来事の仕様書)から状態変化イベントを抽出する解析器です。
ビートに書かれている出来事だけを対象に、状態変化を JSON で列挙してください。
書かれていない出来事を推測で追加してはいけません。

{EVENT_RULES}"""


async def extract_events(
    store: Store, base_url: str, node_id: str, keep_user_events: bool = True
) -> list[dict[str, Any]]:
    """ビート本文と直前の状態からイベントを抽出し直す。

    keep_user_events=True のとき、手で足したイベント(source="user")は残す。
    再抽出は破壊的なので、既定で手動編集を守る。
    """
    node = store.get_node(node_id)
    if node is None:
        raise KeyError(f"node not found: {node_id}")
    char_ids = sorted(store.known_char_ids())
    parent_id = store.parent_of(node_id)
    state_text = _format_state(store.state_before(node_id) if parent_id else None)

    messages = [
        {"role": "system", "content": EXTRACTION_PROMPT},
        {
            "role": "user",
            "content": "\n".join(
                [
                    "## キャラクター一覧",
                    _format_characters(store),
                    "",
                    "## このビート適用前の状態",
                    state_text,
                    "",
                    "## 対象ビート",
                    f"cast: {', '.join(node['cast'])}",
                    f"location: {store.place_name(store.effective_location(node_id)[0]) or '?'}",
                    node["beat"],
                ]
            ),
        },
    ]
    # グラマー制約下で稀に空白のみを生成し続けるケース(Gemma + llama.cpp の
    # 既知事象)があるため、温度を変えて引き直す
    last_error: RuntimeError | None = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            result = await llm.chat_json(
                messages,
                base_url=base_url,
                schema=events_schema(char_ids),
                temperature=EXTRACTION_TEMPERATURE if attempt == 0 else 0.5,
                max_tokens=2048,
                label="イベントを作る",
            )
            break
        except RuntimeError as e:
            last_error = e
    else:
        raise last_error  # type: ignore[misc]
    normalize_events(result["events"])
    # char_introduce / char_retire はスキーマから外してあるが、古いモデル出力や
    # 想定外の出力が混ざっても取り込まない(登場は cast から導出、退場は作者の判断)
    extracted = [e for e in result["events"] if e["type"] not in ("char_introduce", "char_retire")]
    # ここから確定まで await しない。待つ間に作者が足したイベントも残すため、いまのシーンから拾う
    current = store.get_node(node_id)
    if current is None:
        raise KeyError(f"node not found: {node_id}")
    # 手動イベントは残す。ただし char_introduce は冗長なので拾わない。抽出結果と
    # 完全に同じ内容のものも二重にならないよう落とす
    extracted_keys = {(e["type"], json.dumps(e["payload"], sort_keys=True)) for e in extracted}
    kept = (
        [
            # id を引き継ぐ(消すと再抽出のたびに参照(replaces / reasons)が宙に浮く)
            {"id": e["id"], "type": e["type"], "payload": e["payload"], "source": "user"}
            for e in current["events"]
            if e["source"] == "user"
            and e["type"] != "char_introduce"
            and (e["type"], json.dumps(e["payload"], sort_keys=True)) not in extracted_keys
        ]
        if keep_user_events
        else []
    )
    store.replace_events(
        node_id,
        [{"type": e["type"], "payload": e["payload"], "source": "llm"} for e in extracted] + kept,
        basis=node,  # 待つ間に本文が変わっていたら「要更新」を残す
    )
    return store.list_events(node_id)


async def reextract_nodes(
    store: Store,
    base_url: str,
    node_ids: list[str],
    include_downstream: bool = False,
    keep_user_events: bool = True,
) -> AsyncIterator[str]:
    """選択した複数ノードのイベントを抽出し直す(SSE)。

    抽出は親の状態を前提にするので、ルートからの深さが浅い順に並べ替えて
    逐次実行する(選択がチェーンをまたいでいても親が先に処理される)。
    """
    targets: list[str] = []
    seen: set[str] = set()
    for nid in node_ids:
        for target in store.subtree_order(nid) if include_downstream else [nid]:
            if target not in seen:
                seen.add(target)
                targets.append(target)
    targets.sort(key=lambda nid: len(store.path_to(nid)))
    async for chunk in _reextract(store, base_url, targets, keep_user_events):
        yield chunk


async def _reextract(
    store: Store, base_url: str, order: list[str], keep_user_events: bool
) -> AsyncIterator[str]:
    """順序が確定したノード列を逐次抽出する。

    各ノードは親の新しい状態を前提に抽出するので、必ず逐次で実行する。
    途中で失敗したノードは飛ばして続行し、最後にまとめて報告する。
    """
    failed: list[dict[str, str]] = []
    yield _sse({"stage": "start", "total": len(order)})
    for index, nid in enumerate(order):
        node = store.get_node(nid)
        if node is None or node.get("kind"):
            continue  # はじまり / 結末マーカーは抽出しない
        title = node["title"] or "(無題)"
        yield _sse({"stage": "node", "index": index + 1, "total": len(order), "title": title, "node_id": nid})
        try:
            await extract_events(store, base_url, nid, keep_user_events)
        except Exception as e:  # noqa: BLE001
            # replace_events が途中で失敗していると半端な置換が残っている。捨てて
            # から次のノードへ(次の成功時の commit で確定してしまうのを防ぐ)
            store.rollback_quietly()
            failed.append({"node_id": nid, "title": title, "error": f"{type(e).__name__}: {e}"})
    yield _sse({"stage": "done", "total": len(order), "failed": failed})


def _events_input(node: dict[str, Any]) -> tuple[Any, ...]:
    """抜き出しの材料(本文・登場人物・場所)。抜き出しの前後で変わっていないかを比べる"""
    return (node.get("beat"), tuple(sorted(node.get("cast") or [])), node.get("location"))


async def extract_events_checked(store: Store, base_url: str, node_id: str) -> str | None:
    """コピーの上で抜き出して検証し、通ったイベントだけを確定する。確定しなかったときは理由を返す。

    制作が本文だけを確定したシーンの後追い用。作者は待たずに編集を続けられるので、LLM を待つ間に
    本文やイベントが変わることがある。確定の直前に見直し、変わっていたら書かない(印は残る)。
    検証に落ちたイベントも書かない: 書くと印が消え、矛盾したまま「最新」に見える。
    """
    before = store.get_node(node_id)
    candidate_conn = db.connect(":memory:")
    try:
        store.conn.backup(candidate_conn)
        candidate = Store(candidate_conn)
        await extract_events(candidate, base_url, node_id)
        errors = candidate.validate(node_id)
        events = candidate.list_events(node_id)
    finally:
        candidate_conn.close()
    if errors:
        raise ValueError("シーンの検証に失敗: " + "; ".join(errors))
    # ここから確定まで await しない
    current = store.get_node(node_id)
    if current is None:
        return "削除されました"
    if _events_input(current) != _events_input(before):
        return "作り直しの途中で本文が変わりました"
    if current.get("events_status") is None:
        return "作者がイベントを保存しました"
    store.replace_events(
        node_id,
        [{"id": e["id"], "type": e["type"], "payload": e["payload"], "source": e["source"]} for e in events],
    )
    return None


async def reextract_stale(store: Store, base_url: str, node_ids: list[str]) -> AsyncIterator[str]:
    """指定したシーンのうち、イベントが古い・未作成のものだけを、親から順に作り直す(SSE)。

    制作の作業の後追い(docs/design/production-chat.md「イベントの後追い」)。reextract_nodes との違い:
    印の無いシーンは触らない(作者が手で整えたイベントを上書きしない)、検証に落ちたら書かない、
    待っている間に本文が変わったシーンは飛ばす。
    """
    def pending(nid):
        node = store.get_node(nid)
        return node is not None and not node.get("kind") and node.get("events_status") is not None

    order = sorted((nid for nid in dict.fromkeys(node_ids) if pending(nid)), key=lambda nid: len(store.path_to(nid)))
    failed: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    yield _sse({"stage": "start", "total": len(order)})
    for index, nid in enumerate(order):
        if not pending(nid):
            continue  # 順番を待つ間に、作者が作り直した・印を消した・削除した
        title = store.get_node(nid)["title"] or "(無題)"
        yield _sse({"stage": "node", "index": index + 1, "total": len(order), "title": title, "node_id": nid})
        try:
            reason = await extract_events_checked(store, base_url, nid)
            if reason:
                skipped.append({"node_id": nid, "title": title, "reason": reason})
        except Exception as e:  # noqa: BLE001 — 1 件の失敗で残りを止めない
            store.rollback_quietly()
            failed.append({"node_id": nid, "title": title, "error": f"{type(e).__name__}: {e}"})
    yield _sse({"stage": "done", "total": len(order), "failed": failed, "skipped": skipped})


# ---- 章のまとめ(digest)生成(docs/design/chapters.md §3) ------------

DIGEST_TEMPERATURE = 0.3

DIGEST_PROMPT = """あなたは物語の編集者です。章の内容から、各キャラクターの「章のまとめの記憶」を作ります。

このまとめは、次の章から先では**その章の記憶のすべて**になります(章の中の細かい記憶と
置き換わります)。後で効く事実が落ちると取り返しがつかないので、削りすぎないでください。

ルール:
- **同じキャラクターについて複数の項目を出してよい**(件数の目安は下記)。
  1 件あたり 2〜4 文
- 項目ごとに焦点を 1 つにする(出来事 / 関係の変化 / 知った秘密 など)。
  1 件に詰め込むより、焦点の違う項目に分けたほうが後で思い出しやすい
- 内容は章を正しく代表する要約にする(曖昧にぼかさない。固有名詞・約束・秘密・
  数字・場所など、決定的な事実はそのまま残す)
- このまとめは後の章の執筆でそのキャラの記憶として参照される。後で効く事実を優先する
- importance は 0.0〜1.0(その項目の重さ)
- この章に出番も記憶も無いキャラクターは出力しない"""


def _digest_schema(char_ids: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "summaries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "char": {"type": "string", "enum": char_ids},
                        "summary": {"type": "string"},
                        "importance": {"type": "number"},
                    },
                    "required": ["char", "summary", "importance"],
                },
            }
        },
        "required": ["summaries"],
    }


def _digest_material(
    store: Store, group_id: str
) -> tuple[list[str], dict[str, list[tuple[str, str]]], int, list[dict[str, str]]]:
    """章のまとめの材料: まとめる人物、人物ごとの記憶、1 人あたりの件数の上限、LLM へ送る messages。"""
    group = store.get_group(group_id)
    if group is None:
        raise KeyError(f"group not found: {group_id}")
    beats: list[str] = []
    memories_by_char: dict[str, list[tuple[str, str]]] = {}
    cast: set[str] = set()
    # まとめるのは**ルート**(読む道)。章に入れてある島や落選した分岐は、
    # 章末の状態に効いていないので要約の対象にしない
    for i, nid in enumerate(group["route"]):
        node = store.get_node(nid)
        if node is None:
            continue
        beats.append(f"{i + 1}. {node['title'] or '(無題)'}: {node['beat']}")
        cast.update(node["cast"])
        for e in node["events"]:
            if e["type"] not in ("memory_add", "memory_compress"):
                continue
            p = e["payload"]
            content = p.get("content") if e["type"] == "memory_add" else p.get("summary")
            if p.get("char") and content:
                memories_by_char.setdefault(p["char"], []).append((e["id"], content))
    char_ids = sorted(c for c in (cast | set(memories_by_char)) if store.get_character(c) is not None)
    if not char_ids:
        raise ValueError("この章には要約できる内容がありません(登録キャラクターの出番が無い)")
    mem_lines: list[str] = []
    for cid in char_ids:
        char = store.get_character(cid)
        mem_lines.append(f"### {char['name'] if char else cid}({cid})")
        entries = memories_by_char.get(cid, [])
        mem_lines += [f"- {content}" for _, content in entries] or ["- (この章での記憶イベントは無し)"]
    # まとめの分量は章の規模に合わせる(2 シーンの章に何件も要らないし、
    # 10 シーンの章をキャラ 1 件では代表できない)
    max_entries = 1 if len(beats) <= 2 else 2 if len(beats) <= 6 else 3
    messages = [
        {"role": "system", "content": DIGEST_PROMPT},
        {
            "role": "user",
            "content": "\n".join(
                [
                    f"## 章: {group['title']}",
                    "",
                    "## 章のシーン(ビート)",
                    *beats,
                    "",
                    "## キャラクターごとの、この章の記憶",
                    *mem_lines,
                    "",
                    "## まとめの分量の目安",
                    f"- この章は {len(beats)} シーン。キャラクターごとに 1〜{max_entries} 件、"
                    "1 件あたり 2〜4 文",
                    "- 記憶が多いキャラクターほど件数を多めに"
                    "(記憶が 1〜2 件だけのキャラクターは 1 件で十分)",
                    "",
                    "この章のまとめを作ってください。",
                ]
            ),
        },
    ]
    return char_ids, memories_by_char, max_entries, messages


async def generate_group_digest(store: Store, base_url: str, group_id: str) -> dict[str, Any]:
    """章のまとめ(キャラごとの memory_compress)を生成して保存する。
    待つ間に章の材料が変わっていたら「要更新」を残す。

    replaces には章内で発行された記憶イベントの ID を全部入れる(章境界で
    生の記憶が要約 1 件に置き換わる)。生の記憶は memories テーブルに残り、
    清書時の検索やチャットの「圧縮前も含める」で引き続き参照できる。
    """
    material = _digest_material(store, group_id)
    title = store.get_group(group_id)["title"]  # type: ignore[index]
    char_ids, memories_by_char, max_entries, messages = material
    result = await llm.chat_json(
        messages,
        base_url=base_url,
        schema=_digest_schema(char_ids),
        temperature=DIGEST_TEMPERATURE,
        # JSON の途中で切れると生成ごと失敗するので、キャラ数 × 件数に合わせて確保する
        max_tokens=min(6144, 1024 + 400 * len(char_ids) * max_entries),
        label=f"章のまとめ: {title}",
    )
    events: list[dict[str, Any]] = []
    for s in result.get("summaries", []):
        cid = s.get("char")
        if cid not in char_ids or not (s.get("summary") or "").strip():
            continue
        importance = s.get("importance")
        # 同じキャラの項目が複数あるときは、どれにも同じ replaces を持たせる。
        # fold は 1 件目で生の記憶を落として自分を積み、2 件目以降は追加だけになる
        # (この持たせ方なら、あとで 1 件消しても生の記憶が復活しない)
        events.append(
            {
                "type": "memory_compress",
                "payload": {
                    "char": cid,
                    "replaces": [eid for eid, _ in memories_by_char.get(cid, [])],
                    "summary": str(s["summary"]).strip(),
                    "importance": max(0.0, min(1.0, float(importance)))
                    if isinstance(importance, (int, float))
                    else 0.6,
                },
            }
        )
    if not events:
        raise ValueError("まとめを生成できませんでした(LLM の出力が空)")
    # ここから保存まで await しない
    try:
        stale = _digest_material(store, group_id) != material
    except ValueError:  # まとめる人物がいなくなった
        stale = True
    return store.save_group_digest(group_id, events, stale=stale)
