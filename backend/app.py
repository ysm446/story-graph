"""story-graph FastAPI sidecar。

起動: .venv/Scripts/python.exe -m uvicorn app:app --host 127.0.0.1 --port 8765
      (cwd = backend/)

エンドポイントはすべて async def にしてイベントループ上で直列実行する。
ローカル単一ユーザー前提なので、これで SQLite への書き込み競合を避ける。
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import uuid
import zipfile
from collections.abc import AsyncIterator, Coroutine, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, FiniteFloat
from starlette.exceptions import HTTPException as StarletteHTTPException

import app_settings
import auto_images
import backup
import bulk_update
import character_card
import chat_agent
import chat_rules
import comfy
import comfy_installer
import comfy_manager
import db
import embed
import external_tools
import generation
import gguf_info
import image_gen
import llama_installer
import llama_manager
import llm
import node_clipboard
import node_operations
import production_agent
import production_suggest
import production_undo
import rendering
import setting_documents
import snapshots
import story_clock
import system_info
import tts
import tts_installer
import tts_manager
import tts_models
import validation
import voice
from comfy_manager import ComfyManager
from llama_manager import LlamaManager, resolve_model_path
from store import Store
from tts_manager import TtsManager

# 相手は Electron レンダラ(dev は http://localhost:<port>、本番は file:// で Origin が
# "null")だけ。"*" だとブラウザで開いた任意のサイトからインストーラや設定を
# 叩けてしまうので、それ以外の Origin にはプリフライトを通さない
ALLOWED_ORIGINS = r"^(null|file://.*|https?://(localhost|127\.0\.0\.1)(:\d+)?)$"

app = FastAPI(title="story-graph backend")
app.add_middleware(production_agent.ProductionMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 起動時のライブラリ解決: STORY_GRAPH_LIBRARY(ルートフォルダ) >
# STORY_GRAPH_DB(DB ファイル直指定。テスト用) > リポジトリ内 data/
_library_root = os.environ.get("STORY_GRAPH_LIBRARY")
_db_path = os.environ.get("STORY_GRAPH_DB")
if _library_root:
    store = Store(db.connect(Path(_library_root) / "story-graph.db"), root=_library_root)
else:
    store = Store(db.connect(_db_path), root=str(db.DEFAULT_DB_PATH.parent))
llama = LlamaManager()
comfy_mgr = ComfyManager()
tts_mgr = TtsManager()


# create_task の戻りは握っておく(イベントループはタスクを弱参照しか持たず、
# 参照ゼロのタスクは GC で途中終了することがある)
_bg_tasks: set[asyncio.Task] = set()


def _spawn_bg(coro) -> None:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


async def _until_disconnect(request: Request, work: Coroutine[Any, Any, Any]) -> Any:
    """work の結果を返す。待つ間に画面側が取り消したら(接続が切れたら)work も取り消す。

    ふつうの POST は接続が切れてもハンドラが最後まで走るので、画像生成のような長い処理はこれで包む。"""
    task = asyncio.ensure_future(work)

    async def watch() -> None:
        while not await request.is_disconnected():
            await asyncio.sleep(0.5)

    watcher = asyncio.create_task(watch())
    try:
        await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            raise HTTPException(499, "取り消されました")
        return task.result()
    finally:
        watcher.cancel()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


# 読み上げ音声の掃除(docs/design/voice.md §6)。清書の保存・台本や声の設定の変更・シーンの削除の
# たびに呼ばれるので、数秒まとめてから 1 回だけ走らせる
AUDIO_GC_DELAY_SEC = 3.0
_audio_gc_pending = False


def _schedule_audio_gc(delay: float = AUDIO_GC_DELAY_SEC) -> None:
    global _audio_gc_pending
    if _audio_gc_pending:
        return
    _audio_gc_pending = True

    async def run() -> None:
        global _audio_gc_pending
        await asyncio.sleep(delay)
        _audio_gc_pending = False
        await _gc_audio_now()

    _spawn_bg(run())


def _prune_renders() -> None:
    """ライブラリを開いたときに、上限を超えて溜まった古い清書を整理する。失敗しても開くのは止めない。"""
    try:
        removed = store.prune_renders()
        if removed:
            print(f"[renders] 古い清書を {removed} 件整理しました")
    except Exception as e:  # noqa: BLE001
        print(f"[renders] 古い清書の整理に失敗: {e}")


def _voice_housekeeping() -> None:
    """ライブラリを開いたときの声まわりの片付け。Step 1 の語り手の設定キーを声に移し、
    どの声からも参照されない参照音声(assets/voices)を消す。失敗しても開くのは止めない。"""
    try:
        if voice.migrate_legacy_narrator(store):
            print("[voice] 語り手の設定を「語り手」の声に移しました")
        removed = store.gc_voices()
        if removed:
            print(f"[voice] 使われていない参照音声を {removed} 件削除しました")
    except Exception as e:  # noqa: BLE001
        print(f"[voice] 片付けに失敗: {e}")


async def _gc_audio_now() -> int:
    """いま読むと使う音声以外を assets/audio から消す。声の設定が壊れているときは何も消さない
    (「使う音声」が割り出せないのに消すと、全部消えてしまうため)。"""
    audio = store.audio_dir()
    # 音声が 1 つも無ければ消すものも無い(「使う音声」を割り出すのは、清書が多いと数百 ms かかる)
    if audio is None or not any(Path(audio).glob("*")):
        return 0
    try:
        keep = voice.expected_audio(store, store.get_settings())
    except Exception as e:  # noqa: BLE001 — 掃除の失敗で本来の操作を止めない
        print(f"[audio] 掃除を見送りました: {e}")
        return 0
    removed = await asyncio.to_thread(voice.sweep_audio, Path(audio), keep)
    if removed:
        print(f"[audio] 使われなくなった読み上げ音声を {removed} 件削除しました")
    return removed


# 書き込みメソッドの途中で例外が出ると、共有コネクションに半端な変更が残り、
# 次のリクエストの commit で意図せず確定してしまう。エラー応答時は必ず捨てる。
@app.exception_handler(StarletteHTTPException)
async def _http_error_rollback(request: Request, exc: StarletteHTTPException):
    store.rollback_quietly()
    return await http_exception_handler(request, exc)


@app.exception_handler(Exception)
async def _unhandled_error_rollback(request: Request, exc: Exception):
    store.rollback_quietly()
    # この応答は CORSMiddleware の外側で作られ、許可のヘッダーが付かない。付けないと、画面には
    # 理由の代わりに「Failed to fetch」だけが届く
    origin = request.headers.get("origin", "")
    headers = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"} if re.fullmatch(ALLOWED_ORIGINS, origin) else None
    return JSONResponse(status_code=500, content={"detail": f"{type(exc).__name__}: {exc}"}, headers=headers)


# store の例外を API の応答に変える: KeyError → 404、ValueError → 400。
# 404 の本文は message を渡せばそれ、無ければ例外の文言のまま
@contextmanager
def _not_found(message: str | None = None) -> Iterator[None]:
    try:
        yield
    except KeyError as e:
        raise HTTPException(404, message or str(e))


@contextmanager
def _bad_request() -> Iterator[None]:
    try:
        yield
    except ValueError as e:
        raise HTTPException(400, str(e))


@contextmanager
def _http_errors(not_found: str | None = None) -> Iterator[None]:
    with _not_found(not_found), _bad_request():
        yield


@app.on_event("startup")
async def _startup() -> None:
    # 埋め込みモデル(約 1.2GB)。設定「起動時に Embedding を読み込む」(既定オン)なら、裏で読み込み
    # 始める(起動は待たせない)。オフなら最初の記憶検索のときに embed.available() が読み込み、
    # それまでは FTS だけで検索する。アプリから起動したときだけ行う: テストや検証スクリプトが
    # バックエンドを単体で起こすたびに読み込まないよう、アプリの設定が有効なときに限る
    try:
        if app_settings.enabled() and store.get_settings().get("embedding_load_on_startup") != "0":
            embed.preload()
    except Exception as e:  # 読み込みの開始に失敗しても起動を止めない
        print(f"[embed] 起動時の読み込みを始められませんでした: {e}")

    try:
        # 削除・インストール失敗の残骸(.removing-* / .installing-*)を回収する
        asyncio.get_event_loop().run_in_executor(None, llama_installer.cleanup_leftovers)
    except Exception as e:  # 回収の失敗で起動を止めない
        print(f"[llama] 残骸の回収に失敗: {e}")
    try:
        removed = store.gc_assets()
        if removed:
            print(f"[assets] 未参照ファイルを {removed} 件削除しました")
    except Exception as e:  # GC の失敗で起動を止めない
        print(f"[assets] GC に失敗: {e}")
    _prune_renders()
    _voice_housekeeping()
    _schedule_audio_gc()
    _spawn_bg(_deferred_auto_backup())


@app.on_event("shutdown")
def _shutdown() -> None:
    llama.stop()
    comfy_mgr.stop()
    tts_mgr.stop()


# ---- schemas --------------------------------------------------------

class CharacterIn(BaseModel):
    name: str
    profile: str | None = None
    appearance: str | None = None
    voice: str | None = None
    color: str | None = None


class CharacterPatch(BaseModel):
    name: str | None = None
    profile: str | None = None
    appearance: str | None = None
    voice: str | None = None
    color: str | None = None
    graph_x: float | None = None
    graph_y: float | None = None
    portrait_path: str | None = None
    portrait_source_path: str | None = None
    portrait_crop: str | None = None
    ref_image_path: str | None = None
    ref_image_prompt: str | None = None
    ref_image_instructions: str | None = None
    ref_image_seed: int | None = None
    voice_profile_id: str | None = None  # 読み上げの声(null で外す = 語り手の声で読む)
    reading: str | None = None  # 名前の読み(ひらがな。読み上げで名前を置き換える)


class PlaceIn(BaseModel):
    name: str
    description: str | None = None
    atmosphere: str | None = None
    color: str | None = None


class PlacePatch(BaseModel):
    name: str | None = None
    description: str | None = None
    atmosphere: str | None = None
    color: str | None = None
    image_path: str | None = None
    reading: str | None = None  # 名前の読み(ひらがな。読み上げで名前を置き換える)


class EventIn(BaseModel):
    # id は既存イベントの編集時に引き継ぐ(無ければ新規発行)。ID を保つことで
    # memory_compress.replaces や関係の reasons のイベント参照が編集で壊れない
    id: str | None = None
    type: str
    payload: dict[str, Any]
    source: str = "user"


ElapsedUnit = Literal["immediate", "same_day", "hour", "day", "week", "month", "year"]


class NodeIn(BaseModel):
    title: str | None = None
    beat: str
    emotional_core: str | None = None
    cast: list[str] = Field(default_factory=list)
    location: str | None = None
    # 前のシーンからの経過(story_clock.py)。None = 未設定
    elapsed_unit: ElapsedUnit | None = None
    elapsed_count: int | None = Field(default=None, ge=1, le=story_clock.MAX_COUNT)
    parent_id: str | None = None
    draft: bool = False  # True で常に draft ブランチとして挿入(提案カード用)
    detached: bool = False  # True でどこにも繋がない独立シーン(島の起点)
    events: list[EventIn] = Field(default_factory=list)


class NodePatch(BaseModel):
    title: str | None = None
    beat: str | None = None
    emotional_core: str | None = None
    cast: list[str] | None = None
    location: str | None = None
    elapsed_unit: ElapsedUnit | None = None
    elapsed_count: int | None = Field(default=None, ge=1, le=story_clock.MAX_COUNT)
    status: str | None = None


class EventsPut(BaseModel):
    events: list[EventIn]


class SettingsPut(BaseModel):
    values: dict[str, str]


# ---- health / library ----------------------------------------------

@app.get("/health")
async def health() -> dict[str, str]:
    # library は、外部の LLM の橋(mcp_bridge.py)が繋ぐ相手を見分けるのに使う(検証用の隔離 sidecar と取り違えない)
    return {"status": "ok", "service": "story-graph", "library": store.root or ""}


class LibrarySwitchIn(BaseModel):
    root: str


@app.get("/library")
async def get_library() -> dict[str, Any]:
    return {"root": store.root}


@app.post("/library/switch")
async def switch_library(body: LibrarySwitchIn) -> dict[str, Any]:
    try:
        store.switch_library(body.root)
    except (OSError, sqlite3.DatabaseError) as e:  # DB でないファイルは DatabaseError
        raise HTTPException(400, f"ライブラリを開けません: {e}")
    try:
        store.gc_assets()
    except Exception as e:  # GC の失敗で切替を止めない
        print(f"[assets] GC に失敗: {e}")
    _prune_renders()
    _voice_housekeeping()
    _schedule_audio_gc()
    _spawn_bg(_auto_backup_quietly())  # 開いたライブラリの日次チェック
    return {"root": store.root}


# ---- characters -----------------------------------------------------

def _node_or_404(node_id: str) -> dict[str, Any]:
    node = store.get_node(node_id)
    if node is None:
        raise HTTPException(404, "node not found")
    return node


def _character_or_404(char_id: str) -> dict[str, Any]:
    char = store.get_character(char_id)
    if char is None:
        raise HTTPException(404, "character not found")
    return char


def _place_or_404(place_id: str) -> dict[str, Any]:
    place = store.get_place(place_id)
    if place is None:
        raise HTTPException(404, "place not found")
    return place


def _assets_dir() -> str:
    assets = store.assets_dir()
    if assets is None:
        raise HTTPException(500, "ライブラリが未設定です")
    return assets


@app.get("/characters")
async def list_characters() -> list[dict[str, Any]]:
    return store.list_characters()


@app.post("/characters")
async def create_character(body: CharacterIn) -> dict[str, Any]:
    return store.create_character(body.model_dump())


@app.get("/characters/{char_id}")
async def get_character(char_id: str) -> dict[str, Any]:
    char = _character_or_404(char_id)
    return char


@app.patch("/characters/{char_id}")
async def update_character(char_id: str, body: CharacterPatch) -> dict[str, Any]:
    patch = body.model_dump(exclude_unset=True)
    if patch.get("voice_profile_id") and store.get_voice_profile(patch["voice_profile_id"]) is None:
        raise HTTPException(400, "voice profile not found")
    char = store.update_character(char_id, patch)
    if char is None:
        raise HTTPException(404, "character not found")
    if {"voice_profile_id", "reading", "name"} & patch.keys():
        _schedule_audio_gc()  # 前の声・読みで作った音声は使われなくなる
    return char


@app.delete("/characters/{char_id}")
async def delete_character(char_id: str) -> dict[str, str]:
    store.delete_character(char_id)
    return {"status": "deleted"}


# ---- キャラクターカードの書き出し(docs/design/character-card.md) ----

class CardExportIn(BaseModel):
    anchor: str | None = None  # None = 正史の末尾(キャラ会話の既定と同じ)
    path: str
    label: str | None = None


def _build_card(char_id: str, anchor: str | None, label: str | None) -> character_card.CardBuild:
    if not store.root:
        raise HTTPException(400, "ライブラリが未設定のため書き出せません")
    try:
        return character_card.build_card(store, char_id, anchor, label)
    except KeyError as e:
        raise HTTPException(404, str(e.args[0]))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/characters/{char_id}/card/preview")
async def character_card_preview(char_id: str, anchor: str | None = None) -> dict[str, Any]:
    """確認ダイアログ用。既定のラベルとファイル名、入るものの件数、注意書きを返す(何も書かない)。"""
    return _build_card(char_id, anchor, None).summary()


@app.post("/characters/{char_id}/card/export")
async def character_card_export(char_id: str, body: CardExportIn) -> dict[str, Any]:
    """カードを zip に書き出す。中身はループ上で作り、zip はスレッドで書く。"""
    build = _build_card(char_id, body.anchor, body.label)
    try:
        written = await asyncio.to_thread(character_card.write_zip, body.path, build.card, build.files)
    except OSError as e:
        raise HTTPException(400, f"書き出せません: {e}")
    return {**written, **build.summary()}


# ---- places ---------------------------------------------------------

@app.get("/places")
async def list_places() -> list[dict[str, Any]]:
    return store.list_places()


@app.post("/places")
async def create_place(body: PlaceIn) -> dict[str, Any]:
    return store.create_place(body.model_dump())


@app.get("/places/{place_id}")
async def get_place(place_id: str) -> dict[str, Any]:
    place = _place_or_404(place_id)
    return place


@app.patch("/places/{place_id}")
async def update_place(place_id: str, body: PlacePatch) -> dict[str, Any]:
    patch = body.model_dump(exclude_unset=True)
    place = store.update_place(place_id, patch)
    if place is None:
        raise HTTPException(404, "place not found")
    if {"reading", "name"} & patch.keys():
        _schedule_audio_gc()  # 前の読みで作った音声は使われなくなる
    return place


@app.delete("/places/{place_id}")
async def delete_place(place_id: str) -> dict[str, str]:
    store.delete_place(place_id)
    return {"status": "deleted"}


# ---- 設定資料 -------------------------------------------------------

@app.get("/setting-documents")
async def list_setting_documents() -> list[dict[str, Any]]:
    return store.list_setting_documents()


# HTTP経由の手動編集は制作実行中にロックする。


@app.post("/setting-documents")
async def create_setting_document(body: setting_documents.DocumentInput) -> dict[str, Any]:
    if production_agent.gate.active:
        raise HTTPException(409, "制作を停止してから設定資料を編集してください")
    with _bad_request():
        return store.save_setting_document(body.model_dump())


@app.put("/setting-documents/{document_id}")
async def update_setting_document(document_id: str, body: setting_documents.DocumentUpdate) -> dict[str, Any]:
    if production_agent.gate.active:
        raise HTTPException(409, "制作を停止してから設定資料を編集してください")
    try:
        return store.save_setting_document(body.model_dump(exclude={"revision"}), document_id, body.revision)
    except KeyError as error:
        raise HTTPException(404, "設定資料が見つかりません") from error
    except setting_documents.RevisionConflict as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@app.delete("/setting-documents/{document_id}")
async def delete_setting_document(document_id: str, revision: int) -> dict[str, str]:
    if production_agent.gate.active:
        raise HTTPException(409, "制作を停止してから設定資料を編集してください")
    try:
        store.delete_setting_document(document_id, revision)
    except KeyError as error:
        raise HTTPException(404, "設定資料が見つかりません") from error
    except setting_documents.RevisionConflict as error:
        raise HTTPException(409, str(error)) from error
    return {"status": "deleted"}

# ---- timeline / nodes ----------------------------------------------

@app.get("/graph")
async def graph() -> dict[str, Any]:
    return store.graph()


def _default_anchor(anchor: str | None) -> str | None:
    """指定が無ければ正史の末尾(正史が空なら None)。"""
    if anchor is not None:
        return anchor
    canon = store.canon_path()
    return canon[-1] if canon else None


async def _read_upload(file: UploadFile, limit: int, refusal: str) -> bytearray:
    """アップロードを 1MB ずつ読み、limit を超えたら 400 で断る。"""
    data = bytearray()
    while chunk := await file.read(1 << 20):
        data.extend(chunk)
        if len(data) > limit:
            raise HTTPException(400, f"{limit // (1024 * 1024)}MB を超える{refusal}")
    return data


@app.post("/nodes")
async def create_node(body: NodeIn) -> dict[str, Any]:
    data = body.model_dump(exclude={"events", "parent_id", "draft", "detached"})
    events = [e.model_dump() for e in body.events]
    try:
        node = store.append_node(
            data, events, parent_id=body.parent_id, force_draft=body.draft, detached=body.detached
        )
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:  # 結末の先につなぐ等(store が拒否する)
        raise HTTPException(400, str(e))
    node["validation"] = store.validate(node["id"])
    return node


@app.post("/nodes/{node_id}/insert_after")
async def insert_node_after(node_id: str, body: NodeIn) -> dict[str, Any]:
    """node_id とその後続シーンの間に新しいシーンを割り込ませる。"""
    data = body.model_dump(exclude={"events", "parent_id", "draft"})
    events = [e.model_dump() for e in body.events]
    try:
        node = node_operations.insert(store, node_id, data, events)
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:  # 結末の先につなぐ等(store が拒否する)
        raise HTTPException(400, str(e))
    return node  # validation は node_operations.insert が付けている


@app.post("/nodes/{node_id}/make_canon")
async def make_canon(node_id: str) -> dict[str, Any]:
    """このノードを通る道を正史にする(先の結末をアクティブに。無ければ作る)。"""
    await snapshots.auto(store, "正史切替の前", 0)
    with _http_errors("node not found"):
        store.make_canon(node_id)
    return {"canon_path": store.canon_path()}


class EndingIn(BaseModel):
    title: str | None = None
    activate: bool = True


@app.post("/nodes/{node_id}/ending")
async def create_ending(node_id: str, body: EndingIn) -> dict[str, Any]:
    """このシーンの先に新しい結末を作る(docs/design/endings.md)。"""
    with _http_errors("node not found"):
        return store.create_ending(node_id, body.title, body.activate)


@app.post("/endings")
async def create_floating_ending(body: EndingIn) -> dict[str, Any]:
    """どこにも繋がない結末を作る(あとでシーンからドラッグしてつなぐ)。"""
    return store.create_ending(None, body.title, activate=False)


class AttachIn(BaseModel):
    parent_id: str
    child_id: str
    canon: bool = False  # 既定は draft で繋ぐ(正史にするのは make_canon)
    # True で「つなぎ替え」: 繋ぎ先に既に親がいれば、その親エッジを切ってから繋ぐ
    replace_parent: bool = False


@app.post("/nodes/{node_id}/detach")
async def detach_node(node_id: str) -> dict[str, Any]:
    """親エッジを切って、このシーン以下を独立した島にする。"""
    await snapshots.auto(store, "つなぎ替えの前", 60)
    with _http_errors("node not found"):
        detached = store.detach_node(node_id)
    return {"detached": detached, "canon_path": store.canon_path()}


@app.post("/nodes/{node_id}/normalize_chain")
async def normalize_chain(node_id: str) -> dict[str, Any]:
    """このシーン以下の char_introduce の重複を掃除し、検証結果を返す(LLM 不要)。"""
    with _not_found("node not found"):
        return store.normalize_chain(node_id)


@app.post("/edges")
async def create_edge(body: AttachIn) -> dict[str, Any]:
    """シーンを他のシーンの子として繋ぐ(replace_parent=True で既存の親から繋ぎ替え)。"""
    await snapshots.auto(store, "つなぎ替えの前", 60)
    with _http_errors("node not found"):
        store.attach_node(body.parent_id, body.child_id, body.canon, body.replace_parent)
    return {"canon_path": store.canon_path()}


# ---- 章グループ(docs/design/chapters.md) ---------------------------


class GroupCreateIn(BaseModel):
    title: str
    node_ids: list[str]


class GroupPatch(BaseModel):
    title: str | None = None
    color: str | None = None
    # 章カードの表紙にするシーン(null = 自動。章内で最初に挿絵があるシーンを使う)
    cover_node_id: str | None = None


@app.get("/groups")
async def list_groups() -> list[dict[str, Any]]:
    return store.list_groups()


@app.post("/groups")
async def create_group(body: GroupCreateIn) -> dict[str, Any]:
    """正史パス上の連続区間を章にする。"""
    with _bad_request():
        return store.create_group(body.title, body.node_ids)


@app.patch("/groups/{group_id}")
async def update_group(group_id: str, body: GroupPatch) -> dict[str, Any]:
    with _bad_request():
        group = store.update_group(group_id, body.model_dump(exclude_unset=True))
    if group is None:
        raise HTTPException(404, "group not found")
    return group


class GroupDuplicateIn(BaseModel):
    title: str
    # 複製した章カードの位置(null = 導出位置)
    x: FiniteFloat | None = None
    y: FiniteFloat | None = None


@app.post("/groups/{group_id}/duplicate")
async def duplicate_group(group_id: str, body: GroupDuplicateIn) -> dict[str, Any]:
    """章を複製する。元の章と同じ親から生える別の章になり、後ろの章にはつながない。"""
    await snapshots.auto(store, "章の複製の前", 30)
    with _http_errors("group not found"):
        return node_clipboard.duplicate_group(store, group_id, body.title, body.x, body.y)


@app.delete("/groups/{group_id}")
async def delete_group(group_id: str) -> dict[str, str]:
    """章を解除する(シーンはそのまま残る)。"""
    store.delete_group(group_id)
    return {"status": "deleted"}


class GroupMoveIn(BaseModel):
    after: str | None = None  # None = 先頭(「はじまり」の直後)へ


@app.post("/groups/{group_id}/move")
async def move_group(group_id: str, body: GroupMoveIn) -> list[dict[str, Any]]:
    """章を別の章の後ろへつなぎ替える(並べ替え)。"""
    await snapshots.auto(store, "章の並べ替えの前", 60)
    with _http_errors("group not found"):
        return store.move_group(group_id, body.after)


class DigestIn(BaseModel):
    events: list[EventIn]


@app.get("/groups/{group_id}/digest")
async def get_group_digest(group_id: str) -> dict[str, Any]:
    """章のまとめ(digest)。無ければ digest_events は null。"""
    group = store.get_group(group_id)
    if group is None:
        raise HTTPException(404, "group not found")
    return {"digest_events": group["digest_events"], "digest_stale": group["digest_stale"]}


@app.post("/groups/{group_id}/digest/generate")
async def generate_group_digest(group_id: str, request: Request, snapshot: bool = True) -> dict[str, Any]:
    """LLM で章のまとめを生成してそのまま保存する(内容は後から編集できる)。

    snapshot=false は「まとめて更新」用(始めるときに 1 回保存済み。章ごとに自動保存を積むと、
    件数の上限で古い自動保存が押し出される)。
    """
    if snapshot:
        await snapshots.auto(store, "章のまとめ更新の前", 60)
    try:
        base_url = await llama.ensure_running(store.get_settings())
        return await _until_disconnect(request, generation.generate_group_digest(store, base_url, group_id))
    except KeyError:
        raise HTTPException(404, "group not found")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(500, str(e))


@app.put("/groups/{group_id}/digest")
async def put_group_digest(group_id: str, body: DigestIn) -> dict[str, Any]:
    """手直ししたまとめを保存する。内容が変わったときだけ下流(次章側)へ波及する。"""
    await snapshots.auto(store, "章のまとめ更新の前", 60)
    with _http_errors("group not found"):
        return store.save_group_digest(
            group_id, [e.model_dump(exclude={"source"}) for e in body.events]
        )


@app.delete("/groups/{group_id}/digest")
async def delete_group_digest(group_id: str) -> dict[str, Any]:
    """まとめを削除する(章は残る。下流は生の状態に戻る)。"""
    await snapshots.auto(store, "章のまとめ更新の前", 60)
    with _not_found("group not found"):
        return store.delete_group_digest(group_id)


@app.post("/groups/{group_id}/route/{node_id}")
async def set_group_route(group_id: str, node_id: str) -> dict[str, Any]:
    """章の読む道を、このシーンを通る道にする(出口をその枝の端へ繋ぎ替える)。"""
    await snapshots.auto(store, "章の道の差し替えの前", 60)
    with _http_errors():
        group = store.set_group_route(group_id, node_id)
    return {"group": group, "groups": store.list_groups()}


@app.post("/groups/{group_id}/nodes/{node_id}")
async def add_node_to_group(group_id: str, node_id: str) -> dict[str, Any]:
    """シーンを章に入れる(章の端に隣接しているときだけ。後続の一続きも一緒に)。"""
    with _http_errors():
        group = store.add_node_to_group(group_id, node_id)
    return {"group": group, "groups": store.list_groups()}


@app.delete("/groups/{group_id}/nodes/{node_id}")
async def remove_node_from_group(group_id: str, node_id: str) -> dict[str, Any]:
    """シーンを章から外す(端のシーンのみ)。"""
    with _http_errors("node not found"):
        store.remove_node_from_group(node_id)
    return {"groups": store.list_groups()}


@app.get("/nodes/{node_id}")
async def get_node(node_id: str) -> dict[str, Any]:
    node = _node_or_404(node_id)
    return node


@app.patch("/nodes/{node_id}")
async def update_node(node_id: str, body: NodePatch) -> dict[str, Any]:
    await snapshots.auto(store, "シーン編集の前", 600)
    with _not_found("node not found"):
        node = node_operations.update(store, node_id, body.model_dump(exclude_unset=True))
    return node


@app.delete("/nodes/{node_id}")
async def delete_node(node_id: str) -> dict[str, str]:
    await snapshots.auto(store, "シーン削除の前", 30)
    with _http_errors("node not found"):
        node_operations.delete(store, node_id)
    _schedule_audio_gc()
    return {"status": "deleted"}


class DeleteSelectionIn(BaseModel):
    node_ids: list[str] = []
    group_ids: list[str] = []


@app.post("/nodes/paste")
async def paste_nodes(body: node_clipboard.PasteIn) -> dict[str, Any]:
    await snapshots.auto(store, "シーン貼り付けの前", 30)
    with _http_errors():
        return node_clipboard.paste(store, body)


@app.post("/nodes/delete-selection")
async def delete_selection(body: DeleteSelectionIn) -> dict[str, Any]:
    await snapshots.auto(store, "選択したシーン・章の削除の前", 30)
    with _http_errors():
        result = node_operations.delete_many(store, body.node_ids, body.group_ids)
    _schedule_audio_gc()
    return result


class PositionIn(BaseModel):
    x: float
    y: float


class NodePositionIn(BaseModel):
    id: str
    x: float
    y: float


class PositionsIn(BaseModel):
    positions: list[NodePositionIn]


class NodeImageIn(BaseModel):
    image_path: str | None = None


class NodeThumbIn(BaseModel):
    thumb_path: str | None = None


class NodeTargetCharsIn(BaseModel):
    # このシーンだけの目安の字数。None / 0 で共通の設定(reader_target_chars)に従う
    target_chars: int | None = None


# ---- 画像/動画アセット(装飾専用。LLM には渡さない) ------------------

ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
ALLOWED_VIDEO_EXTS = {".mp4", ".webm"}
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_VIDEO_BYTES = 100 * 1024 * 1024


@app.post("/assets/upload")
async def upload_asset(file: UploadFile) -> dict[str, str]:
    assets = _assets_dir()
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS | ALLOWED_VIDEO_EXTS:
        raise HTTPException(400, f"対応していない形式です: {ext}(画像: png/jpg/gif/webp、動画: mp4/webm)")
    name = f"{uuid.uuid4().hex[:12]}{ext}"
    limit = MAX_VIDEO_BYTES if ext in ALLOWED_VIDEO_EXTS else MAX_IMAGE_BYTES
    data = await _read_upload(file, limit, "ファイルはアップロードできません")
    # 大きい動画の書き込みでイベントループを塞がないようスレッドに逃がす
    await asyncio.to_thread((Path(assets) / name).write_bytes, bytes(data))
    return {"path": name}


@app.get("/assets/{filename}")
async def get_asset(filename: str) -> FileResponse:
    assets = store.assets_dir()
    if assets is None:
        raise HTTPException(404, "not found")
    safe_name = Path(filename).name  # パストラバーサル防止
    path = Path(assets) / safe_name
    if not path.exists():
        raise HTTPException(404, "not found")
    # <img> の要求は Origin を送らないので CORS ミドルウェアがヘッダを付けず、その応答が
    # ブラウザにキャッシュされると、後から canvas 用に crossOrigin / fetch で読み直したとき
    # CORS 検査に落ちる(切り抜きモーダル)。同じ URL の応答は常に許可ヘッダ付きにしておく
    # ファイル名は保存のたびに新しく振る(uuid)ので、同じ URL の中身は変わらない。期限を付けないと、
    # 画面を開き直すたびにカード・アイコンの画像を 1 枚ずつ問い合わせ直す
    return FileResponse(str(path), headers={
        "Access-Control-Allow-Origin": "*",
        "Cache-Control": "private, max-age=31536000, immutable",
    })


@app.post("/nodes/{node_id}/image")
async def set_node_image(node_id: str, body: NodeImageIn) -> dict[str, str]:
    _node_or_404(node_id)
    store.set_node_image(node_id, body.image_path)
    return {"status": "ok"}


@app.post("/nodes/{node_id}/thumb")
async def set_node_thumb(node_id: str, body: NodeThumbIn) -> dict[str, str]:
    _node_or_404(node_id)
    store.set_node_thumb(node_id, body.thumb_path)
    return {"status": "ok"}


# ---- 挿絵・参照画像のストック(docs/design/image-gen.md §7) ----


class MediaIn(BaseModel):
    owner_type: str  # 'node' | 'character' | 'place'
    owner_id: str
    path: str  # /assets/upload または generate の戻り値
    select: bool = True  # 足した画像をそのまま現在の画像にする(ドロップ / ファイル選択の既定)
    # 生成物のとき: 生成に使ったセット(generate の戻り値をそのまま渡す)。手持ちの画像は全部 None
    prompt: str | None = None
    instructions: str | None = None
    seed: int | None = None
    ref_chars: list[str] | None = None
    workflow: str | None = None  # 生成に使ったワークフローの組(variants.json の id)
    source_path: str | None = None  # 加工した画像の元の画像(加工の戻り値をそのまま渡す)


def _check_media_owner(owner_type: str, owner_id: str) -> None:
    if owner_type == "node":
        _node_or_404(owner_id)
    elif owner_type == "character":
        _character_or_404(owner_id)
    elif owner_type == "place":
        _place_or_404(owner_id)
    else:
        raise HTTPException(400, f"unknown owner_type: {owner_type}")


class MediaReuseIn(BaseModel):
    owner_type: str  # 写し先(いまストックを開いている持ち主)
    owner_id: str
    select: bool = True


# 持ち主ごとに使える形式(MediaPicker に渡す accept と同じ)。参照画像は ComfyUI の編集モデルへ渡すので
# 静止画だけ(gif も外す)、場所の画像は動画を使わない
MEDIA_OWNER_EXTS = {
    "node": ALLOWED_IMAGE_EXTS | ALLOWED_VIDEO_EXTS,
    "character": {".png", ".jpg", ".jpeg", ".webp"},
    "place": ALLOWED_IMAGE_EXTS,
}


@app.get("/media")
async def list_all_media() -> dict[str, Any]:
    """作品全体のストック(新しい順)。持ち主の名前と、持ち主の選択中かどうかを添える。"""
    return {"items": store.list_all_media()}


@app.post("/media/{media_id}/reuse")
async def reuse_media(media_id: str, body: MediaReuseIn) -> dict[str, Any]:
    """ほかの持ち主のストックの 1 枚を、この持ち主のストックへ写す(ファイルは共有)。"""
    _check_media_owner(body.owner_type, body.owner_id)
    src = store.get_media(media_id)
    if src is None:
        raise HTTPException(404, "media not found")
    if Path(src["path"]).suffix.lower() not in MEDIA_OWNER_EXTS[body.owner_type]:
        raise HTTPException(400, "この形式の画像はここでは使えません")
    m = store.reuse_media(media_id, body.owner_type, body.owner_id)
    if body.select:
        store.select_media(m["id"])
    return m


class MediaFileIn(BaseModel):
    path: str  # assets/images 内のファイル名


@app.post("/media/files/delete")
async def delete_media_file(body: MediaFileIn) -> dict[str, int]:
    """ファイルを作品全体のストックから外す。使っている持ち主があれば画像を外してから消す(メディアページ)。"""
    return store.delete_media_file(body.path)


@app.post("/media/unused/delete")
async def delete_unused_media() -> dict[str, int]:
    """どの持ち主も選んでいないファイルを、作品全体のストックからまとめて外す。"""
    return {"deleted": store.delete_unused_media()}


@app.get("/media/{owner_type}/{owner_id}")
async def list_media(owner_type: str, owner_id: str) -> dict[str, Any]:
    """持ち主のストック(新しい順)と、いま選択中のファイル名。"""
    _check_media_owner(owner_type, owner_id)
    return {"items": store.list_media(owner_type, owner_id), "selected": store._selected_media_path(owner_type, owner_id)}


@app.post("/media")
async def add_media(body: MediaIn) -> dict[str, Any]:
    """ストックに足す。手持ちの画像 / 動画(セットは空)と、生成ウインドウの「決定」(生成に使った
    セット付き)の両方がここを通る。select で同時に現在の画像にする。"""
    _check_media_owner(body.owner_type, body.owner_id)
    m = store.add_media(
        body.owner_type, body.owner_id, body.path,
        prompt=body.prompt, instructions=body.instructions, seed=body.seed, ref_chars=body.ref_chars,
        workflow=body.workflow, source_path=body.source_path,
    )
    if body.select:
        store.select_media(m["id"])
    return m


@app.post("/media/{media_id}/select")
async def select_media(media_id: str) -> dict[str, Any]:
    with _not_found("media not found"):
        return store.select_media(media_id)


@app.delete("/media/{media_id}")
async def delete_media(media_id: str) -> dict[str, Any]:
    with _bad_request():
        ok = store.delete_media(media_id)
    if not ok:
        raise HTTPException(404, "media not found")
    return {"ok": True}


@app.delete("/media/{owner_type}/{owner_id}/unselected")
async def delete_unselected_media(owner_type: str, owner_id: str) -> dict[str, int]:
    """選択中以外の候補をまとめて消す。"""
    _check_media_owner(owner_type, owner_id)
    return {"deleted": store.delete_unselected_media(owner_type, owner_id)}


@app.post("/nodes/{node_id}/target_chars")
async def set_node_target_chars(node_id: str, body: NodeTargetCharsIn) -> dict[str, str]:
    _node_or_404(node_id)
    store.set_node_target_chars(node_id, body.target_chars)
    return {"status": "ok"}


@app.post("/nodes/{node_id}/position")
async def set_node_position(node_id: str, body: PositionIn) -> dict[str, str]:
    _node_or_404(node_id)
    store.set_node_position(node_id, body.x, body.y)
    return {"status": "ok"}


@app.post("/groups/{group_id}/position")
async def set_group_position(group_id: str, body: PositionIn) -> dict[str, str]:
    """章ビューでの章カードの配置を保存する(並べ替えではなく表示位置)。

    章カードは導出表示なので、位置は nodes ではなく groups に持つ
    (docs/design/chapters.md §6)。並べ替えは /groups/{id}/move。
    """
    if not store.set_group_position(group_id, body.x, body.y):
        raise HTTPException(404, "group not found")
    return {"status": "ok"}


@app.post("/layout/positions")
async def set_node_positions(body: PositionsIn) -> dict[str, int]:
    """複数ノードの配置をまとめて保存する。

    自動レイアウト(pos が NULL)のノードを、画面に出ている位置でそのまま
    固定するのに使う。以後は構造が変わってもノードが勝手に動かない。
    """
    updated = store.set_node_positions([(p.id, p.x, p.y) for p in body.positions])
    return {"updated": updated}


@app.post("/layout/reset")
async def reset_layout() -> dict[str, str]:
    store.reset_positions()
    return {"status": "ok"}


@app.put("/nodes/{node_id}/events")
async def put_events(node_id: str, body: EventsPut) -> dict[str, Any]:
    _node_or_404(node_id)
    events_in = [e.model_dump() for e in body.events]
    # 必須フィールドの無いイベントを保存すると、このノード以降の fold が全部
    # 落ちる(状態・検証・追加が 500 になる)ので、保存前に断る
    problems = validation.payload_errors(events_in)
    if problems:
        raise HTTPException(400, "保存できないイベントがあります: " + " / ".join(problems))
    await snapshots.auto(store, "イベント編集の前", 600)
    events = store.replace_events(node_id, events_in)
    return {"events": events, "validation": store.validate(node_id)}


@app.post("/nodes/{node_id}/events/confirm")
async def confirm_events(node_id: str) -> dict[str, Any]:
    """「このままでよい」: イベントを変えずに、古さの印だけ消す(docs/design/event-staleness.md §5)。"""
    node = store.confirm_events(node_id)
    if node is None:
        raise HTTPException(404, "node not found")
    return node


@app.get("/nodes/{node_id}/state")
async def node_state(node_id: str) -> dict[str, Any]:
    _node_or_404(node_id)
    try:
        return store.get_state(node_id)
    except (KeyError, TypeError, ValueError) as e:
        # 保存済みの不正イベント(必須フィールド欠落など)で fold が失敗したケース
        raise HTTPException(422, f"fold に失敗しました(不正なイベント): {type(e).__name__}: {e}")


@app.get("/nodes/{node_id}/state_before")
async def node_state_before(node_id: str) -> dict[str, Any]:
    """そのシーンに入る直前の状態(パス上の 1 つ前のノードの状態。先頭なら空の状態)。
    詳細欄のイベントで、関係が「どこからどこへ」動いたかを出すのに使う"""
    _node_or_404(node_id)
    try:
        return store.state_before(node_id)
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(422, f"fold に失敗しました(不正なイベント): {type(e).__name__}: {e}")


@app.get("/nodes/{node_id}/validate")
async def node_validate(node_id: str) -> dict[str, Any]:
    return {"errors": store.validate(node_id)}


# ---- システム情報 / モデル一覧 --------------------------------------

@app.get("/system/resources")
async def system_resources() -> dict[str, Any]:
    return system_info.resources()


# ---- 外部の LLM(MCP。docs/design/mcp.md) ----------------------------
#
# 橋(mcp_bridge.py)が stdio で受けた呼び出しを、ここへ転送する。ツールの中身は external_tools.py。

class ExternalCallIn(BaseModel):
    name: str
    arguments: dict[str, Any] | None = None
    library: str | None = None  # 橋がライブラリで相手を固定しているときのフォルダ。違うライブラリを開いていたら断る


@app.get("/external/tools")
async def external_tool_list() -> dict[str, Any]:
    return {"instructions": external_tools.INSTRUCTIONS, "tools": external_tools.definitions(),
            "library": external_tools.library(store)}


@app.post("/external/call")
async def external_call(body: ExternalCallIn) -> dict[str, Any]:
    """ツールを 1 つ実行する。ツールの失敗は 200 のまま {"ok": false, "error": …} で返す。"""
    return await external_tools.call(store, body.name, body.arguments, on_delete=_schedule_audio_gc,
                                     expect_library=body.library)


@app.get("/external/status")
async def external_status() -> dict[str, Any]:
    """外部の LLM が書き込んだ回数と、最後の変更。画面が 2 秒ごとに見て、変わっていたら読み直す(mcp.md §9)。"""
    return external_tools.status(store)


@app.get("/external/changes")
async def external_changes() -> dict[str, Any]:
    """外部の LLM による直近の変更(理由つき。sidecar を再起動すると消える)。"""
    return {"changes": external_tools.recent_changes(store)}


@app.get("/external/setup")
async def external_setup() -> dict[str, Any]:
    """クライアントへ登録するときに書く内容(設定画面に、コピーできる形で出す)。"""
    return {**external_tools.setup(), "library": external_tools.library(store)}


@app.get("/debug/prompts")
async def debug_prompts() -> list[dict[str, Any]]:
    return list(llm.PROMPT_LOG)


@app.get("/generation_prompt")
async def get_generation_prompt() -> dict[str, str]:
    return {
        "default": generation.DEFAULT_GENERATION_PROMPT,
        "rules": generation.GENERATION_RULES,
        "current": store.get_settings().get("generation_system_prompt", ""),
    }


@app.get("/prompts/fixed")
async def get_fixed_prompts() -> dict[str, str]:
    """設定では変えられず、システムプロンプトに必ず付く部分(設定画面の読み取り専用表示用)。"""
    return {
        "generation": generation.GENERATION_RULES,
        "rendering": "\n".join(rendering.fixed_rules(False)),
        "production_execute": production_agent.execute_rules(None).strip(),
        "production_consult": production_agent.CONSULT_RULES.strip(),
    }


@app.get("/image_prompts")
async def get_image_prompts() -> dict[str, Any]:
    """画像生成の英語プロンプトを LLM に書かせるときのシステムプロンプトの既定(設定画面の「画像生成プロンプト」)。
    `defaults` は設定 `image_prompt_*` が空のときに使う文面、`fixed` は機械的に後ろへ足す接尾辞など(編集不可)。"""
    return {
        "keys": image_gen.PROMPT_SETTING_KEYS,
        "defaults": image_gen.default_prompts(),
        "fixed": {
            "character_suffix": image_gen.REF_IMAGE_SUFFIX,
            "portrait": f"{auto_images.PORTRAIT_REF_PROMPT}, {auto_images.PORTRAIT_SUFFIX}",
            "place_suffix": image_gen.PLACE_IMAGE_SUFFIX,
            "scene_suffix": image_gen.SCENE_SUFFIX,
        },
    }


@app.get("/models")
async def list_models() -> dict[str, Any]:
    settings = store.get_settings()
    models_dir = system_info.resolve_models_dir(settings.get("models_dir"))
    return {
        "models": system_info.list_models(settings.get("models_dir")),
        "current": resolve_model_path(settings),
        # モデルを探しているフォルダ(設定が空なら既定の models/)。設定画面と
        # モデル選択が「どこを見ているか」を出すために返す
        "models_dir": str(models_dir),
        "default_models_dir": str(system_info.DEFAULT_MODELS_DIR),
        "models_dir_exists": models_dir.exists(),
    }


# ---- LLM / 生成 -----------------------------------------------------

class GenerateBeatIn(BaseModel):
    instruction: str | None = None
    parent_id: str | None = None  # 指定時はそのノードからのブランチ生成(draft)
    # 指定時はそのノードの直後へ割り込ませる(章の中への追加。章の出口の手前に入る)
    after_id: str | None = None


@app.get("/llm/status")
async def llm_status() -> dict[str, Any]:
    settings = store.get_settings()
    base_url = llm.resolve_base_url(settings)
    healthy = await llm.health(base_url)
    info = llama.status()
    # spawn 済みだがまだ応答しない = モデルの読み込み中。生成の自動ロード
    # (ensure_running)でもここが立つので、モデル選択バーが状態を映せる
    return {
        "base_url": base_url,
        "healthy": healthy,
        "loading": bool(info["spawned"]) and not healthy,
        **info,
    }


@app.get("/llm/vram_estimate")
async def llm_vram_estimate(ctx: str, model: str | None = None) -> dict[str, Any]:
    """設定の Context Length の横に出す、VRAM の目安。ctx はカンマ区切りのコンテキスト長
    (スライダーの目盛りぶんを 1 回で返し、動かすたびに問い合わせない)。
    model を省くと、次に起動するときのモデル(設定の llm_model_path か既定)"""
    path = model or llama_manager.resolve_model_path(store.get_settings())
    try:
        sizes = [int(c) for c in ctx.split(",") if c.strip()]
    except ValueError:
        raise HTTPException(400, f"ctx は数のカンマ区切りで指定してください: {ctx}")
    if not Path(path).is_file():
        raise HTTPException(404, f"モデルが見つかりません: {path}")
    try:
        # ヘッダーだけを読むが、語彙の配列を読み飛ばすのに数十 ms かかるのでスレッドへ逃がす
        profile = await asyncio.to_thread(gguf_info.model_profile, path)
    except (OSError, ValueError, EOFError) as e:
        raise HTTPException(422, f"GGUF のヘッダーを読めませんでした: {path}: {e}")
    resources = system_info.resources()
    return {
        "model": path,
        "architecture": profile["architecture"],
        "context_length": profile["context_length"],
        "estimates": [gguf_info.estimate_bytes(profile, n) for n in sizes],
        "vram_total": resources.get("vram_total"),
    }


@app.post("/llm/start")
async def llm_start() -> dict[str, Any]:
    try:
        base_url = await llama.ensure_running(store.get_settings())
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    return {"base_url": base_url, "healthy": True, **llama.status()}


@app.post("/llm/stop")
async def llm_stop() -> dict[str, Any]:
    # taskkill の完走待ちでイベントループを塞がないようスレッドに逃がす
    await llama.stop_async()
    return {"stopped": True}


@app.post("/llm/load")
async def llm_load() -> dict[str, Any]:
    """設定中の llm_model_path でモデルを起動し直す(モデル選択からのロード)。"""
    try:
        base_url = await llama.switch(store.get_settings())
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    return {"base_url": base_url, "healthy": True, **llama.status()}


# ---- llama.cpp の自動ダウンロード/インストール ----------------------

@app.get("/llama/releases")
async def llama_releases() -> dict[str, Any]:
    try:
        releases = await llama_installer.fetch_releases()
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    return {"releases": releases}


@app.get("/llama/server_status")
async def llama_server_status() -> dict[str, Any]:
    # フォルダサイズの集計(rglob)と PATH 走査を含むので、イベントループを塞がない
    return await asyncio.to_thread(llama_installer.status)


class LlamaInstallIn(BaseModel):
    # フロントの variant をそのまま受け取る(asset_url / cudart_url / asset_name などを含む)
    variant: dict[str, Any]
    # CUDA ランタイム DLL を本体と一緒に落とすか(CUDA Toolkit 導入済みなら不要)
    include_cudart: bool = True
    # 本体は落とさず、既存インストールに CUDA ランタイム DLL だけ足す
    cudart_only: bool = False


@app.post("/llama/install")
async def llama_install(body: LlamaInstallIn) -> StreamingResponse:
    with _bad_request():
        dest_dir = llama_installer.dest_dir_for(body.variant.get("asset_name") or "")

    # 起動中のサーバのフォルダへの展開は拒否する(exe / DLL がロックされていて
    # 途中で失敗するだけなので、始めさせない。uninstall と同じガード)
    running = llama.status()
    if running.get("spawned") and running.get("server_path"):
        try:
            in_use = Path(running["server_path"]).resolve().parent == dest_dir.resolve()
        except OSError:
            in_use = False
        if in_use:
            raise HTTPException(409, "起動中の llama-server です。停止してからインストールしてください。")

    if body.cudart_only:
        source = llama_installer.install_cudart(body.variant)
    else:
        source = llama_installer.install_variant(body.variant, body.include_cudart)
    return _progress_sse(source)


def _progress_sse(source: AsyncIterator[dict[str, Any]]) -> StreamingResponse:
    """インストーラの進捗(dict の非同期列)を SSE で流す。失敗は error イベントにする。"""

    async def stream():
        try:
            async for progress in source:
                yield llm.sse(progress)
        except asyncio.CancelledError:
            # クライアント切断でキャンセル。ここでの yield は届かないので何もしない
            raise
        except Exception as e:  # noqa: BLE001
            yield llm.sse({"phase": "error", "message": str(e)})

    return StreamingResponse(stream(), media_type="text/event-stream")


class LlamaUninstallIn(BaseModel):
    install_dir: str


@app.post("/llama/uninstall")
async def llama_uninstall(body: LlamaUninstallIn) -> dict[str, Any]:
    """インストール済みの llama-server を 1 つ削除する(runtime/ 配下のみ)。"""
    running = llama.status()
    if running.get("spawned") and running.get("server_path"):
        try:
            in_use = Path(running["server_path"]).resolve().parent == Path(body.install_dir).resolve()
        except OSError:
            in_use = False
        if in_use:
            raise HTTPException(409, "起動中の llama-server です。停止してから削除してください。")

    try:
        result = await asyncio.to_thread(llama_installer.uninstall, body.install_dir)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except (RuntimeError, OSError) as e:
        raise HTTPException(500, str(e))
    return {**result, **(await asyncio.to_thread(llama_installer.status))}


# ---- ComfyUI(画像生成) ----------------------------------------------
# 設計: docs/design/image-gen.md。llama と同じく「外部起動を優先、無ければ runtime/ の
# インストールを spawn」。生成物は挿絵と同じ assets/images に置く

@app.get("/comfy/status")
async def comfy_status() -> dict[str, Any]:
    settings = store.get_settings()
    base_url = comfy_manager.resolve_base_url(settings)
    healthy = await comfy.health(base_url)
    info = comfy_mgr.status()
    return {
        **info,
        **(await asyncio.to_thread(comfy_installer.status)),
        # マネージャの base_url(未起動なら None)より、設定から解決した URL を優先して返す
        "base_url": base_url,
        "healthy": healthy,
        "loading": bool(info["spawned"]) and not healthy,
        "models_dir": comfy_manager.resolve_models_dir(settings),
        "default_models_dir": comfy_manager.DEFAULT_MODELS_DIR,
    }


@app.post("/comfy/start")
async def comfy_start() -> dict[str, Any]:
    try:
        base_url = await comfy_mgr.ensure_running(store.get_settings())
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    return {"base_url": base_url, "healthy": True, **comfy_mgr.status()}


@app.post("/comfy/stop")
async def comfy_stop() -> dict[str, Any]:
    await comfy_mgr.stop_async()
    return {"stopped": True}


@app.get("/comfy/releases")
async def comfy_releases() -> dict[str, Any]:
    try:
        releases = await comfy_installer.fetch_releases()
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    return {"releases": releases}


class ComfyInstallIn(BaseModel):
    variant: dict[str, Any]


@app.post("/comfy/install")
async def comfy_install(body: ComfyInstallIn) -> StreamingResponse:

    if comfy_mgr.status()["spawned"]:
        raise HTTPException(409, "ComfyUI が起動中です。停止してからインストールしてください。")

    return _progress_sse(comfy_installer.install_variant(body.variant))


@app.post("/comfy/uninstall")
async def comfy_uninstall() -> dict[str, Any]:
    if comfy_mgr.status()["spawned"]:
        raise HTTPException(409, "ComfyUI が起動中です。停止してから削除してください。")
    try:
        await asyncio.to_thread(comfy_installer.uninstall)
    except (RuntimeError, OSError) as e:
        raise HTTPException(500, str(e))
    return await asyncio.to_thread(comfy_installer.status)


# ---- TTS(清書の読み上げ) -----------------------------------------------
# 設計: docs/design/voice.md。ComfyUI と同じく「外部起動を優先、無ければサーバーの置き場
# (既定は runtime/tts/<engine>/、設定 tts_server_dir_<engine> で上書き)を spawn」。エンジンの違いは tts_engines/<id>.json に閉じ込め、ここでは中身を解釈しない

def _tts_engine() -> dict[str, Any]:
    with _bad_request():
        return tts.get_engine(tts.resolve_engine_id(store.get_settings()))


def _audio_dir():
    audio = store.audio_dir()
    if audio is None:
        raise HTTPException(500, "ライブラリが未設定です")
    return Path(audio)


@app.get("/tts/status")
async def tts_status() -> dict[str, Any]:
    settings = store.get_settings()
    engine = _tts_engine()
    base_url = tts.resolve_base_url(settings, engine)
    healthy = await tts.health(base_url, engine.get("health_path", "/health"))
    info = tts_mgr.status()
    spawned = bool(info["spawned"]) and info["spawned_engine"] == engine["id"]
    audio = store.audio_dir()
    return {
        **info,
        **(await asyncio.to_thread(tts_installer.status, engine["id"], settings)),
        "engine": {"id": engine["id"], "label": engine.get("label") or engine["id"],
                   "description": engine.get("description"), "voice_modes": (engine.get("voice") or {}).get("modes", [])},
        "engines": [{"id": e["id"], "label": e.get("label") or e["id"]} for e in tts.list_engines()],
        "base_url": base_url,
        "healthy": healthy,
        "spawned": spawned,
        "loading": spawned and not healthy,
        # 応答しているのに自分で起動していない = 外部で起動済み(止めない)
        "external": healthy and not spawned,
        "models_dir": tts_manager.resolve_models_dir(settings),
        "default_models_dir": tts_manager.DEFAULT_MODELS_DIR,
        "cache": await asyncio.to_thread(voice.cache_status, Path(audio) if audio else None),
    }


@app.post("/tts/start")
async def tts_start() -> dict[str, Any]:
    try:
        base_url = await tts_mgr.ensure_running(store.get_settings())
    except (RuntimeError, ValueError) as e:
        raise HTTPException(500, str(e))
    return {"base_url": base_url, "healthy": True, **tts_mgr.status()}


@app.post("/tts/stop")
async def tts_stop() -> dict[str, Any]:
    await tts_mgr.stop_async()
    return {"stopped": True}


@app.post("/tts/install")
async def tts_install() -> StreamingResponse:

    engine = _tts_engine()
    if tts_mgr.status()["spawned"]:
        raise HTTPException(409, "TTS サーバーが起動中です。停止してからインストールしてください。")

    return _progress_sse(tts_installer.install(engine, store.get_settings()))


@app.post("/tts/uninstall")
async def tts_uninstall() -> dict[str, Any]:
    engine = _tts_engine()
    if tts_mgr.status()["spawned"]:
        raise HTTPException(409, "TTS サーバーが起動中です。停止してから削除してください。")
    settings = store.get_settings()
    if tts_installer.is_external(engine["id"], settings):
        # 設定で指した外の置き場(共用のことがある)は消さない。外すのは設定を空に戻す操作で行う
        raise HTTPException(409, tts_installer.EXTERNAL_KEEP_MESSAGE)
    try:
        await asyncio.to_thread(tts_installer.uninstall, engine["id"], settings)
    except (RuntimeError, OSError) as e:
        raise HTTPException(500, str(e))
    return await asyncio.to_thread(tts_installer.status, engine["id"], settings)


# ---- TTS のモデルの版(docs/design/voice.md §2.3) ----

_tts_model_busy: set[str] = set()  # 取得中のリポジトリ(同じものを二重に取らない・取得中は掃除しない)


def _tts_models_payload(engine: dict[str, Any], settings: dict[str, str]) -> dict[str, Any]:
    models_dir = tts_manager.resolve_models_dir(settings)
    return {
        "engine": engine["id"],
        "models": tts_models.status(engine, settings, models_dir),
        "cache_dir": str(tts_models.hub_cache_dir(models_dir)),
        "busy": sorted(_tts_model_busy),
    }


async def _stop_tts_using(repo: str) -> bool:
    """自分で起こしたサーバーがそのリポジトリを使っていれば止める(次の読み上げで新しい版で起動する)。"""
    info = tts_mgr.status()
    if not info["spawned"] or not info["spawned_engine"]:
        return False
    try:
        uses = any(m["repo"] == repo for m in tts_models.models(tts.get_engine(info["spawned_engine"])))
    except (OSError, ValueError):
        return False
    if uses:
        await tts_mgr.stop_async()
    return uses


class TtsModelIn(BaseModel):
    repo: str


class TtsModelUpdateIn(BaseModel):
    repo: str
    revision: str
    changed_files: list[str] = []
    download_bytes: int = 0


@app.get("/tts/models")
async def tts_models_status() -> dict[str, Any]:
    settings = store.get_settings()
    return await asyncio.to_thread(_tts_models_payload, _tts_engine(), settings)


@app.post("/tts/models/check")
async def tts_models_check() -> dict[str, Any]:
    """上流の最新の版と、使うファイルが変わったかを調べる(ネットワーク)。"""
    return {"results": await tts_models.check(_tts_engine(), store.get_settings())}


@app.post("/tts/models/update")
async def tts_models_update(body: TtsModelUpdateIn) -> StreamingResponse:
    engine = _tts_engine()
    with _bad_request():
        tts_models.find_model(engine, body.repo)
    if body.repo in _tts_model_busy:
        raise HTTPException(409, f"{body.repo} は取得中です")
    settings = store.get_settings()
    models_dir = tts_manager.resolve_models_dir(settings)

    async def run() -> AsyncIterator[dict[str, Any]]:
        _tts_model_busy.add(body.repo)
        try:
            source = tts_models.update(
                engine, body.repo, body.revision, body.changed_files, settings, models_dir, body.download_bytes
            )
            async for progress in source:
                if progress["phase"] == "switch":
                    store.set_settings(progress["settings"])
                    if await _stop_tts_using(body.repo):
                        yield {"phase": "step", "label": "動いていたサーバーを止めました(次の読み上げで新しい版で起動します)"}
                    continue
                yield progress
        finally:
            _tts_model_busy.discard(body.repo)

    return _progress_sse(run())


@app.post("/tts/models/revert")
async def tts_models_revert(body: TtsModelIn) -> dict[str, Any]:
    engine = _tts_engine()
    if body.repo in _tts_model_busy:
        raise HTTPException(409, f"{body.repo} は取得中です")
    settings = store.get_settings()
    with _bad_request():
        patch = tts_models.revert_settings(engine, body.repo, settings, tts_manager.resolve_models_dir(settings))
    store.set_settings(patch)
    stopped = await _stop_tts_using(body.repo)
    return {**await asyncio.to_thread(_tts_models_payload, engine, store.get_settings()), "stopped": stopped}


@app.post("/tts/models/cleanup")
async def tts_models_cleanup(body: TtsModelIn) -> dict[str, Any]:
    """どのエンジンも使わない版と、途中で切れた取得の残りを消す。"""
    engine = _tts_engine()
    if body.repo in _tts_model_busy:
        raise HTTPException(409, f"{body.repo} は取得中です。終わってから消してください")
    settings = store.get_settings()
    try:
        with _bad_request():
            freed = await asyncio.to_thread(
                tts_models.cleanup, engine, body.repo, settings, tts_manager.resolve_models_dir(settings)
            )
    except OSError as e:
        raise HTTPException(500, f"消せないファイルがありました(サーバーが使っている可能性があります): {e}")
    return {**await asyncio.to_thread(_tts_models_payload, engine, settings), "freed_bytes": freed}


def _render_or_404(render_id: str) -> dict[str, Any]:
    render = store.get_render(render_id)
    if render is None:
        raise HTTPException(404, "render not found")
    return render


@app.get("/renders/{render_id}/voice_script")
async def render_voice_script(render_id: str) -> dict[str, Any]:
    """読み上げに使う朗読台本。保存があればそれ、無ければ規則ベースで作り、同じシーンの前の清書の
    台本から同じ文の行を引き継ぐ(このときは保存しない)。"""
    render = _render_or_404(render_id)
    return {"render_id": render_id, **voice.resolve_script(store, render)}


class VoiceScriptIn(BaseModel):
    lines: list[dict[str, Any]]


@app.put("/renders/{render_id}/voice_script")
async def save_render_voice_script(render_id: str, body: VoiceScriptIn) -> dict[str, Any]:
    """作者が直した台本を保存する。source(LLM で付けたか)は保存済みのものを引き継ぐ。"""
    render = _render_or_404(render_id)
    with _bad_request():
        lines = voice.normalize_lines(body.lines)
    if not lines:
        raise HTTPException(400, "読む行が 1 つもありません")
    current = store.get_voice_script(render_id)
    store.save_voice_script(render_id, render["node_id"], lines, current["source"] if current else "rule")
    _schedule_audio_gc()  # 直す前の行の音声は使われなくなる
    return {"render_id": render_id, **voice.resolve_script(store, render)}


@app.post("/renders/{render_id}/voice_script/reset")
async def reset_render_voice_script(render_id: str) -> dict[str, Any]:
    """清書から規則ベースで作り直して保存する(話者・感情・手直しを捨てる)。削除ではなく保存にするのは、
    保存が無いと前の清書の台本から引き継いでしまい、やり直しにならないため。"""
    render = _render_or_404(render_id)
    lines = voice.build_script(render.get("prose") or "")
    store.save_voice_script(render_id, render["node_id"], lines, "rule")
    _schedule_audio_gc()
    return {"render_id": render_id, **voice.resolve_script(store, render)}


class VoiceAnnotateIn(BaseModel):
    # 画面で直しかけの台本(保存前)にそのまま付けたいときに渡す。省略時は読み上げに使う台本
    lines: list[dict[str, Any]] | None = None


@app.post("/renders/{render_id}/voice_script/annotate")
async def annotate_render_voice_script(render_id: str, body: VoiceAnnotateIn | None = None) -> dict[str, Any]:
    """LLM で台詞の話者と各行の感情・強さを付けて保存する。作者が直した行(edited)には触らない。"""
    render = _render_or_404(render_id)
    with _bad_request():
        lines = voice.normalize_lines(body.lines) if body and body.lines else voice.resolve_script(store, render)["lines"]
    if not lines:
        raise HTTPException(400, "読む行が 1 つもありません")
    try:
        base_url = await llama.ensure_running(store.get_settings())
        annotated = await voice.annotate_script(store, render, lines, base_url)
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    store.save_voice_script(render_id, render["node_id"], annotated, "llm")
    _schedule_audio_gc()
    # 一人称なら地の文の話者を視点人物にした形で返す(読み上げと同じ見え方)
    return {"render_id": render_id, **voice.resolve_script(store, render)}


class TtsLineIn(BaseModel):
    text: str
    kind: str | None = None
    speaker: str | None = None
    emotion: str | None = None
    intensity: float | None = None
    # この声で読む(声の試し読み用)。省略時は話者から決める(キャラの声 → 語り手の声)
    profile_id: str | None = None
    effect: str | None = None  # 効果音の行(gasp など。voice.EFFECTS)


@app.post("/tts/speak")
async def tts_speak(body: TtsLineIn) -> FileResponse:
    """台本の 1 行を合成して音声を返す。キャッシュ(assets/audio)にあれば合成しない。
    TTS サーバーが止まっていれば起動する(初回はモデルの取得で数分かかることがある)。"""
    if not body.text.strip():
        raise HTTPException(400, "読む文字がありません")
    settings = store.get_settings()
    engine = _tts_engine()
    line = body.model_dump(exclude={"profile_id"}, exclude_none=True)
    try:
        book = voice.VoiceBook(store, settings)
        base_url = await tts_mgr.ensure_running(settings)
        path = await voice.speak(book, engine, line, base_url, _audio_dir(), body.profile_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    if path is None:
        # エンジンが鳴らせない効果音の行。フロントは鳴らさずに間だけ置く
        return Response(status_code=204)  # type: ignore[return-value]
    media = {"wav": "audio/wav", "mp3": "audio/mpeg", "flac": "audio/flac", "opus": "audio/ogg", "aac": "audio/aac"}
    return FileResponse(str(path), media_type=media.get(path.suffix.lstrip("."), "application/octet-stream"))


class ChatLinesIn(BaseModel):
    text: str
    char_id: str | None = None
    mode: str | None = None  # interview | roleplay(キャラモードのとき)


@app.post("/tts/chat_lines")
async def tts_chat_lines(body: ChatLinesIn) -> dict[str, Any]:
    """チャットの返答(の一部)を読み上げの行にする(docs/design/voice.md §6.1)。
    返答はストリーミングで届くので、フロントが文の切れ目ごとに呼ぶ。保存はしない。"""
    settings = store.get_settings()
    chat_profile = (settings.get("tts_chat_profile") or "").strip() or None
    # （）のト書きを読むか(既定: 読む。'0' で読まない)
    read_directions = settings.get("tts_chat_directions") != "0"
    return {"lines": voice.chat_lines(body.text, body.char_id, body.mode, chat_profile, read_directions)}


# ---- 読み上げの声(docs/design/voice.md §5) ----------------------------

ALLOWED_VOICE_EXTS = {".wav", ".mp3", ".flac", ".ogg"}
MAX_VOICE_BYTES = 30 * 1024 * 1024


class VoiceProfileIn(BaseModel):
    name: str | None = None
    caption: str | None = None
    seed: int | None = None
    preset: str | None = None
    params: dict[str, Any] | None = None
    ref_paths: list[str] | None = None  # 並べ替え・取り外し用(取り込みは /refs)
    ref_enabled: bool | None = None  # False = 参照音声を登録したまま使わない


def _voice_profile_or_404(profile_id: str) -> dict[str, Any]:
    profile = store.get_voice_profile(profile_id)
    if profile is None:
        raise HTTPException(404, "voice profile not found")
    return profile


@app.get("/voice_profiles")
async def list_voice_profiles() -> dict[str, Any]:
    """声の一覧と、語り手・キャラへの割り当て。"""
    return {
        "profiles": store.list_voice_profiles(),
        "narrator_profile_id": (store.get_settings().get("tts_narrator_profile") or None),
        "chat_profile_id": (store.get_settings().get("tts_chat_profile") or None),
        "assignments": {c["id"]: c.get("voice_profile_id") for c in store.list_characters() if c.get("voice_profile_id")},
    }


@app.post("/voice_profiles")
async def create_voice_profile(body: VoiceProfileIn) -> dict[str, Any]:
    return store.create_voice_profile(body.model_dump(exclude_unset=True))


@app.patch("/voice_profiles/{profile_id}")
async def update_voice_profile(profile_id: str, body: VoiceProfileIn) -> dict[str, Any]:
    profile = _voice_profile_or_404(profile_id)
    patch = body.model_dump(exclude_unset=True)
    if "ref_paths" in patch:
        # 取り外しと並べ替えだけを受け付ける(知らないファイル名を足させない)
        known = set(profile["ref_paths"])
        patch["ref_paths"] = [p for p in patch["ref_paths"] or [] if p in known]
    updated = store.update_voice_profile(profile_id, patch)
    _schedule_audio_gc()  # 声を変えると、前の声で作った音声は使われなくなる
    return updated  # type: ignore[return-value]


@app.delete("/voice_profiles/{profile_id}")
async def delete_voice_profile(profile_id: str) -> dict[str, str]:
    _voice_profile_or_404(profile_id)
    store.delete_voice_profile(profile_id)
    _schedule_audio_gc()
    return {"status": "deleted"}


@app.post("/voice_profiles/{profile_id}/refs")
async def add_voice_ref(profile_id: str, file: UploadFile) -> dict[str, Any]:
    """参照音声を取り込み(ライブラリの assets/voices へ)、声の末尾に足す。"""
    profile = _voice_profile_or_404(profile_id)
    voices = store.voices_dir()
    if voices is None:
        raise HTTPException(500, "ライブラリが未設定です")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_VOICE_EXTS:
        raise HTTPException(400, f"対応していない形式です: {ext or '(拡張子なし)'}(wav / mp3 / flac / ogg)")
    data = await _read_upload(file, MAX_VOICE_BYTES, "音声は取り込めません")
    name = f"{uuid.uuid4().hex[:12]}{ext}"
    await asyncio.to_thread((Path(voices) / name).write_bytes, bytes(data))
    # 取り込んだ音声は使うために足すものなので、オフにしていても使う状態に戻す
    updated = store.update_voice_profile(profile_id, {"ref_paths": [*profile["ref_paths"], name], "ref_enabled": True})
    _schedule_audio_gc()
    return updated  # type: ignore[return-value]


class VoiceSampleIn(BaseModel):
    text: str
    kind: str | None = None  # narration | dialogue(試し読みと同じ読み方にする)


@app.post("/voice_profiles/{profile_id}/refs/from_sample")
async def add_voice_ref_from_sample(profile_id: str, body: VoiceSampleIn) -> dict[str, Any]:
    """いまの声で試し読みした音声を、その声の参照音声にする(声色を固定する。docs/design/voice.md §5)。

    試し読みと同じリクエスト(同じ文・同じ seed)を、形式だけ wav にして合成し直して取り込む。
    キャッシュの opus をそのまま使わないのは、TTS サーバーが参照音声として opus を読めるとは限らないため。"""
    profile = _voice_profile_or_404(profile_id)
    voices = store.voices_dir()
    if voices is None:
        raise HTTPException(500, "ライブラリが未設定です")
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "読む文字がありません")
    line = {"text": text, "kind": "dialogue" if body.kind == "dialogue" else "narration", "speaker": "narrator"}
    settings = store.get_settings()
    engine = _tts_engine()
    try:
        book = voice.VoiceBook(store, settings)
        audio = book.line_audio(engine, line, profile_id)
        if audio is None:
            raise HTTPException(400, "この文は参照音声にできません")
        _, request_body = audio
        request_body["response_format"] = "wav"
        base_url = await tts_mgr.ensure_running(settings)
        data = await tts.synthesize(base_url, request_body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    name = f"{uuid.uuid4().hex[:12]}.wav"
    await asyncio.to_thread((Path(voices) / name).write_bytes, data)
    # 固定した直後から効くよう、参照音声をオフにしていても使う状態に戻す(オフのあいだの試し読みは
    # 参照音声なしで合成しているので、いま聞いた声がそのまま手本になる)
    updated = store.update_voice_profile(profile_id, {"ref_paths": [*profile["ref_paths"], name], "ref_enabled": True})
    _schedule_audio_gc()  # 声が変わるので、前の声で作った音声は使われなくなる
    return updated  # type: ignore[return-value]


@app.get("/voices/{filename}")
async def get_voice_file(filename: str) -> FileResponse:
    """参照音声の再生用。"""
    voices = store.voices_dir()
    path = Path(voices) / Path(filename).name if voices else None  # パストラバーサル防止
    if path is None or not path.exists():
        raise HTTPException(404, "not found")
    # ファイル名は保存のたびに新しく振る(uuid)ので、同じ URL の中身は変わらない。期限を付けないと、
    # 画面を開き直すたびにカード・アイコンの画像を 1 枚ずつ問い合わせ直す
    return FileResponse(str(path), headers={
        "Access-Control-Allow-Origin": "*",
        "Cache-Control": "private, max-age=31536000, immutable",
    })


@app.post("/characters/{char_id}/voice_caption")
async def draft_character_voice_caption(char_id: str) -> dict[str, str]:
    """キャラの資料から声の説明の下書きを LLM で作る(保存はしない)。"""
    char = _character_or_404(char_id)
    try:
        base_url = await llama.ensure_running(store.get_settings())
        return {"caption": await voice.draft_caption(char, base_url)}
    except RuntimeError as e:
        raise HTTPException(502, str(e))


class VoiceCaptionPolishIn(BaseModel):
    text: str


@app.post("/voice_caption/polish")
async def polish_voice_caption(body: VoiceCaptionPolishIn) -> dict[str, str]:
    """書きかけの声の説明を、TTS に渡す形に LLM で整える(保存はしない)。"""
    if not body.text.strip():
        raise HTTPException(400, "声の説明が空です")
    try:
        base_url = await llama.ensure_running(store.get_settings())
        return {"caption": await voice.polish_caption(body.text, base_url)}
    except RuntimeError as e:
        raise HTTPException(502, str(e))


@app.post("/tts/cache/clear")
async def tts_cache_clear() -> dict[str, Any]:
    audio = _audio_dir()
    removed = await asyncio.to_thread(voice.clear_cache, audio)
    return {"removed": removed, **(await asyncio.to_thread(voice.cache_status, audio))}


class RefImagePromptIn(BaseModel):
    instructions: str | None = None  # 作者の追加指示(日本語可)。LLM に渡して英語プロンプトへ織り込む


@app.post("/characters/{char_id}/ref_image/prompt")
async def character_ref_image_prompt(char_id: str, body: RefImagePromptIn | None = None) -> StreamingResponse:
    """外見・プロフィール(+ 追加指示)から、参照画像の英語プロンプト(人物描写)を LLM でストリーミング生成する。
    SSE: {meta:{suffix}} → {delta}… → {done, prompt} / {error}。保存はしない。"""
    char = _character_or_404(char_id)
    return _image_prompt_sse(image_gen.REF_IMAGE_SUFFIX, image_gen.stream_character_prompt, char, body)


def _image_prompt_sse(suffix: str, stream_fn: Any, item: dict[str, Any],
                      body: RefImagePromptIn | None) -> StreamingResponse:
    """人物・場所の画像プロンプトの SSE(meta.suffix → LLM の起動 → stream_fn の出力)。"""
    instructions = body.instructions if body else None

    async def stream():
        yield llm.sse({"meta": {"suffix": suffix}})
        try:
            base_url = await llama.ensure_running(store.get_settings())
        except Exception as e:
            yield llm.sse({"error": str(e)})
            return
        async for chunk in stream_fn(item, base_url=base_url, instructions=instructions, settings=store.get_settings()):
            yield chunk

    return StreamingResponse(stream(), media_type="text/event-stream")


class RefImageGenerateIn(BaseModel):
    prompt: str
    seed: int | None = None
    instructions: str | None = None  # 生成に使った追加指示(プロンプト・seed と 1 セットで保存する)
    workflow: str | None = None  # workflows/variants.json の id(None = 既定)


@app.get("/comfy/workflows")
async def comfy_workflows(check: bool = False) -> dict[str, Any]:
    """生成ウインドウで選べるワークフローの組(workflows/variants.json)と、設定の既定の組の id。

    check=true なら組ごとに使うモデル(`models`)と、ComfyUI のモデルフォルダに見つからないもの
    (`missing`)を添える。ComfyUI が止まっていて確かめられなければ `missing` は null。"""
    settings = store.get_settings()
    variants = comfy.list_variants()
    default_id = image_gen.resolve_variant(settings, None)["id"]
    # effect = できた画像の加工に使える組(生成ウインドウの「加工」はこの組だけを出す)
    out: list[dict[str, Any]] = [
        {"id": v["id"], "label": v.get("label") or v["id"], "effect": bool(v.get("effect"))} for v in variants
    ]
    if check:
        # checkpoint は組に書かれていなければ以前の設定を使う(image_gen._common_values と同じ)
        fallback = {"checkpoint": (settings.get("comfy_checkpoint") or "").strip()}
        models = [comfy.variant_models(v, fallback) for v in variants]
        available: dict[str, set[str] | None] = {}
        base_url = comfy_manager.resolve_base_url(settings)
        if await comfy.health(base_url):
            for folder in sorted({m["folder"] for ms in models for m in ms}):
                try:
                    found = await comfy.list_models(base_url, folder)
                    # サブフォルダの区切りは OS によって違うので / にそろえて比べる
                    available[folder] = {x.replace("\\", "/") for x in found}
                except Exception:  # noqa: BLE001 — 確かめられないフォルダは「不明」にして一覧は返す
                    available[folder] = None
        for row, ms in zip(out, models):
            row["models"] = ms
            if not available:
                row["missing"] = None
                continue
            row["missing"] = [
                m for m in ms
                if not m["name"]
                or (available.get(m["folder"]) is not None and m["name"].replace("\\", "/") not in available[m["folder"]])
            ]
    return {"variants": out, "default": default_id}


@app.post("/characters/{char_id}/ref_image/generate")
async def character_ref_image_generate(char_id: str, body: RefImageGenerateIn, request: Request) -> dict[str, Any]:
    """ComfyUI で参照画像を生成し、assets に**候補として**保存する(ストックにもキャラにも入れない)。

    採用は UI の「決定」→ POST /media(生成に使ったセット付き、select)。不採用の候補は参照が
    無いので gc_assets が回収する。使ったプロンプト・追加指示・seed はキャラの生成ウインドウの
    保存状態に 1 セットで写し(再現用)、戻り値にも含める(「決定」がそのままストックへ渡す)。"""
    char = _character_or_404(char_id)
    assets = _assets_dir()
    if not body.prompt.strip():
        raise HTTPException(400, "プロンプトが空です")
    settings = store.get_settings()
    try:
        base_url = await comfy_mgr.ensure_running(settings)
        data, seed = await _until_disconnect(request, image_gen.generate_character_image(
            settings, body.prompt, comfy_base_url=base_url, seed=body.seed, variant=body.workflow
        ))
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    name = await image_gen.save_png(assets, data)
    instructions = (body.instructions or "").strip() or None
    workflow = image_gen.resolve_variant(settings, body.workflow)["id"]
    store.update_character(
        char_id,
        {
            "ref_image_prompt": body.prompt, "ref_image_instructions": instructions,
            "ref_image_seed": seed, "ref_image_workflow": workflow,
        },
    )
    return {
        "image_path": name, "seed": seed, "prompt": body.prompt, "instructions": instructions,
        "ref_chars": None, "workflow": workflow,
    }


@app.post("/places/{place_id}/image/prompt")
async def place_image_prompt(place_id: str, body: RefImagePromptIn | None = None) -> StreamingResponse:
    """説明・雰囲気(+ 追加指示)から、場所の画像の英語プロンプト(風景描写)を LLM でストリーミング生成する。
    SSE: {meta:{suffix}} → {delta}… → {done, prompt} / {error}。保存はしない。"""
    place = _place_or_404(place_id)
    return _image_prompt_sse(image_gen.PLACE_IMAGE_SUFFIX, image_gen.stream_place_prompt, place, body)


@app.post("/places/{place_id}/image/generate")
async def place_image_generate(place_id: str, body: RefImageGenerateIn, request: Request) -> dict[str, Any]:
    """ComfyUI で場所の画像を生成し、assets に**候補として**保存する(キャラの参照画像と同じ流れ)。

    採用は UI の「決定」→ POST /media(owner_type='place'、生成に使ったセット付き、select)。
    使ったプロンプト・追加指示・seed・組は場所の生成ウインドウの保存状態に 1 セットで写す。"""
    _place_or_404(place_id)
    assets = _assets_dir()
    if not body.prompt.strip():
        raise HTTPException(400, "プロンプトが空です")
    settings = store.get_settings()
    try:
        base_url = await comfy_mgr.ensure_running(settings)
        data, seed = await _until_disconnect(request, image_gen.generate_place_image(
            settings, body.prompt, comfy_base_url=base_url, seed=body.seed, variant=body.workflow
        ))
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    name = await image_gen.save_png(assets, data)
    instructions = (body.instructions or "").strip() or None
    workflow = image_gen.resolve_variant(settings, body.workflow)["id"]
    store.update_place(
        place_id,
        {"image_prompt": body.prompt, "image_instructions": instructions, "image_seed": seed, "image_workflow": workflow},
    )
    return {
        "image_path": name, "seed": seed, "prompt": body.prompt, "instructions": instructions,
        "ref_chars": None, "workflow": workflow,
    }


def _scene_context(node_id: str) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
    """場面画像用の (node, cast のキャラ(cast 順), 実効ロケーションの場所)。"""
    node = _node_or_404(node_id)
    chars = []
    for cid in node.get("cast") or []:
        c = store.get_character(cid)
        if c:
            chars.append(c)
    place_id, _ = store.effective_location(node_id)
    place = store.get_place(place_id) if place_id else None
    return node, chars, place


class SceneImagePromptIn(BaseModel):
    # 参照画像として使うキャラ(cast 順、最大 3 人)。省略時は参照画像のあるキャラを cast 順に自動選択
    char_ids: list[str] | None = None
    instructions: str | None = None  # 作者の追加指示(日本語可)


@app.post("/nodes/{node_id}/image/prompt")
async def node_image_prompt(node_id: str, body: SceneImagePromptIn) -> StreamingResponse:
    """ビート・場所・cast から場面の英語プロンプトを LLM でストリーミング生成する(保存はしない)。
    SSE: {meta:{suffix, refs, cast}} → {delta}… → {done, prompt} / {error}。
    参照画像を渡すキャラは meta.refs に image1.. のラベルで入る。"""
    node, chars, place = _scene_context(node_id)
    settings = store.get_settings()

    async def stream():
        try:
            base_url = await llama.ensure_running(settings)
        except Exception as e:
            yield llm.sse({"error": str(e)})
            return
        if body.char_ids is not None:
            # 作者が手本を選び直したとき: その人物を中心にし、選ばなかった人物は絵から外す
            wanted = set(body.char_ids)
            focus = [c for c in chars if c["id"] in wanted] or chars
            refs = [c for c in focus if c.get("ref_image_path")][: image_gen.MAX_SCENE_REFS]
        else:
            # 既定: 本文から中心の人物(話す・動く人)を選び、その人物の参照画像を手本にする
            focus = await image_gen.choose_scene_focus(node, chars, base_url=base_url, settings=settings)
            refs = image_gen.select_scene_refs(focus)
        others = [c for c in chars if c not in focus]
        yield llm.sse({"meta": {
            "suffix": image_gen.SCENE_SUFFIX,
            "refs": [{"char_id": c["id"], "name": c["name"], "label": f"image{i + 1}"} for i, c in enumerate(refs)],
            "cast": [{"char_id": c["id"], "name": c["name"], "has_ref": bool(c.get("ref_image_path"))} for c in chars],
        }})
        async for chunk in image_gen.stream_scene_prompt(
            node, focus, refs, place, base_url=base_url, instructions=body.instructions, others=others, settings=settings
        ):
            yield chunk

    return StreamingResponse(stream(), media_type="text/event-stream")


class SceneImageGenerateIn(BaseModel):
    prompt: str
    char_ids: list[str] = Field(default_factory=list)
    seed: int | None = None
    instructions: str | None = None  # 生成に使った追加指示(プロンプト・seed・参照キャラと 1 セットで保存する)
    workflow: str | None = None  # workflows/variants.json の id(None = 既定)


@app.post("/nodes/{node_id}/image/generate")
async def node_image_generate(node_id: str, body: SceneImageGenerateIn, request: Request) -> dict[str, Any]:
    """場面の挿絵を ComfyUI で生成し、assets に**候補として**保存する(ストックにも挿絵にも入れない)。
    採用は UI の「決定」→ POST /media(生成に使ったセット付き、select)。不採用の候補は gc_assets が回収する。
    使ったプロンプト・追加指示・seed・参照キャラはシーンの生成ウインドウの保存状態に 1 セットで写し
    (再現用)、戻り値にも含める(「決定」がそのままストックへ渡す)。"""
    _node, chars, _place = _scene_context(node_id)
    assets = _assets_dir()
    if not body.prompt.strip():
        raise HTTPException(400, "プロンプトが空です")
    wanted = set(body.char_ids)
    refs = [c for c in chars if c["id"] in wanted and c.get("ref_image_path")][: image_gen.MAX_SCENE_REFS]
    ref_files: list[tuple[str, bytes]] = []
    for c in refs:
        p = Path(assets) / Path(c["ref_image_path"]).name
        if not p.exists():
            raise HTTPException(400, f"{c['name']} の参照画像ファイルが見つかりません")
        ref_files.append((p.name, await asyncio.to_thread(p.read_bytes)))
    settings = store.get_settings()
    try:
        base_url = await comfy_mgr.ensure_running(settings)
        data, seed = await _until_disconnect(request, image_gen.generate_scene_image(
            settings, body.prompt, ref_files, comfy_base_url=base_url, seed=body.seed, variant=body.workflow
        ))
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    name = await image_gen.save_png(assets, data)
    instructions = (body.instructions or "").strip() or None
    workflow = image_gen.resolve_variant(settings, body.workflow)["id"]
    store.set_node_image_gen(
        node_id, prompt=body.prompt, instructions=instructions, seed=seed, ref_chars=body.char_ids, workflow=workflow
    )
    return {
        "image_path": name, "seed": seed, "prompt": body.prompt, "instructions": instructions,
        "ref_chars": body.char_ids, "workflow": workflow,
    }


class ImageEffectIn(BaseModel):
    owner_type: str  # 'node' | 'character' | 'place'
    owner_id: str
    source_path: str  # 加工する画像(assets のファイル名。ふつうは選択中の画像か、加工した候補)
    prompt: str  # 作者の指示(日本語のまま渡す)
    seed: int | None = None
    workflow: str | None = None  # workflows/variants.json の id(None = 既定。effect を持つ組だけ)


@app.post("/images/effect")
async def image_effect(body: ImageEffectIn, request: Request) -> dict[str, Any]:
    """できた画像を指示どおりに加工し(鉛筆画にする など)、assets に**候補として**保存する。

    生成と同じく、採用は UI の「決定」→ POST /media(戻り値をそのまま渡す。source_path 付き)。
    生成ウインドウの保存状態(プロンプト・seed など)には書かない(加工の指示は生成のプロンプトではない)。"""
    _check_media_owner(body.owner_type, body.owner_id)
    assets = _assets_dir()
    if not body.prompt.strip():
        raise HTTPException(400, "加工の指示が空です")
    if Path(body.source_path).suffix.lower() in ALLOWED_VIDEO_EXTS:
        raise HTTPException(400, "動画は加工できません")
    src = Path(assets) / Path(body.source_path).name
    if not src.exists():
        raise HTTPException(400, "元の画像ファイルが見つかりません")
    settings = store.get_settings()
    try:
        base_url = await comfy_mgr.ensure_running(settings)
        data, seed, workflow = await _until_disconnect(request, image_gen.generate_effect_image(
            settings, body.prompt, (src.name, await asyncio.to_thread(src.read_bytes)),
            comfy_base_url=base_url, seed=body.seed, variant=body.workflow,
        ))
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    name = await image_gen.save_png(assets, data)
    return {
        "image_path": name, "seed": seed, "prompt": body.prompt.strip(), "instructions": None,
        "ref_chars": None, "workflow": workflow, "source_path": src.name,
    }


def _sse_error_response(message: str) -> StreamingResponse:
    """SSE を返す前段(llama 起動など)で失敗したとき、1 件の error イベントだけを流す。

    except 節の中でジェネレータを定義して ``e`` を参照すると、ジェネレータが走る時点では
    Python が ``e`` を削除済みで NameError になる(メッセージがクライアントに届かない)。
    メッセージを先に文字列へ写して閉じ込める。
    """

    async def error_stream():
        yield llm.sse({"error": message})

    return StreamingResponse(error_stream(), media_type="text/event-stream")


@app.post("/generate/beat")
async def generate_beat(body: GenerateBeatIn) -> StreamingResponse:
    try:
        base_url = await llama.ensure_running(store.get_settings())
    except Exception as e:
        return _sse_error_response(str(e))
    return StreamingResponse(
        generation.generate_beat_stream(
            store, base_url, body.instruction, parent_id=body.parent_id, after_id=body.after_id
        ),
        media_type="text/event-stream",
    )


class SuggestFieldIn(BaseModel):
    beat: str
    field: str  # title | emotional_core


class ProofreadIn(BaseModel):
    text: str
    preset_id: str
    context_before: str = ""
    context_after: str = ""


@app.get("/proofread/presets")
async def list_proofread_presets() -> list[dict[str, str]]:
    return generation.proofread_presets(store)


@app.post("/proofread/stream")
async def proofread_stream(body: ProofreadIn) -> StreamingResponse:
    if not body.text.strip():
        raise HTTPException(400, "文章が空です")
    try:
        base_url = await llama.ensure_running(store.get_settings())
    except Exception as e:
        return _sse_error_response(str(e))
    return StreamingResponse(
        generation.proofread_stream(
            store, base_url, body.text, body.preset_id, body.context_before, body.context_after
        ),
        media_type="text/event-stream",
    )


@app.post("/suggest/scene_meta")
async def suggest_scene_meta(body: SuggestFieldIn) -> dict[str, str]:
    if not body.beat.strip():
        raise HTTPException(400, "シーン本文が空です")
    try:
        base_url = await llama.ensure_running(store.get_settings())
        value = await generation.suggest_field(base_url, body.beat, body.field)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    return {"value": value}


class SuggestSettingIn(BaseModel):
    field: Literal["elapsed", "location"]
    beat: str  # 画面の本文(未保存の下書きでも、いま見えている文章で推測する)


@app.post("/nodes/{node_id}/suggest_setting")
async def suggest_scene_setting(node_id: str, body: SuggestSettingIn) -> dict[str, Any]:
    """シーンの経過 / 場所を本文から推測する。保存はしない(画面が下書きに入れる)。"""
    if not body.beat.strip():
        raise HTTPException(400, "シーン本文が空です")
    try:
        base_url = await llama.ensure_running(store.get_settings())
        return await generation.suggest_scene_setting(store, base_url, node_id, body.beat, body.field)
    except KeyError:
        raise HTTPException(404, "node not found")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(500, str(e))


@app.get("/embedding/status")
async def embedding_status() -> dict[str, str]:
    """埋め込みモデルの状態(設定画面の表示用)。読み込みは始めない。"""
    return {"state": embed.status(), "model": embed.MODEL_NAME}


@app.post("/nodes/{node_id}/extract_events")
async def extract_events(node_id: str) -> dict[str, Any]:
    _node_or_404(node_id)
    await snapshots.auto(store, "イベント作り直しの前", 60)
    try:
        base_url = await llama.ensure_running(store.get_settings())
        events = await generation.extract_events(store, base_url, node_id)
    except KeyError:  # 待つ間にシーンが削除された
        raise HTTPException(404, "node not found")
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    return {"events": events, "validation": store.validate(node_id)}


class ReextractIn(BaseModel):
    node_ids: list[str]
    include_downstream: bool = False  # 選択したノードの下流も対象にする
    keep_user_events: bool = True
    # 制作の後追い用: イベントが古い・未作成のシーンだけを、検証してから書く(generation.reextract_stale)
    only_stale: bool = False
    # まとめて更新用: 始める前に 1 回保存してあるので、1 シーンずつ呼ぶたびの自動保存は積まない
    # (自動保存は 30 件までなので、シーンの数だけ積むと古いものが押し出される)
    snapshot: bool = True


@app.post("/nodes/reextract")
async def reextract_nodes(body: ReextractIn) -> StreamingResponse:
    """選択した複数シーンのイベントを抽出し直す(親から順に逐次、SSE)。"""
    if not body.node_ids:
        raise HTTPException(400, "node_ids が空です")
    if body.snapshot:
        await snapshots.auto(store, "イベント作り直しの前", 60)
    try:
        base_url = await llama.ensure_running(store.get_settings())
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    return StreamingResponse(
        generation.reextract_stale(store, base_url, body.node_ids) if body.only_stale
        else generation.reextract_nodes(
            store, base_url, body.node_ids, body.include_downstream, body.keep_user_events
        ),
        media_type="text/event-stream",
    )


# ---- レンダリング(鑑賞モード) --------------------------------------

class PresetIn(BaseModel):
    id: str | None = None
    name: str
    person: str = "third"
    tone: str = ""
    params: str = "{}"


class RenderIn(BaseModel):
    preset_id: str
    pov_char: str | None = None
    from_node: str | None = None
    mode: str = "to_end"  # single | to_end
    # 構造モードの一括清書用。指定するとこのシーンだけを対象にする
    # (順序は正史・深さ順に並べ替える。前のシーンの散文に接続するため)
    node_ids: list[str] | None = None
    skip_existing: bool = False  # 既に清書済み(stale でない)シーンを飛ばす
    # 1 シーンあたりの目安の字数(None / 0 なら指定なし)。プロンプトの分量指示と
    # max_tokens の両方に効く
    target_chars: int | None = None


@app.get("/presets")
async def list_presets() -> list[dict[str, Any]]:
    return store.list_presets()


@app.post("/presets")
async def upsert_preset(body: PresetIn) -> dict[str, Any]:
    try:
        return store.upsert_preset(body.model_dump())
    except PermissionError as e:
        raise HTTPException(403, str(e))


@app.delete("/presets/{preset_id}")
async def delete_preset(preset_id: str) -> dict[str, str]:
    try:
        store.delete_preset(preset_id)
    except PermissionError as e:
        raise HTTPException(403, str(e))
    return {"status": "deleted"}


@app.get("/renders")
async def list_renders(
    preset_id: str, pov_char: str | None = None, group_id: str | None = None
) -> list[dict[str, Any]]:
    """正史パスのシーン一覧。group_id を渡すとその章だけ(島・分岐の章でも読める)。"""
    return store.list_renders(preset_id, pov_char, group_id)


@app.get("/renders/{node_id}")
async def get_render(node_id: str, preset_id: str, pov_char: str | None = None) -> dict[str, Any]:
    """単一シーンの最新清書(構造モードの清書タブ用)。

    /renders と違って正史パスに限らないので、分岐や島のシーンでも取れる。
    """
    return {"render": store.latest_render(node_id, preset_id, pov_char or None)}


@app.post("/render")
async def render(body: RenderIn) -> StreamingResponse:
    canon = store.canon_path()
    if body.node_ids is not None:
        # 一括清書: 前のシーンの散文に接続するので、必ず時系列順に並べ替える
        node_ids = sorted(
            dict.fromkeys(body.node_ids),
            key=lambda nid: (canon.index(nid) if nid in canon else len(canon) + len(store.path_to(nid))),
        )
        if body.skip_existing:
            node_ids = [
                nid
                for nid in node_ids
                if (r := store.latest_render(nid, body.preset_id, body.pov_char)) is None or r["stale"]
            ]
        if not node_ids:
            async def empty_stream():
                yield llm.sse({"done": True, "skipped": True})
            return StreamingResponse(empty_stream(), media_type="text/event-stream")
    else:
        if not canon:
            raise HTTPException(409, "正史パスにシーンがありません")
        start = body.from_node or canon[0]
        if start not in canon:
            raise HTTPException(404, "from_node が正史パス上にありません")
        node_ids = [start] if body.mode == "single" else canon[canon.index(start):]
    try:
        base_url = await llama.ensure_running(store.get_settings())
    except Exception as e:
        return _sse_error_response(str(e))
    async def stream():
        try:
            async for chunk in rendering.render_stream(
                store, base_url, node_ids, body.preset_id, body.pov_char, body.target_chars
            ):
                yield chunk
        finally:
            # 上書きされた清書の読み上げ音声を消す(変わらなかった文の音声は使い回すので残る)
            _schedule_audio_gc()

    return StreamingResponse(stream(), media_type="text/event-stream")


# ---- まとめて更新(docs/design/bulk-update.md) -----------------------

@app.get("/bulk-update/plan")
async def bulk_update_plan(include_branches: bool = False) -> dict[str, Any]:
    """古くなったイベント・章のまとめ・清書・台本を、実行する順に並べて返す(書き込まない)。"""
    return bulk_update.plan(store, include_branches)


@app.post("/bulk-update/start")
async def bulk_update_start() -> dict[str, Any]:
    """始める前の状態を保存する。保存できなければ始めさせない(無人で走るので、戻せることを先に確かめる)。"""
    try:
        snapshot = await snapshots.create_async(store, "まとめて更新の前", kind="auto")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"始める前の状態を保存できませんでした: {e}")
    return {"snapshot": snapshot}


# ---- 相談チャット ---------------------------------------------------

class ChatSendIn(BaseModel):
    chat_id: str | None = None
    anchor_node: str | None = None
    scope: str = "upto"  # upto | all
    message: str
    char_id: str | None = None  # 設定時は「キャラクターと話す」モード
    mode: str = "interview"  # interview | roleplay(char_id 設定時のみ意味を持つ)
    # 巻き戻し用。指定すると履歴をこの位置まで捨ててから message を積み直す
    replace_from: int | None = None
    # 再生成用。この位置の user 発言はそのままに、その往復の返事だけ作り直す(以降は残す)。
    # message は使わない
    replace_turn: int | None = None


@app.get("/chats")
async def list_chats() -> list[dict[str, Any]]:
    return [c for c in store.list_chats() if c.get("mode") != "production"]


@app.get("/chats/{chat_id}")
async def get_chat(chat_id: str) -> dict[str, Any]:
    chat = store.get_chat(chat_id)
    if chat is None:
        raise HTTPException(404, "chat not found")
    return chat


class ChatPatchIn(BaseModel):
    title: str | None = None


@app.patch("/chats/{chat_id}")
async def patch_chat(chat_id: str, body: ChatPatchIn) -> dict[str, Any]:
    """会話名の変更(空なら冒頭の発言を見出しに使う)。"""
    chat = store.set_chat_title(chat_id, body.title)
    if chat is None:
        raise HTTPException(404, "chat not found")
    return chat


@app.delete("/chats/{chat_id}/turn/{index}")
async def delete_chat_turn(chat_id: str, index: int, keep_user: bool = False) -> dict[str, Any]:
    """1 往復を履歴から削除する。keep_user=true なら返事だけを消す。"""
    chat = store.delete_chat_turn(chat_id, index, keep_user)
    if chat is None:
        raise HTTPException(404, "chat or message not found")
    return chat


@app.delete("/chats/{chat_id}/message/{index}")
async def delete_chat_message(chat_id: str, index: int) -> dict[str, Any]:
    """履歴の 1 件(キャラ同士の会話室の発言 / 演出指示)だけを削除する。"""
    chat = store.delete_chat_message(chat_id, index)
    if chat is None:
        raise HTTPException(404, "chat or message not found")
    return chat


class ChatMessagePatchIn(BaseModel):
    content: str


@app.patch("/chats/{chat_id}/message/{index}")
async def patch_chat_message(chat_id: str, index: int, body: ChatMessagePatchIn) -> dict[str, Any]:
    """作者の発言 1 件の本文を書き換える(返事はそのまま。作り直しは再生成で別に行う)。"""
    content = body.content.strip()
    if not content:
        raise HTTPException(400, "content is empty")
    chat = store.set_chat_message_content(chat_id, index, content)
    if chat is None:
        raise HTTPException(404, "chat or user message not found")
    return chat


class ChatBranchIn(BaseModel):
    index: int
    whole_turn: bool = False  # True なら index の往復の終わり(返事・ツール行)まで含める


@app.post("/chats/{chat_id}/branch")
async def branch_chat(chat_id: str, body: ChatBranchIn) -> dict[str, Any]:
    """履歴をその位置まで複製した新しい会話を作る(元の会話はそのまま)。"""
    chat = store.branch_chat(chat_id, body.index, body.whole_turn)
    if chat is None:
        raise HTTPException(404, "chat or message not found")
    return chat


@app.delete("/chats/{chat_id}")
async def delete_chat(chat_id: str) -> dict[str, str]:
    store.delete_chat(chat_id)
    return {"status": "deleted"}


class RoomSendIn(BaseModel):
    """キャラ同士の会話室(docs/design/chat.md §8)。作者は参加せず演出の指示だけ出す。"""

    chat_id: str | None = None
    anchor_node: str | None = None
    participants: list[str] | None = None  # 新規のとき必須(2〜6 人)。以後は chats に固定
    instruction: str | None = None  # 演出の指示(空なら指示なしで会話を進める)
    speaker: str | None = None  # 最初に話す人の指名(None = 前の話者の次)
    turns: int = 1  # 続けて話させる発言数(サーバー側で MAX_ROOM_TURNS に丸める)
    # 演出指示の編集・作り直し用。指定すると履歴をこの位置まで巻き戻してから進める
    replace_from: int | None = None


@app.post("/chat/room/send")
async def chat_room_send(body: RoomSendIn) -> StreamingResponse:
    try:
        base_url = await llama.ensure_running(store.get_settings())
    except Exception as e:
        return _sse_error_response(str(e))
    anchor = _default_anchor(body.anchor_node)
    return StreamingResponse(
        chat_agent.room_stream(
            store,
            base_url,
            body.chat_id,
            anchor,
            body.participants,
            body.instruction,
            body.speaker,
            body.turns,
            body.replace_from,
        ),
        media_type="text/event-stream",
    )


@app.post("/chat/send")
async def chat_send(body: ChatSendIn) -> StreamingResponse:
    if body.chat_id and (store.get_chat(body.chat_id) or {}).get("mode") == "production":
        raise HTTPException(400, "制作チャットは制作画面から開いてください")
    try:
        base_url = await llama.ensure_running(store.get_settings())
    except Exception as e:
        return _sse_error_response(str(e))
    anchor = _default_anchor(body.anchor_node)
    return StreamingResponse(
        chat_agent.chat_stream(
            store,
            base_url,
            body.chat_id,
            anchor,
            body.scope,
            body.message,
            body.char_id,
            body.mode,
            body.replace_from,
            body.replace_turn,
        ),
        media_type="text/event-stream",
    )


class ProductionPolicyIn(BaseModel):
    allowed_ids: list[str] | None = None
    protected_ids: list[str] = Field(default_factory=list)
    group_id: str | None = None


class ProductionViewIn(BaseModel):
    """送信時に作者が見ていた階層。chapter_id が無ければ作品全体。構造モード以外では view 自体を送らない"""
    chapter_id: str | None = Field(default=None, max_length=64)


def _production_view(body) -> dict[str, Any] | None:
    return production_agent.screen_view(store, body.view.chapter_id) if body.view else None


class ProductionIn(BaseModel):
    selected_node_ids: list[str] = Field(default_factory=list, max_length=1000)
    view: ProductionViewIn | None = None
    policy: ProductionPolicyIn = Field(default_factory=ProductionPolicyIn)
    chat_id: str | None = None
    message: str = Field(min_length=1, max_length=20000)
    execute: bool = False


class ProductionMemoryIn(BaseModel):
    content: str = Field(max_length=6000)
    revision: int = Field(ge=0)


class ProductionUsageIn(BaseModel):
    selected_node_ids: list[str] = Field(default_factory=list, max_length=1000)
    view: ProductionViewIn | None = None
    policy: ProductionPolicyIn = Field(default_factory=ProductionPolicyIn)
    chat_id: str | None = None
    message: str = Field(default="", max_length=20000)
    execute: bool = False


@app.post("/production/token_usage")
async def production_token_usage(body: ProductionUsageIn) -> dict[str, Any]:
    chat = store.get_chat(body.chat_id) if body.chat_id else None
    if body.chat_id and (chat is None or chat.get("mode") != "production"):
        raise HTTPException(404, "制作の会話がありません")
    with _bad_request():
        policy = production_agent.ProductionPolicy(store, **body.policy.model_dump())
        selection = production_agent.selected_nodes(store, body.selected_node_ids)
        view = _production_view(body)
    history = list(chat["messages"]) if chat else []
    if body.message.strip():
        history.append({"role": "user", "content": body.message.strip(), "selected_nodes": selection, **({"view": view} if view else {})})
    messages = production_agent.build_messages(store, history, body.message.strip(), body.execute, policy,
        production_agent.production_memory.read(store)["checkpoint"], [], [], selection=selection, view=view)
    settings = store.get_settings()
    return await production_agent.context_usage(store, llm.resolve_base_url(settings),
                                                messages, body.execute)


@app.get("/production/memory")
async def production_memory_get():
    return production_agent.production_memory.read(store)


@app.get("/production/memory/history")
async def production_memory_history():
    return production_agent.production_memory.history(store)


@app.put("/production/memory")
async def production_memory_put(body: ProductionMemoryIn):
    try:
        return production_agent.production_memory.write(store, body.content, "作者による修正", "user", expected_revision=body.revision)
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.delete("/production/memory")
async def production_memory_reset(revision: int):
    try:
        return production_agent.production_memory.reset(store, revision)
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.get("/production/chats")
async def production_chats() -> list[dict[str, Any]]:
    return [c for c in store.list_chats() if c.get("mode") == "production"]


@app.get("/production/status")
async def production_status() -> dict[str, bool]:
    return {"active": production_agent.gate.active}


class ProductionPauseIn(BaseModel):
    run_id: str = Field(min_length=1, max_length=64)
    paused: bool


@app.post("/production/pause")
async def production_pause(body: ProductionPauseIn) -> dict[str, bool]:
    run = production_agent.gate.run
    if run is None or run.id != body.run_id:
        raise HTTPException(409, "指定した制作は終了しています")
    if not body.paused and production_agent.gate.inflight > 1:
        raise HTTPException(409, "手動操作の保存が完了してから再開してください")
    try:
        run.set_paused(body.paused)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"paused": run.paused}


class ProductionInstructionIn(BaseModel):
    selected_node_ids: list[str] = Field(default_factory=list, max_length=1000)
    view: ProductionViewIn | None = None
    run_id: str = Field(min_length=1, max_length=64)
    instruction_id: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=20000)


@app.post("/production/instruction")
async def production_instruction(body: ProductionInstructionIn) -> dict[str, Any]:
    run = production_agent.gate.run
    if run is None or run.id != body.run_id:
        raise HTTPException(409, "指定した制作は終了しています。次の依頼として送ってください")
    if not body.message.strip():
        raise HTTPException(400, "途中指示を入力してください")
    try:
        existing = next((m for m in run.history if m.get("instruction", {}).get("id") == body.instruction_id), None)
        # 再送では受付済みの名称を保持する。受付後に改名・削除されても二重登録しない。
        # 階層は None(構造モード外) / ""(作品全体) / 章ID で照合する
        view_key = None if body.view is None else body.view.chapter_id or ""
        same_view = existing is not None and (existing["view"].get("chapter_id") or "" if "view" in existing else None) == view_key
        if same_view and [n["id"] for n in existing.get("selected_nodes", [])] == list(dict.fromkeys(body.selected_node_ids)):
            selection, view = existing.get("selected_nodes", []), existing.get("view")
        else:
            selection, view = production_agent.selected_nodes(store, body.selected_node_ids), _production_view(body)
        return run.submit(body.instruction_id, body.message.strip(), selection, view)
    except ValueError as e:
        raise HTTPException(409, str(e))


class ProductionSuggestIn(BaseModel):
    chat_id: str = Field(min_length=1, max_length=64)


_production_suggest_task: asyncio.Task | None = None


def _cancel_production_suggest() -> None:
    task = _production_suggest_task
    if task is not None and not task.done():
        task.cancel()


@app.post("/production/suggest")
async def production_suggest_post(body: ProductionSuggestIn) -> dict[str, Any]:
    """直前の応答に合わせた依頼候補。設定が無効、LLM 未起動、生成失敗、送信による打ち切りは空を返す
    (画面は固定の候補を出したままにするので、失敗をエラーとして扱わない)。

    generated は LLM が判断できたか。false のとき、画面は固定の「この案で進めて」を代わりに出す
    (true で空なら「進める案が無い」という判断なので出さない)。"""
    global _production_suggest_task
    settings = store.get_settings()
    unavailable: dict[str, Any] = {"suggestions": [], "generated": False}
    if settings.get("chat_dynamic_suggestions") == "0":
        return unavailable
    base_url = llm.resolve_base_url(settings)
    if not await llm.health(base_url):
        return unavailable
    _cancel_production_suggest()
    task = asyncio.create_task(production_suggest.suggest(store, base_url, body.chat_id))
    _production_suggest_task = task
    try:
        return {"suggestions": await task, "generated": True}
    except asyncio.CancelledError:
        task.cancel()
        return unavailable
    except Exception:  # noqa: BLE001
        return unavailable
    finally:
        if _production_suggest_task is task:
            _production_suggest_task = None


class ProductionUndoIn(BaseModel):
    chat_id: str = Field(min_length=1, max_length=64)
    snapshot_id: str = Field(min_length=1, max_length=64)


@app.post("/production/undo")
async def production_undo_run(body: ProductionUndoIn) -> dict[str, Any]:
    """制作の 1 回の作業を作業前のスナップショットへ戻す(production_undo)。成功したらフロントはリロードする。"""
    if production_agent.gate.active:
        raise HTTPException(409, "制作中は元に戻せません。終了を待ってください")
    if production_agent.gate.inflight > 1:
        raise HTTPException(409, "ほかの処理が終わってから元に戻してください")
    try:
        result = production_undo.undo(store, body.chat_id, body.snapshot_id)
    except ValueError as e:
        raise HTTPException(409, str(e))
    except KeyError:
        raise HTTPException(404, "snapshot not found")
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    _schedule_audio_gc()
    return result


@app.post("/production/send")
async def production_send(body: ProductionIn) -> StreamingResponse:
    if not body.message.strip():
        raise HTTPException(400, "依頼を入力してください")
    if body.chat_id and (store.get_chat(body.chat_id) or {}).get("mode") != "production":
        raise HTTPException(404, "制作チャットが見つかりません")
    with _bad_request():
        selection = production_agent.selected_nodes(store, body.selected_node_ids)
        view = _production_view(body)
    # 依頼候補の生成が残っていると、開始待ち(gate.begin)とモデルの順番待ちが延びる。送信を優先して打ち切る
    _cancel_production_suggest()
    try:
        await production_agent.gate.begin()
    except (RuntimeError, TimeoutError) as e:
        raise HTTPException(409, str(e) or "ほかの処理の終了を待っています。少し待ってから実行してください")
    with _bad_request():
        policy = production_agent.ProductionPolicy(store, **body.policy.model_dump())
    try:
        base_url = await llama.ensure_running(store.get_settings())
    except Exception as e:
        production_agent.gate.active = False
        return _sse_error_response(str(e))
    def image_hook(requests: list[dict[str, Any]]):
        # 制作で作った人物・場所の画像と generate_images の予約(docs/design/image-gen.md §14)
        return auto_images.run(store, requests, llm_base_url=base_url, ensure_comfy=comfy_mgr.ensure_running)

    return StreamingResponse(
        production_agent.stream(store, base_url, body.chat_id, body.message, body.execute, _schedule_audio_gc, policy=policy, selection=selection,
                                image_hook=image_hook, view=view),
        media_type="text/event-stream",
    )


class ChatSuggestIn(BaseModel):
    chat_id: str | None = None
    anchor_node: str | None = None
    scope: str = "upto"
    char_id: str | None = None  # token_usage 用(キャラモードの新規チャット)
    mode: str = "interview"
    participants: list[str] | None = None  # token_usage 用(会話室の新規チャット)


@app.post("/chat/token_usage")
async def chat_token_usage(body: ChatSuggestIn) -> dict[str, Any]:
    """相談チャットのコンテキスト使用量。ctx_size は設定値(llama-server の
    --ctx-size に渡している値)。サーバー未起動時は文字数からの概算を返す。"""
    settings = store.get_settings()
    base_url = llm.resolve_base_url(settings)
    anchor = _default_anchor(body.anchor_node)
    usage = await chat_agent.token_usage(
        store, base_url, body.chat_id, anchor, body.scope, body.char_id, body.mode, body.participants
    )
    return {**usage, "ctx_size": llm.resolve_ctx_size(settings)}


@app.post("/chat/suggest_questions")
async def chat_suggest_questions(body: ChatSuggestIn) -> dict[str, Any]:
    """内容ベースの候補(相談は質問、キャラとの会話は質問か台詞・行動、会話室は演出の指示)。
    設定が無効、LLM 未起動、生成失敗のときは空を返す
    (UI 側は固定の候補を出したままにするので、失敗をエラーとして扱わない)。"""
    settings = store.get_settings()
    if settings.get("chat_dynamic_suggestions") == "0":
        return {"questions": []}
    base_url = llm.resolve_base_url(settings)
    if not await llm.health(base_url):
        return {"questions": []}
    anchor = _default_anchor(body.anchor_node)
    try:
        questions = await chat_agent.suggest_questions(
            store, base_url, body.chat_id, anchor, body.scope, body.char_id, body.mode
        )
    except Exception:  # noqa: BLE001
        return {"questions": []}
    return {"questions": questions}


# ---- スナップショット(バックアップ) --------------------------------

class SnapshotIn(BaseModel):
    label: str = ""


@app.get("/snapshots")
async def list_snapshots() -> dict[str, Any]:
    return {"snapshots": snapshots.list_snapshots(store)}


@app.post("/snapshots")
async def create_snapshot(body: SnapshotIn) -> dict[str, Any]:
    try:
        return await snapshots.create_async(store, body.label, kind="manual")
    except RuntimeError as e:
        raise HTTPException(400, str(e))


@app.post("/snapshots/{snap_id}/restore")
async def restore_snapshot(snap_id: str) -> dict[str, Any]:
    """スナップショットの時点に戻す。成功したらフロントはリロードする。"""
    try:
        snapshots.restore(store, snap_id)
    except KeyError:
        raise HTTPException(404, "snapshot not found")
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    _schedule_audio_gc()  # 戻した時点の清書で使う音声だけを残す(消した分は読むときに作り直す)
    return {"restored": snap_id, "root": store.root}


@app.delete("/snapshots/{snap_id}")
async def delete_snapshot(snap_id: str) -> dict[str, str]:
    try:
        if not snapshots.delete(store, snap_id):
            raise HTTPException(404, "snapshot not found")
    except OSError as e:
        raise HTTPException(500, f"スナップショットを削除できませんでした: {snap_id}: {e}")
    return {"status": "deleted"}


# ---- 外部バックアップ(zip 書き出し。docs/design/backup.md) ----------

class BackupExportIn(BaseModel):
    path: str
    include_snapshots: bool = False


class BackupConfigIn(BaseModel):
    enabled: bool | None = None
    dir: str | None = None
    keep: int | None = None
    inside: bool | None = None  # True でライブラリの中(<root>/backups/)に置く


class BackupPathIn(BaseModel):
    path: str


class BackupRestoreIn(BaseModel):
    path: str
    dest_root: str


# 自動バックアップの多重起動を防ぐ(起動直後の遅延実行とライブラリ切替が重なりうる)
_backup_lock = asyncio.Lock()


async def _write_backup(dest: str, *, include_snapshots: bool, kind: str) -> dict[str, Any]:
    """DB のコピーはループ上で、zip 書き出しはスレッドで(設計 §書き出しの実装)。"""
    root = str(store.root)  # 書き出し中のライブラリ切替で assets の出所がずれないよう控える
    db_copy = backup.prepare_db(store)
    try:
        return await asyncio.to_thread(
            backup.write_zip,
            db_copy,
            root,
            dest,
            include_snapshots=include_snapshots,
            kind=kind,
        )
    finally:
        backup.cleanup(db_copy)


async def _run_auto_backup(force: bool = False) -> dict[str, Any]:
    async with _backup_lock:
        root = store.root
        plan = backup.plan_auto(store, force=force)
        if plan is None:
            return {"skipped": True, "config": backup.get_config(store)}
        result = await _write_backup(plan["dest"], include_snapshots=False, kind="auto")
        if store.root != root:
            # zip 書き出し中にライブラリが切り替わった。settings への記録は今の
            # (別の)ライブラリに落ちてしまうので諦める(元のライブラリは次回の
            # 契機で撮り直される)。古い zip の整理だけは plan の対象で行う
            removed = backup.rotate(plan["dir"], plan["name"], plan["keep"])
        else:
            removed = backup.record_auto(store, plan, result)
    return {"skipped": False, "removed": removed, **result, "config": backup.get_config(store)}


async def _auto_backup_quietly() -> None:
    """失敗してもアプリは止めない(保存先が外付けで未接続、などが普通に起こる)。"""
    try:
        result = await _run_auto_backup()
        if not result.get("skipped"):
            print(f"[backup] 自動バックアップを保存しました: {result['path']}")
    except Exception as e:  # noqa: BLE001
        print(f"[backup] 自動バックアップに失敗: {e}")


async def _deferred_auto_backup() -> None:
    # 再利用 sidecar ではレンダラが起動直後に /library/switch を投げてくるので、
    # 先走って別のライブラリを撮らないよう少し待つ
    await asyncio.sleep(15)
    await _auto_backup_quietly()


@app.get("/backup/config")
async def get_backup_config() -> dict[str, Any]:
    config = backup.get_config(store)
    return {**config, "entries": backup.list_backups(config["dir"])}


@app.put("/backup/config")
async def put_backup_config(body: BackupConfigIn) -> dict[str, Any]:
    config = backup.set_config(
        store, enabled=body.enabled, dir=body.dir, keep=body.keep, inside=body.inside
    )
    return {**config, "entries": backup.list_backups(config["dir"])}


@app.get("/backup/suggested_name")
async def backup_suggested_name() -> dict[str, str]:
    """保存ダイアログの既定ファイル名(ライブラリ名 + 日時)。"""
    return {"name": backup.suggested_name(store)}


@app.post("/backup/export")
async def export_backup(body: BackupExportIn) -> dict[str, Any]:
    if not store.root:
        raise HTTPException(400, "ライブラリが未設定のためバックアップできません")
    try:
        return await _write_backup(
            body.path, include_snapshots=body.include_snapshots, kind="manual"
        )
    except OSError as e:
        raise HTTPException(400, f"書き出せません: {e}")


@app.post("/backup/auto")
async def run_auto_backup(force: bool = False) -> dict[str, Any]:
    if not store.root:
        raise HTTPException(400, "ライブラリが未設定のためバックアップできません")
    try:
        return await _run_auto_backup(force=force)
    except OSError as e:
        raise HTTPException(400, f"書き出せません: {e}")


@app.post("/backup/inspect")
async def inspect_backup(body: BackupPathIn) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(backup.inspect, body.path)
    except KeyError:
        raise HTTPException(404, "バックアップが見つかりません")
    except (OSError, zipfile.BadZipFile) as e:
        raise HTTPException(400, f"読めません: {e}")


@app.post("/backup/restore")
async def restore_backup(body: BackupRestoreIn) -> dict[str, Any]:
    """新しいライブラリとして展開する。切替とリロードはフロントが行う。"""
    try:
        return await asyncio.to_thread(backup.restore, body.path, body.dest_root)
    except KeyError:
        raise HTTPException(404, "バックアップが見つかりません")
    except FileExistsError as e:
        raise HTTPException(409, str(e))
    except (OSError, ValueError, zipfile.BadZipFile) as e:
        raise HTTPException(400, f"展開できません: {e}")


# ---- settings -------------------------------------------------------

@app.get("/settings")
async def get_settings() -> dict[str, str]:
    return store.get_settings()


@app.put("/settings")
async def put_settings(body: SettingsPut) -> dict[str, str]:
    if len(body.values.get(chat_rules.KEY, "")) > chat_rules.MAX_CHARS:
        raise HTTPException(422, "制作エージェントへの指示は6000文字以内で指定してください")
    store.set_settings(body.values)
    if any(k.startswith("tts_") for k in body.values):
        _schedule_audio_gc()  # 声やエンジンを変えると、前の設定で作った音声は使われなくなる
    return store.get_settings()
