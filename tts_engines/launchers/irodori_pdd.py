"""Irodori-TTS v5 の PDD 蒸留版(dena-ai/Irodori-TTS-v5-Small-PDD-*step)を Irodori-TTS-Server で動かす起動口。

設計: docs/design/voice.md §2.2。エンジン定義 tts_engines/irodori-v5-pdd.json の launch から、
Irodori-TTS-Server(irodori-v5 と同じ置き場)の Python 環境で実行する。アプリの .venv では動かさない。

上流の Irodori-TTS は、PDD の「ステップごとに頭を持つ出力層」とサンプラーに対応していない。
モデルカードの手順どおり、モデルを読み込む前にその 2 か所を差し替えてから、サーバーをそのまま起こす
(サーバーのフォルダには手を入れない)。差し替えは Irodori-TTS のコミット 671c62b で確かめたもの。
サーバーの版を上げるときは、モデルカードの指定と合っているか確かめる。

ステップ数はモデルごとに決まっている(4step のモデルは 4)。IRODORI_PDD_STEPS で渡す。
リクエストの num_steps や CFG の強さは無視される(ガイダンスは重みに蒸留済み)。
"""

from __future__ import annotations

import math
import os

import irodori_pinned  # noqa: F401 — モデルの版の固定(irodori_tts より先に読み込む。§2.3)
import irodori_tts.checkpoint
import irodori_tts.generation
import torch

STEPS = int(os.environ.get("IRODORI_PDD_STEPS") or 4)
if STEPS <= 0 or 128 % STEPS:
    raise SystemExit(f"IRODORI_PDD_STEPS は 128 を割り切る正の数にしてください: {STEPS}")


class PDDModel(irodori_tts.checkpoint.TextToLatentRFDiT):
    """出力層に、サンプリングのステップごとの速度の頭を持つ。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        out = self.out_proj
        self.out_proj = torch.nn.Linear(out.in_features, STEPS * out.out_features)


def pdd_schedule(steps: int) -> torch.Tensor:
    """学習時と同じコサインの時刻の格子。ノイズ(t=1)からデータ(t=0)へ。"""
    grid = torch.cos(torch.arange(129, dtype=torch.float64) * math.pi / 256)
    grid[0], grid[-1] = 1.0, 0.0
    return grid.float()[:: 128 // steps]


@torch.inference_mode()
def sample_pdd(model, conditions, latent_mask, *, initial_noise, use_context_kv_cache=True, **_):
    """1 ステップにつき条件付きの順伝播を 1 回だけ行う(ガイダンスの枝は要らない)。"""
    x = initial_noise.float()
    context = model.project_context(conditions) if use_context_kv_cache else None
    times = pdd_schedule(STEPS).to(x.device)
    for i in range(STEPS):
        t = times[i].expand(x.shape[0]).to(model.dtype)
        out = model.velocity(x.to(model.dtype), t, conditions, latent_mask, context_kv=context)
        velocity = out.reshape(*x.shape[:2], STEPS, x.shape[2])[:, :, i].float()
        x = x + (times[i + 1] - times[i]) * velocity
    return x.to(model.dtype)


# ランタイムはこの名前を通してモデルを組み立て、サンプリングする。読み込む前に差し替える
irodori_tts.checkpoint.TextToLatentRFDiT = PDDModel
irodori_tts.generation.sample_euler_rf_cfg = sample_pdd

if __name__ == "__main__":
    from irodori_openai_tts.__main__ import main

    main()
