"""外部の LLM(MCP)に出すツール(docs/design/mcp.md)。

制作チャットのツールを、名前と引数を変えずにそのまま出す。会話と文脈は外部のクライアントが持つので、
ローカル LLM のための制御(ツールの出し分け・作業メモ・計画・停滞の監視)は持ち込まない。
ローカル LLM は呼ばない(§6): イベントと章のまとめも外部の LLM が書く。

- `definitions()` — ツールの定義(MCP の形)。DB も sidecar も要らないので、橋(mcp_bridge.py)が直接読む
- `call()` — ツールの実行。sidecar の `/external/call` から呼ぶ
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import bulk_update
import chat_agent
import external_events
import production_agent
import production_chapters
import production_library
import snapshots
import validation
from store import Store

SOURCE = "external"  # 外部の LLM が書いたイベントの出どころ(制作チャットは "llm"、作者は "user")
SNAPSHOT_LABEL = "外部 LLM の編集の前"
SNAPSHOT_INTERVAL_SEC = 600

INSTRUCTIONS = (
    "story-graph は、物語をシーン(出来事の仕様書)のつながりとして組み立てるアプリです。"
    "このサーバーは、アプリでいま開いているライブラリ(作品)を読み書きします。結果の library がその作品です。"
    "作業の型: (1) 書く前に読む(get_beats で本文、read_library で人物・場所のID、read_chapters で章)。"
    "(2) シーンを書いたらイベントも書く(insert_scene / update_scene の events、または set_scene_events)。"
    "イベントは、その時点の人物の記憶・関係・事実になり、書かないと「イベント要更新」の印が残る。"
    "(3) 新しい人物・場所は先に資料庫へ登録し、返されたIDを cast / location に使う。"
    "(4) 作業の終わりに list_pending で、イベントやまとめが古いままのものが残っていないか確かめる。"
    "シーン本文は要約ではなく、そのシーンで起きることを書いた文章です。長さと語り口は既存のシーンに揃えてください。"
    "書き込みはすぐにアプリの画面へ反映されます。取り消しは、アプリの設定のスナップショット一覧から行います。"
)

DESTRUCTIVE = {"delete_scene", "delete_character", "delete_place", "delete_chapter"}
_EXCLUDED = {"generate_images", "update_work_memory", "use_tools"}  # 段階 2、またはローカル LLM のための制御
_EXTRA_READ = {"get_events", "list_pending"}
_EXTRA_WRITE = {"set_scene_events", "set_chapter_digest"}
_SCENE_WRITE = {"insert_scene", "branch_scene", "update_scene", "patch_scene", "delete_scene", "reconnect_scene"}
_LIBRARY_WRITE = production_library.WRITE_TOOLS

_REASON = {"type": "string", "description": "変更理由(なぜ変えるか)"}


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required, "additionalProperties": False}}


def _extra_tools() -> list[dict[str, Any]]:
    return [
        _tool("get_events", "シーンに保存されているイベントを、書くときと同じ形で読む。events_status は stale=本文を変えたあとイベントを"
              "書いていない / missing=イベントを一度も書いていない / null=最新。by_author=true は作者が手で足したイベント。",
              {"node_id": {"type": "string"}}, ["node_id"]),
        _tool("list_pending", "イベントが古い・未作成のシーンと、まとめが要更新の章を一覧する。作業の終わりに確かめる。", {}, []),
        _tool("set_scene_events", "シーンのイベントを、いまの本文に合わせて書き直す(全件置換)。先に get_beats で本文を読む。"
              "作者が手で足したイベントは残る。イベントが無いシーンは空の配列を渡すと「確認済み」になる。",
              {"node_id": {"type": "string"}, "events": external_events.SCHEMA, "reason": _REASON},
              ["node_id", "events", "reason"]),
        _tool("set_chapter_digest", "章のまとめを書く(全件置換)。先に read_chapters と get_beats で章の読む道(route)を読む。"
              "置き換える記憶はアプリが対応付ける。章の中身を変えた後は、まとめも書き直す。",
              {"chapter_id": {"type": "string"}, "summaries": external_events.DIGEST_SCHEMA, "reason": _REASON},
              ["chapter_id", "summaries", "reason"]),
    ]


def _adapt_scene_tool(tool: dict[str, Any]) -> None:
    """制作チャットのシーンのツールに、外部の LLM 向けの項目を足す(§5)。"""
    name, params = tool["name"], tool["parameters"]
    if name not in ("insert_scene", "branch_scene", "update_scene"):
        return
    props = params["properties"]
    props["emotional_core"] = {"type": "string", "description": "感情の核(このシーンで読者に残したい感情を短く)"}
    props["events"] = copy.deepcopy(external_events.SCHEMA)
    props["events"]["description"] = ("本文と一緒に保存するイベント(このシーンの全件)。省略すると本文だけが保存され、"
                                      "「イベント要更新 / 未作成」の印が付く。" + external_events.GUIDE)
    if name == "update_scene":
        # 本文を変えずに登場人物・場所・経過・感情の核だけを直せるようにする
        params["required"] = [k for k in params["required"] if k != "beat"]
        props["beat"]["description"] = "シーンの本文全文(省略時は維持)。" + props["beat"].get("description", "")
        tool["description"] += " 本文以外(cast / location / 経過 / emotional_core)だけの変更は beat を省略する。"
    else:
        # 経過と場所は、ローカル LLM による推測をしないので必ず指定する
        params["required"] = [*params["required"], "location", "elapsed_unit"]
        props["location"]["description"] = "登録済み場所ID。null で前のシーンの場所を引き継ぐ(必須)"
        props["elapsed_unit"]["description"] = ("前のシーンからの経過(必須)。immediate=直後 / same_day=同じ日 / hour / day / week / month / year。"
                                                "本文や依頼から決められないときは unset(未設定)")


def _definitions() -> list[dict[str, Any]]:
    base = [t["function"] for t in production_agent.tools(True, memory=False)]
    tools = [copy.deepcopy(t) for t in base if t["name"] not in _EXCLUDED] + _extra_tools()
    for tool in tools:
        _adapt_scene_tool(tool)
    return tools


WRITE_TOOLS = (production_agent.WRITE_TOOLS | _EXTRA_WRITE) - _EXCLUDED
READ_TOOLS = {t["name"] for t in _definitions()} - WRITE_TOOLS


def definitions() -> list[dict[str, Any]]:
    """MCP のツール一覧。annotations で読み取りと破壊的な操作を示す(クライアントが承認の要否を決められる)。"""
    result = []
    for tool in _definitions():
        name = tool["name"]
        read_only = name in READ_TOOLS
        result.append({
            "name": name,
            "description": tool["description"],
            "inputSchema": tool["parameters"],
            "annotations": {"readOnlyHint": read_only, "destructiveHint": name in DESTRUCTIVE,
                            "idempotentHint": read_only, "openWorldHint": False},
        })
    return result


# ---- 画面への反映(§9) ----------------------------------------------
#
# 書き込みが成功するたびに番号を進める。renderer は 2 秒ごとに /external/status で
# 番号を見て、変わっていたら読み直す。直近の変更は、理由(reason)と一緒にメモリに持つ(再起動で消える)。

_revision = {"story": 0, "library": 0}
_changes: deque[dict[str, Any]] = deque(maxlen=50)  # 各項目の root は、書いた先のライブラリ(外へは出さない)
_write_lock = asyncio.Lock()  # 並列で届いた MCP 書き込みを直列化する(スナップショット競合と DB 書き込みの交差を防ぐ)


def same_folder(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _public(change: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in change.items() if k != "root"}


def status(store: Store) -> dict[str, Any]:
    """番号はライブラリをまたいで進む(画面は切替のたびに読み直すので困らない)。last と active は、いま開いているライブラリのものだけ。"""
    root = store.root or ""
    last = next((c for c in reversed(_changes) if c["root"] == root), None)
    return {**_revision, "last": _public(last) if last else None, "active": active(root)}


# ---- いま触っている対象(§9.1) ----------------------------------------
#
# 外部の LLM がツールを呼ぶたびに、その対象(シーン・章・人物・場所・設定資料)を覚える。画面は対象のシーンの枠を光らせ、
# 「作業対象を追う」がオンなら画面を切り替える。MCP には作業の始まりと終わりが無いので、最後の呼び出しから
# ACTIVE_SEC 何も来なければ「終わった」とみなす。

ACTIVE_SEC = 30.0
_activity: dict[str, Any] = {"seq": 0, "target": None, "tool": None, "at": 0.0, "root": ""}
_LIBRARY_KINDS = {"character": "character", "place": "place", "setting_document": "setting_document"}


def active(root: str) -> dict[str, Any] | None:
    """作業中なら {seq, tool, target}。target は対象が 1 つに決まる呼び出しのときだけ入る(全体を読むだけなら None)。
    別のライブラリを開いていたときの作業は、いまの画面には出さない。"""
    if not _activity["seq"] or time.monotonic() - _activity["at"] > ACTIVE_SEC or _activity.get("root", "") != root:
        return None
    return {"seq": _activity["seq"], "tool": _activity["tool"], "target": _activity["target"]}


def _touch(root: str, name: str, target: dict[str, Any] | None, keep: bool = False) -> None:
    """呼び出しを 1 つ記録する。keep=True なら、対象が決まらないときに前の対象を残す。"""
    if _activity.get("root", "") != root:
        _activity.update(target=None, tool=None)  # 前のライブラリの対象は引き継がない
    if target is None and keep:
        target = _activity["target"]
    if target != _activity["target"] or name != _activity["tool"]:
        _activity["seq"] += 1
    _activity.update(target=target, tool=name, at=time.monotonic(), root=root)
    if not _activity["seq"]:
        _activity["seq"] = 1


def _target(store: Store, name: str, args: dict[str, Any], result: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """ツールの引数(と結果)から、触っている対象を 1 つ決める。決まらなければ None。"""
    def scene(node_id: Any) -> dict[str, Any] | None:
        node = store.get_node(node_id) if isinstance(node_id, str) else None
        if node is None:
            return None
        if node.get("kind") in ("chapter_in", "chapter_out") and node.get("group_id"):
            return chapter(node["group_id"])
        return {"kind": "scene", "id": node["id"], "title": node.get("title") or "(無題)"}

    def chapter(group_id: Any) -> dict[str, Any] | None:
        group = store.get_group(group_id) if isinstance(group_id, str) else None
        return {"kind": "chapter", "id": group["id"], "title": group.get("title") or "(無題)"} if group else None

    def entry(kind: str, entity_id: Any) -> dict[str, Any] | None:
        if not isinstance(entity_id, str):
            return None
        item = (store.get_character(entity_id) if kind == "character" else store.get_place(entity_id) if kind == "place"
                else store.get_setting_document(entity_id))
        return {"kind": kind, "id": entity_id, "title": item.get("name") or item.get("title") or "(無題)"} if item else None

    result = result or {}
    if name.startswith("delete_"):
        return None if result else (scene(args.get("node_id")) or chapter(args.get("chapter_id"))
                                    or next((entry(k, args.get("id")) for k in _LIBRARY_KINDS if name == f"delete_{k}"), None))
    if name in ("get_beats",):
        ids = args.get("node_ids")
        return scene(ids[0]) if isinstance(ids, list) and len(ids) == 1 else None
    if name in _SCENE_WRITE or name in ("get_state", "get_events", "set_scene_events"):
        return scene(result.get("node_id") or args.get("node_id") or args.get("after_id"))
    if name in production_chapters.WRITE_TOOLS or name == "set_chapter_digest":
        return chapter(result.get("entity_id") or result.get("chapter_id") or args.get("chapter_id")) or scene(args.get("after_id"))
    if name == "read_library":
        return entry(args.get("kind"), args.get("id")) if args.get("kind") in ("character", "place") else None
    if name == "read_setting_document":
        return entry("setting_document", args.get("id"))
    for kind in _LIBRARY_KINDS:
        if name in (f"create_{kind}", f"update_{kind}"):
            return entry(kind, result.get("entity_id") or args.get("id"))
    return None


def recent_changes(store: Store) -> list[dict[str, Any]]:
    """いま開いているライブラリへの直近の変更(古い順)。"""
    root = store.root or ""
    return [_public(c) for c in _changes if c["root"] == root]


def _record(root: str, name: str, title: str | None, reason: str | None) -> None:
    _revision["story"] += 1
    if name in _LIBRARY_WRITE:
        _revision["library"] += 1
    _changes.append({"at": datetime.now(timezone.utc).isoformat(), "tool": name, "title": title or "", "reason": reason or "",
                     "root": root})


def setup() -> dict[str, Any]:
    """橋(mcp_bridge.py)をクライアントへ登録するときの書き方。sidecar を動かしている Python と同じものを使う。"""
    python = sys.executable
    script = str(Path(__file__).resolve().parent / "mcp_bridge.py")
    return {
        "command": python,
        "args": [script],
        # --scope user: どのフォルダで開いた Claude Code からも使える。既定(local)は、コマンドを実行したフォルダのプロジェクトにだけ
        # 登録され、別のフォルダで開くとツールが出ない。書き込み先はアプリで開いているライブラリで、フォルダとは関係がない
        "claude_code": f'claude mcp add --scope user story-graph -- "{python}" "{script}"',
        "json": json.dumps({"mcpServers": {"story-graph": {"command": python, "args": [script]}}}, ensure_ascii=False, indent=2),
    }


def library(store: Store) -> dict[str, Any]:
    """いま開いているライブラリ。結果に毎回添える(途中でライブラリを切り替えても、間違った作品に書いたと気付けるように)。"""
    root = store.root or ""
    return {"name": os.path.basename(os.path.normpath(root)) if root else "", "root": root}


# ---- 実行 ------------------------------------------------------------

def _scene(store: Store, node_id: Any) -> dict[str, Any]:
    node = store.get_node(node_id) if isinstance(node_id, str) else None
    if node is None:
        raise ValueError(f"対象シーンがありません: {node_id}")
    if node.get("kind") is not None:
        raise ValueError("はじまり・結末・章の境界にはイベントを書けません")
    return node


def _reason(args: dict[str, Any]) -> str:
    if not isinstance(args.get("reason"), str) or not args["reason"].strip():
        raise ValueError("変更理由(reason)が必要です")
    return args["reason"]


def _read(store: Store, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "read_library":
        return production_library.read(store, args)
    if name == "read_chapters":
        return production_chapters.read(store)
    if name == "get_events":
        node = _scene(store, args.get("node_id"))
        return {"node_id": node["id"], "title": node["title"], "events_status": node["events_status"],
                "events": [external_events.to_external(e) for e in node["events"]]}
    if name == "list_pending":
        plan = bulk_update.plan(store, include_branches=True)
        return {"events": plan["events"], "digests": plan["digests"],
                "note": "events は set_scene_events(または update_scene の events)で、digests は set_chapter_digest で書き直す"}
    result = chat_agent.dispatch_tool(store, name, args, store.canon_path(), "all")
    if isinstance(result, dict) and result.get("error"):
        raise ValueError(str(result["error"]))
    return result


async def _write(store: Store, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """書き込みを 1 つ確定する。(結果, 画面に出す名前)を返す。"""
    reason = _reason(args)
    if name == "set_scene_events":
        node = _scene(store, args.get("node_id"))
        converted, warnings = external_events.convert(store, args.get("events"), node["cast"])
        # 本文は変えないので、update_scene の経路(コピー上で検証してから確定)にイベントだけを渡す
        events = external_events.merge(node["events"], converted, SOURCE)
        await production_agent.apply_edit(store, "", "update_scene", {"node_id": node["id"], "beat": node["beat"], "reason": reason},
                                          infer=False, extract=False, continuity=False, events=events, source=SOURCE, allow_empty_beat=True)
        return ({"action": name, "node_id": node["id"], "title": node["title"], "events": len(events),
                 "events_status": store.get_node(node["id"])["events_status"],
                 **({"warnings": warnings} if warnings else {})}, node["title"])
    if name == "set_chapter_digest":
        group = store.get_group(args.get("chapter_id")) if isinstance(args.get("chapter_id"), str) else None
        if group is None:
            raise ValueError(f"指定した章がありません: {args.get('chapter_id')}")
        events = external_events.convert_digest(store, group, args.get("summaries"))
        events = external_events.inherit_ids(group.get("digest_events") or [], events)
        saved = store.save_group_digest(group["id"], events)
        return ({"action": name, "chapter_id": group["id"], "title": group["title"],
                 "summaries": len(events), "digest_stale": bool(saved["digest_stale"])}, group["title"])
    if name not in _SCENE_WRITE:
        # 資料庫・章。制作チャットと同じ検査と確定の経路
        result = await production_agent.apply_edit(store, "", name, args)
        return result, result.get("title")

    args = dict(args)
    warnings: list[str] = []
    events = None
    if name in ("insert_scene", "branch_scene"):
        for key in ("location", "elapsed_unit"):
            if key not in args:
                raise ValueError(f"{key} を指定してください(場所を引き継ぐなら location: null、経過を決められないなら elapsed_unit: \"unset\")")
    allow_empty_beat = False
    if name == "update_scene" and "beat" not in args:
        node = _scene(store, args.get("node_id"))
        args["beat"] = node["beat"]
        allow_empty_beat = True
    if "events" in args:
        if name not in ("insert_scene", "branch_scene", "update_scene"):
            raise ValueError("events は insert_scene / branch_scene / update_scene で指定できます")
        raw = args.pop("events")
        # cast は名前で来ることがある。検査の前に、いま決まっている登場人物で照らす
        if name == "update_scene":
            node = _scene(store, args.get("node_id"))
            cast, existing = args.get("cast", node["cast"]), node["events"]
        else:
            cast, existing = args.get("cast"), []
        converted, warnings = external_events.convert(store, raw, cast if isinstance(cast, list) else None)
        events = external_events.merge(existing, converted, SOURCE)
        problems = validation.payload_errors(events)
        if problems:
            raise ValueError("保存できないイベントがあります: " + " / ".join(problems))
    payload = await production_agent.apply_edit(store, "", name, args, infer=False, extract=False, continuity=False,
                                                events=events, source=SOURCE, allow_empty_beat=allow_empty_beat)
    result = {k: v for k, v in payload.items() if k not in ("scene", "previous_beat")}
    if name != "delete_scene":
        node = store.get_node(payload["node_id"])
        result["events_status"] = node["events_status"]
        if node["events_status"]:
            result["note"] = "イベントが本文に合っていません。set_scene_events で書いてください"
    if warnings:
        result["warnings"] = warnings
    return result, payload.get("title")


async def call(store: Store, name: str, args: Any, on_delete=None, expect_library: str | None = None) -> dict[str, Any]:
    """ツールを 1 つ実行する。失敗は例外にせず {"ok": False, "error": …} で返す(外部の LLM が読んで直せるように)。

    expect_library は、橋がライブラリで相手を固定しているとき(STORY_GRAPH_MCP_LIBRARY)のフォルダ。
    アプリが別のライブラリへ切り替わっていたら、読み書きの前に断る(mismatch=True。橋が相手を探し直す)。
    """
    info = library(store)
    root = info["root"]
    if expect_library and not same_folder(expect_library, root):
        return {"ok": False, "library": info, "mismatch": True,
                "error": f"アプリが開いているライブラリ「{info['name']}」は、固定したライブラリ({expect_library})ではありません。"
                         "アプリで固定したライブラリを開いてください"}
    if name not in READ_TOOLS and name not in WRITE_TOOLS:
        return {"ok": False, "library": info, "error": f"そのツールはありません: {name}"}
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return {"ok": False, "library": info, "error": "引数はオブジェクトで指定してください"}
    gate = production_agent.gate
    writing = name in WRITE_TOOLS
    if writing and gate.active:
        return {"ok": False, "library": info,
                "error": "アプリの制作チャットが作業中です。終わってから書き込んでください(読み取りはできます)"}
    if writing:
        gate.inflight += 1  # 制作の開始(gate.begin)は、進行中の書き込みが終わるのを待つ
    try:
        # 対象が 1 つに決まらない読み取り(全体の一覧・検索)では、前の対象を残したまま作業中の印だけ延ばす
        _touch(root, name, _target(store, name, args), keep=not writing)
        if not writing:
            return {"ok": True, "library": info, "result": _read(store, name, args)}
        async with _write_lock:
            if gate.active:
                raise ValueError("アプリの制作チャットが作業中です。終わってから書き込んでください(読み取りはできます)")
            if (store.root or "") != root:
                raise ValueError("アプリのライブラリが切り替わりました。書き込んでいません。読み直してから、もう一度呼んでください")
            await snapshots.auto(store, SNAPSHOT_LABEL, SNAPSHOT_INTERVAL_SEC)
            if gate.active:
                raise ValueError("アプリの制作チャットが作業を始めました。終わってから書き込んでください")
            if (store.root or "") != root:
                # スナップショットを待つ間に切り替わった。保存したのも、結果に添える名前も前のライブラリなので書かない
                raise ValueError("アプリのライブラリが切り替わりました。書き込んでいません。読み直してから、もう一度呼んでください")
            result, title = await _write(store, name, args)
            _record(root, name, title, args.get("reason"))
            _touch(root, name, _target(store, name, args, result))  # 新しく作ったものは、結果の ID で指し直す。削除したら対象なし
            if on_delete is not None and (name == "delete_scene" or name in _LIBRARY_WRITE):
                on_delete()
            return {"ok": True, "library": info, "result": result}
    except (ValueError, KeyError, RuntimeError, TypeError) as error:
        store.rollback_quietly()
        message = str(error) if not isinstance(error, KeyError) else f"対象がありません: {error.args[0] if error.args else ''}"
        return {"ok": False, "library": info, "error": message}
    finally:
        if writing:
            gate.inflight -= 1
