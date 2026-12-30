import asyncio
import json

import httpx
import pytest

import comfy
import comfy_installer as ci
import image_gen


def _asset(name, size=100):
    return {"name": name, "browser_download_url": f"https://example.com/{name}", "size": size}


def test_build_release_picks_portable_variants_nvidia_first():
    raw = {
        "tag_name": "v0.34.0",
        "published_at": "2026-08-26T00:00:00Z",
        "html_url": "https://example.com/v0.34.0",
        "assets": [
            _asset("ComfyUI_windows_portable_amd.7z", 10),
            _asset("ComfyUI_windows_portable_nvidia.7z", 20),
            _asset("ComfyUI_windows_portable_nvidia_cu126.7z", 19),
            _asset("something-else.zip"),
        ],
    }
    rel = ci._build_release(raw)
    assert rel is not None
    assert rel["tag"] == "v0.34.0"
    assert [v["backend"] for v in rel["variants"]] == ["nvidia", "nvidia_cu126", "amd"]
    assert rel["variants"][0]["asset_url"].endswith("ComfyUI_windows_portable_nvidia.7z")


def test_build_release_without_portable_assets_is_none():
    assert ci._build_release({"tag_name": "x", "assets": [_asset("source.zip")]}) is None


def test_extra_model_paths_yaml_quotes_base_path():
    text = ci.extra_model_paths_text(r"D:\ai-models\diffusion\comfyui")
    assert "base_path: 'D:\\ai-models\\diffusion\\comfyui'" in text
    assert "  checkpoints: checkpoints" in text
    assert "  loras: loras" in text
    assert text.startswith("story_graph:\n")


def test_write_extra_model_paths_removes_when_empty(tmp_path):
    (tmp_path / "ComfyUI").mkdir()
    target = ci.write_extra_model_paths(tmp_path, r"D:\x")
    assert target.exists()
    ci.write_extra_model_paths(tmp_path, "")
    assert not target.exists()


def test_t2i_workflow_wires_nodes():
    wf = comfy.build_t2i_workflow(checkpoint="Qwen-Rapid-AIO.safetensors", positive="a girl", seed=7)
    assert wf["1"]["inputs"]["ckpt_name"] == "Qwen-Rapid-AIO.safetensors"
    ks = wf["6"]["inputs"]
    assert ks["model"] == ["2", 0]  # shift ノードを経由
    assert ks["positive"] == ["3", 0] and ks["negative"] == ["4", 0]
    assert ks["seed"] == 7 and ks["steps"] == comfy.DEFAULT_STEPS and ks["cfg"] == comfy.DEFAULT_CFG
    assert wf["3"]["inputs"]["text"] == "a girl"
    assert wf["7"]["inputs"]["vae"] == ["1", 2]
    assert wf["8"]["class_type"] == "SaveImage"


def _only_variant(monkeypatch, **values):
    """variants.json の代わりに組を 1 つだけにする(リポジトリの variants.json のモデル名に依らない)。"""
    v = {"id": "only", "label": "テスト", "t2i": "ref_t2i", "edit": "scene_edit", "values": values}
    monkeypatch.setattr(comfy, "list_variants", lambda: [v])
    return v


def test_character_workflow_uses_variant_values_and_suffix(monkeypatch):
    _only_variant(monkeypatch, checkpoint="ckpt.safetensors", steps=8, cfg=1.5, shift=2.0)
    # 設定の steps / cfg / shift はもう使わない(組の values が持つ)
    settings = {"comfy_checkpoint": "old.safetensors", "comfy_steps": "4", "comfy_cfg": "3"}
    wf = image_gen.character_workflow(settings, "red hair, blue eyes,", seed=1)
    pos = wf["3"]["inputs"]["text"]
    assert pos.startswith("red hair, blue eyes, full body standing portrait")
    assert wf["1"]["inputs"]["ckpt_name"] == "ckpt.safetensors"
    assert wf["6"]["inputs"]["steps"] == 8 and wf["6"]["inputs"]["cfg"] == 1.5
    assert wf["2"]["inputs"]["shift"] == 2.0


def test_checkpoint_falls_back_to_old_setting_and_reports_when_missing(monkeypatch):
    import pytest

    _only_variant(monkeypatch)
    wf = image_gen.character_workflow({"comfy_checkpoint": "old.safetensors"}, "x", seed=1)
    assert wf["1"]["inputs"]["ckpt_name"] == "old.safetensors"
    assert wf["6"]["inputs"]["steps"] == comfy.DEFAULT_STEPS  # 書いていない steps は既定値
    with pytest.raises(RuntimeError, match="checkpoint"):
        image_gen.character_workflow({}, "x")


def test_unfilled_placeholder_is_reported_before_sending():
    import pytest

    with pytest.raises(comfy.MissingValuesError) as e:
        comfy.build_t2i_workflow(positive="p", seed=1)  # checkpoint が無い
    assert e.value.names == ["checkpoint"]


def test_store_keeps_ref_image_columns():
    import db
    from store import Store

    store = Store(db.connect(":memory:"))
    c = store.create_character({"name": "A"})
    updated = store.update_character(c["id"], {"ref_image_path": "abc.png", "ref_image_prompt": "p"})
    assert updated["ref_image_path"] == "abc.png" and updated["ref_image_prompt"] == "p"


def test_edit_workflow_wires_reference_images():
    wf = comfy.build_edit_workflow(checkpoint="c.safetensors", positive="p", ref_images=["a.png", "b.png"], seed=3)
    assert wf["10"]["inputs"]["image"] == "a.png" and wf["11"]["inputs"]["image"] == "b.png"
    enc = wf["3"]["inputs"]
    assert enc["image1"] == ["10", 0] and enc["image2"] == ["11", 0] and "image3" not in enc
    assert enc["vae"] == ["1", 2] and wf["4"]["inputs"]["image1"] == ["10", 0]
    assert wf["6"]["inputs"]["positive"] == ["3", 0]
    assert wf["5"]["inputs"]["width"] == 1216


def test_edit_workflow_limits_refs():
    import pytest

    with pytest.raises(ValueError):
        comfy.build_edit_workflow(checkpoint="c", positive="p", ref_images=["1", "2", "3", "4"])
    with pytest.raises(ValueError):
        comfy.build_edit_workflow(checkpoint="c", positive="p", ref_images=[])


def test_scene_workflow_falls_back_to_t2i_without_refs():
    settings = {"comfy_checkpoint": "c.safetensors"}
    wf = image_gen.scene_workflow(settings, "a quiet street", [], seed=1)
    assert wf["3"]["class_type"] == "CLIPTextEncode"
    assert wf["3"]["inputs"]["text"].startswith("a quiet street, cinematic illustration")
    wf2 = image_gen.scene_workflow(settings, "two people", ["r.png"], seed=1)
    assert wf2["3"]["class_type"] == "TextEncodeQwenImageEditPlus"


def test_select_scene_refs_keeps_cast_order_and_limit():
    chars = [{"id": "a", "ref_image_path": None}, {"id": "b", "ref_image_path": "b.png"},
             {"id": "c", "ref_image_path": "c.png"}, {"id": "d", "ref_image_path": "d.png"},
             {"id": "e", "ref_image_path": "e.png"}]
    assert [c["id"] for c in image_gen.select_scene_refs(chars)] == ["b", "c", "d"]


def test_scene_notes_label_refs_and_place():
    node = {"title": "T", "beat": "本文", "cast": ["a", "b"]}
    chars = [{"id": "a", "name": "A", "ref_image_path": "a.png", "appearance": "赤髪"}, {"id": "b", "name": "B"}]
    notes = image_gen._scene_notes(node, chars, image_gen.select_scene_refs(chars), {"name": "港", "description": "古い"})
    assert "- A: image1 (has reference image); appearance: 赤髪" in notes
    assert "- B: no reference image" in notes
    assert "Place: 港 — 古い" in notes


def test_instructions_are_appended_to_notes():
    assert image_gen._with_instructions("N", None) == "N"
    assert image_gen._with_instructions("N", "  ") == "N"
    out = image_gen._with_instructions("N", "夕方の逆光で")
    assert out.startswith("N\n\n") and out.endswith("夕方の逆光で") and "priority" in out


def test_store_keeps_image_gen_state():
    import db
    from store import Store

    store = Store(db.connect(":memory:"))
    n = store.append_node({"beat": "b", "cast": []})
    store.set_node_image_gen(n["id"], prompt="p", instructions="i", seed=7, ref_chars=["a", "b"])
    got = store.get_node(n["id"])
    assert got["image_prompt"] == "p" and got["image_instructions"] == "i" and got["image_seed"] == 7
    assert got["image_ref_chars"] == ["a", "b"]
    store.set_node_image_gen(n["id"], prompt=None, instructions=None, seed=None, ref_chars=None)
    assert store.get_node(n["id"])["image_ref_chars"] is None


def test_clean_prompt_strips_fences_and_quotes():
    assert image_gen._clean_prompt('"anime style, red hair"') == "anime style, red hair"
    assert image_gen._clean_prompt("```text\nanime style\n```") == "anime style"
    assert image_gen._clean_prompt("  plain  ") == "plain"


def test_variants_include_default_and_lora():
    ids = [v["id"] for v in comfy.list_variants()]
    assert ids[0] == "default" and "zeniji" in ids
    assert comfy.get_variant("nope")["id"] == "default"  # 不明な id は既定に落ちる
    assert comfy.get_variant(None)["id"] == "default"


def test_lora_variant_inserts_loader_between_checkpoint_and_sampling():
    v = comfy.get_variant("zeniji")
    wf = comfy.build_t2i_workflow(template=v["t2i"], extra_values=v["values"], checkpoint="c", positive="p", seed=1)
    assert wf["9"]["class_type"] == "LoraLoaderModelOnly"
    assert wf["9"]["inputs"]["lora_name"] == "qwen-image-zeniji.safetensors"
    assert wf["9"]["inputs"]["strength_model"] == 1.0 and wf["9"]["inputs"]["model"] == ["1", 0]
    assert wf["2"]["inputs"]["model"] == ["9", 0]
    wf2 = comfy.build_edit_workflow(
        template=v["edit"], extra_values=v["values"], checkpoint="c", positive="p", ref_images=["a.png"], seed=1
    )
    assert wf2["9"]["inputs"]["lora_name"] == "qwen-image-zeniji.safetensors" and "11" not in wf2
    # 既定の組には LoRA ノードが無い
    assert "9" not in comfy.build_t2i_workflow(checkpoint="c", positive="p", seed=1)


def test_scene_workflow_honours_variant():
    settings = {"comfy_checkpoint": "c.safetensors"}
    wf = image_gen.scene_workflow(settings, "x", ["r.png"], seed=1, variant="zeniji")
    assert wf["9"]["class_type"] == "LoraLoaderModelOnly"
    assert "9" not in image_gen.scene_workflow(settings, "x", ["r.png"], seed=1)
    assert "9" not in image_gen.character_workflow(settings, "x", seed=1, variant="missing")


def test_optional_node_is_dropped_and_rewired_when_value_missing():
    v = comfy.get_variant("krea2")
    wf = comfy.build_t2i_workflow(template=v["t2i"], extra_values=v["values"], checkpoint="c", positive="p", seed=1)
    assert "9" not in wf  # 画風 LoRA(lora 未指定)は外れる
    assert wf["2"]["inputs"]["model"] == ["1", 0]  # ModelSamplingFlux は UNETLoader に直結
    assert wf["1"]["class_type"] == "UNETLoader" and wf["1"]["inputs"]["unet_name"] == "krea2_turbo_bf16.safetensors"
    assert wf["20"]["inputs"]["type"] == "krea2"
    assert "_optional" not in json.dumps(wf)
    v2 = comfy.get_variant("krea2_zeniji")
    wf2 = comfy.build_t2i_workflow(template=v2["t2i"], extra_values=v2["values"], checkpoint="c", positive="p", seed=1)
    assert wf2["9"]["inputs"]["lora_name"] == "krea2-zeniji-style.safetensors" and wf2["2"]["inputs"]["model"] == ["9", 0]


def test_krea2_edit_workflow_keeps_identity_lora_and_reference_wiring():
    v = comfy.get_variant("krea2")
    wf = comfy.build_edit_workflow(
        template=v["edit"], extra_values=v["values"], checkpoint="c", positive="p", ref_images=["a.png", "b.png"], seed=3
    )
    assert wf["9"]["inputs"]["lora_name"] == "krea2_identity_edit_v1_2.safetensors"
    assert "13" not in wf and wf["2"]["inputs"]["model"] == ["9", 0]  # 画風 LoRA 無し → identity に直結
    enc = wf["3"]["inputs"]
    assert enc["image1"] == ["10", 0] and enc["image2"] == ["11", 0] and "image3" not in enc and "12" not in wf
    assert wf["26"]["inputs"]["reference_latents_method"] == "index_timestep_zero"
    assert wf["22"]["inputs"]["positive"] == ["26", 0] and wf["22"]["inputs"]["cfg"] == 1.0
    assert wf["24"]["inputs"]["steps"] == 8 and wf["25"]["inputs"]["noise_seed"] == 3
    assert wf["2"]["inputs"]["max_shift"] == 1.15
    v2 = comfy.get_variant("krea2_zeniji")
    wf2 = comfy.build_edit_workflow(
        template=v2["edit"], extra_values=v2["values"], checkpoint="c", positive="p", ref_images=["a.png"], seed=3
    )
    assert wf2["13"]["inputs"]["model"] == ["9", 0] and wf2["2"]["inputs"]["model"] == ["13", 0]


def test_variant_values_override_arguments():
    wf = image_gen.scene_workflow({}, "x", [], seed=1, variant="krea2")
    assert wf["24"]["inputs"]["steps"] == 8 and wf["22"]["inputs"]["cfg"] == 1.0


def test_default_workflow_setting_picks_the_variant():
    settings = {"comfy_workflow": "krea2"}
    assert image_gen.resolve_variant(settings, None)["id"] == "krea2"
    assert image_gen.scene_workflow(settings, "x", [], seed=1)["1"]["class_type"] == "UNETLoader"
    # 生成ウインドウで選んだ組(保存済みの組)が設定より優先
    assert image_gen.resolve_variant(settings, "zeniji")["id"] == "zeniji"
    # 不明な id は設定の既定、設定も不明なら先頭
    assert image_gen.resolve_variant(settings, "missing")["id"] == "krea2"
    assert image_gen.resolve_variant({"comfy_workflow": "gone"}, None)["id"] == "default"


def test_variant_models_lists_loader_files_by_folder():
    models = comfy.variant_models(comfy.get_variant("krea2"))
    by_key = {m["key"]: m for m in models}
    assert by_key["unet"]["folder"] == "diffusion_models" and by_key["unet"]["name"] == "krea2_turbo_bf16.safetensors"
    assert by_key["clip"]["folder"] == "text_encoders" and by_key["vae"]["folder"] == "vae"
    assert by_key["identity_lora"]["folder"] == "loras"
    assert "lora" not in by_key  # 画風 LoRA は _optional で外れる組
    assert "lora" in {m["key"] for m in comfy.variant_models(comfy.get_variant("krea2_zeniji"))}
    v = {"id": "x", "t2i": "ref_t2i", "edit": "scene_edit", "values": {}}
    assert comfy.variant_models(v) == [{"key": "checkpoint", "folder": "checkpoints", "name": ""}]
    assert comfy.variant_models(v, {"checkpoint": "old.safetensors"})[0]["name"] == "old.safetensors"


def test_effect_workflow_keeps_source_size_and_passes_instruction_as_is():
    wf = image_gen.effect_workflow({}, " モノクロの鉛筆画にして。クロスハッチングを入れて ", "story-graph/a.png", seed=3)
    assert wf["10"]["inputs"]["image"] == "story-graph/a.png"
    assert "11" not in wf and "12" not in wf
    assert wf["3"]["inputs"]["prompt"] == "モノクロの鉛筆画にして。クロスハッチングを入れて"  # 接尾辞を足さない
    assert wf["3"]["inputs"]["image1"] == ["13", 0] and wf["13"]["class_type"] == "ImageScaleToTotalPixels"
    # 最初の latent は元の画像(縮めたもの)から作る = 縦横比は元の画像のまま
    assert wf["6"]["inputs"]["latent_image"] == ["5", 0] and wf["5"]["inputs"]["pixels"] == ["13", 0]
    assert wf["6"]["inputs"]["seed"] == 3 and wf["1"]["class_type"] == "CheckpointLoaderSimple"


def test_effect_variant_falls_back_to_one_with_effect(monkeypatch):
    plain = {"id": "plain", "label": "効果なし", "t2i": "ref_t2i", "edit": "scene_edit", "values": {}}
    fx = {"id": "fx", "label": "効果あり", "t2i": "ref_t2i", "edit": "scene_edit", "effect": "image_effect", "values": {}}
    monkeypatch.setattr(comfy, "list_variants", lambda: [plain, fx])
    assert image_gen.resolve_effect_variant({"comfy_workflow": "plain"}, None)["id"] == "fx"
    assert image_gen.resolve_effect_variant({}, "plain")["id"] == "fx"
    monkeypatch.setattr(comfy, "list_variants", lambda: [plain])
    with pytest.raises(RuntimeError, match="加工に使えるワークフロー"):
        image_gen.resolve_effect_variant({}, None)


def test_ref_label_is_only_applied_when_variant_asks():
    assert image_gen.apply_ref_label("image1 and <image2>, image10, reimage1", "<image{n}>") == (
        "<image1> and <image2>, image10, reimage1"
    )
    wf = image_gen.scene_workflow({"comfy_checkpoint": "c"}, "the man from image1", ["a.png"], seed=1)
    assert wf["3"]["inputs"]["prompt"].startswith("the man from image1, ")


def test_choose_scene_focus_keeps_only_known_ids_and_falls_back(monkeypatch):
    import asyncio
    import llm

    chars = [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}, {"id": "c", "name": "C"}, {"id": "d", "name": "D"}]
    node = {"beat": "B と D が言い争う。A は黙って見ている。"}

    def run(answer):
        async def chat_json(messages, **kwargs):
            assert messages[0]["content"] == image_gen.FOCUS_SYSTEM
            if isinstance(answer, Exception):
                raise answer
            return answer
        monkeypatch.setattr(llm, "chat_json", chat_json)
        return [c["id"] for c in asyncio.run(image_gen.choose_scene_focus(node, chars, base_url="x"))]

    assert run({"character_ids": ["d", "zzz", "b", "d"]}) == ["d", "b"]  # 選んだ順、重複と不明は捨てる
    assert run({"character_ids": ["a", "b", "c", "d"]}) == ["a", "b", "c"]  # 手本の上限まで
    assert run({"character_ids": []}) == ["a", "b", "c", "d"]  # 空なら cast 順のまま
    assert run(RuntimeError("down")) == ["a", "b", "c", "d"]  # 失敗しても描ける

    async def never(*args, **kwargs):
        raise AssertionError("called")
    monkeypatch.setattr(llm, "chat_json", never)
    assert asyncio.run(image_gen.choose_scene_focus(node, chars[:1], base_url="x")) == chars[:1]  # 1 人以下なら呼ばない


def test_focus_rules_include_the_object_of_the_action():
    """退場した人物(遺体など)も出来事の対象なら描く(2026-10-17 ユーザー指摘「他人の死体が描かれるのは変」)。"""
    assert "出来事の対象" in image_gen.FOCUS_SYSTEM and "遺体" in image_gen.FOCUS_SYSTEM
    assert "object of the action" in image_gen.SCENE_PROMPT_SYSTEM and "a body" in image_gen.SCENE_PROMPT_SYSTEM


def test_scene_notes_lists_left_out_cast():
    node = {"title": "t", "beat": "b"}
    chars = [{"id": "a", "name": "A", "ref_image_path": "a.png"}, {"id": "b", "name": "B"}]
    notes = image_gen._scene_notes(node, chars[:1], image_gen.select_scene_refs(chars[:1]), None, others=chars[1:])
    assert "- A: image1" in notes and "NOT in the picture (leave them out): B" in notes and "- B:" not in notes
    assert "NOT in the picture" not in image_gen._scene_notes(node, chars, image_gen.select_scene_refs(chars), None)


def test_image_prompts_can_be_overridden_by_settings():
    custom = {"image_prompt_character": " 人物の指示 ", "image_prompt_scene": "", "image_prompt_scene_focus": "中心の指示"}
    assert image_gen.character_prompt_messages({"name": "A"}, settings=custom)[0]["content"] == "人物の指示"
    assert image_gen.character_prompt_messages({"name": "A"})[0]["content"] == image_gen.PROMPT_SYSTEM
    # 空は既定
    assert image_gen.scene_prompt_messages({"beat": "b"}, [], [], None, settings=custom)[0]["content"] == image_gen.SCENE_PROMPT_SYSTEM
    assert image_gen.focus_messages({"beat": "b"}, [], custom)[0]["content"] == "中心の指示"
    assert image_gen.place_prompt_messages({"name": "P"}, settings={})[0]["content"] == image_gen.PLACE_PROMPT_SYSTEM
    assert set(image_gen.default_prompts()) == set(image_gen.PROMPT_SETTING_KEYS) == {"character", "place", "scene_focus", "scene"}


def _fake_comfy(monkeypatch, log):
    """描き終わらない ComfyUI。受けた要求を log に積む。"""
    def handle(request):
        log.append((request.url.path, json.loads(request.content) if request.content else None))
        return httpx.Response(200, json={"prompt_id": "p1"} if request.url.path == "/prompt" else {})

    monkeypatch.setattr(comfy.managed_process, "http_client",
                        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handle)))


STOPPED = [("/queue", {"delete": ["p1"]}), ("/interrupt", {"prompt_id": "p1"})]


@pytest.mark.parametrize("cancels", [1, 5])
def test_cancelling_a_generation_interrupts_comfyui(monkeypatch, cancels):
    """取り消したら、その生成だけを止める要求が届く。SSE の切断のように、後始末の間も取り消しが続いても届く。"""
    log = []
    _fake_comfy(monkeypatch, log)

    async def go():
        task = asyncio.create_task(comfy.run_workflow("http://x", {}))
        while not log:
            await asyncio.sleep(0)
        for _ in range(cancels):
            task.cancel()
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.gather(*comfy._interrupts)

    asyncio.run(go())
    assert log[-2:] == STOPPED


def test_timeout_interrupts_comfyui(monkeypatch):
    log = []
    _fake_comfy(monkeypatch, log)
    with pytest.raises(RuntimeError, match="タイムアウト"):
        asyncio.run(comfy.run_workflow("http://x", {}, timeout=-1))
    assert log[-2:] == STOPPED


def test_lost_connection_becomes_a_reason_and_stops_the_generation(monkeypatch):
    """生成の途中で通信が切れたら、理由の分かる RuntimeError にして、その生成を止めにいく。"""
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "p1"})
        if request.url.path.startswith("/history"):
            raise httpx.ReadTimeout("", request=request)
        return httpx.Response(200)

    monkeypatch.setattr(
        comfy.managed_process, "http_client",
        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    async def no_sleep(_):
        pass

    monkeypatch.setattr(comfy.asyncio, "sleep", no_sleep)
    with pytest.raises(RuntimeError, match="ComfyUI と通信できませんでした.*ReadTimeout"):
        asyncio.run(comfy.run_workflow("http://comfy", {}))
    assert calls[-2:] == ["/queue", "/interrupt"]
