"""外部の LLM(MCP)が書くイベントと章のまとめの、検査と変換(docs/design/mcp.md §7)。

外部の LLM には書きやすい形(memory / relation / fact / retire)で書いてもらい、ここで内部の type / payload へ
変換する。形は、削除した取り込み JSON(docs/design/import-json.md)と同じ考え方だが、人物は名前ではなく ID で指す
(MCP では read_library で ID が分かり、cast など他のツールも ID で揃っているため。名前で来ても読み替える)。
"""

from __future__ import annotations

import json
import math
from typing import Any

_KEYS = {
    "memory": {"type", "who", "text", "importance", "emotion"},
    "relation": {"type", "who", "toward", "change", "value", "label", "reason"},
    "fact": {"type", "who", "world", "key", "value"},
    "retire": {"type", "who", "reason"},
}

# ツールの説明文に入れる、質の目安(削除した取り込み JSON の仕様書から引き継いだ内容)
GUIDE = (
    "イベントの形: "
    '{"type":"memory","who":人物ID,"text":記憶の内容,"importance":0〜1,"emotion":-1〜1} / '
    '{"type":"relation","who":人物ID,"toward":相手の人物ID,"change":増減(-1〜1) または "value":絶対値(-1〜1),"label":関係の呼び名,"reason":理由} / '
    '{"type":"fact","who":人物ID,"key":項目名,"value":値}(誰もが知る世界の事実は who の代わりに "world":true) / '
    '{"type":"retire","who":人物ID,"reason":理由}(死亡・物語からの退場)。'
    "書き方: 記憶はその場に居た人物ごとに書く(行動した本人だけでなく、見た・聞いた・気づいた人物にも)。"
    "人から聞いた話は誰から聞いたかを含める。"
    "importance の目安は 人生を変える出来事 0.8〜1.0 / 当事者の重要な体験 0.5〜0.7 / 目撃・伝聞 0.3〜0.5 / 些細なこと 0.1〜0.2。"
    "関係の変化は小さく(±0.3 程度)、±1.0 は人生を変える出来事だけ。"
    "その人物だけが知る秘密は世界の事実にせず、知っている人物の fact にする。"
    "誰がどこに居るかは cast と location で決まるので、fact に書かない。"
)

SCHEMA = {
    "type": "array",
    "description": "このシーンで起きたこと。" + GUIDE,
    "items": {
        "type": "object",
        "properties": {
            "type": {"type": "string", "enum": list(_KEYS)},
            "who": {"type": "string", "description": "人物ID"},
            "toward": {"type": "string", "description": "relation の相手の人物ID"},
            "text": {"type": "string", "description": "memory の内容"},
            "importance": {"type": "number"},
            "emotion": {"type": "number"},
            "change": {"type": "number"},
            "value": {"description": "relation では絶対値(-1〜1)、fact では値(文字列・数・true/false)"},
            "label": {"type": "string"},
            "reason": {"type": "string"},
            "key": {"type": "string"},
            "world": {"type": "boolean"},
        },
        "required": ["type"],
    },
}


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _present(item: dict[str, Any]) -> dict[str, Any]:
    """null の項目は、書かなかったものとして扱う(任意の項目を null で埋めて送るクライアントがある)。"""
    return {k: v for k, v in item.items() if v is not None}


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _characters(store) -> tuple[set[str], dict[str, str], str]:
    chars = store.list_characters()
    listing = ", ".join(f"{c['id']}={c['name']}" for c in chars) or "なし"
    return {c["id"] for c in chars}, {c["name"]: c["id"] for c in chars}, listing


def convert(store, events: Any, cast: list[str] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """書きやすい形のイベントを検査し、内部の type / payload へ変換する。(イベント, 注意)を返す。

    誤りがあれば、全部をまとめて ValueError にする(1 つずつ直させない)。
    """
    if not isinstance(events, list):
        raise ValueError("events は配列で指定してください")
    ids, by_name, listing = _characters(store)
    # cast は名前で来ることがある(production_agent._validate_args が後で ID に読み替える)。who は ID に直して比べるので揃える
    cast = [by_name.get(c, c) for c in cast if isinstance(c, str)] if cast else cast
    errors: list[str] = []
    warnings: list[str] = []
    out: list[dict[str, Any]] = []

    for index, event in enumerate(events):
        where = f"events の {index + 1} 番目"
        if not isinstance(event, dict):
            errors.append(f"{where}: {{ }} のオブジェクトにしてください")
            continue
        event = _present(event)
        kind = event.get("type")
        if kind not in _KEYS:
            errors.append(f'{where}: "type" は {" / ".join(_KEYS)} のいずれかにしてください')
            continue
        before = len(errors)
        for key in sorted(set(event) - _KEYS[kind]):
            errors.append(f'{where}({kind}): 不明な項目 "{key}" があります(使える項目: {", ".join(sorted(_KEYS[kind]))})')

        def person(key: str) -> str | None:
            value = _text(event.get(key))
            value = by_name.get(value, value) if value else value
            if value is None:
                errors.append(f'{where}({kind}): "{key}" に人物IDが必要です')
            elif value not in ids:
                errors.append(f'{where}({kind}): "{key}" の「{value}」は登録されていません(登録済み: {listing})')
            else:
                return value
            return None

        def strings(*keys: str) -> None:
            for key in keys:
                if event.get(key) is not None and not isinstance(event[key], str):
                    errors.append(f'{where}({kind}): "{key}" は文字列にしてください')

        world = kind == "fact" and event.get("world") is True
        who = None
        if world:
            if "who" in event:
                errors.append(f'{where}: 世界の事実("world": true)には "who" を書きません')
        else:
            who = person("who")
            if who is not None and cast and who not in cast and kind != "retire":
                warnings.append(f"{where}: 「{who}」はこのシーンの cast に居ません(その場に居ない人物のイベントになります)")

        if kind == "memory":
            if _text(event.get("text")) is None:
                errors.append(f'{where}: "text" に記憶の内容が必要です')
            for key, low in (("importance", 0.0), ("emotion", -1.0)):
                if key in event and not (_number(event[key]) and low <= event[key] <= 1.0):
                    errors.append(f'{where}: "{key}" は {low:g}〜1 の数にしてください')
            if len(errors) == before:
                out.append({"type": "memory_add", "payload": {
                    "char": who, "content": event["text"].strip(),
                    "emotion": float(event.get("emotion", 0.0)),
                    "importance": float(event.get("importance", 0.5)), "refs": []}})
        elif kind == "relation":
            toward = person("toward")
            if who is not None and toward == who:
                errors.append(f'{where}: "who" と "toward" が同じ人物です')
            if ("change" in event) == ("value" in event):
                errors.append(f'{where}: "change"(増減)か "value"(絶対値)のどちらか一方を書いてください')
            for key in ("change", "value"):
                if key in event and not (_number(event[key]) and -1.0 <= event[key] <= 1.0):
                    errors.append(f'{where}: "{key}" は -1〜1 の数にしてください')
            strings("label", "reason")
            if len(errors) == before:
                payload = {"char": who, "target_type": "char", "target": toward,
                           **({"label": event["label"].strip()} if _text(event.get("label")) else {}),
                           **({"reason": event["reason"].strip()} if _text(event.get("reason")) else {})}
                if "change" in event:
                    out.append({"type": "relationship_update", "payload": {**payload, "delta": float(event["change"])}})
                else:
                    out.append({"type": "relationship_set", "payload": {**payload, "value": float(event["value"])}})
        elif kind == "fact":
            if _text(event.get("key")) is None:
                errors.append(f'{where}: "key" に事実の項目名が必要です')
            val = event.get("value")
            if not isinstance(val, (str, int, float, bool)) or (isinstance(val, float) and not math.isfinite(val)):
                errors.append(f'{where}: "value" は文字列・数・true/false のいずれかにしてください')
            if "world" in event and not isinstance(event["world"], bool):
                errors.append(f'{where}: "world" は true か false にしてください')
            if len(errors) == before:
                payload = {"scope": "world"} if world else {"scope": "char", "char": who}
                out.append({"type": "fact_set", "payload": {**payload, "key": event["key"].strip(), "value": event["value"]}})
        else:
            strings("reason")
            if len(errors) == before:
                out.append({"type": "char_retire", "payload": {"char": who, "reason": _text(event.get("reason")) or "departure"}})
    if errors:
        raise ValueError("イベントを保存できません: " + " / ".join(errors))
    return out, warnings


def _same(event: dict[str, Any]) -> tuple[str, str]:
    return event["type"], json.dumps(event["payload"], sort_keys=True, ensure_ascii=False)


def merge(existing: list[dict[str, Any]], converted: list[dict[str, Any]], source: str) -> list[dict[str, Any]]:
    """シーンに保存するイベント列を組み立てる。

    - 作者が手で足したイベント(source="user")は残す(ローカルの作り直しと同じ扱い。generation.extract_events)
    - 中身が前と同じイベントは ID と出どころを引き継ぐ(章のまとめ・関係の理由からの参照を壊さない)
    """
    # 同じ内容の既存イベント(作者が手で足したものを含む)は ID と出どころを引き継ぐ。
    # user イベントを優先して照合し、外部 LLM が get_events の結果を書き戻しても作者イベントが乗っ取られないようにする。
    unused = sorted((e for e in existing if e["type"] != "char_introduce"), key=lambda e: e["source"] != "user")
    result = []
    for event in converted:
        match = next((e for e in unused if _same(e) == _same(event)), None)
        if match is not None:
            unused.remove(match)
            result.append({"id": match["id"], "type": match["type"], "payload": match["payload"], "source": match["source"]})
        else:
            result.append({**event, "source": source})
    result += [{"id": e["id"], "type": e["type"], "payload": e["payload"], "source": "user"}
               for e in unused if e["source"] == "user"]
    return result


def inherit_ids(old: list[dict[str, Any]], events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """中身が前と同じイベントに、前の ID を引き継がせる(章のまとめ用)。同じ中身が複数あっても、1 つの ID は 1 回しか使わない。"""
    unused: dict[tuple[str, str], list[str]] = {}
    for event in old:
        unused.setdefault(_same(event), []).append(event["id"])
    result = []
    for event in events:
        ids = unused.get(_same(event))
        result.append({**event, "id": ids.pop(0)} if ids else event)
    return result


def to_external(event: dict[str, Any]) -> dict[str, Any]:
    """保存済みのイベントを、書きやすい形で返す(get_events 用)。書きやすい形に無い型は内部の形のまま返す。"""
    kind, payload = event["type"], event["payload"]
    if kind == "memory_add":
        out = {"type": "memory", "who": payload.get("char"), "text": payload.get("content"),
               "importance": payload.get("importance"), "emotion": payload.get("emotion")}
    elif kind in ("relationship_update", "relationship_set"):
        out = {"type": "relation", "who": payload.get("char"), "toward": payload.get("target"),
               **({"change": payload.get("delta")} if kind == "relationship_update" else {"value": payload.get("value")}),
               **{k: payload[k] for k in ("label", "reason") if payload.get(k)}}
    elif kind == "fact_set":
        out = {"type": "fact", **({"world": True} if payload.get("scope") == "world" else {"who": payload.get("char")}),
               "key": payload.get("key"), "value": payload.get("value")}
    elif kind == "char_retire":
        out = {"type": "retire", "who": payload.get("char"), "reason": payload.get("reason")}
    else:
        out = {"internal_type": kind, "payload": payload}
    if event.get("source") == "user":
        out["by_author"] = True  # 作者が手で足したもの。set_scene_events で置き換えても残る
    return out


# ---- 章のまとめ ------------------------------------------------------

DIGEST_SCHEMA = {
    "type": "array",
    "description": "人物ごとの章のまとめ。次の章から先では、これがその人物の「この章の記憶のすべて」になる"
                   "(章の中の細かい記憶と置き換わる)。同じ人物に複数の項目を出してよい(章の規模に応じて 1〜3 件、1 件 2〜4 文)。"
                   "項目ごとに焦点を 1 つにし、固有名詞・約束・秘密・数字など後で効く事実はそのまま残す。"
                   "この章に出番も記憶も無い人物は書かない。",
    "items": {
        "type": "object",
        "properties": {
            "who": {"type": "string", "description": "人物ID"},
            "text": {"type": "string", "description": "まとめの記憶"},
            "importance": {"type": "number", "description": "0〜1。省略時 0.6"},
        },
        "required": ["who", "text"],
    },
}


def chapter_memory_ids(store, group: dict[str, Any]) -> dict[str, list[str]]:
    """章の読む道の上で発行された記憶イベントの ID(人物ごと)。まとめが置き換える対象。"""
    by_char: dict[str, list[str]] = {}
    for node_id in group["route"]:
        node = store.get_node(node_id)
        for event in (node or {}).get("events", []):
            if event["type"] in ("memory_add", "memory_compress") and event["payload"].get("char"):
                by_char.setdefault(event["payload"]["char"], []).append(event["id"])
    return by_char


def convert_digest(store, group: dict[str, Any], summaries: Any) -> list[dict[str, Any]]:
    """章のまとめを内部の memory_compress へ変換する。置き換える記憶の ID はアプリ側で対応付ける
    (ローカルの生成 generation.generate_group_digest と同じ持たせ方: 同じ人物の項目にはどれも同じ replaces)。"""
    if not isinstance(summaries, list) or not summaries:
        raise ValueError("summaries に、人物ごとのまとめを 1 つ以上指定してください")
    ids, by_name, listing = _characters(store)
    memories = chapter_memory_ids(store, group)
    errors: list[str] = []
    out: list[dict[str, Any]] = []
    for index, item in enumerate(summaries):
        where = f"summaries の {index + 1} 番目"
        if not isinstance(item, dict):
            errors.append(f"{where}: {{ }} のオブジェクトにしてください")
            continue
        item = _present(item)
        for key in sorted(set(item) - {"who", "text", "importance"}):
            errors.append(f'{where}: 不明な項目 "{key}" があります(使える項目: importance, text, who)')
        who = _text(item.get("who"))
        who = by_name.get(who, who) if who else who
        if who is None or who not in ids:
            errors.append(f'{where}: "who" に登録済みの人物IDが必要です(登録済み: {listing})')
        text = _text(item.get("text"))
        if text is None:
            errors.append(f'{where}: "text" にまとめの内容が必要です')
        importance = item.get("importance", 0.6)
        if not (_number(importance) and 0.0 <= importance <= 1.0):
            errors.append(f'{where}: "importance" は 0〜1 の数にしてください')
        if not errors:
            out.append({"type": "memory_compress", "payload": {
                "char": who, "replaces": memories.get(who, []), "summary": text, "importance": float(importance)}})
    if errors:
        raise ValueError("章のまとめを保存できません: " + " / ".join(errors))
    return out
