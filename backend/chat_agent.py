"""相談チャット — 状態の読み取り専用エージェント(spec §8)。

news-picker の chat_agent.py の tool calling ループを踏襲。
- ツール: get_beats / get_state / search_memories(読み取りのみ)。展開の提案は通常の文章で返す
- スコープ: upto = アンカーノードまでの情報しか見えない(未来のネタバレ禁止)。
  all はユーザーが明示的に切り替えたときのみ
- 履歴は chats テーブルにアンカーノード付きで保存(LLM メッセージ形式のまま)
"""

from __future__ import annotations


import json
from datetime import datetime, timezone
from typing import Any, AsyncIterator

import llm
import retrieval
import setting_documents
import story_clock
from fold import describe_score
from store import Store, _is_turn_start


def _now() -> str:
    """発言時刻(UTC の ISO 8601)。表示側でローカル時刻に直す。"""
    return datetime.now(timezone.utc).isoformat()


MAX_TOOL_STEPS = 8
# get_beats 1 回で返す本文の合計文字数の目安(少なくとも 1 シーンは返す)。超えた分は next_from_index で続きを取らせる。
# 全件を一度に返すと ctx 8192 の 31B ではそれだけで溢れる(2026-10-30 レビュー)
GET_BEATS_CHAR_BUDGET = 6000


def beats_budget_for(ctx: int | None) -> int:
    """相談チャットで get_beats が 1 回に返す本文の上限(字)。サーバーのコンテキスト長が大きければ広げる。

    固定の 6000 字だと、650 字のシーンで 10 個ほどしか 1 回で読めない。Gemma 31B は打ち切りの続きを読まずに、
    読めた前半だけで答える(2026-12-20。制作チャットの章レビューで確認)。相談チャットはターンの中の取得結果を
    全部積むので、1 回ぶんは ctx の 1/4 の字数まで(ctx 24000 以下は今までと同じ)。
    """
    return max(GET_BEATS_CHAR_BUDGET, (ctx or 0) // 4)
# 以前のターンのツール結果はこの文字数を超えたら 1 行の要約に畳んで送る(保存はそのまま)。
# 毎ターン全履歴を送るので、畳まないと章を 1〜2 回読んだだけで ctx を使い切る
PAST_TOOL_RESULT_KEEP = 600
CHAT_TEMPERATURE = 0.7
MEMORY_TOP_K = 8
STATE_OVERVIEW_MEMORIES = 5  # 全体 state で 1 キャラあたりに載せる記憶数(char_id 指定なら絞らない)


_sse = llm.sse


class _StatsTotal:
    """ツールステップをまたいだ生成統計の合計。ツール呼び出しの分も含めて「この返事にかかった量」"""

    def __init__(self) -> None:
        self.tokens = 0
        self.elapsed_sec = 0.0
        self.steps = 0
        self.finish_reason: str | None = None
        self.model: str | None = None

    def add(self, result: dict[str, Any]) -> None:
        """llm.chat_stream_tools の done の値を 1 回分足す"""
        s = result.get("stats") or {}
        self.tokens += s.get("tokens") or 0
        self.elapsed_sec += s.get("elapsed_sec") or 0.0
        self.finish_reason = s.get("finish_reason") or self.finish_reason
        self.model = s.get("model") or self.model
        self.steps += 1

    def summary(self) -> dict[str, Any] | None:
        """発言に添える統計(何も生成していなければ None)"""
        if not self.tokens:
            return None
        elapsed = self.elapsed_sec or None
        return {
            "tokens": self.tokens,
            "elapsed_sec": round(elapsed, 2) if elapsed else None,
            "tokens_per_sec": round(self.tokens / elapsed, 1) if elapsed else None,
            "finish_reason": self.finish_reason,
            "steps": self.steps,
            "model": self.model,
        }


def build_tools() -> list[dict[str, Any]]:
    return setting_documents.tools() + [
        {
            "type": "function",
            "function": {
                "name": "get_beats",
                "description": "シーン本文を取得する。正史 → 枝(1本ずつ) → 未接続の順に並べる。前後は index や並びでなく各シーンの prev / next で判断する。node_ids か from_index / to_index で必要な分に絞る。1回で返す本文は合計約6000文字までで、残りは truncated の next_from_index から続けて取る。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "node_ids": {"type": "array", "items": {"type": "string"}, "description": "取得するシーンID"},
                        "from_index": {"type": "integer", "description": "開始番号(1始まり)"},
                        "to_index": {"type": "integer", "description": "終了番号(含む)"},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_state",
                "description": (
                    "fold 済みの物語状態(キャラの facts / 関係値 / 記憶、世界の facts)を取得する。"
                    "記憶は 1 キャラあたり数件に絞られるので、特定のキャラを詳しく見るときは "
                    "char_id を指定する。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "node_id": {"type": "string", "description": "状態を確認するシーンID。全体スコープで省略すると正史末尾。そのノードに至る経路だけを反映する"},
                        "char_id": {
                            "type": "string",
                            "description": "指定するとそのキャラの状態のみ(記憶も多めに返る)",
                        },
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_memories",
                "description": "キャラの記憶をハイブリッド検索する(意味検索 + キーワード)。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "検索クエリ"},
                        "char_id": {"type": "string", "description": "指定するとそのキャラの記憶のみ"},
                    },
                    "required": ["query"],
                },
            },
        },
    ]


# LLM が「A $\to$ B」のように数式記法で矢印や記号を書く癖があり、吹き出しには
# 数式の描画が無いので記号がそのまま見える(2026-10-09 ユーザー報告)。3 つのプロンプトで禁じ、
# 漏れた分は renderer の Markdown.tsx が描画前に → などへ置き換える
NO_MATH_RULE = "- 数式記法($…$、\\to、\\times など)は使わない。矢印は →、掛け算は × のように普通の文字で書く"

# ---- ツール実装(すべて読み取り専用) --------------------------------

def _visible_path(store: Store, anchor: str | None, scope: str) -> list[str]:
    # 保存済みチャットのアンカーが削除済みシーンを指していることがある(delete_node は
    # chats.anchor_node を掃除しない)。その場合はアンカー無しとして正史全体に倒す
    if anchor is not None and store.get_node(anchor) is None:
        anchor = None
    if scope == "all" or anchor is None:
        # all の既定の状態取得先。全シーンの列挙・接続図は別に取得し、
        # 複数の枝を一本の path として fold しない。
        return store.canon_path()
    # はじまり / 結末マーカーはシーンではないので除く(fold はイベントが無く素通り)
    return [nid for nid in store.path_to(anchor) if store._node_kind(nid) is None]


def _story_graph(store: Store) -> dict[str, Any]:
    """本文を含めない接続図。マーカーも残して章・結末への接続を切らない。"""
    nodes = store.conn.execute("SELECT id, title, kind, group_id FROM nodes ORDER BY created_at, rowid").fetchall()
    edges = store.conn.execute("SELECT from_node, to_node FROM edges ORDER BY rowid").fetchall()
    canon = store.canon_path()
    ending = store.active_ending()
    parents = {e["to_node"]: e["from_node"] for e in edges}
    route = set(store.canon_chain(parents))
    canon_groups = {n["group_id"] for n in nodes if n["id"] in route and n["group_id"]}
    groups = [dict(r) for r in store.conn.execute("SELECT id, title FROM groups ORDER BY created_at, rowid")]
    canon_set = set(canon)
    return {
        "counts": {"all_scenes": sum(n["kind"] is None for n in nodes), "canon_scenes": len(canon),
                   "all_chapters": len(groups), "canon_chapters": len(canon_groups)},
        "groups": groups,
        "branch_entries": [{"from_node": e["from_node"], "branch_root": e["to_node"]}
                           for e in edges if e["from_node"] in route and e["to_node"] not in route],
        "detached_roots": [n["id"] for n in nodes if n["id"] not in parents and n["kind"] != "start"],
        "nodes": [{"id": n["id"], "title": n["title"], "kind": n["kind"] or "scene", "group_id": n["group_id"]} for n in nodes],
        # 正史のシーン同士の順は canon_path で分かるので、その間のエッジは省く(2026-10-25 プロンプト整理)。
        # 枝・未接続・章の入口と出口へのエッジは残す
        "edges": [dict(e) for e in edges if not (e["from_node"] in canon_set and e["to_node"] in canon_set)],
        "canon_path": canon,
        "active_ending": ending,
    }


def _scene_flow(store: Store) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """全シーンを流れの順に並べ、シーン単位の前後(マーカーは飛ばす)を引く。

    作成順のまま返すと、後から途中へ挿入・つなぎ替えたシーンが末尾に並び、LLM が本文の並びを
    物語の順と読み違える(2026-10-13 ユーザー報告: 章のレビューでつながりを取り違える)。
    並びは「正史 → 分岐元が早い枝から順に → 未接続」。枝は1本ずつ末尾まで続けて並べる。
    """
    nodes = {r["id"]: r for r in store.conn.execute("SELECT id, title, kind FROM nodes ORDER BY created_at, rowid")}
    parents: dict[str, str] = {}
    children: dict[str, list[str]] = {}
    for e in store.conn.execute("SELECT from_node, to_node FROM edges ORDER BY rowid"):
        parents.setdefault(e["to_node"], e["from_node"])
        children.setdefault(e["from_node"], []).append(e["to_node"])
    route = set(store.canon_chain(parents))
    order: list[str] = []
    seen: set[str] = set()
    roots = sorted((nid for nid in nodes if nid not in parents), key=lambda nid: nodes[nid]["kind"] != "start")
    for root in roots:
        queue = [root]
        while queue:
            current: str | None = queue.pop(0)
            while current is not None and current in nodes and current not in seen:
                seen.add(current)
                if nodes[current]["kind"] is None:
                    order.append(current)
                kids = sorted(children.get(current, []), key=lambda nid: nid not in route)
                queue.extend(kids[1:])
                current = kids[0] if kids else None
    order += [nid for nid, n in nodes.items() if nid not in seen and n["kind"] is None]  # 循環の防御

    def ref(nid: str) -> dict[str, Any]:
        return {"node_id": nid, "title": nodes[nid]["title"]}

    links: dict[str, dict[str, Any]] = {}
    for nid in order:
        prev = parents.get(nid)
        guard = {nid}
        while prev is not None and prev in nodes and nodes[prev]["kind"] is not None and prev not in guard:
            guard.add(prev)
            prev = parents.get(prev)
        following: list[str] = []
        pending = list(children.get(nid, []))
        while pending:
            child = pending.pop(0)
            if child in guard or child not in nodes:
                continue
            guard.add(child)
            if nodes[child]["kind"] is None:
                following.append(child)
            else:
                pending = list(children.get(child, [])) + pending
        links[nid] = {
            "prev": ref(prev) if prev is not None and prev in nodes and nodes[prev]["kind"] is None else None,
            "next": [ref(child) for child in following],
        }
    return order, links


MARKER_LABELS = {"start": "はじまり", "ending": "結末", "chapter_in": "章の入口", "chapter_out": "章の出口"}


def _tool_get_beats(store: Store, path: list[str], args: dict[str, Any], scope: str = "upto",
                    budget: int | None = None) -> dict[str, Any]:
    # budget: 1 回で返す本文の合計の上限(字)。制作はサーバーのコンテキスト長に合わせて広げる
    budget = budget or GET_BEATS_CHAR_BUDGET
    links: dict[str, dict[str, Any]] = {}
    if scope == "all":
        path, links = _scene_flow(store)
    requested = args.get("node_ids")
    skipped: list[dict[str, Any]] = []
    if requested is not None:
        if not isinstance(requested, list):
            return {"error": "node_ids はシーンIDの配列で指定してください"}
        # 章の入口・出口などのマーカーは本文を持たない。章の構成(read_chapters)には in_id / out_id が
        # シーンの一覧と並んで載るので、LLM がまとめて渡すことがある。全体を拒否すると読めないまま
        # 同じ失敗を繰り返して止まるので、マーカーは飛ばして残りを返す(2026-10-13 ユーザー報告)。
        scenes = set(path)
        unknown = []
        for nid in requested:
            if isinstance(nid, str) and nid in scenes:
                continue
            kind = store._node_kind(nid) if isinstance(nid, str) and store.get_node(nid) is not None else None
            if kind is None:
                unknown.append(nid)
            else:
                skipped.append({"node_id": nid, "kind": kind, "reason": f"{MARKER_LABELS.get(kind, 'マーカー')}で、本文はありません"})
        if unknown:
            return {"error": "node_ids に、存在しないIDまたは参照範囲外のシーンが含まれています: "
                             + ", ".join(str(nid) for nid in unknown) + "。これらを除いて指定し直してください"}
    from_i = max(int(args.get("from_index") or 1), 1)
    to_i = min(int(args.get("to_index") or len(path)), len(path))
    beats = []
    chars = 0
    truncated: dict[str, Any] | None = None
    for i in range(from_i - 1, to_i):
        if requested is not None and path[i] not in requested:
            continue
        if beats and chars >= budget:
            remaining = sum(1 for nid in path[i:to_i] if requested is None or nid in requested)
            # 「打ち切りました」だけだと、Gemma 31B は続きを読まずに読めた分だけで答える。残りの件数と、
            # 答える前に読むことを書く
            truncated = {"next_from_index": i + 1, "remaining": remaining,
                         "note": f"本文の量の上限で打ち切りました。まだ {remaining} シーンを読んでいません。"
                                 f"依頼が対象の全体に関わるなら、答える前に続きを from_index={i + 1} で取得してください"
                                 + ("(node_ids は同じ指定のまま)" if requested is not None else "")
                                 + "。必要なシーンだけに絞ると早く済みます"}
            break
        node = store.get_node(path[i])
        if node is None:
            continue
        chars += len(node["beat"] or "")
        beats.append(
            {
                "node_id": path[i],
                "index": i + 1,
                "title": node["title"],
                "beat": node["beat"],
                "cast": node["cast"],
                "location": store.place_name(store.effective_location(path[i])[0]),
                # 前のシーンからの経過(「3日後」など)。null は未設定で、直後とは限らない
                "elapsed": story_clock.label(node.get("elapsed_unit"), node.get("elapsed_count")),
                **links.get(path[i], {}),
            }
        )
    return {"total": len(path), "beats": beats, **({"skipped": skipped} if skipped else {}),
            **({"truncated": truncated} if truncated else {})}


# fold の state(fold.py の StateSnapshot)は memories / reasons を event_id、キャラや
# 勢力を ID で持つ。そのまま返すとツール結果が ID の羅列になり、LLM 側には ID から
# 本文を引く手段が無い(search_memories はクエリ検索)。記憶は「何件あるか」しか
# 伝わっていなかったので、キャラモードのシステムプロンプト(build_character_system)
# と同じように、名前と本文に解決してから渡す。

def _name_map(store: Store) -> dict[str, str]:
    """char_id → 名前。関係の相手を読める形に直すのに使う。"""
    return {c["id"]: c["name"] for c in store.list_characters()}


def _memory_row(row: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"content": row["content"]}
    if row["importance"] is not None:
        item["importance"] = round(float(row["importance"]), 2)
    return item


def _memories_view(store: Store, memory_ids: list[str], limit: int | None) -> dict[str, Any]:
    """記憶 ID の配列を本文に解決する。選び方はキャラモードと同じ(_select_memories)。

    limit を渡すと important / recent をそれぞれその件数までに絞る(全体 state 用)。
    載せきれなかった分は omitted で件数だけ伝える(search_memories で探せる)。
    """
    if not memory_ids:
        return {"total": 0, "recent": []}
    important, recent, total = _select_memories(store, memory_ids)
    if limit is not None:
        important = important[:limit]
        recent = recent[-limit:]
    view: dict[str, Any] = {"total": total}
    if important:
        view["important"] = [_memory_row(r) for r in important]
    view["recent"] = [_memory_row(r) for r in recent]
    omitted = total - len(important) - len(recent)
    if omitted > 0:
        view["omitted"] = omitted
    return view


def _relationships_view(names: dict[str, str], rels: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for target, rel in rels.items():
        item: dict[str, Any] = {
            "name": names.get(target, target),
            "score": rel.get("score", 0.0),
            # reasons は event_id の配列で LLM からは引けない。更新回数だけ残す
            "updates": len(rel.get("reasons") or []),
        }
        if rel.get("label"):
            item["label"] = rel["label"]
        out[target] = item
    return out


def _char_state_view(
    store: Store,
    names: dict[str, str],
    char_id: str,
    cs: dict[str, Any],
    memory_limit: int | None,
) -> dict[str, Any]:
    # キーは ID のまま残す(get_state / search_memories の char_id で LLM が ID を使うため)
    view: dict[str, Any] = {
        "name": names.get(char_id, char_id),
        "status": cs.get("status"),
        "facts": cs.get("facts") or {},
        "relationships": _relationships_view(names, cs.get("relationships") or {}),
        "memories": _memories_view(store, list(cs.get("memories") or []), memory_limit),
    }
    if cs.get("retire_reason"):
        view["retire_reason"] = cs["retire_reason"]
    return view


def _tool_get_state(store: Store, path: list[str], args: dict[str, Any], scope: str = "upto") -> dict[str, Any]:
    node_id = args.get("node_id")
    if node_id:
        node = store.get_node(node_id)
        if node is None or node.get("kind") is not None or (scope != "all" and node_id not in path):
            return {"error": "参照範囲内のシーンIDを指定してください"}
        path = store.path_to(node_id)
    if not path:
        return {"error": "シーンがまだありません"}
    state = store.get_state(path[-1])
    names = _name_map(store)
    char_id = args.get("char_id")
    if char_id:
        char_state = state["chars"].get(char_id)
        if char_state is None:
            return {"error": f"キャラ {char_id} はまだ登場していません"}
        return {"node_id": path[-1], "char": char_id, "state": _char_state_view(store, names, char_id, char_state, None)}
    result: dict[str, Any] = {
        "node_id": path[-1],
        "world": state["world"],
        "chars": {
            cid: _char_state_view(store, names, cid, cs, STATE_OVERVIEW_MEMORIES)
            for cid, cs in state["chars"].items()
        },
    }
    place = store.location_context(path[-1])
    if place is not None:
        result["place"] = {"name": place["name"], "description": place.get("description")}
    return result


def _tool_search_memories(store: Store, path: list[str], scope: str, args: dict[str, Any]) -> dict[str, Any]:
    query = args.get("query") or ""
    if not query:
        return {"error": "query が必要です"}
    char_id = args.get("char_id")
    if scope == "all":
        rows = store.conn.execute("SELECT id, char_id FROM memories").fetchall()
        candidates = {r["id"] for r in rows if not char_id or r["char_id"] == char_id}
        current_order = len(store.canon_path()) - 1
    else:
        if not path:
            return {"memories": []}
        state = store.get_state(path[-1])
        candidates = set()
        for cid, cs in state["chars"].items():
            if char_id and cid != char_id:
                continue
            candidates.update(cs["memories"])
        current_order = len(path) - 1
    hits = retrieval.search_memories(
        store.conn, query, candidates, current_order, top_k=MEMORY_TOP_K,
        half_life=retrieval.half_life(store.get_settings()),
        path=path if scope != "all" else None,
    )
    origins = {
        h["id"]: store.conn.execute("SELECT node_id FROM events WHERE id = ?", (h["event_id"],)).fetchone()
        for h in hits
    }
    # いまから見ていつのことか(「3日前」など)。本文に載せた記憶と同じ基準で、分かるものだけ添える。
    # all は複数の枝をまたぐので、1 本の道の上の距離としては出せない
    ages = _ages_by_node(store, path) if scope != "all" else {}
    # 時期を引くシーン。章のまとめの要約記憶は node_id を持たないが、章の最後のシーンの時点として扱う
    scenes = _memory_scenes(store, [h["event_id"] for h in hits]) if ages else {}

    def item(h: Any) -> dict[str, Any]:
        node_id = origins[h["id"]]["node_id"] if origins[h["id"]] else None
        row = {"node_id": node_id, "char_id": h["char_id"], "content": h["content"], "importance": h["importance"]}
        if scenes.get(h["event_id"]) in ages:
            row["when"] = ages[scenes[h["event_id"]]]
        return row

    return {
        "memories": [item(h) for h in hits]
    }


def parse_tool_args(tool_call: dict[str, Any], truncated: bool) -> tuple[dict[str, Any], str | None]:
    """ツール引数の JSON を読む。壊れていれば ({}, エラー文)。

    黙って空の引数で実行すると、get_beats が全件を返すなど頼んでいない結果になり、さらに溢れる。
    エラーとしてモデルへ返し、呼び直させる(制作チャットと同じ扱い)。
    """
    try:
        args = json.loads(tool_call.get("function", {}).get("arguments") or "{}")
    except json.JSONDecodeError as e:
        if truncated:
            return {}, "ツール呼び出しの引数が応答の長さ上限で途切れました。引数を短くし、1回の応答で呼ぶツールは1つにしてください"
        return {}, f"引数のJSONが不正です: {e}"
    if not isinstance(args, dict):
        return {}, "引数はオブジェクトで指定してください"
    return args, None


OMITTED_HINT = "本文は省いたので、要るなら同じツールで読み直す"


def summarize_tool_result(name: str, content: str, hint: str = OMITTED_HINT) -> str:
    """以前のツール結果を 1 行に畳む。何を読んだかだけ残し、本文は呼び直させる(制作の直近の取得結果でも使う。
    制作は hint を差し替える)"""
    try:
        payload = json.loads(content)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("beats"), list):
        titles = "、".join(f"{b.get('title') or '(無題)'}({b.get('node_id')})" for b in payload["beats"] if isinstance(b, dict))
        what = f"シーン {len(payload['beats'])} 件: {titles}"
    elif isinstance(payload, dict):
        counts = [f"{k} {len(v)} 件" for k, v in payload.items() if isinstance(v, list)]
        what = "、".join(counts) or f"{len(content)} 文字"
    else:
        what = f"{len(content)} 文字"
    return json.dumps({"omitted": f"以前の {name or 'ツール'} の結果({what})。{hint}"},
                      ensure_ascii=False)


def history_for_llm(history: list[dict[str, Any]], current_from: int) -> list[dict[str, Any]]:
    """保存した履歴を LLM へ送る形にする。

    meta(生成統計)・ts(発言時刻)・prompt_messages(生成時に送った内容の控え)は保存用の付加情報なので外す。
    system_prompt は prompt_messages の旧形式(控えを system だけにしていた頃)の名残。
    current_from より前(以前のターン)の長いツール結果は _past_tool_summary に畳む。
    """
    out: list[dict[str, Any]] = []
    names: dict[str, str] = {}
    pending: list[str] = []  # tool_call_id が空のサーバー向けに、呼び出しの順でも名前を引く
    for i, m in enumerate(history):
        item = {k: v for k, v in m.items() if k not in ("meta", "ts", "system_prompt", "prompt_messages")}
        if m.get("tool_calls"):
            pending = []
            for tc in m["tool_calls"]:
                name = tc.get("function", {}).get("name", "")
                pending.append(name)
                if tc.get("id"):
                    names[tc["id"]] = name
        elif m.get("role") == "tool":
            name = names.get(m.get("tool_call_id") or "") or (pending[0] if pending else "")
            if pending:
                pending.pop(0)
            content = m.get("content")
            if i < current_from and isinstance(content, str) and len(content) > PAST_TOOL_RESULT_KEEP:
                item["content"] = summarize_tool_result(name, content)
        out.append(item)
    return out


def _current_turn_start(history: list[dict[str, Any]]) -> int:
    return next((i for i in range(len(history) - 1, -1, -1) if _is_turn_start(history[i])), 0)


def dispatch_tool(store: Store, name: str, args: dict[str, Any], path: list[str], scope: str,
                  beats_budget: int | None = None) -> dict[str, Any]:
    try:
        if name in {"search_setting_documents", "read_setting_document"}:
            return setting_documents.dispatch(store.conn, name, args)
        if name == "get_beats":
            return _tool_get_beats(store, path, args, scope, beats_budget)
        if name == "get_state":
            return _tool_get_state(store, path, args, scope)
        if name == "search_memories":
            return _tool_search_memories(store, path, scope, args)
        return {"error": f"unknown tool: {name}"}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


# ---- キャラクターと話す(キャラモード。docs/design/chat.md §6) --------
#
# アンカー時点の fold 済み state をキャラの人格材料にする。シーン一覧は
# 渡さない(居合わせていない場面を含むため)。知識は facts + 記憶のみ。

CHARACTER_MEMORY_LIMIT = 15  # システムプロンプトに直接入れる記憶数
CHARACTER_RECENT_SLOTS = 5  # うち「最近の出来事」に確保する枠(残りを重要度で埋める)


def build_character_tools() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "recall",
                "description": "自分の記憶を思い出す(意味検索)。会話で聞かれたことが手元の記憶にないときに使う。"
                               "結果の when は、いまから見ていつのことか(無ければ時期は分からない)。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "思い出したい内容"},
                    },
                    "required": ["query"],
                },
            },
        },
    ]


APPEARANCE_HINT_CHARS = 60


def appearance_hint(char: dict[str, Any] | None) -> str:
    """他のキャラの外見を短く。キャラ会話で、相手が何者か(人か動物か)を本人に分からせるため。

    渡すのは外見だけ。外見は見れば分かるので本人が知っていてよいが、profile(性格・内面)には
    秘密や本心が書かれうるので渡さない(知識の境界)。"""
    text = " ".join(((char or {}).get("appearance") or "").split())
    if len(text) > APPEARANCE_HINT_CHARS:
        text = text[:APPEARANCE_HINT_CHARS] + "…"
    return text


def _select_memories(
    store: Store, memory_ids: list[str]
) -> tuple[list[Any], list[Any], int]:
    """本文に載せる記憶を選ぶ。返り値は (強く残っている記憶, 最近の記憶, 総数)。

    重要度だけで上位を取ると、記憶が増えるほど「少し前の出来事」が押し出されて
    本人が覚えていないことになる(retrieval 側は story_order の時間減衰を持って
    いるのに、プロンプト側には新しさの概念が無かった)。章のまとめ(digest)の
    要約記憶は importance が高め(既定 0.6)なので、章を重ねるほどこれが効く。
    そこで直近 CHARACTER_RECENT_SLOTS 件の枠を先に確保し、残りを重要度で埋める。

    全部載るときは (空, 全件を古い順, 総数) を返し、呼び出し側が 1 節にまとめる。
    """
    rows = _memories_newest_first(store, memory_ids)
    if len(rows) <= CHARACTER_MEMORY_LIMIT:
        return [], list(reversed(rows)), len(rows)
    recent = rows[:CHARACTER_RECENT_SLOTS]
    important = _by_importance(rows[CHARACTER_RECENT_SLOTS:])[: CHARACTER_MEMORY_LIMIT - len(recent)]
    return important, list(reversed(recent)), len(rows)


def _memories_newest_first(store: Store, memory_ids: list[str]) -> list[Any]:
    if not memory_ids:
        return []
    unique_ids = list(dict.fromkeys(memory_ids))
    by_id: dict[str, Any] = {}
    for i in range(0, len(unique_ids), 500):
        chunk = unique_ids[i : i + 500]
        placeholders = ",".join("?" for _ in chunk)
        for r in store.conn.execute(
            f"SELECT id, content, importance, event_id FROM memories WHERE id IN ({placeholders})",
            chunk,
        ):
            by_id[r["id"]] = r
    # memory_ids は fold がルートから現在ノードまでの道順・イベント seq 順(章のまとめも境界位置)で
    # 積んだ配列なので、逆順にするだけで正史・分岐・島を問わず(途中の再抽出や割り込み挿入の後でも)
    # 正確な新しい順になる
    return [by_id[mid] for mid in dict.fromkeys(reversed(memory_ids)) if mid in by_id]


def _by_importance(rows: list[Any]) -> list[Any]:
    return sorted(rows, key=lambda r: r["importance"] if r["importance"] is not None else 0.0, reverse=True)


def memories_by_priority(store: Store, memory_ids: list[str]) -> list[Any]:
    """記憶を全件、大事な順に並べる(キャラクターカード用。docs/design/character-card.md §3)。

    _select_memories の選び方を上限なしに延ばしたもの: 直近 CHARACTER_RECENT_SLOTS 件を新しい順、
    残りを重要度の高い順。前から N 件を取ると、キャラ会話が N 件に絞ったときとほぼ同じ顔ぶれになる。
    """
    rows = _memories_newest_first(store, memory_ids)
    return rows[:CHARACTER_RECENT_SLOTS] + _by_importance(rows[CHARACTER_RECENT_SLOTS:])


def _memory_scenes(store: Store, event_ids: list[str]) -> dict[str, str]:
    """記憶のイベント ID → その記憶が生まれたシーン。

    章のまとめの要約記憶はノードの events に居ないので、その章の最後のシーンで代表させる
    (章全体を 1 つの時点として扱う。「どれくらい前の章か」が分かればよい)。
    """
    if not event_ids:
        return {}
    marks = ",".join("?" for _ in event_ids)
    scenes = {
        r["id"]: r["node_id"]
        for r in store.conn.execute(f"SELECT id, node_id FROM events WHERE id IN ({marks})", event_ids)
    }
    if len(scenes) < len(set(event_ids)):
        digests = store.digest_memory_scenes()
        for event_id in event_ids:
            if event_id not in scenes and event_id in digests:
                scenes[event_id] = digests[event_id]
    return scenes


def _ages_by_node(store: Store, path: list[str]) -> dict[str, str]:
    """道の上のシーン ID → 道の末尾(いま)から見ていつのことか。距離が分かるシーンだけ返す。

    経過を 1 つも設定していない道では空を返す(末尾のシーンだけに「今日」と付くのを避ける)。
    """
    steps = story_clock.steps_for(store, path)
    if not any(unit is not None for unit, _ in steps[1:]):
        return {}
    points = story_clock.points(steps)
    ages = {nid: story_clock.ago(point, points[-1]) for nid, point in zip(path, points)}
    return {nid: age for nid, age in ages.items() if age is not None}


def memory_ages(store: Store, path: list[str], rows: list[Any]) -> dict[str, str]:
    """記憶 ID → いまから見ていつのことか(「3日前」など。story_clock.py)。

    記憶が生まれたシーンと会話の時点(道の末尾)の間で、経過が全部設定されているものだけ返す。
    経過を 1 つも設定していない作品では空になり、記憶の見え方は変わらない(末尾のシーンの
    記憶だけに「今日」と付くのを避ける)。章のまとめの要約記憶は、その章の最後のシーンの時点とする。
    """
    by_node = _ages_by_node(store, path)
    if not rows or not by_node:
        return {}
    node_of = _memory_scenes(store, [r["event_id"] for r in rows])
    return {r["id"]: by_node[node_of[r["event_id"]]] for r in rows if node_of.get(r["event_id"]) in by_node}


def build_character_system(store: Store, path: list[str], char_id: str, mode: str) -> str:
    char = store.get_character(char_id)
    if char is None:
        raise ValueError(f"キャラが見つかりません: {char_id}")
    state = store.get_state(path[-1]) if path else {"world": {"facts": {}}, "chars": {}}
    cs = state["chars"].get(char_id) or {"facts": {}, "relationships": {}, "memories": []}

    lines: list[str] = [f"あなたは「{char['name']}」という人物です。"]
    if char.get("profile"):
        lines.append(f"性格: {char['profile']}")
    if char.get("appearance"):
        lines.append(f"外見: {char['appearance']}")
    if char.get("voice"):
        lines.append(f"口調: {char['voice']}")

    facts = cs.get("facts") or {}
    if facts or state["world"]["facts"]:
        lines += ["", "## 現在のあなたの状況"]
        for k, v in facts.items():
            lines.append(f"- {k}: {v}")
        # world facts は「誰もが知っている公のこと」という規約(2026-07-29)なので
        # 本人に渡してよい。秘密は知っているキャラの char fact に置く運用
        for k, v in state["world"]["facts"].items():
            lines.append(f"- (世間で知られていること){k}: {v}")

    rels = cs.get("relationships") or {}
    if rels:
        lines += ["", "## 他者への今の気持ち"]
        for target, rel in rels.items():
            t = store.get_character(target)
            t_name = t["name"] if t else target
            seen = appearance_hint(t)
            t_name += f"(見た目: {seen})" if seen else ""
            label = f"「{rel['label']}」" if rel.get("label") else ""
            lines.append(f"- {t_name}: {describe_score(float(rel['score']))}{label}(強さ {rel['score']:+.2f})")

    memory_ids = list(cs.get("memories") or [])
    if memory_ids:
        important, recent, total = _select_memories(store, memory_ids)
        when = memory_ages(store, path, [*important, *recent])
        dated = bool(when)

        def line(r: Any) -> str:
            return f"- ({when[r['id']]}){r['content']}" if r["id"] in when else f"- {r['content']}"

        if not important:
            lines += ["", "## あなたの記憶"]
            lines += [line(r) for r in recent]
        else:
            lines += ["", "## 強く残っている記憶"]
            lines += [line(r) for r in important]
            lines += ["", "## 最近の出来事"]
            lines += [line(r) for r in recent]
        if dated:
            lines.append("(先頭の( )は、いまから見ていつのことか。付いていない記憶は時期が分からない)")
        rest = total - len(important) - len(recent)
        if rest > 0:
            lines.append(
                f"(ここに書かれていない記憶がほかに {rest} 件ある。"
                "思い出せないことは recall で思い出せる)"
            )

    frame = (
        [
            "あなたは今、この物語の外で作者からインタビューを受けています。",
            "作者の質問に、あなた自身の言葉で答えてください。これまでの出来事への気持ち、",
            "いまの考え、これからの望みなど、あなたが知っている範囲で率直に話してください。",
        ]
        if mode != "roleplay"
        else [
            "あなたは今、見知らぬ相手と言葉を交わしています。この会話は物語の本編には含まれません。",
            "相手が誰であっても、いまのあなたとして自然に応対してください。",
            "初対面の相手に話さないようなこと(秘密や本心)は、簡単には明かさないでください。",
        ]
    )
    lines += [
        "",
        "## この会話について",
        *frame,
        "",
        "## 厳守すること",
        # 「書かれていないことは知らないと答えろ」だけだと recall を呼ばずに打ち切って
        # しまう(本文には重要度・直近で選んだ一部しか載っていない)。先に思い出させる
        "- 上に書かれていないことを聞かれたら、まず recall で思い出そうとする。"
        "それでも出てこなければ「覚えていない」「知らない」と答える",
        "- 知っているのは、上に書かれた状況・気持ち・記憶と、recall で思い出したことだけ",
        "- 記憶にない大きな出来事や事実を発明しない(言い回しや細部の脚色は構いません)",
        "- これから先に何が起きるかは知りません",
        "- 一人称で、あなたの口調で話す。物語・シーン・登場人物などのメタな言葉は使わない",
        NO_MATH_RULE,
    ]
    return "\n".join(lines)


# ---- キャラ同士の会話室(docs/design/chat.md §8) ------------------------
#
# 複数のキャラを同じ場に置き、作者は会話に参加せず演出家として指示だけ出す。
# 目的は記憶・関係性の点検(片方だけが知っている秘密が漏れないか、関係値どおりの
# 距離感で話すか)。会話は物語に戻さず、state にも書かない。
#
# 履歴に保存するのは「演出指示(user)」と「キャラの発言(assistant + speaker)」だけ。
# recall の往復は保存せず、発言ごとの prompt_messages(控え)に残す。

MAX_ROOM_TURNS = 8  # 1 リクエストで続けて話させる発言数の上限(UI の選択肢より広め)
ROOM_MAX_TOKENS = 512  # 発言 1 つの長さ(長広舌にさせない)
ROOM_PARTICIPANTS_MAX = 6


def _strip_speaker_prefix(text: str, name: str) -> str:
    """モデルが「名前:」「名前「…」」の形で返したときに接頭辞を落とす。"""
    t = text.strip()
    for sep in (":", "："):
        if t.startswith(name + sep):
            return t[len(name) + len(sep):].strip()
    if t.startswith(name + "「") and t.endswith("」") and t.count("「") == 1:
        return t[len(name) + 1 : -1].strip()
    return t


def build_room_system(store: Store, path: list[str], speaker_id: str, participants: list[str]) -> str:
    """会話室での発言者 1 人分のシステムプロンプト。本人の知識はキャラチャットと同じ
    build_character_system で作り、枠組み(この会話について)だけを会話室用に差し替える。"""
    base = build_character_system(store, path, speaker_id, "roleplay")
    # 「## この会話について」以降を会話室の枠組みに置き換える(知識の節はそのまま)
    head = base.split("\n## この会話について", 1)[0].rstrip()
    others = []
    seen_lines = []
    for cid in participants:
        if cid == speaker_id:
            continue
        c = store.get_character(cid)
        name = c["name"] if c else cid
        others.append(name)
        # 同じ場にいるので、関係の無い相手でも見た目は分かる
        seen = appearance_hint(c)
        if seen:
            seen_lines.append(f"- {name}の見た目: {seen}")
    me = store.get_character(speaker_id)
    my_name = me["name"] if me else speaker_id
    lines = [
        head,
        "",
        "## この会話について",
        f"あなた({my_name})は今、{'、'.join(others) or '誰か'}と同じ場所で言葉を交わしています。",
        *seen_lines,
        "これは作者が人物どうしの関係と記憶を確かめるための試しの会話で、物語の本編には含まれません。",
        "相手の発言は「名前「…」」の形で届きます。作者(演出家)からの指示は（演出: …）の形で届きます。",
        "演出の指示には従ってください。ただし指示そのものを台詞にしたり、演出家に向けて話したりしないでください。",
        "",
        "## 厳守すること",
        "- 知っているのは、上に書かれた状況・気持ち・記憶と、recall で思い出したこと、"
        "そしてこの場で相手から直接聞いたことだけ",
        "- 上に書かれていないことを話題にされたら、まず recall で思い出そうとする。"
        "それでも出てこなければ、知らない・覚えていないものとして振る舞う",
        "- 記憶にない大きな出来事や事実を発明しない(言い回しや細部の脚色は構いません)",
        "- これから先に何が起きるかは知りません",
        "- 相手への今の気持ちに沿った距離感で話す。初対面や警戒している相手には、秘密や本心を簡単には明かさない",
        f"- あなた({my_name})の発言だけを書く。相手の台詞や相手の行動を書かない",
        "- 発言は一人称で、あなたの口調で、長くても数文にとどめる。短い動作や表情は（）で添えてよい",
        "- 名前の接頭辞(「名前:」)は付けない。物語・シーン・登場人物などのメタな言葉は使わない",
        NO_MATH_RULE,
    ]
    return "\n".join(lines)


def _room_transcript_messages(
    store: Store, history: list[dict[str, Any]], speaker_id: str
) -> list[dict[str, Any]]:
    """保存済みの会話室の履歴を、発言者の視点の messages にする。

    自分の発言は assistant、他のキャラの発言と演出指示は user に置く。user 側が続く
    ところは 1 つにまとめる(役割の交互を崩さないため)。
    """
    names = _name_map(store)
    out: list[dict[str, Any]] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            out.append({"role": "user", "content": "\n".join(pending)})
            pending.clear()

    for m in history:
        role = m.get("role")
        content = m.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        if role == "user":
            pending.append(f"（演出: {content.strip()}）")
        elif role == "assistant":
            sp = m.get("speaker")
            if sp == speaker_id:
                flush()
                out.append({"role": "assistant", "content": content})
            else:
                pending.append(f"{names.get(sp, sp or '?')}「{content.strip()}」")
    flush()
    if not out or out[-1]["role"] != "user":
        # 口火を切るとき(履歴が空、または直前が自分)も user で終わらせる
        out.append({"role": "user", "content": "（演出: あなたの番です。話してください）"})
    return out


def next_room_speaker(participants: list[str], history: list[dict[str, Any]]) -> str:
    """指名が無いときの話者: 最後に話した人の次(ラウンドロビン)。誰も話していなければ先頭。"""
    last = next((m.get("speaker") for m in reversed(history) if m.get("role") == "assistant"), None)
    if last in participants:
        return participants[(participants.index(last) + 1) % len(participants)]
    return participants[0]


async def room_stream(
    store: Store,
    base_url: str,
    chat_id: str | None,
    anchor_node: str | None,
    participants: list[str] | None,
    instruction: str | None,
    speaker: str | None,
    turns: int,
    replace_from: int | None = None,
) -> AsyncIterator[str]:
    try:
        async for chunk in _room_impl(
            store, base_url, chat_id, anchor_node, participants, instruction, speaker, turns, replace_from
        ):
            yield chunk
    except Exception as e:  # noqa: BLE001
        store.rollback_quietly()
        yield _sse({"error": f"{type(e).__name__}: {e}"})


async def _room_impl(
    store: Store,
    base_url: str,
    chat_id: str | None,
    anchor_node: str | None,
    participants: list[str] | None,
    instruction: str | None,
    speaker: str | None,
    turns: int,
    replace_from: int | None = None,
) -> AsyncIterator[str]:
    if chat_id:
        chat = store.get_chat(chat_id)
        if chat is None:
            yield _sse({"error": f"チャットが見つかりません: {chat_id}"})
            return
        if chat.get("mode") != "room" or not chat.get("participants"):
            yield _sse({"error": "キャラ同士の会話ではありません"})
            return
        anchor_node = chat["anchor_node"]
        participants = list(chat["participants"])
    else:
        participants = list(dict.fromkeys(participants or []))
        if len(participants) < 2:
            yield _sse({"error": "参加者を 2 人以上選んでください"})
            return
        if len(participants) > ROOM_PARTICIPANTS_MAX:
            yield _sse({"error": f"参加者は {ROOM_PARTICIPANTS_MAX} 人までです"})
            return
        for cid in participants:
            if store.get_character(cid) is None:
                yield _sse({"error": f"キャラが見つかりません: {cid}"})
                return
        # 会話室は常に upto(未来を知るキャラは成立しない)
        chat = store.create_chat(anchor_node, "upto", mode="room", participants=participants)
        chat_id = chat["id"]
    yield _sse({"chat_id": chat_id})

    turns = max(0, min(int(turns), MAX_ROOM_TURNS))
    if speaker is not None and speaker not in participants:
        yield _sse({"error": f"参加者ではありません: {speaker}"})
        return

    path = _visible_path(store, anchor_node, "upto")
    history: list[dict[str, Any]] = list(chat["messages"])
    # 演出指示の編集・作り直し: 指定位置以降を捨ててから積み直す(話者の順もそこから数え直す)
    if replace_from is not None and 0 <= replace_from <= len(history):
        history = history[:replace_from]
    if instruction and instruction.strip():
        history.append({"role": "user", "content": instruction.strip(), "ts": _now()})
    tools = build_character_tools()
    names = _name_map(store)

    try:
        for turn in range(turns):
            # 指名は最初の発言だけ。以降はその人の次から順に回す
            current = speaker if (turn == 0 and speaker) else next_room_speaker(participants, history)
            system = build_room_system(store, path, current, participants)
            transcript = _room_transcript_messages(store, history, current)
            # ツール往復はこの発言の間だけ持つ(履歴には残さない)
            scratch: list[dict[str, Any]] = []

            def messages() -> list[dict[str, Any]]:
                return [{"role": "system", "content": system}, *transcript, *scratch]

            yield _sse({"speaker": current, "turn": turn})
            stats_total = _StatsTotal()
            text = ""
            used_tools: list[str] = []
            for step in range(MAX_TOOL_STEPS):
                yield _sse({"stage": "thinking", "speaker": current})
                result: dict[str, Any] = {}
                async for kind, value in llm.chat_stream_tools(
                    messages(),
                    base_url=base_url,
                    temperature=CHAT_TEMPERATURE,
                    max_tokens=ROOM_MAX_TOKENS,
                    tools=tools,
                    label=f"会話室 {names.get(current, current)}(step {step + 1})",
                ):
                    if kind == "content":
                        yield _sse({"delta": value, "speaker": current})
                    elif kind == "done":
                        result = value
                stats_total.add(result)
                tool_calls = result.get("tool_calls")
                if not tool_calls:
                    text = result.get("content") or ""
                    break
                scratch.append(result["message"])
                truncated = (result.get("stats") or {}).get("finish_reason") == "length"
                for tc in tool_calls:
                    name = tc.get("function", {}).get("name", "")
                    args, arg_error = parse_tool_args(tc, truncated)
                    yield _sse({"tool_call": {"name": name, "args": args}, "speaker": current})
                    payload: dict[str, Any]
                    if arg_error:
                        payload = {"error": arg_error}
                    elif name == "recall":
                        payload = _tool_search_memories(
                            store, path, "upto", {"query": args.get("query") or "", "char_id": current}
                        )
                    else:
                        payload = {"error": f"unknown tool: {name}"}
                    used_tools.append(name)
                    scratch.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.get("id", ""),
                            "content": json.dumps(payload, ensure_ascii=False),
                        }
                    )
                    yield _sse({"tool_result": {"name": name, "is_error": "error" in payload}, "speaker": current})
            else:
                scratch.append(
                    {"role": "user", "content": "(これ以上 recall は使えません。思い出せたことで話してください)"}
                )
                yield _sse({"stage": "thinking", "speaker": current})
                result = {}
                async for kind, value in llm.chat_stream_tools(
                    messages(),
                    base_url=base_url,
                    temperature=CHAT_TEMPERATURE,
                    max_tokens=ROOM_MAX_TOKENS,
                    label=f"会話室 {names.get(current, current)}(まとめ)",
                ):
                    if kind == "content":
                        yield _sse({"delta": value, "speaker": current})
                    elif kind == "done":
                        result = value
                stats_total.add(result)  # まとめの 1 回分も統計に足す(_chat_impl の上限時と同じ)
                text = result.get("content") or ""
            text = _strip_speaker_prefix(text, names.get(current, current))
            stats = stats_total.summary()
            history.append(
                {
                    "role": "assistant",
                    "speaker": current,
                    "content": text,
                    "ts": _now(),
                    "prompt_messages": messages(),
                    **({"tools_used": used_tools} if used_tools else {}),
                    **({"meta": stats} if stats else {}),
                }
            )
            # 発言が確定するたびに保存する(途中で止めてもそこまでは残る)
            store.save_chat_messages(chat_id, history)
            yield _sse({"utterance": {"speaker": current, "text": text, "stats": stats, "index": len(history) - 1}})
    finally:
        store.save_chat_messages(chat_id, history)

    yield _sse({"done": True, "chat_id": chat_id})


# ---- システムプロンプト ----------------------------------------------

def build_system(store: Store, path: list[str], scope: str, *, production: bool = False,
                 graph_inline: bool = True) -> str:
    """graph_inline=False なら接続図の JSON を載せず、読み方だけを書く。図は呼び出し側が story_graph_text で
    最新の依頼文に付ける(制作チャット。シーンを足すたびに図が変わり、そこから後ろのプロンプトが
    llama-server のキャッシュから外れて毎回読み直しになっていた。2026-11-14 の計測)。"""
    chars = "\n".join(f"- {c['id']}: {c['name']}" for c in store.list_characters())
    anchor_text = (
        f"あなたに見えているのはシーン {len(path)} までの情報だけです。"
        "それ以降の展開について聞かれたら、まだ見えていないことを伝えてください。"
        if scope == "upto"
        else "枝・未接続ノードを含む物語全体を参照できます。シーン本文は get_beats で確認してください。"
    )
    return "\n".join(
        [
            ("あなたは物語作りの制作担当です。作者の依頼に応じて構成を編集します。" if production else
             "あなたは物語作りの相談相手です。作者と一緒に物語の状態を確認し、展開を考えます。"),
            "",
            "ルール:",
            "- 推測で答えず、必要に応じて get_beats / get_state / search_memories で事実を確認してから答える",
            f"- {anchor_text}",
            ("- 作成・編集を依頼されたら、指定範囲の本文と設定を確認し、ツールで実際に編集する。"
             "手順や場面数が未指定でも依頼の目的に沿って判断し、案の提示や実行の再確認だけで終わらない。"
             "対象が特定できない場合や、両立しない条件がある場合は質問する。"
             "作者が相談・提案・確認だけを求めた場合は編集しない。" if production else
             "- 展開の提案は通常の文章で返し、各案の内容と狙いを説明する。提案用のツールは使わない。"
             "案数は固定せず、作者が数を指定した場合はその数に従う"),
            # 役割を「展開を考える」とだけ書いていたら、小説風の試し書きを役割外として断った(2026-11-29)
            *([] if production else [
                "- 作者が文体や形式を指定したり、場面の試し書き(小説風の文章など)を求めたら、断らずにその形式で書いて返す。"
                "このときは簡潔さより依頼された形式と長さを優先する。書いた文章は会話の中の試し書きで、物語のデータは変わらない",
            ]),
            "- 回答は簡潔に。作者の判断材料になる観察(関係値の流れ、未回収の記憶など)を優先する",
            NO_MATH_RULE,
            "",
            "## キャラクター ID 一覧",
            chars,
            setting_documents.context(store.conn),
            *([
                "",
                "## 物語全体の接続図",
                "edges は from_node → to_node の有向接続(正史のシーン同士の順は canon_path の並びで分かるので、その間のエッジは省いている)。配列順や一覧番号は物語の時系列ではない。",
                "counts はマーカーを除くシーン数と章数の集計。branch_entries は正史の分岐元from_nodeと枝の先頭branch_rootを区別する。枝を説明するときは分岐元→枝の先頭の両IDを示す。detached_rootsは親のない未接続の入口。",
                "canon_path が現在の正史。その他の枝・別の結末・未接続ノードも相談対象に含める。",
                "別経路の出来事を一続きの出来事として混ぜない。記憶の node_id を接続図と照合する。",
                "get_state は node_id で経路を選ぶ。省略時は正史末尾であり、全枝を合成した状態ではない。",
                "過去の会話の取得結果より、この接続図と今回取得する本文を優先する。",
                story_graph_text(store) if graph_inline
                else "接続図そのものは、最新の依頼文の先頭に「物語全体の接続図(最新)」として付く。作業で変わるたびに更新される。",
            ] if scope == "all" else []),
        ]
    )


def story_graph_text(store: Store) -> str:
    return json.dumps(_story_graph(store), ensure_ascii=False)


# ---- エージェントループ ----------------------------------------------

async def chat_stream(
    store: Store,
    base_url: str,
    chat_id: str | None,
    anchor_node: str | None,
    scope: str,
    user_message: str,
    char_id: str | None = None,
    mode: str = "interview",
    replace_from: int | None = None,
    replace_turn: int | None = None,
) -> AsyncIterator[str]:
    try:
        async for chunk in _chat_impl(
            store, base_url, chat_id, anchor_node, scope, user_message, char_id, mode, replace_from, replace_turn
        ):
            yield chunk
    except Exception as e:  # noqa: BLE001
        # エラー時に半端な書き込みを次のリクエストへ持ち越さない(app.py の
        # ロールバックハンドラは SSE 生成器内の例外には届かない)
        store.rollback_quietly()
        yield _sse({"error": f"{type(e).__name__}: {e}"})


async def _chat_impl(
    store: Store,
    base_url: str,
    chat_id: str | None,
    anchor_node: str | None,
    scope: str,
    user_message: str,
    char_id: str | None,
    mode: str,
    replace_from: int | None = None,
    replace_turn: int | None = None,
) -> AsyncIterator[str]:
    """replace_from: その位置以降を捨てて user_message を積み直す(巻き戻し)。
    replace_turn: その位置の user 発言はそのままに、**その往復の返事(ツール行込み)だけ**を
    作り直す。以降の往復は残す(履歴がずれるのは承知の上、ユーザー決定 2026-10-09)。
    生成に渡すのはその発言までの履歴だけ(未来を見せない)。user_message は使わない。
    """
    if chat_id:
        chat = store.get_chat(chat_id)
        if chat is None:
            yield _sse({"error": f"チャットが見つかりません: {chat_id}"})
            return
        anchor_node = chat["anchor_node"]
        scope = chat["scope"]
        char_id = chat.get("char_id")
        mode = chat.get("mode") or "interview"
    else:
        # キャラチャットは常に upto(未来を知るキャラは成立しない)
        if char_id:
            scope = "upto"
        chat = store.create_chat(anchor_node, scope, char_id=char_id, mode=mode if char_id else None)
        chat_id = chat["id"]
    yield _sse({"chat_id": chat_id})

    path = _visible_path(store, anchor_node, scope)
    history: list[dict[str, Any]] = list(chat["messages"])
    tail: list[dict[str, Any]] = []  # replace_turn のとき、残しておく以降の往復
    if replace_turn is not None:
        if not (0 <= replace_turn < len(history)) or history[replace_turn].get("role") != "user":
            yield _sse({"error": f"作り直す発言が見つかりません: {replace_turn}"})
            return
        end = replace_turn + 1
        while end < len(history) and not _is_turn_start(history[end]):
            end += 1
        tail = history[end:]
        history = history[: replace_turn + 1]
    else:
        # 巻き戻し: 指定位置以降を捨ててから、新しい発言を積み直す
        if replace_from is not None and 0 <= replace_from <= len(history):
            history = history[:replace_from]
        history.append({"role": "user", "content": user_message, "ts": _now()})
    if char_id:
        system = build_character_system(store, path, char_id, mode)
        tools = build_character_tools()
    else:
        system = build_system(store, path, scope)
        tools = build_tools()

    # このターンの始まり。ここより前のツール結果は畳んで送る(history_for_llm)
    current_from = _current_turn_start(history)
    beats_budget: int | None = None  # 最初に get_beats を呼ぶときに、サーバーのコンテキスト長から決める

    def messages() -> list[dict[str, Any]]:
        return [{"role": "system", "content": system}, *history_for_llm(history, current_from)]

    stats_total = _StatsTotal()

    final_answer: str | None = None
    try:
        for step in range(MAX_TOOL_STEPS):
            yield _sse({"stage": "thinking"})
            result: dict[str, Any] = {}
            async for kind, value in llm.chat_stream_tools(
                messages(),
                base_url=base_url,
                temperature=CHAT_TEMPERATURE,
                max_tokens=2048,
                tools=tools,
                label=f"相談チャット(step {step + 1})",
            ):
                if kind == "content":
                    yield _sse({"delta": value})
                elif kind == "done":
                    result = value
            stats_total.add(result)
            tool_calls = result.get("tool_calls")
            if not tool_calls:
                final_answer = result["content"]
                stats = stats_total.summary()
                # prompt_messages はこの返事を作った LLM 呼び出しに実際に送った内容の
                # 控え(system + それまでの履歴 + ツール結果)。UI の閲覧用で、履歴が
                # 長くなると返事ごとに全文が積まれて嵩むが、正確さを優先して許容する
                history.append(
                    {
                        "role": "assistant",
                        "content": final_answer,
                        "ts": _now(),
                        "prompt_messages": messages(),
                        **({"meta": stats} if stats else {}),
                    }
                )
                break
            # ツール呼び出し途中の発言にも控えを付ける(content 付きなら吹き出しになる)
            history.append({**result["message"], "prompt_messages": messages()})
            truncated = (result.get("stats") or {}).get("finish_reason") == "length"
            for tc in tool_calls:
                name = tc.get("function", {}).get("name", "")
                args, arg_error = parse_tool_args(tc, truncated)
                yield _sse({"tool_call": {"name": name, "args": args}})
                if arg_error:
                    payload = {"error": arg_error}
                elif char_id:
                    # キャラモードのツールは recall(自分の記憶の検索)だけ
                    if name == "recall":
                        payload: dict[str, Any] = _tool_search_memories(
                            store, path, scope, {"query": args.get("query") or "", "char_id": char_id}
                        )
                    else:
                        payload = {"error": f"unknown tool: {name}"}
                else:
                    if name == "get_beats" and beats_budget is None:
                        beats_budget = beats_budget_for(await llm.server_ctx(base_url))
                    payload = dispatch_tool(store, name, args, path, scope, beats_budget=beats_budget)
                history.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id", ""),
                        "content": json.dumps(payload, ensure_ascii=False),
                    }
                )
                yield _sse({"tool_result": {"name": name, "is_error": "error" in payload}})
        else:
            # ツール上限到達 → 打ち切らず、手持ちの情報でまとめさせる(news-picker 方式)
            history.append(
                {
                    "role": "user",
                    "content": "(これ以上ツールは使えません。ここまでに得られた情報で回答をまとめてください)",
                }
            )
            yield _sse({"stage": "thinking"})
            result = {}
            async for kind, value in llm.chat_stream_tools(
                messages(),
                base_url=base_url,
                temperature=CHAT_TEMPERATURE,
                max_tokens=2048,
                label="相談チャット(まとめ)",
            ):
                if kind == "content":
                    yield _sse({"delta": value})
                elif kind == "done":
                    result = value
            stats_total.add(result)
            final_answer = result.get("content") or ""
            stats = stats_total.summary()
            history.append(
                {
                    "role": "assistant",
                    "content": final_answer,
                    "ts": _now(),
                    "prompt_messages": messages(),
                    **({"meta": stats} if stats else {}),
                }
            )
    finally:
        # 途中失敗・切断でも、ここまでの往復(ユーザー発言・ツール結果)は保存する
        store.save_chat_messages(chat_id, history + tail)

    yield _sse({"answer": final_answer or "", "chat_id": chat_id, "stats": stats_total.summary()})


# ---- コンテキスト使用量 ----------------------------------------------
#
# lm-chat の /history/sessions/{id}/token_count と同方式。次のターンで
# llama-server に送られる内容(システム + ツール定義 + 保存済み履歴)を
# 連結して /tokenize で数え、ctx_size との比を UI のリングに出す。

CHAR_PER_TOKEN_FALLBACK = 2  # サーバー未起動時の概算(lm-chat と同じ len//2)


def _usage_text(
    store: Store,
    chat: dict[str, Any] | None,
    path: list[str],
    scope: str,
    char_id: str | None = None,
    mode: str = "interview",
    participants: list[str] | None = None,
) -> str:
    if participants:
        # 会話室は発言者ごとにシステムプロンプトが違う。次に送る量の目安として一番長い人で数える
        systems = [
            build_room_system(store, path, cid, participants)
            for cid in participants
            if store.get_character(cid) is not None
        ]
        system = max(systems, key=len) if systems else ""
        tools = build_character_tools()
    elif char_id:
        system = build_character_system(store, path, char_id, mode)
        tools = build_character_tools()
    else:
        system = build_system(store, path, scope)
        tools = build_tools()
    parts = [system, json.dumps(tools, ensure_ascii=False)]
    saved = list(chat["messages"]) if chat else []
    # 次のターンでは保存済みの分がすべて「以前のターン」になる
    for m in history_for_llm(saved, len(saved)):
        role = str(m.get("role", ""))
        content = m.get("content")
        if isinstance(content, str) and content:
            parts.append(f"{role}: {content}")
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", {})
            parts.append(f"{role}: {fn.get('name', '')}({fn.get('arguments', '')})")
    return "\n".join(parts)


async def token_usage(
    store: Store,
    base_url: str,
    chat_id: str | None,
    anchor_node: str | None,
    scope: str,
    char_id: str | None = None,
    mode: str = "interview",
    participants: list[str] | None = None,
) -> dict[str, Any]:
    chat = store.get_chat(chat_id) if chat_id else None
    if chat is not None:
        anchor_node = chat["anchor_node"]
        scope = chat["scope"]
        char_id = chat.get("char_id")
        mode = chat.get("mode") or "interview"
        participants = chat.get("participants") if mode == "room" else None
    path = _visible_path(store, anchor_node, scope)
    if char_id and store.get_character(char_id) is None:
        char_id = None  # 削除済みキャラの履歴はシステム部を相談扱いで数える
    text = _usage_text(store, chat, path, scope, char_id, mode, participants)
    counted = await llm.count_tokens(text, base_url=base_url)
    if counted is None:
        return {"token_count": len(text) // CHAR_PER_TOKEN_FALLBACK, "estimated": True}
    return {"token_count": counted, "estimated": False}


# ---- 内容ベースの質問候補 --------------------------------------------
#
# video-content-analyzer の /review/questions を参考にした軽量な生成。
# ツールは使わせず、見えている範囲のシーン見出しと直近の会話だけを渡して
# 3 件出させる(設定 chat_dynamic_suggestions が '0' のときは呼ばれない)。

SUGGEST_TEMPERATURE = 0.9
SUGGEST_HISTORY_TURNS = 2  # 直近の往復数
SUGGEST_BEATS = 12  # 末尾から渡すシーン数

QUESTIONS_SCHEMA = {
    "type": "object",
    "properties": {
        "questions": {
            "type": "array",
            "minItems": 1,
            "maxItems": 3,
            "items": {"type": "string", "minLength": 6, "maxLength": 60},
        }
    },
    "required": ["questions"],
}


def _recent_exchanges(messages: list[dict[str, Any]], turns: int) -> list[str]:
    """保存済み履歴から user / assistant の発言だけを取り出して末尾 turns 往復分。"""
    lines: list[str] = []
    for m in messages:
        role = m.get("role")
        content = m.get("content")
        if role == "user" and isinstance(content, str) and not content.startswith("(これ以上ツールは使えません"):
            lines.append(f"作者: {content}")
        elif role == "assistant" and isinstance(content, str) and content:
            lines.append(f"相談相手: {content}")
    return lines[-(turns * 2) :]


# ---- キャラとの会話・会話室の候補(docs/design/chat.md §6.5) -----------
#
# 相談の質問候補と違い、材料は**直近の会話だけ**(シーン一覧も state も渡さない)。
# キャラは居合わせていない場面を知らないので、物語の内容から作ると本人が知らない
# 出来事を前提にした候補になる。会話に出た言葉だけを拾わせれば、その心配が無い。
# 会話がまだ無いうちは作らない(画面は固定の候補のまま)。

SUGGEST_CHAR_MESSAGES = 6  # キャラとの会話で渡す発言数(3 往復)
SUGGEST_ROOM_MESSAGES = 8  # 会話室で渡す件数(発言と演出指示)
SUGGEST_LINE_CHARS = 400  # 1 発言の上限。長い返事は頭だけ渡す


def _clip_line(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= SUGGEST_LINE_CHARS else flat[:SUGGEST_LINE_CHARS] + "…"


def _character_suggest_prompt(store: Store, chat: dict[str, Any]) -> tuple[str, str] | None:
    """キャラとの会話の候補のプロンプトと、ログ用のラベル。会話に返事がまだ無ければ None。"""
    char = store.get_character(chat["char_id"])
    if char is None:
        return None
    name = char["name"]
    roleplay = chat.get("mode") == "roleplay"
    me = "あなた" if roleplay else "作者"
    lines: list[str] = []
    answered = False
    for m in chat["messages"]:
        content = m.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        if m.get("role") == "user" and not content.startswith("(これ以上ツールは使えません"):
            lines.append(f"{me}: {_clip_line(content)}")
        elif m.get("role") == "assistant":
            lines.append(f"{name}: {_clip_line(content)}")
            answered = True
    if not answered:
        return None
    recent = lines[-SUGGEST_CHAR_MESSAGES:]
    if roleplay:
        parts = [
            f"以下は、物語の登場人物「{name}」と、初対面の相手(あなた)が劇中で交わしている会話の直近です。",
            "あなたが次に言う台詞、または取る行動の候補を3つ作ってください。",
            "",
            "条件:",
            "- そのまま発言として送れる文にする。40字以内、日本語",
            "- 台詞はそのまま書く(かぎ括弧は付けない)。行動や仕草は全角の（）で囲む。"
            "例: （黙って隣に腰を下ろす） / （水筒を差し出して）喉、渇いてない?",
            f"- {name}の直前の言葉や様子を受けたものにする",
            f"- あなたは{name}と会ったばかりの相手。会話に出ていない{name}の過去や秘密を知っている前提にしない。"
            "あなた自身の身の上や目的も決めつけない",
            "- 3つは互いに違う向きにする(踏み込んで尋ねる / 距離を保つ・話題を変える / 行動で示す など)",
        ]
        label = "発言候補"
    else:
        parts = [
            f"以下は、作者が物語の登場人物「{name}」本人にインタビューしている会話の直近です。",
            "作者が次に聞く質問を3つ作ってください。",
            "",
            "条件:",
            f"- 作者が{name}に直接問いかける文として書く。40字以内、日本語、疑問文",
            f"- {name}の直前の答えに出てきた言葉・人・出来事を拾って掘り下げる"
            "(理由、きっかけ、そのときの気持ち、言わなかったこと、これからどうするか など)",
            "- 会話に出ていない出来事や事実を前提にしない",
            "- すでに答えの出ている質問を繰り返さない。一般論(「趣味は何ですか」など)は避ける",
            "- 3つは互いに違う切り口にする",
        ]
        label = "質問候補(キャラ)"
    parts += ["", "## 直近の会話", *recent]
    return "\n".join(parts), label


def _room_suggest_prompt(store: Store, chat: dict[str, Any]) -> tuple[str, str] | None:
    """会話室の演出指示の候補のプロンプト。発言がまだ無ければ None。"""
    names = _name_map(store)
    lines: list[str] = []
    spoken = False
    for m in chat["messages"]:
        content = m.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        if m.get("role") == "user":
            lines.append(f"（演出: {_clip_line(content)}）")
        elif m.get("role") == "assistant":
            sp = m.get("speaker")
            lines.append(f"{names.get(sp, sp or '?')}「{_clip_line(content)}」")
            spoken = True
    if not spoken:
        return None
    who = "、".join(names.get(p, p) for p in (chat.get("participants") or []))
    parts = [
        f"以下は、物語の登場人物どうし({who})の試しの会話の直近です。",
        "作者は会話に参加せず、演出家として指示だけを出します(（演出: …）の行が過去の指示)。",
        "作者が次に出す演出の指示を3つ作ってください。",
        "",
        "条件:",
        "- 演出家から人物たちへの指示文として書く。40字以内、日本語、「〜して」「〜させて」の形",
        "- 誰が何をするかを名前で指す。直前のやり取りに出た言葉・話題・食い違いを拾う",
        "- 台詞そのものは書かない(何を話すか・どう振る舞うかを指示する)",
        "- 会話に出ていない出来事や事実を前提にしない。すでに出した指示を繰り返さない",
        "- 3つは互いに違う向きにする(掘り下げる / ぶつける・問い詰める / 話題や空気を変える など)",
        "",
        "## 直近の会話",
        *lines[-SUGGEST_ROOM_MESSAGES:],
    ]
    return "\n".join(parts), "演出候補"


async def suggest_questions(
    store: Store,
    base_url: str,
    chat_id: str | None,
    anchor_node: str | None,
    scope: str,
    char_id: str | None = None,
    mode: str = "interview",
) -> list[str]:
    """候補チップに足す文を最大 3 件。相談は質問、キャラとの会話は質問(interview)か
    台詞・行動(roleplay)、会話室は演出の指示。char_id / mode は会話がまだ無いときの相手
    (キャラ・会話室は会話が始まるまで作らないので、空を返すためだけに見る)。"""
    if chat_id:
        chat = store.get_chat(chat_id)
        if chat is not None:
            anchor_node = chat["anchor_node"]
            scope = chat["scope"]
    else:
        chat = None
    if chat is None and (char_id or mode == "room"):
        return []
    if chat is not None and (chat.get("char_id") or chat.get("mode") == "room"):
        built = (
            _character_suggest_prompt(store, chat) if chat.get("char_id") else _room_suggest_prompt(store, chat)
        )
        if built is None:
            return []
        prompt, label = built
        result = await llm.chat_json(
            [{"role": "user", "content": prompt}],
            base_url=base_url,
            schema=QUESTIONS_SCHEMA,
            max_tokens=512,
            temperature=SUGGEST_TEMPERATURE,
            label=label,
        )
        items = [q.strip() for q in (result.get("questions") or []) if isinstance(q, str) and q.strip()]
        return items[:3]
    path = _visible_path(store, anchor_node, scope)
    if not path:
        return []

    beats: list[str] = []
    for i, node_id in list(enumerate(path))[-SUGGEST_BEATS:]:
        node = store.get_node(node_id)
        if node is None:
            continue
        summary = (node["beat"] or "").replace("\n", " ")
        if len(summary) > 120:
            summary = summary[:120] + "…"
        beats.append(f"{i + 1}. {node['title'] or '(無題)'}: {summary}")

    parts = [
        "以下は執筆中の物語の、ここまでのシーン一覧です。",
        "作者がこの先を考えるうえで、聞いてみたくなる質問を3つ作ってください。",
        "",
        "条件:",
        "- 作者が相談相手(あなた)に投げる文として書く。40字以内、日本語、疑問文または依頼文",
        "- この物語の固有名詞(人物名・場所・出来事)を使い、この物語にしか当てはまらない内容にする",
        "- 一般論(「テーマは何ですか」など)や、すでに答えの出ている質問は避ける",
        "- 3つは互いに違う切り口にする(人物の内面 / 関係の変化 / 未回収の要素 / 次の展開 など)",
        "",
        "## シーン一覧",
        *beats,
    ]
    if chat is not None:
        recent = _recent_exchanges(list(chat["messages"]), SUGGEST_HISTORY_TURNS)
        if recent:
            parts += [
                "",
                "## 直近の会話(この続きとして自然な質問にする)",
                *recent,
            ]

    result = await llm.chat_json(
        [{"role": "user", "content": "\n".join(parts)}],
        base_url=base_url,
        schema=QUESTIONS_SCHEMA,
        max_tokens=512,
        temperature=SUGGEST_TEMPERATURE,
        label="質問候補",
    )
    questions = [q.strip() for q in (result.get("questions") or []) if isinstance(q, str) and q.strip()]
    return questions[:3]
