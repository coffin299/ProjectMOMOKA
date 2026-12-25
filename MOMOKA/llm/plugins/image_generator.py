# MOMOKA/llm/plugins/image_generator.py
from __future__ import annotations

import asyncio
import datetime
import io
import logging
import math
import os
import re
import time
import json
from collections import deque
from dataclasses import dataclass
from typing import Any, Deque, Dict, List, Optional

import discord
from discord.abc import Messageable
from PIL import Image

try:
    import numpy as np
except ImportError:
    # Fallback if numpy is not available (should not happen in production)
    np = None

from MOMOKA.generator.image import (
    GenerationParams,
    ImageModelRegistry,
    LocalTxt2ImgPipeline,
)
from MOMOKA.storage import NS_CHANNEL_IMAGE_MODELS, resolve_settings_db
from MOMOKA.utilities.locale import pick_str, resolve_interaction_lang

logger = logging.getLogger(__name__)


@dataclass
class GenerationTask:
    user_id: int
    user_name: str
    prompt: str
    channel_id: int
    arguments: Dict[str, Any]
    position: int = 0
    queue_message: Optional[discord.Message] = None


class ImageGenerator:
    """ローカル diffusers パイプラインを用いた画像生成プラグイン"""

    def __init__(self, bot):
        self.bot = bot
        # LLM の最終応答を Discord に反映してから出す画像生成 UI を保持する。
        self._pending_setup_views: Dict[tuple[int, int], List[tuple[discord.Embed, "ImageGenerationSetupView"]]] = {}
        # SettingsDB（チャンネル別モデル用）
        self.settings_db = resolve_settings_db(bot)
        # 独立 config（image_generator_config）を優先し、旧 llm.image_generator もフォールバック
        top_level = bot.config.get("image_generator") or {}
        # 旧パス（移行期間用）
        legacy = bot.config.get("llm", {}).get("image_generator") or {}
        # トップレベルがあればそれを使い、無ければ旧キー
        self.image_gen_config = top_level if top_level else legacy
        # 互換のため llm セクション参照も残す（他コードが self.config を触る場合）
        self.config = bot.config.get("llm", {})
        self._last_progress_update = 0
        self._update_interval = 1.0  # Minimum seconds between progress updates

        # config の enabled フラグを確認（VRAM不足環境向けキルスイッチ）
        if not self.image_gen_config.get("enabled", True):
            # パイプライン・モデルレジストリを一切ロードせずに無効化
            logger.info(
                "ImageGenerator is disabled in config "
                "(image_generator.enabled=false). "
                "Skipping pipeline/model initialization to conserve VRAM."
            )
            self.provider = "local"
            self.model_registry = None
            self.pipeline = None
            self.available_models = []
            self.default_model = None
            self._enabled = False
            self.default_size = self.image_gen_config.get("default_size", "1024x1024")
            self.save_images = False
            self.save_directory = self.image_gen_config.get("save_directory", "data/image")
            self.default_params = {}
            self.max_width = 2048
            self.max_height = 2048
            self.min_width = 256
            self.min_height = 256
            self.channel_models = {}
            self.generation_queue = deque()
            self.queue_lock = asyncio.Lock()
            self.is_generating = False
            self.current_task = None
            # DoS 防止用の既定上限（無効時も属性欠落を避ける）
            self.min_steps = 1
            self.max_steps = 50
            self.min_cfg_scale = 1.0
            self.max_cfg_scale = 20.0
            self.max_queue_size = 8
            self.max_user_queued = 2
            self.job_timeout_sec = 300.0
            self._active_tasks = set()
            # 終了中は後続キューを起動しない
            self._closing = False
            return

        # local または modal。未知の値はローカル扱いにする。
        self.provider = str(self.image_gen_config.get("provider") or "local").strip().lower()
        # Modal の YAML 節。
        self.modal_config = self.image_gen_config.get("modal") or {}
        # dict 以外は空にする。
        if not isinstance(self.modal_config, dict):
            self.modal_config = {}
        # プロバイダごとにモデル一覧の作り方が違う。
        if self.provider == "modal":
            self._init_modal_models()
        else:
            # forge 表記が残っていても実行系はローカル。
            self.provider = "local"
            self._init_local_models()

        self.default_size = self.image_gen_config.get("default_size", "1024x1024")
        self.save_images = self.image_gen_config.get("save_images", True)
        self.save_directory = self.image_gen_config.get("save_directory", "data/image")
        self.default_params = self.image_gen_config.get("default_params", {})
        self.max_width = self.image_gen_config.get("max_width", 2048)
        self.max_height = self.image_gen_config.get("max_height", 2048)
        self.min_width = self.image_gen_config.get("min_width", 256)
        self.min_height = self.image_gen_config.get("min_height", 256)
        # サンプリングステップ上限（GPU DoS 防止）
        self.min_steps = int(self.image_gen_config.get("min_steps", 1))
        # ステップ下限
        self.max_steps = int(self.image_gen_config.get("max_steps", 50))
        # CFG 下限
        self.min_cfg_scale = float(self.image_gen_config.get("min_cfg_scale", 1.0))
        # CFG 上限
        self.max_cfg_scale = float(self.image_gen_config.get("max_cfg_scale", 20.0))
        # 待機キュー上限
        self.max_queue_size = int(self.image_gen_config.get("max_queue_size", 8))
        # 同一ユーザーの同時キュー件数上限
        self.max_user_queued = int(self.image_gen_config.get("max_user_queued", 2))
        # 生成ジョブのタイムアウト秒
        self.job_timeout_sec = float(self.image_gen_config.get("job_timeout_sec", 300.0))
        # 共通上限のあとで、Modal のときだけ T4 向けに上書きする。
        if self.provider == "modal":
            self._apply_modal_limits()
        # 実行中タスク参照（cancel 用）
        self._active_tasks: set[asyncio.Task] = set()
        # close() 後はキューの次タスクを起動しない
        self._closing = False

        # チャンネル別画像モデルは SettingsDB
        self.channel_models: Dict[str, str] = self._load_channel_models()
        # チャンネル別設定の最終参照時刻
        self._channel_model_used_at: Dict[str, float] = {
            key: time.time() for key in self.channel_models
        }

        self.generation_queue: Deque[GenerationTask] = deque()
        self.queue_lock = asyncio.Lock()
        self.is_generating = False
        self.current_task: Optional[GenerationTask] = None

        if self._enabled:
            logger.info(
                "ImageGenerator initialised provider=%s models=%d",
                self.provider,
                len(self.available_models),
            )
            logger.info("Default model: %s", self.default_model)
        else:
            logger.info("ImageGenerator initialised but disabled (no models found)")

    def _init_local_models(self) -> None:
        """ホスト上の diffusers モデルを列挙する。"""
        # Modal のモデル表はローカルでは使わない。
        self.modal_models = {}
        # ディレクトリ走査。
        self.model_registry = ImageModelRegistry.from_default_root()
        # ローカルパイプライン。Modal のときは作らない。
        self.pipeline = LocalTxt2ImgPipeline(
            device=self.image_gen_config.get("device"),
            idle_unload_seconds=self.image_gen_config.get("idle_unload_seconds", 300),
        )
        # 見つかった名前。
        discovered_models = sorted(self.model_registry.names())
        # 1件も無ければ無効。
        if not discovered_models:
            logger.warning("No local image models found under models/image-models. Image generation will be disabled.")
            self.available_models = []
            self.default_model = None
            self._enabled = False
            return
        # 設定で絞り込みがある場合。
        configured_models = self.image_gen_config.get("available_models")
        if configured_models:
            available = [model for model in configured_models if model in discovered_models]
            # 一致が無ければ発見分へ戻す。
            if not available:
                logger.warning("Configured available_models not found locally. Using discovered models instead.")
                available = discovered_models
        else:
            available = discovered_models
        # 公開する一覧。
        self.available_models = available
        # YAML の model が一覧にあればそれを既定にする。
        configured_default = self.image_gen_config.get("model")
        self.default_model = configured_default if configured_default in self.available_models else self.available_models[0]
        # ローカル生成を有効にする。
        self._enabled = True

    def _init_modal_models(self) -> None:
        """設定された Modal チェックポイントをモデル選択肢にする。"""
        self.modal_models = {}
        self.model_registry = None
        raw_models = self.modal_config.get("models")
        catalog = []
        if isinstance(raw_models, list):
            for item in raw_models:
                if not isinstance(item, dict):
                    continue
                model_id = str(item.get("id") or "").strip()
                filename = str(item.get("filename") or "").strip()
                if not model_id or not filename.endswith(".safetensors"):
                    continue
                model = {
                    "id": model_id,
                    "label": str(item.get("label") or model_id).strip(),
                    "filename": filename,
                    "source": str(item.get("source") or "huggingface").strip(),
                    "repo_id": str(item.get("repo_id") or "").strip(),
                    "version_id": str(item.get("version_id") or "").strip(),
                }
                catalog.append(model)
        # 古い設定との互換: 単一 Hugging Face モデルを受け付ける。
        if not catalog:
            repo_id = str(self.modal_config.get("repo_id") or self.image_gen_config.get("model") or "").strip()
            filename = str(self.modal_config.get("weights_filename") or "Illustrious-XL-v2.0.safetensors").strip()
            if repo_id:
                catalog = [{
                    "id": repo_id, "label": repo_id, "filename": filename,
                    "source": "huggingface", "repo_id": repo_id, "version_id": "",
                }]
        if not catalog:
            logger.warning("Modal image provider has no repo_id / model.")
            self.available_models = []
            self.default_model = None
            self.pipeline = None
            self._enabled = False
            return
        self.available_models = [model["id"] for model in catalog]
        self.modal_models = {model["id"]: model for model in catalog}
        configured_default = self.image_gen_config.get("model")
        self.default_model = configured_default if configured_default in self.modal_models else self.available_models[0]
        # 呼び出しは生成時まで modal を import しない。
        from MOMOKA.generator.image.modal_client import ModalImageClient
        self.pipeline = ModalImageClient(self.modal_config, models=catalog)
        # トークン未設定でもモーダルは出せる。GPU は確定後にエラーになる。
        self._enabled = True

    def _apply_modal_limits(self) -> None:
        """T4 / Starter 向けの上限と Illustrious の既定値を適用する。"""
        # モーダル節の生成パラメータ。
        modal_params = self.modal_config.get("default_params") or {}
        # dict のときだけ既定を差し替える。
        if isinstance(modal_params, dict) and modal_params:
            self.default_params = modal_params
        # 辺の上限。未設定なら 1024。
        self.max_width = int(self.modal_config.get("max_width", 1024))
        self.max_height = int(self.modal_config.get("max_height", 1024))
        # ステップ上限。
        self.max_steps = int(self.modal_config.get("max_steps", 32))
        # GPU 待ち。
        if self.modal_config.get("timeout") is not None:
            self.job_timeout_sec = float(self.modal_config.get("timeout"))

    def display_model_name(self, choice: str) -> str:
        """provider/ 接頭辞だけを外す。モデル ID 内のスラッシュは残す。"""
        # このプロバイダの接頭辞。
        prefix = f"{self.provider}/"
        # 付いているときだけ外す。
        if choice.startswith(prefix):
            return choice[len(prefix):]
        # Hugging Face の org/name はそのまま。
        return choice

    def modal_size_error(self, size: str, lang: str) -> Optional[str]:
        """Modal モードでサイズが範囲外なら、キューに入れる前のエラー文を返す。"""
        # ローカルは従来どおり後段で丸める。
        if self.provider != "modal":
            return None
        try:
            # WIDTHxHEIGHT を分解する。
            width_str, height_str = size.lower().replace(" ", "").split("x", 1)
            width = int(width_str)
            height = int(height_str)
        except (ValueError, AttributeError):
            return pick_str(
                lang,
                ja="Size: 横x縦 の整数で指定してください",
                en="Size: use WIDTHxHEIGHT integers",
            )
        # 上限を超えたら T4 を起動しない。
        if (
            width < self.min_width
            or height < self.min_height
            or width > self.max_width
            or height > self.max_height
        ):
            return pick_str(
                lang,
                ja=(
                    f"Size: {self.min_width}〜{self.max_width} x "
                    f"{self.min_height}〜{self.max_height} にしてください"
                ),
                en=(
                    f"Size: use {self.min_width}-{self.max_width} x "
                    f"{self.min_height}-{self.max_height}"
                ),
            )
        return None

    def _sanitize_generation_args(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """steps/CFG/seed を有限値かつ許容範囲へ正規化する。"""
        # 呼び出し側 dict を壊さない
        sanitized = dict(arguments)
        # 既定 steps
        default_steps = int(self.default_params.get("steps", 20))
        # 既定 CFG
        default_cfg = float(self.default_params.get("cfg_scale", 7.0))
        # 既定 seed
        default_seed = int(self.default_params.get("seed", -1))
        # steps を取る
        try:
            # 整数化
            steps = int(sanitized.get("steps", default_steps))
        except (TypeError, ValueError):
            # 不正なら既定
            steps = default_steps
        # 非有限や異常値を既定へ
        if not math.isfinite(float(steps)):
            # 既定へ戻す
            steps = default_steps
        # 閉区間へ clamp
        steps = max(self.min_steps, min(self.max_steps, steps))
        # 反映
        sanitized["steps"] = steps
        # CFG を取る
        try:
            # 浮動小数化
            cfg_scale = float(sanitized.get("cfg_scale", default_cfg))
        except (TypeError, ValueError):
            # 不正なら既定
            cfg_scale = default_cfg
        # NaN/Inf を拒否
        if not math.isfinite(cfg_scale):
            # 既定へ
            cfg_scale = default_cfg
        # 閉区間へ clamp
        cfg_scale = max(self.min_cfg_scale, min(self.max_cfg_scale, cfg_scale))
        # 反映
        sanitized["cfg_scale"] = cfg_scale
        # seed を取る
        try:
            # 整数化
            seed = int(sanitized.get("seed", default_seed))
        except (TypeError, ValueError):
            # 不正なら既定
            seed = default_seed
        # 反映
        sanitized["seed"] = seed
        # 正規化済みを返す
        return sanitized

    # ------------------------------------------------------------------
    # Channel model helpers
    # ------------------------------------------------------------------
    def _load_channel_models(self) -> Dict[str, str]:
        try:
            # SettingsDB から読む
            data = self.settings_db.load(NS_CHANNEL_IMAGE_MODELS)
            # 無ければ空
            if data is None:
                return {}
            # dict 以外は拒否
            if not isinstance(data, dict):
                return {}
            # キーを文字列に揃える
            loaded = {str(k): v for k, v in data.items()}
            logger.info("Loaded %d channel-specific image model settings", len(loaded))
            return loaded
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to load channel image models: %s", exc)
        return {}

    async def _save_channel_models(self) -> None:
        try:
            # SettingsDB へ非同期保存する
            await self.settings_db.save_async(NS_CHANNEL_IMAGE_MODELS, self.channel_models)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to save channel image models: %s", exc)
            raise

    def get_model_for_channel(self, channel_id: int) -> str:
        selected = self.channel_models.get(str(channel_id), self.default_model)
        if str(channel_id) in self.channel_models:
            self._channel_model_used_at[str(channel_id)] = time.time()
        if selected not in self.available_models:
            logger.warning("Model '%s' not available. Falling back to default.", selected)
            return self.default_model
        return selected

    async def set_model_for_channel(self, channel_id: int, model: str) -> None:
        if model not in self.available_models:
            raise ValueError(f"Model '{model}' is not available")
        self.channel_models[str(channel_id)] = model
        await self._save_channel_models()

    async def reset_model_for_channel(self, channel_id: int) -> bool:
        if str(channel_id) in self.channel_models:
            del self.channel_models[str(channel_id)]
            await self._save_channel_models()
            return True
        return False

    def get_available_models(self) -> List[str]:
        return self.available_models.copy()

    def model_label(self, model_id: str) -> str:
        spec = getattr(self, "modal_models", {}).get(model_id)
        return str(spec.get("label") or model_id) if spec else model_id
    
    @staticmethod
    def _is_black_image(image_bytes: bytes, threshold: float = 0.01) -> bool:
        """Check if the image is mostly black (NSFW filter detected).
        
        Args:
            image_bytes: Image bytes data
            threshold: Maximum average pixel value to consider as black (0.0-1.0)
        
        Returns:
            True if the image is mostly black, False otherwise
        """
        if np is None:
            logger.warning("numpy is not available, cannot check if image is black")
            return False
        
        try:
            # フル解像度を numpy float にしない
            with Image.open(io.BytesIO(image_bytes)) as image:
                # 判定用に縮小する
                thumb = image.convert("L")
                try:
                    # 長辺 64 まで落とす
                    thumb.thumbnail((64, 64))
                    # uint8 平均
                    img_array = np.asarray(thumb, dtype=np.uint8)
                    # 0-1 平均
                    avg_value = float(img_array.mean()) / 255.0
                finally:
                    # 変換結果を閉じる
                    thumb.close()
            # If average is very low, it's likely a black image (NSFW filter)
            return avg_value < threshold
        except Exception as exc:
            logger.warning("Failed to check if image is black: %s", exc)
            return False

    def get_models_by_provider(self) -> Dict[str, List[str]]:
        # 実際の provider。モデル ID にスラッシュがあっても接頭辞は1つだけ付ける。
        provider = getattr(self, "provider", "local")
        return {provider: [f"{provider}/{name}" for name in self.available_models]}

    # ------------------------------------------------------------------
    # Public tool definition
    # ------------------------------------------------------------------
    @property
    def name(self) -> str:
        return "generate_image"

    @property
    def tool_spec(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": (
                    "Ask the user to confirm image generation in a Discord modal. "
                    "Do not claim an image was generated until the user submits that modal. "
                    "After confirmation the configured provider runs (Modal GPU or local diffusers)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "prompt": {
                            "type": "string",
                            "description": (
                                "A detailed description of the desired image. Include style, mood, colours, etc."
                            ),
                        },
                        "negative_prompt": {
                            "type": "string",
                            "description": "Elements to avoid (optional).",
                        },
                        "size": {
                            "type": "string",
                            "description": (
                                f"Image size in WIDTHxHEIGHT format. Allowed range: {self.min_width}x{self.min_height} to "
                                f"{self.max_width}x{self.max_height}. Automatically rounded to multiples of 8."
                            ),
                            "pattern": "^[0-9]+x[0-9]+$",
                        },
                        "steps": {
                            "type": "integer",
                            "description": "Number of sampling steps (optional).",
                            "minimum": 1,
                            "maximum": 150,
                        },
                        "cfg_scale": {
                            "type": "number",
                            "description": "CFG scale / prompt adherence (optional).",
                            "minimum": 1.0,
                            "maximum": 30.0,
                        },
                        "sampler_name": {
                            "type": "string",
                            "description": "Sampler name (optional).",
                        },
                        "seed": {
                            "type": "integer",
                            "description": "Seed for reproducibility (optional, -1 for random).",
                        },
                    },
                    "required": ["prompt"],
                },
            },
        }

    # ------------------------------------------------------------------
    # Queue handling
    # ------------------------------------------------------------------
    async def run(self, arguments: Dict[str, Any], channel_id: int, user_id: int = 0,
                   user_name: str = "Unknown") -> str:
        if not self._enabled:
            # config で明示的に無効化されている場合と、モデル未発見の場合を区別
            if not self.image_gen_config.get("enabled", True):
                return (
                    "❌ Error: Image generation is disabled in the configuration "
                    "(llm.image_generator.enabled=false).\n\n"
                    "エラー: 画像生成は設定ファイルで無効化されています "
                    "(llm.image_generator.enabled=false)。"
                )
            if getattr(self, "provider", "local") == "modal":
                return (
                    "❌ Error: Modal image generation has no model id. "
                    "Set image_generator.model and image_generator.modal.repo_id.\n\n"
                    "エラー: Modal 画像生成のモデル ID がありません。"
                    "image_generator.model と image_generator.modal.repo_id を設定してください。"
                )
            return (
                "❌ Error: Image generation is disabled. "
                "No local image models found under models/image-models.\n\n"
                "エラー: 画像生成が無効です。models/image-models の下にローカル画像モデルが見つかりませんでした。\n\n"
                "Please ensure models are placed in: models/image-models/<model_name>/<weights_file>\n"
                "モデルは次の場所に配置してください: models/image-models/<model_name>/<weights_file>"
            )
        
        prompt = arguments.get("prompt", "").strip()
        if not prompt:
            return "❌ Error: Empty prompt provided. / エラー: プロンプトが空です。"

        sanitized = dict(arguments)
        sanitized["prompt"] = prompt

        channel = self.bot.get_channel(channel_id)
        if not channel:
            logger.error("Channel %s not found when preparing modal", channel_id)
            return "❌ Error: Unable to open image generator modal because the channel was not found."

        requester = self.bot.get_user(user_id) if user_id else None
        if requester:
            user_name = requester.display_name or requester.name or user_name

        view = ImageGenerationSetupView(
            image_generator=self,
            channel_id=channel_id,
            base_arguments=sanitized,
            requester_id=user_id,
            requester_name=user_name,
        )

        description_lines = [f"**Prompt:** {prompt[:200]}{'...' if len(prompt) > 200 else ''}"]
        negative_prompt = sanitized.get("negative_prompt", "").strip()
        if negative_prompt:
            description_lines.append(
                f"**Negative Prompt:** {negative_prompt[:200]}{'...' if len(negative_prompt) > 200 else ''}"
            )
        description_lines.append(
            "Fill in the modal to customise generation parameters. If no action is taken, the modal will expire in 5 minutes."
        )

        embed = discord.Embed(
            title="🖼️ Image Generation Setup / 画像生成設定",
            description="\n".join(description_lines),
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="Model",
            value=view.selected_model,
            inline=True,
        )
        embed.add_field(
            name="Size",
            value=str(sanitized.get("size", self.default_size)),
            inline=True,
        )
        embed.set_footer(text="Modal auto-closes after 5 minutes of inactivity / 5分間操作が無いとモーダルは閉じます")

        # ツール実行中にカードを送ると、LLM が続きを生成している間に
        # セットアップ UI が割り込むため、応答完了後の flush まで送信を保留する。
        self._pending_setup_views.setdefault((channel_id, user_id), []).append((embed, view))

        return (
            "📝 Image generation setup is ready. Finish your user-facing response first; "
            "the setup card will appear immediately after your response."
        )

    async def flush_pending_setup(self, channel_id: int, user_id: int) -> None:
        """LLM の最終応答が表示された後に、保留中のセットアップ UI を送信する。"""
        pending = self._pending_setup_views.pop((channel_id, user_id), [])
        if not pending:
            return

        channel = self.bot.get_channel(channel_id)
        if channel is None:
            logger.error("Channel %s not found when sending deferred image setup", channel_id)
            return

        for embed, view in pending:
            try:
                view.message = await channel.send(embed=embed, view=view)
            except discord.HTTPException:
                logger.exception("Failed to send deferred image generation setup in channel %s", channel_id)

    async def _enqueue_task(self, arguments: Dict[str, Any], channel_id: int, user_id: int,
                             user_name: str) -> str:
        prompt = arguments.get("prompt", "").strip()
        if not prompt:
            return "❌ Error: Empty prompt provided. / エラー: プロンプトが空です。"

        arguments = dict(arguments)
        confirmed = bool(arguments.pop("__modal_confirmed__", False))
        if not confirmed:
            return "📝 Awaiting modal confirmation before starting generation."

        # 実行直前にパラメータを安全範囲へ正規化する
        arguments = self._sanitize_generation_args(arguments)

        task = GenerationTask(
            user_id=user_id,
            user_name=user_name,
            prompt=prompt,
            channel_id=channel_id,
            arguments=arguments,
        )

        queue_message: Optional[discord.Message] = None
        async with self.queue_lock:
            # 同一ユーザーの待機件数を数える
            user_queued = sum(1 for item in self.generation_queue if item.user_id == user_id)
            # 実行中も同一ユーザーなら加算する
            if self.is_generating and self.current_task and self.current_task.user_id == user_id:
                # 実行中分を含める
                user_queued += 1
            # ユーザー上限超過なら拒否する
            if user_queued >= self.max_user_queued:
                # 上限メッセージを返す
                return (
                    f"❌ You already have {self.max_user_queued} generation request(s). / "
                    f"同一ユーザーの同時リクエスト上限（{self.max_user_queued}）に達しています。"
                )
            if self.is_generating:
                # キュー長上限を超えるなら拒否する
                if len(self.generation_queue) >= self.max_queue_size:
                    # 満杯メッセージ
                    return (
                        f"❌ Generation queue is full ({self.max_queue_size}). / "
                        f"生成キューが満杯です（上限 {self.max_queue_size}）。"
                    )
                task.position = len(self.generation_queue) + 1
                self.generation_queue.append(task)
                logger.info("📋 [IMAGE_GEN] User %s enqueued at position %d", user_name, task.position)
                queue_position = task.position
            else:
                self.is_generating = True
                self.current_task = task
                queue_position = 0

        if queue_position:
            queue_message = await self._show_queue_message(channel_id, queue_position, prompt)
            task.queue_message = queue_message
            return (
                "⏳ Your request has been added to the queue (Position #{pos}). Please wait... / "
                "リクエストをキューに追加しました（位置: #{pos}）。お待ちください..."
            ).format(pos=queue_position)

        try:
            # 先頭タスクは完了通知を待ち、失敗時もキュー処理を継続する
            result = await self._process_task(task, return_result=True)
        except Exception:  # noqa: BLE001
            # 例外を記録しても次の待機タスクが停止しないようにする
            logger.exception("Image generation task failed for user %s", user_name)
            return "❌ Image generation failed. / 画像生成に失敗しました。"
        finally:
            # 成否にかかわらず後続タスクを開始する
            await self._schedule_next_task()
        # 送信済みの埋め込み以外に返す内容があれば返す
        return result if result else None

    async def _process_task(self, task: GenerationTask, return_result: bool) -> Optional[str]:
        """生成を実行し、close() からキャンセルできるよう Task を保持する。"""
        # コマンド本体、またはキュー用 create_task の Task
        current = asyncio.current_task()
        # イベントループ上の Task があるときだけ追跡する
        if current is not None:
            # unload 時にこの生成を止められるようにする
            self._active_tasks.add(current)
        try:
            # 追跡と本体を分ける
            return await self._run_generation_task(task, return_result)
        finally:
            # 完了しても集合に残さない
            self._active_tasks.discard(current)

    async def _run_generation_task(self, task: GenerationTask, return_result: bool) -> Optional[str]:
        if task.queue_message:
            await self._update_queue_message(task.queue_message, "Generating... / 生成中...", task.position, task.prompt)

        prompt = task.arguments.get("prompt", "").strip()
        negative_prompt = task.arguments.get("negative_prompt", "").strip()
        # 未指定なら設定の既定ネガティブを使う。
        if not negative_prompt:
            negative_prompt = str(self.default_params.get("negative_prompt") or "").strip()
        size_input = task.arguments.get("size", self.default_size)
        width, height, adjusted_size = self._validate_and_adjust_size(size_input)

        # 実行直前に再度正規化する（キュー滞留中の改変防止）
        task.arguments = self._sanitize_generation_args(task.arguments)
        steps = int(task.arguments.get("steps", self.default_params.get("steps", 20)))
        cfg_scale = float(task.arguments.get("cfg_scale", self.default_params.get("cfg_scale", 7.0)))
        sampler_name = task.arguments.get("sampler_name") or self.default_params.get("sampler_name")
        seed = int(task.arguments.get("seed", self.default_params.get("seed", -1)))

        requested_model = task.arguments.get("model")
        if requested_model and requested_model in self.available_models:
            model_name = requested_model
        else:
            if requested_model and requested_model not in self.available_models:
                logger.warning("Requested model '%s' not available. Falling back to channel/default model.", requested_model)
            model_name = self.get_model_for_channel(task.channel_id)
        # ローカルだけ重みファイルを解決する。Modal はリポジトリ ID のまま。
        model_info = None
        if self.provider != "modal":
            model_info = self.model_registry.ensure_model(model_name)

        params = GenerationParams(
            prompt=prompt,
            negative_prompt=negative_prompt,
            width=width,
            height=height,
            steps=steps,
            cfg_scale=cfg_scale,
            seed=seed,
            sampler_name=sampler_name,
        )

        logger.info(
            "🎨 [IMAGE_GEN] Generating for user=%s | model=%s | size=%s | steps=%d | cfg=%.2f | seed=%d",
            task.user_name,
            model_name,
            adjusted_size,
            steps,
            cfg_scale,
            seed,
        )

        start_time = time.time()
        loop = asyncio.get_running_loop()
        progress_message: Optional[discord.Message] = None
        progress_state = {
            "last_step": 0,
            "start_time": start_time,
            "last_update": 0,
            "last_message_edit": 0
        }

        channel = self.bot.get_channel(task.channel_id)
        if not channel:
            logger.error("Channel %s not found; aborting send", task.channel_id)
            return "❌ Error: Could not find channel to send image."

        try:
            progress_message = await self._send_progress_message(
                channel,
                prompt,
                model_name,
                adjusted_size,
                steps,
                sampler_name or "default",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to send progress message: %s", exc)

        def progress_callback(step: int, _timestep: int, _latents):
            nonlocal progress_state, loop
            current_time = time.time()
            progress_state["last_step"] = step + 1
            # 実行中なら次を投げない
            if progress_state.get("edit_inflight"):
                return
            # Only update if enough time has passed since the last update (at most once per second)
            if current_time - progress_state.get("last_update", 0) >= 1.0:
                progress_state["last_update"] = current_time
                
                # Only update the message if it's been at least 1 second since the last edit
                if current_time - progress_state.get("last_message_edit", 0) >= 1.0:
                    progress_state["last_message_edit"] = current_time
                    # 送信中フラグ
                    progress_state["edit_inflight"] = True
                    
                    # Create a coroutine for the progress update
                    async def update_progress():
                        try:
                            await self._update_progress_message(
                                progress_message,
                                prompt,
                                model_name,
                                adjusted_size,
                                steps,
                                step + 1,
                                sampler_name or "default",
                                current_time - progress_state["start_time"],
                                0.0,
                                "Generating... / 生成中..."
                            )
                        except Exception as e:
                            logger.warning(f"Error in progress update: {e}")
                        finally:
                            # 次の編集を許可する
                            progress_state["edit_inflight"] = False
                    
                    # Schedule the update on the main event loop
                    if loop.is_running():
                        asyncio.run_coroutine_threadsafe(update_progress(), loop)
                    else:
                        # ループが止まっていればフラグを戻す
                        progress_state["edit_inflight"] = False
                        logger.warning("Event loop is not running, skipping progress update")

        try:
            # Modal はリモートのステップを既存の進捗メッセージへ載せる。
            if self.provider == "modal":
                image_bytes = await self._generate_on_modal(
                    params,
                    progress_message,
                    prompt,
                    model_name,
                    adjusted_size,
                    steps,
                    sampler_name or "default",
                    start_time,
                    progress_state,
                    model_name,
                )
            else:
                image_bytes = await asyncio.wait_for(
                    self.pipeline.generate(
                        model_info,
                        params,
                        progress_callback=progress_callback,
                    ),
                    timeout=float(self.job_timeout_sec),
                )
        except Exception as exc:  # noqa: BLE001
            if progress_message:
                await self._update_progress_message(
                    progress_message,
                    prompt,
                    model_name,
                    adjusted_size,
                    steps,
                    progress_state.get("last_step", 0),
                    sampler_name or "default",
                    time.time() - start_time,
                    0.0,
                    status=f"❌ Error: {exc}"
                )
            raise

        elapsed_time = time.time() - start_time
        
        # Check if image is black (NSFW filter detected)
        is_black_image = self._is_black_image(image_bytes)
        is_nsfw_channel = getattr(channel, 'nsfw', False) if hasattr(channel, 'nsfw') else False
        
        if is_black_image and not is_nsfw_channel:
            # NSFW detected in non-NSFW channel - show fallback message
            if progress_message:
                try:
                    await progress_message.delete()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Failed to delete progress message: %s", exc)
            
            embed = discord.Embed(
                title="⚠️ NSFW Content Detected / NSFWコンテンツが検出されました",
                description=(
                    "Potential NSFW content was detected in the generated image. "
                    "A black image was returned instead.\n\n"
                    "**To generate NSFW content, please use an NSFW channel.**\n\n"
                    "潜在的にNSFWなコンテンツが検出されました。"
                    "代わりに黒い画像が返されました。\n\n"
                    "**NSFWコンテンツを生成するには、NSFWチャンネルを使用してください。**"
                ),
                color=discord.Color.orange(),
            )
            embed.add_field(name="Prompt", value=prompt[:200] + ("..." if len(prompt) > 200 else ""), inline=False)
            embed.add_field(name="Model", value=model_name, inline=True)
            embed.add_field(name="Size", value=adjusted_size, inline=True)
            embed.set_footer(text="Try again with a different prompt and/or seed, or use an NSFW channel")
            
            await channel.send(embed=embed)
            
            if task.queue_message:
                try:
                    await task.queue_message.delete()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed to delete queue message: %s", exc)
            
            return None  # Don't return success message for NSFW-filtered images
        
        # Normal image generation - show completed message and send image
        if progress_message:
            await self._update_progress_message(
                progress_message,
                prompt,
                model_name,
                adjusted_size,
                steps,
                steps,
                sampler_name or "default",
                elapsed_time,
                steps / elapsed_time if elapsed_time > 0 else 0.0,
                status="✅ Completed",
            )

        if self.save_images:
            saved_path = await self._save_image(image_bytes, prompt, model_name, adjusted_size)
        else:
            saved_path = None

        embed = discord.Embed(
            title="🎨 Generated Image / 生成された画像",
            description=f"**Prompt:** {prompt[:200]}{'...' if len(prompt) > 200 else ''}",
            color=discord.Color.blue(),
        )
        if negative_prompt:
            embed.add_field(
                name="Negative Prompt",
                value=negative_prompt[:100] + ("..." if len(negative_prompt) > 100 else ""),
                inline=False,
            )
        embed.add_field(name="Model", value=model_name, inline=True)
        embed.add_field(name="Size", value=adjusted_size, inline=True)
        embed.add_field(name="Steps", value=str(steps), inline=True)
        embed.add_field(name="CFG Scale", value=f"{cfg_scale:.2f}", inline=True)
        embed.add_field(name="Sampler", value=sampler_name or "default", inline=True)
        if seed != -1:
            embed.add_field(name="Seed", value=str(seed), inline=True)
        embed.add_field(name="Generation Time", value=f"{elapsed_time:.1f}s", inline=True)
        if size_input != adjusted_size:
            embed.add_field(
                name="ℹ️ Size Adjusted",
                value=f"Requested: {size_input} → Used: {adjusted_size}",
                inline=False,
            )
        embed.set_footer(text="Powered by MOMOKA Local Diffusers Pipeline")

        file = discord.File(io.BytesIO(image_bytes), filename="generated_image.png")
        await channel.send(embed=embed, file=file)

        if task.queue_message:
            try:
                await task.queue_message.delete()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to delete queue message: %s", exc)

        return None  # Don't return success message

    async def _schedule_next_task(self) -> None:
        # close() のあとに次の生成を始めない
        if self._closing:
            # 生成中フラグを下ろす
            self.is_generating = False
            # 現在タスク参照を外す
            self.current_task = None
            # キューを進めない
            return
        async with self.queue_lock:
            if not self.generation_queue:
                self.is_generating = False
                self.current_task = None
                return

            next_task = self.generation_queue.popleft()
            next_task.position = 1
            self.current_task = next_task

        # バックグラウンド処理の例外を回収してキュー停止を防ぐ
        processing_task = asyncio.create_task(
            self._process_task(next_task, return_result=False)
        )
        # 完了時に次のタスクを必ずスケジュールする
        processing_task.add_done_callback(self._on_generation_task_done)

    def _on_generation_task_done(self, processing_task: asyncio.Task) -> None:
        """バックグラウンド生成の結果を回収して後続タスクを開始する。"""
        try:
            # タスク結果を取得して未回収例外を発生させない
            processing_task.result()
        except asyncio.CancelledError:
            # 停止要求によるキャンセルはエラーとして扱わない
            logger.info("Image generation task was cancelled.")
        except Exception:  # noqa: BLE001
            # 失敗内容を記録してもキューは継続する
            logger.exception("Queued image generation task failed.")
        finally:
            # 完了した Task を追跡集合から外す
            self._active_tasks.discard(processing_task)
            # close() 中でなければ次のタスクへ進める
            if not self._closing:
                # 成否にかかわらず次のタスクをスケジュールする
                asyncio.create_task(self._schedule_next_task())

    async def _handle_modal_submission(
        self,
        interaction: discord.Interaction,
        updated_arguments: Dict[str, Any],
        requester_name: str,
    ) -> None:
        payload = dict(updated_arguments)
        payload["__modal_confirmed__"] = True

        try:
            if not interaction.response.is_done():
                # 生成完了まで Discord の「考え中…」を出し続けない。
                # 進捗は _run_generation_task が別メッセージで更新する。
                await interaction.response.send_message(
                    "🎨 画像生成を受け付けました。進捗をこのチャンネルに表示します。\n"
                    "🎨 Image generation accepted. Progress will appear in this channel.",
                    ephemeral=False,
                )
        except discord.HTTPException as exc:  # noqa: BLE001
            logger.warning("Failed to acknowledge image generation modal: %s", exc)

        try:
            result = await self._enqueue_task(
                payload,
                channel_id=interaction.channel_id,
                user_id=interaction.user.id,
                user_name=requester_name,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Image generation modal submission failed")
            result = f"❌ Image generation failed: {exc} / 画像生成に失敗しました。"

        # 生成成功時は画像を別途送信する。キュー入りや失敗時だけ追記する。
        if result:
            try:
                await interaction.followup.send(result, ephemeral=False)
            except discord.HTTPException as exc:  # noqa: BLE001
                logger.error("Failed to send modal follow-up message: %s", exc)

    async def _show_queue_message(
        self,
        channel_id: int,
        position: int,
        prompt: str,
    ) -> Optional[discord.Message]:
        """待機キューの受付メッセージをチャンネルへ送る。"""
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            logger.error("Channel %s not found when showing image generation queue", channel_id)
            return None
        embed = discord.Embed(
            title="⏳ Generation Queued / 生成待ち",
            description=f"**Prompt:** {prompt[:200]}{'...' if len(prompt) > 200 else ''}",
            color=discord.Color.orange(),
        )
        embed.add_field(name="Position / 順番", value=f"#{position}", inline=True)
        embed.add_field(name="Status / 状態", value="Waiting / 待機中", inline=True)
        return await channel.send(embed=embed)

    async def _update_queue_message(self, message: discord.Message, status: str, position: int, prompt: str) -> None:
        try:
            embed = discord.Embed(
                title="🎨 Generation Starting... / 生成開始中...",
                description=f"**Prompt:** {prompt[:100]}{'...' if len(prompt) > 100 else ''}",
                color=discord.Color.blue(),
            )
            embed.add_field(name="Position", value=f"#{position}", inline=True)
            embed.add_field(name="Status", value=status, inline=True)
            embed.set_footer(text="Generating... / 生成中...")
            await message.edit(embed=embed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to update queue message: %s", exc)

    async def _generate_on_modal(
        self,
        params: GenerationParams,
        progress_message: Optional[discord.Message],
        prompt: str,
        model_name: str,
        adjusted_size: str,
        steps: int,
        sampler_name: str,
        start_time: float,
        progress_state: Dict[str, Any],
        model_id: str,
    ) -> bytes:
        """確定後に Modal を呼び、ステップを既存の進捗メッセージへ反映する。"""

        async def on_progress(step: int, total: int, status: str) -> None:
            # メッセージが無ければ表示だけ飛ばす。
            if progress_message is None:
                return
            # 現在時刻。
            now = time.time()
            # ステップ更新は 1 秒に 1 回。起動中の文言はすぐ出す。
            step_update = "生成中" in status
            if step_update and now - progress_state.get("last_message_edit", 0) < 1.0 and step < total:
                progress_state["last_step"] = step
                return
            # 編集時刻を記録する。
            progress_state["last_message_edit"] = now
            progress_state["last_step"] = step
            # 経過秒。
            elapsed = now - start_time
            # ステップが始まるまでは速度を出さない。
            speed = (step / elapsed) if elapsed > 0 and step else 0.0
            await self._update_progress_message(
                progress_message,
                prompt,
                model_name,
                adjusted_size,
                total,
                step,
                sampler_name,
                elapsed,
                speed,
                status,
            )

        # クライアントが進捗と PNG を返す。
        return await self.pipeline.generate(
            prompt=params.prompt,
            negative_prompt=params.negative_prompt,
            width=params.width,
            height=params.height,
            steps=params.steps,
            cfg_scale=params.cfg_scale,
            seed=params.seed,
            sampler_name=params.sampler_name or "",
            model_id=model_id,
            on_progress=on_progress,
        )

    async def _send_progress_message(
        self,
        channel: Messageable,
        prompt: str,
        model_name: str,
        size: str,
        total_steps: int,
        sampler: str,
    ) -> discord.Message:
        embed = discord.Embed(
            title="🎨 Generating... / 生成中...",
            description=f"**Prompt:** {prompt[:200]}{'...' if len(prompt) > 200 else ''}",
            color=discord.Color.orange(),
        )
        embed.add_field(name="Model", value=model_name, inline=True)
        embed.add_field(name="Size", value=size, inline=True)
        embed.add_field(name="Sampler", value=sampler, inline=True)
        embed.add_field(name="Progress", value=self._format_progress(0, total_steps), inline=False)
        embed.add_field(name="Speed", value="-- it/s", inline=True)
        embed.add_field(name="Elapsed", value="0.0s", inline=True)
        return await channel.send(embed=embed)

    async def _update_progress_message(
        self,
        message: discord.Message,
        prompt: str,
        model_name: str,
        size: str,
        total_steps: int,
        current_step: int,
        sampler: str,
        elapsed: float,
        it_per_s: float,
        status: str,
    ) -> None:
        try:
            embed = discord.Embed(
                title=f"🎨 {status}",
                description=f"**Prompt:** {prompt[:200]}{'...' if len(prompt) > 200 else ''}",
                color=discord.Color.orange() if "Generating" in status else discord.Color.green(),
            )
            embed.add_field(name="Model", value=model_name, inline=True)
            embed.add_field(name="Size", value=size, inline=True)
            embed.add_field(name="Sampler", value=sampler, inline=True)
            embed.add_field(
                name="Progress",
                value=self._format_progress(current_step, total_steps),
                inline=False,
            )
            embed.add_field(name="Speed", value=f"{it_per_s:.2f} it/s", inline=True)
            embed.add_field(name="Elapsed", value=f"{elapsed:.1f}s", inline=True)
            await message.edit(embed=embed)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed to update progress message: %s", exc)

    @staticmethod
    def _format_progress(current: int, total: int, bar_length: int = 24) -> str:
        clamped = max(0, min(current, total))
        filled = int((clamped / total) * bar_length) if total else 0
        bar = "█" * filled + "░" * (bar_length - filled)
        percentage = (clamped / total * 100) if total > 0 else 0
        return (
            f"`{bar}`\n"
            f"`{percentage:5.1f}%` ({clamped:3d}/{total:3d} steps) - "
            f"`ETA: {((total - clamped) / 2.5):.1f}s`"
        )

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------
    def _validate_and_adjust_size(self, size: str) -> tuple[int, int, str]:
        try:
            width_str, height_str = size.lower().replace(" ", "").split("x", maxsplit=1)
            width = int(width_str)
            height = int(height_str)
        except (ValueError, AttributeError):
            logger.warning("Invalid size '%s'. Falling back to default %s.", size, self.default_size)
            return self._validate_and_adjust_size(self.default_size) if size != self.default_size else (1024, 1024, "1024x1024")

        original = (width, height)
        width = max(self.min_width, min(width, self.max_width))
        height = max(self.min_height, min(height, self.max_height))
        width = (width // 8) * 8
        height = (height // 8) * 8
        adjusted = f"{width}x{height}"
        if original != (width, height):
            logger.info("Adjusted requested size %sx%s to %s", original[0], original[1], adjusted)
        return width, height, adjusted

    async def _save_image(self, image_data: bytes, prompt: str, model: str, size: str) -> Optional[str]:
        try:
            os.makedirs(self.save_directory, exist_ok=True)
            timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_prompt = re.sub(r"[^\w\s-]", "", prompt[:50])
            safe_prompt = re.sub(r"[-\s]+", "_", safe_prompt).strip("_")
            model_token = re.sub(r"[^\w-]", "", model.split(".")[0])
            filename = f"{timestamp}_{model_token}_{size}_{safe_prompt}.png"
            path = os.path.join(self.save_directory, filename)
            try:
                import aiofiles

                async with aiofiles.open(path, "wb") as fp:
                    await fp.write(image_data)
            except ImportError:
                with open(path, "wb") as fp:
                    fp.write(image_data)
            return path
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to save image: %s", exc, exc_info=True)
            return None

    async def close(self) -> None:
        """進行中の生成を止め、VRAM 上のパイプラインを解放する。"""
        # 後続スケジュールを止める
        self._closing = True
        # 待機列を空にする
        async with self.queue_lock:
            # 未着手のジョブを捨てる
            self.generation_queue.clear()
            # 生成中フラグを下ろす
            self.is_generating = False
            # 現在ジョブ参照を外す
            self.current_task = None
        # close 自身はキャンセルしない
        current = asyncio.current_task()
        # まだ終わっていない生成 Task
        pending = [
            task
            for task in list(self._active_tasks)
            if task is not current and not task.done()
        ]
        # 各生成へキャンセルを送る
        for task in pending:
            # スレッド側の推論はすぐには止まらないが、待ちは打ち切る
            task.cancel()
        # キャンセル完了を少しだけ待つ
        if pending:
            # タイムアウト後は unload を続ける
            await asyncio.wait(pending, timeout=5)
        # アイドル解放タスクとキャッシュを止める
        pipeline = getattr(self, "pipeline", None)
        # 無効化時はパイプラインが無い
        if pipeline is not None and hasattr(pipeline, "clear_cache"):
            # 遅延アンロードが clear と競合しないように止める
            cancel_idle = getattr(pipeline, "_cancel_idle_unload", None)
            # メソッドがあるときだけ呼ぶ
            if cancel_idle is not None:
                # 予約済みのアイドル解放を取り消す
                cancel_idle()
            try:
                # VRAM 解放は同期処理なのでスレッドへ逃す
                await asyncio.to_thread(pipeline.clear_cache)
            except Exception as error:  # noqa: BLE001
                # 解放失敗でも Cog の unload は続ける
                logger.warning("Failed to clear image pipeline cache: %s", error)
            else:
                # キャッシュを空にしたときだけ成功ログを出す
                logger.info("ImageGenerator pipeline cache cleared.")


class ImageModelSelect(discord.ui.Select):
    def __init__(self, parent_view: "ImageGenerationSetupView", default_model: str):
        options = [
            discord.SelectOption(
                label=parent_view.image_generator.model_label(model),
                value=model,
                default=(model == default_model),
            )
            for model in parent_view.image_generator.get_available_models()
        ]
        if not options:
            options = [discord.SelectOption(label="No Models Available", value=default_model, default=True)]
        super().__init__(
            placeholder="Select an image generation model... / モデルを選択してください",
            min_values=1,
            max_values=1,
            options=options[:25],
        )
        self.parent_view = parent_view

    async def callback(self, interaction: discord.Interaction) -> None:
        if not self.parent_view._is_authorized(interaction):
            await interaction.response.send_message(
                "❌ Only the original requester can change the model selection. / 元のリクエストしたユーザーのみ変更できます。",
                ephemeral=False,
            )
            return
        self.parent_view.selected_model = self.values[0]
        await interaction.response.defer()


class ImageGenerationModal(discord.ui.Modal):
    def __init__(self, parent_view: "ImageGenerationSetupView", *, lang: str = "en"):
        # UI 言語を正規化する
        ui_lang = "ja" if lang == "ja" else "en"
        # タイトルを単一言語にする
        super().__init__(
            title=pick_str(
                ui_lang,
                ja="画像生成設定",
                en="Configure Image Generation",
            ),
            timeout=180,
        )
        self.parent_view = parent_view
        self.lang = ui_lang
        generator = parent_view.image_generator
        base_args = parent_view.base_arguments
        default_steps = base_args.get("steps", generator.default_params.get("steps", 20))
        default_cfg = base_args.get("cfg_scale", generator.default_params.get("cfg_scale", 7.0))
        default_size = base_args.get("size", generator.default_size)
        default_seed = base_args.get("seed", generator.default_params.get("seed", -1))
        default_sampler = base_args.get("sampler_name", generator.default_params.get("sampler_name", ""))

        self.steps_input = discord.ui.TextInput(
            label=pick_str(ui_lang, ja="ステップ数", en="Steps"),
            placeholder="20",
            default=str(default_steps),
            required=False,
            max_length=4,
        )
        self.cfg_input = discord.ui.TextInput(
            label=pick_str(ui_lang, ja="CFG スケール", en="CFG Scale"),
            placeholder="7.0",
            default=str(default_cfg),
            required=False,
            max_length=5,
        )
        self.size_input = discord.ui.TextInput(
            label=pick_str(ui_lang, ja="サイズ (横x縦)", en="Size (WIDTHxHEIGHT)"),
            placeholder=generator.default_size,
            default=str(default_size),
            required=False,
            max_length=15,
        )
        self.seed_input = discord.ui.TextInput(
            label=pick_str(ui_lang, ja="シード (-1 でランダム)", en="Seed (-1 for random)"),
            placeholder="-1",
            default=str(default_seed),
            required=False,
            max_length=12,
        )
        self.sampler_input = discord.ui.TextInput(
            label=pick_str(ui_lang, ja="サンプラー（任意）", en="Sampler (optional)"),
            placeholder=default_sampler or "e.g. DPM++ 2M Karras",
            default=default_sampler or "",
            required=False,
            max_length=40,
        )

        self.add_item(self.steps_input)
        self.add_item(self.cfg_input)
        self.add_item(self.size_input)
        self.add_item(self.seed_input)
        self.add_item(self.sampler_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not self.parent_view._is_authorized(interaction):
            msg_lang = resolve_interaction_lang(interaction)
            await interaction.response.send_message(
                pick_str(
                    msg_lang,
                    ja="❌ 元のリクエストしたユーザーのみ設定できます。",
                    en="❌ Only the original requester can configure image generation.",
                ),
                ephemeral=False,
            )
            return

        updated_args = dict(self.parent_view.base_arguments)
        errors: List[str] = []

        def parse_int(value: str, field: str) -> Optional[int]:
            if not value.strip():
                return None
            try:
                return int(value.strip())
            except ValueError:
                errors.append(
                    pick_str(
                        self.lang,
                        ja=f"{field}: 整数が不正です",
                        en=f"{field}: invalid integer",
                    )
                )
                return None

        def parse_float(value: str, field: str) -> Optional[float]:
            if not value.strip():
                return None
            try:
                return float(value.strip())
            except ValueError:
                errors.append(
                    pick_str(
                        self.lang,
                        ja=f"{field}: 数値が不正です",
                        en=f"{field}: invalid number",
                    )
                )
                return None

        if (steps := parse_int(self.steps_input.value, "Steps")) is not None:
            # 画像生成器の許容範囲外ならエラーにする
            gen = self.parent_view.image_generator
            if steps < gen.min_steps or steps > gen.max_steps:
                errors.append(
                    pick_str(
                        self.lang,
                        ja=f"Steps: {gen.min_steps}〜{gen.max_steps} の整数にしてください",
                        en=f"Steps: must be an integer between {gen.min_steps} and {gen.max_steps}",
                    )
                )
            else:
                updated_args["steps"] = steps
        if (cfg := parse_float(self.cfg_input.value, "CFG Scale")) is not None:
            # 有限値かつ許容範囲のみ受け付ける
            gen = self.parent_view.image_generator
            if not math.isfinite(cfg) or cfg < gen.min_cfg_scale or cfg > gen.max_cfg_scale:
                errors.append(
                    pick_str(
                        self.lang,
                        ja=(
                            f"CFG Scale: {gen.min_cfg_scale}〜{gen.max_cfg_scale} の有限値にしてください"
                        ),
                        en=(
                            f"CFG Scale: must be a finite number between "
                            f"{gen.min_cfg_scale} and {gen.max_cfg_scale}"
                        ),
                    )
                )
            else:
                updated_args["cfg_scale"] = cfg
        if self.size_input.value.strip():
            updated_args["size"] = self.size_input.value.strip()
        # 空欄なら既存引数か既定サイズ。Modal は範囲外を確定前に返す。
        generator = self.parent_view.image_generator
        effective_size = str(updated_args.get("size") or generator.default_size)
        size_error = generator.modal_size_error(effective_size, self.lang)
        if size_error:
            errors.append(size_error)
        if (seed := parse_int(self.seed_input.value, "Seed")) is not None:
            updated_args["seed"] = seed
        if self.sampler_input.value.strip():
            updated_args["sampler_name"] = self.sampler_input.value.strip()
        else:
            updated_args.pop("sampler_name", None)

        if errors:
            await interaction.response.send_message(
                pick_str(
                    self.lang,
                    ja="❌ 入力が不正です:\n" + "\n".join(errors),
                    en="❌ Invalid input:\n" + "\n".join(errors),
                ),
                ephemeral=False,
            )
            return

        updated_args["model"] = self.parent_view.selected_model

        requester_name = interaction.user.display_name or interaction.user.name or self.parent_view.requester_name

        await self.parent_view.finalize_interaction(message_suffix="✅ Configuration received")
        await self.parent_view.image_generator._handle_modal_submission(interaction, updated_args, requester_name)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error("Error in ImageGenerationModal: %s", error, exc_info=True)
        msg_lang = resolve_interaction_lang(interaction)
        message = pick_str(
            msg_lang,
            ja="❌ モーダル処理中に予期しないエラーが発生しました。",
            en="❌ An unexpected error occurred while processing the modal.",
        )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            logger.exception("Failed to report image generation modal error")


class ImageGenerationSetupView(discord.ui.View):
    def __init__(
        self,
        image_generator: ImageGenerator,
        channel_id: int,
        base_arguments: Dict[str, Any],
        requester_id: int,
        requester_name: str,
    ):
        super().__init__(timeout=300)
        self.image_generator = image_generator
        self.channel_id = channel_id
        self.base_arguments = base_arguments
        self.requester_id = requester_id
        self.requester_name = requester_name
        default_model = base_arguments.get("model") or image_generator.get_model_for_channel(channel_id)
        if default_model not in image_generator.get_available_models():
            default_model = image_generator.default_model
        self.selected_model = default_model
        self.message: Optional[discord.Message] = None

        self.model_select = ImageModelSelect(self, default_model)
        self.add_item(self.model_select)

    def _is_authorized(self, interaction: discord.Interaction) -> bool:
        # requester_id が未設定/0 のときは安全側で全員拒否する
        if not self.requester_id or int(self.requester_id) <= 0:
            # 不正な所有者は操作不可
            return False
        # 元リクエストユーザーのみ許可する
        return interaction.user.id == self.requester_id

    async def finalize_interaction(self, message_suffix: str = "") -> None:
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                embed = self.message.embeds[0] if self.message.embeds else None
                if embed and message_suffix:
                    embed = embed.copy()
                    embed.add_field(name="Status", value=message_suffix, inline=False)
                await self.message.edit(embed=embed, view=self)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to update modal setup message: %s", exc)

    async def on_timeout(self) -> None:
        if self.message:
            try:
                embed = self.message.embeds[0] if self.message.embeds else None
                if embed:
                    embed = embed.copy()
                    embed.add_field(
                        name="Status",
                        value="⏱️ Modal expired due to inactivity. / 5分間操作が無かったためモーダルは無効化されました。",
                        inline=False,
                    )
                for item in self.children:
                    item.disabled = True
                await self.message.edit(embed=embed, view=self)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to disable modal view after timeout: %s", exc)

    @discord.ui.button(label="Configure & Generate / 設定して生成", style=discord.ButtonStyle.primary, emoji="🎨")
    async def open_modal(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message(
                "❌ Only the original requester can configure image generation. / 元のリクエストしたユーザーのみ設定できます。",
                ephemeral=False,
            )
            return
        await interaction.response.send_modal(
            ImageGenerationModal(
                self,
                lang=resolve_interaction_lang(interaction),
            )
        )

    @discord.ui.button(
        label="Cancel / キャンセル",
        style=discord.ButtonStyle.danger,
        row=0,
    )
    async def cancel_setup(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self._is_authorized(interaction):
            await interaction.response.send_message(
                "❌ Only the original requester can cancel this setup. / 元の依頼者のみキャンセルできます。",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "画像生成の設定をキャンセルしました。 / Image generation setup cancelled.",
            ephemeral=True,
        )
        await self.finalize_interaction(message_suffix="❌ Cancelled / キャンセル")
