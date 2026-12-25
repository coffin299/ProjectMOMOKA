# MOMOKA/music/audio_mixer.py
import discord
import asyncio
import io
import os
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Dict, Optional, List, Tuple
import logging

import numpy as np

from MOMOKA.music.plugins.process_log_bridge import (
    ChildProcessLogPump,
    redact_media_url,
)
from MOMOKA.music.plugins.process_tree import (
    KillJob,
    child_process_env,
    popen_in_job,
)

from MOMOKA.music.plugins.ytdlp_wrapper import (
    release_nico_cache_file,
    retain_nico_cache_file,
)

logger = logging.getLogger(__name__)

# パイプ入力でもハードウェアデコーダを開かせない。
# probesize を小さくすると moov が末尾の m4a が再生不能になるため、ここには置かない。
# 映像そのものは yt-dlp 側の音声フォーマットで避ける。
_FFMPEG_PIPE_GUARD = [
    "-hwaccel",
    "none",
    "-threads",
    "1",
    "-thread_queue_size",
    "8",
]
# シーク可能な入力（ローカルファイル等）向け。プローブ上限は掛けない。
_FFMPEG_FILE_GUARD = [
    "-hwaccel",
    "none",
    "-threads",
    "1",
]
# Bring very quiet web audio and generated speech up to a usable level while
# limiting peaks. User-provided -af/-filter:a options remain authoritative.
_DYNAMIC_NORMALIZER = "dynaudnorm=f=150:g=5:p=0.95:m=20"


def _spawn_ytdlp(cmd: list[str], job: Optional[KillJob]) -> subprocess.Popen:
    """yt-dlp を起動する。Windows ではコンソール窓を出さない。"""
    # 標準出力は ffmpeg へ、標準エラーはログポンプへ渡す
    kwargs: dict = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "stdin": subprocess.DEVNULL,
        # 親の Python バッファにメディア本体を溜めない
        "bufsize": 0,
        # 子 Python に Deno 回収パッチを読ませる
        "env": child_process_env(),
    }
    # Windows はコンソールを割り当てない
    if os.name == "nt":
        # CREATE_NO_WINDOW。子の deno も窓を出しにくい
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        # POSIX はプロセスグループごと殺せるようにする
        kwargs["start_new_session"] = True
    # ジョブへ入れてから実行し、終了時に Deno ごと回収できるようにする
    return popen_in_job(job, cmd, **kwargs)


def _terminate_process_tree(proc: Optional[subprocess.Popen]) -> None:
    """yt-dlp と、それが起動した deno / ffmpeg をまとめて終了する。"""
    # 未起動なら何もしない
    if proc is None:
        # 呼び出し側の後始末を続ける
        return
    # ツリー終了に使う PID
    pid = getattr(proc, "pid", None)
    # Windows の Process.kill は子（deno や結合用 ffmpeg）を残す
    if os.name == "nt" and pid:
        # /T で子孫ごと強制終了する
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        # taskkill が効かなかった場合だけ単体 kill に落とす
        if proc.poll() is None:
            try:
                # 親プロセスが残っていれば止める
                proc.kill()
            except Exception:
                # 終了競合は待機側で回収する
                pass
    elif proc.poll() is None:
        try:
            # プロセスグループ全体へ SIGKILL
            os.killpg(pid, signal.SIGKILL)
        except Exception:
            try:
                # グループが取れなければプロセス単体を止める
                proc.kill()
            except Exception:
                # 既に終了していれば無視する
                pass
    try:
        # ゾンビ化を避けるため終了を待つ
        proc.wait(timeout=3)
    except Exception:
        try:
            # まだ生きていれば最後に単体 kill する
            if proc.poll() is None:
                # 待機に失敗したプロセスを止める
                proc.kill()
        except Exception:
            # 終了済みならクリーンアップを続行する
            pass


# Discord PCM: 20ms / 48kHz / 16bit LE / stereo → 960*2*2 = 3840 bytes
_FRAME_BYTES = 3840
# 1フレームあたりのサンプル数（L/R を含む）
_FRAME_SAMPLES = _FRAME_BYTES // 2
# PCM int16 リトルエンディアン（Discord 仕様に合わせる）
_PCM_DTYPE = np.dtype('<i2')


async def _acquire_thread_lock(lock: threading.Lock) -> None:
    """Acquire a blocking source lock without freezing asyncio, even on cancel."""
    loop = asyncio.get_running_loop()
    waiter = loop.run_in_executor(None, lock.acquire)
    try:
        await asyncio.shield(waiter)
    except asyncio.CancelledError:
        # shield keeps the worker alive; release if it acquires after cancellation.
        def release_late_acquisition(future):
            try:
                acquired = future.result()
            except Exception:
                return
            if acquired:
                lock.release()

        waiter.add_done_callback(release_late_acquisition)
        raise


class AudioMixer(discord.AudioSource):
    def __init__(self, on_source_removed_callback=None):
        # ソース辞書: ソース名→AudioSourceオブジェクト
        self.sources: Dict[str, discord.AudioSource] = {}
        # ボリューム辞書: ソース名→音量(float)
        self.volumes: Dict[str, float] = {}
        # ソース単位で read() と cleanup()/差し替えを直列化する。
        self._source_locks: Dict[str, threading.Lock] = {}
        # asyncio用ロック（非同期メソッド間の排他制御）
        self.lock = asyncio.Lock()
        # スレッド間の排他制御用ロック（read()はオーディオスレッドから呼ばれる）
        self._thread_lock = threading.Lock()
        # ミキサーの終了フラグ
        self._is_done = False
        # ミキサーのアクティブ状態
        self.active = True
        # ソース削除時に呼ばれるコールバック（各ソース削除ごとに発火）
        self.on_source_removed_callback = on_source_removed_callback

    def is_done(self) -> bool:
        """ミキサーが終了したかどうかを返す"""
        return self._is_done

    def stop(self):
        """ミキサーを停止し、全リソースをクリーンアップ"""
        self.active = False
        self._is_done = True
        self.cleanup()

    def read(self) -> bytes:
        """
        オーディオフレームを読み取り、全ソースをミキシングして返す。
        注意: このメソッドはDiscordのオーディオスレッドから呼ばれるため、
        asyncio APIは使用不可。threading.Lockで排他制御する。
        """
        # 停止済みなら空バイトを返してプレイヤーを終了させる
        if not self.active or self._is_done:
            return b''

        # 終了したソースを (名前, ソース参照) のタプルで記録
        finished_sources: List[Tuple[str, discord.AudioSource]] = []

        # ソース・音量・入出力ロックを同じスナップショットで取得する。
        with self._thread_lock:
            sources_to_process = [
                (name, source, self.volumes.get(name, 1.0), self._source_locks[name])
                for name, source in self.sources.items()
                if name in self._source_locks
            ]

        # 音楽・TTSを含めて再生可能な音源が無い場合はプレイヤーを終了する
        if not sources_to_process:
            return b''

        # int32 累積バッファ（加算オーバーフロー回避、最後に一度だけ clip）
        mixed = np.zeros(_FRAME_SAMPLES, dtype=np.int32)

        # 各ソースからフレームを読み取り、NumPy でベクタ加算
        for name, source, volume, source_lock in sources_to_process:
            try:
                # 置き換え済みソースは読まず、read/cleanup が同時に走らないよう保護する。
                with source_lock:
                    with self._thread_lock:
                        if self.sources.get(name) is not source:
                            continue
                    frame = source.read()
                # 空フレーム＝ソース終了
                if not frame:
                    finished_sources.append((name, source))
                    continue

                # フレーム長を Discord 20ms に揃える（不足はゼロ埋め、超過は切り捨て）
                frame_len = len(frame)
                if frame_len < _FRAME_BYTES:
                    frame = frame + b'\x00' * (_FRAME_BYTES - frame_len)
                elif frame_len > _FRAME_BYTES:
                    frame = frame[:_FRAME_BYTES]

                # 16bit LE PCM をゼロコピーで int16 ビュー化
                src = np.frombuffer(frame, dtype=_PCM_DTYPE)
                src32 = src.astype(np.int32, copy=False)
                # volume=1.0 は乗算を省略して int32 加算のみ
                if volume == 1.0:
                    mixed += src32
                else:
                    # int(s * volume) 相当（ゼロ方向へ切り捨て）で加算
                    mixed += (src.astype(np.float32) * np.float32(volume)).astype(np.int32)

            except Exception as read_err:
                # 読み取りエラーが発生したソースは終了扱い
                logger.warning(f"AudioMixer: Source '{name}' raised exception during read(): {read_err}")
                finished_sources.append((name, source))

        # 終了したソースを削除
        actually_removed: List[Tuple[str, discord.AudioSource]] = []
        if finished_sources:
            with self._thread_lock:
                for name, finished_source in finished_sources:
                    # ソースが置き換えられていないか確認（seek等で別ソースに差し替わっている場合はスキップ）
                    current_source = self.sources.get(name)
                    if current_source is not finished_source:
                        # 別のソースに差し替わっている→削除しない（新しいソースを保持）
                        continue
                    # ソース辞書から削除
                    self.sources.pop(name, None)
                    # ボリューム・ソースロックも同時に破棄
                    self.volumes.pop(name, None)
                    self._source_locks.pop(name, None)
                    # 実際に削除されたソースを記録（失敗フラグ参照用にソースも残す）
                    actually_removed.append((name, finished_source))

            # FFmpeg cleanup は thread lock の外で行う。
            for name, finished_source in actually_removed:
                if finished_source and hasattr(finished_source, 'cleanup'):
                    try:
                        finished_source.cleanup()
                    except Exception as e:
                        logger.error(f"Error cleaning up finished source '{name}': {e}")

            # コールバックはロック外で実行（デッドロック防止）
            # 各ソースの削除ごとにコールバックを発火
            if self.on_source_removed_callback and actually_removed:
                for name, removed_source in actually_removed:
                    try:
                        # ソース参照も渡し、NO audio / 403 判定を可能にする
                        self.on_source_removed_callback(name, removed_source)
                    except TypeError:
                        # 旧シグネチャ（name のみ）互換
                        try:
                            self.on_source_removed_callback(name)
                        except Exception as e:
                            logger.error(f"Error in on_source_removed_callback for '{name}': {e}")
                    except Exception as e:
                        logger.error(f"Error in on_source_removed_callback for '{name}': {e}")

        # 音源削除後に音楽・TTSとも残っていない場合だけプレイヤーを終了する
        if not self.has_sources():
            return b''

        # 16bit 範囲へ一括クリップして PCM bytes に戻す
        np.clip(mixed, -32768, 32767, out=mixed)
        return mixed.astype(_PCM_DTYPE).tobytes()

    async def add_source(self, name: str, source: discord.AudioSource, volume: float = 1.0):
        """
        ソースをミキサーに追加する。同名のソースが存在する場合は置き換え。
        """
        async with self.lock:
            old_source = None
            old_lock = None
            with self._thread_lock:
                # stop() 後の Mixer は VoiceClient の AudioPlayer から切り離され、read() が呼ばれない。
                # ソースだけ追加すると再生表示のまま無音になるため、停止済み参照を拒否する。
                if not self.active or self._is_done:
                    raise RuntimeError("Cannot add a source to a stopped AudioMixer")
                old_source = self.sources.get(name)
                old_lock = self._source_locks.get(name)
                if old_source is None:
                    self.sources[name] = source
                    self.volumes[name] = max(0.0, volume)
                    self._source_locks[name] = threading.Lock()
                    return

            # 読み取り中の旧ソースを壊さず、イベントループもブロックしない。
            if old_lock is not None:
                await _acquire_thread_lock(old_lock)
            try:
                with self._thread_lock:
                    if not self.active or self._is_done:
                        raise RuntimeError("Cannot add a source to a stopped AudioMixer")
                    if self.sources.get(name) is not old_source:
                        # read() が先に終了処理した場合は新ソースをそのまま登録。
                        self.sources[name] = source
                        self.volumes[name] = max(0.0, volume)
                        self._source_locks[name] = threading.Lock()
                    else:
                        self.sources[name] = source
                        self.volumes[name] = max(0.0, volume)
                        self._source_locks[name] = threading.Lock()
                if old_source is not source and hasattr(old_source, "cleanup"):
                    try:
                        old_source.cleanup()
                    except Exception as cleanup_err:
                        logger.warning("AudioMixer: Failed to clean replaced source '%s': %s", name, cleanup_err)
            except Exception:
                try:
                    source.cleanup()
                except Exception:
                    pass
                raise
            finally:
                if old_lock is not None:
                    old_lock.release()

    async def remove_source(self, name: str) -> Optional[discord.AudioSource]:
        """
        指定名のソースをミキサーから削除する。
        """
        removed_source = None
        source_lock = None
        async with self.lock:
            with self._thread_lock:
                removed_source = self.sources.get(name)
                source_lock = self._source_locks.get(name)
            if source_lock is None:
                return None
            await _acquire_thread_lock(source_lock)
            try:
                with self._thread_lock:
                    if self.sources.get(name) is not removed_source:
                        return None
                    self.sources.pop(name, None)
                    self.volumes.pop(name, None)
                    self._source_locks.pop(name, None)
                # skip 等の意図的削除では途中再開判定を抑止する
                if removed_source is not None and hasattr(removed_source, "request_stop"):
                    # 以後の空 read を途中切断とみなさない
                    removed_source.request_stop()
                    # 競合で先に立った premature もクリアする
                    if hasattr(removed_source, "premature_stream_end"):
                        # 意図的スキップなので再開しない
                        removed_source.premature_stream_end = False
                if removed_source and hasattr(removed_source, 'cleanup'):
                    removed_source.cleanup()
            finally:
                source_lock.release()
        # ソース削除コールバックを発火（asyncio lock外で実行）
        if removed_source and self.on_source_removed_callback:
            try:
                # ソース参照も渡す（スキップ時は失敗フラグ無し）
                self.on_source_removed_callback(name, removed_source)
            except TypeError:
                # 旧シグネチャ互換
                try:
                    self.on_source_removed_callback(name)
                except Exception as e:
                    logger.error(f"Error in on_source_removed_callback for '{name}': {e}")
            except Exception as e:
                logger.error(f"Error in on_source_removed_callback for '{name}': {e}")
        return removed_source

    async def set_volume(self, name: str, volume: float):
        """指定ソースの音量を変更する"""
        async with self.lock:
            with self._thread_lock:
                if name in self.volumes:
                    self.volumes[name] = max(0.0, volume)

    def get_source(self, name: str) -> Optional[discord.AudioSource]:
        """指定ソースを取得する"""
        with self._thread_lock:
            return self.sources.get(name)

    def has_sources(self) -> bool:
        """ミキサーにソースが存在するかどうかを返す"""
        with self._thread_lock:
            return bool(self.sources)

    def get_source_names(self) -> list:
        """現在登録されているソース名のリストを返す"""
        with self._thread_lock:
            return list(self.sources.keys())

    def cleanup(self):
        """全ソースのリソースをクリーンアップ"""
        # スレッド安全にコピーを作成してからイテレート
        with self._thread_lock:
            sources_copy = [
                (source, self._source_locks[name])
                for name, source in self.sources.items()
                if name in self._source_locks
            ]
            self.sources.clear()
            self.volumes.clear()
            self._source_locks.clear()
        # クリーンアップはロック外で実行
        for source, source_lock in sources_copy:
            # stop() は同期APIのためここでは待たない。read中なら後始末を別スレッドへ委譲する。
            if not source_lock.acquire(blocking=False):
                threading.Thread(
                    target=self._cleanup_source_when_idle,
                    args=(source, source_lock),
                    name="audio-mixer-cleanup",
                    daemon=True,
                ).start()
                continue
            if hasattr(source, 'cleanup'):
                try:
                    source.cleanup()
                except Exception as e:
                    logger.error(f"Error cleaning up source: {e}")
                finally:
                    source_lock.release()
            else:
                source_lock.release()

    @staticmethod
    def _cleanup_source_when_idle(source: discord.AudioSource, source_lock: threading.Lock) -> None:
        with source_lock:
            if hasattr(source, "cleanup"):
                try:
                    source.cleanup()
                except Exception as e:
                    logger.error("Error cleaning up deferred audio source: %s", e)


class MusicAudioSource(discord.FFmpegPCMAudio):
    """
    音楽再生用のFFmpegオーディオソース。
    YouTube は googlevideo 直読みだと FFmpeg が 403 になるため、
    yt-dlp の stdout を FFmpeg stdin へパイプして再生する。
    ローカルファイル等はそのまま -i URL/PATH で再生する。
    """

    # 20ms × 500 = 10秒間の起動猶予（yt-dlp EJS + パイプ開始待ち）
    STARTUP_GRACE_FRAMES = 500
    # 3840バイト = 960サンプル × 2バイト(16bit) × 2チャンネル(ステレオ) = 20ms分の無音PCMフレーム
    SILENCE_FRAME = b'\x00' * 3840
    # 残時間がこれより大きいときだけ途中切断とみなす（秒）
    EARLY_END_MIN_REMAINING_SEC = 30.0
    # 総時間に対する途中切断判定の下限比率（短い曲向け）
    EARLY_END_MIN_REMAINING_RATIO = 0.02
    # stderr に含まれると再試行対象にするマーカー（正常 EOF / broken pipe は含めない）
    _STREAM_CUT_MARKERS = (
        "0 bytes read",
        "partial file",
        "giving up after",
        "invalid data found",
        "nothing was encoded",
        "truncated",
        "requested format is not available",
        "server returned 4",
        "error in the pull function",
        "connection reset",
        "i/o error",
        "http error",
        "session has been invalidated",
        # YouTube bot / ログイン要求（パイプ再試行の対象にする）
        "sign in to confirm",
        "confirm you're not a bot",
        "confirm youre not a bot",
        "use --cookies",
        "login required",
        # SABR / URL 欠落（extract をすり抜けた場合の保険）
        "missing a url",
        "missing a URL",
        "sabr",
        "formats have been skipped",
    )

    def __init__(
        self,
        source,
        *,
        title: str = "Unknown Track",
        guild_id: int,
        webpage_url: Optional[str] = None,
        http_headers: Optional[dict] = None,
        player_clients: Optional[list] = None,
        pipe_format: Optional[str] = None,
        pipe_use_cookies: Optional[bool] = None,
        expected_duration: Optional[float] = None,
        start_offset_seconds: float = 0.0,
        executable: str = "ffmpeg",
        before_options: Optional[str] = None,
        options: Optional[str] = None,
        **kwargs,
    ):
        # FFmpeg stderr はポンプ＋末尾 deque で保持する
        self._stderr_file = None
        # FFmpeg stderr ポンプ
        self._ffmpeg_stderr_pump: Optional[ChildProcessLogPump] = None
        # ストリームURLを保持（エラーログ用）
        self._stream_url = source if isinstance(source, str) else "(pipe)"
        # 署名・IP等を含むクエリを除去したログ専用URLを保持する。
        self._safe_stream_url = redact_media_url(self._stream_url)
        # トラックのタイトル（ログ用）
        self.title = title
        # ギルドID（ログ用）
        self.guild_id = guild_id
        # メタデータ上の総再生秒（未知なら None / 0）
        try:
            self.expected_duration = (
                float(expected_duration) if expected_duration is not None else None
            )
        except (TypeError, ValueError):
            self.expected_duration = None
        # このソース開始時点の曲内オフセット（途中再開時に加算する）
        try:
            self.start_offset_seconds = max(0.0, float(start_offset_seconds or 0.0))
        except (TypeError, ValueError):
            self.start_offset_seconds = 0.0
        # read()呼び出し回数（FFmpeg起動猶予の判定に使用）
        self._read_count = 0
        # 実 PCM（無音パディング以外）を出したフレーム数（再生位置算出用）
        self._produced_audio_frames = 0
        # 1フレームでもオーディオを出力したかどうか
        self._has_produced_audio = False
        # prime_until_audio で先読みした先頭フレーム（次の read で返す）
        self._primed_frame: Optional[bytes] = None
        # yt-dlp パイプ用プロセス（未使用時は None）
        self._ytdlp_proc: Optional[subprocess.Popen] = None
        # yt-dlp と Deno をまとめて終了する Windows ジョブ（未使用時は None）
        self._process_job: Optional[KillJob] = KillJob.create()
        # yt-dlp stderrを常時排出するログポンプ（未使用時はNone）
        self._ytdlp_stderr_pump: Optional[ChildProcessLogPump] = None
        # ローカルキャッシュファイルの参照を保持する
        self._local_cache_path: Optional[str] = None
        try:
            # コンストラクタ引数は source。実在するローカルファイルだけ対象
            if isinstance(source, str) and source and Path(source).is_file():
                # 正規化
                self._local_cache_path = str(Path(source).resolve())
                # 再生中は消さない
                retain_nico_cache_file(self._local_cache_path)
        except OSError:
            # パス判定失敗は無視
            self._local_cache_path = None
        # 一度も PCM を出せずに終了したか
        self.no_audio_failure: bool = False
        # yt-dlp / FFmpeg 側が HTTP 403 だったか
        self.http_forbidden_failure: bool = False
        # 403 以外でも代替 client 再試行すべきストリーム失敗か（途中切断等）
        self.stream_retryable_failure: bool = False
        # 実音を出したあと、想定より早くストリームが切れたか
        self.premature_stream_end: bool = False
        # skip / seek / stop など外部からの意図的停止（途中再開判定を抑止する）
        self._stop_requested: bool = False
        # パイプ再生時に使う player_client 列（未指定なら一次セット）
        self._player_clients = player_clients

        # YouTube 判定用に遅延インポートする（循環 import 回避）
        from MOMOKA.music.plugins.ytdlp_wrapper import (
            build_ytdlp_pipe_command,
            is_youtube_media_url,
        )

        # ページ URL または CDN URL が YouTube 系ならパイプ再生する
        use_ytdlp_pipe = bool(
            webpage_url
            and is_youtube_media_url(webpage_url)
            and not (isinstance(source, str) and Path(source).is_file())
        ) or (
            isinstance(source, str)
            and is_youtube_media_url(source)
            and webpage_url
            and not Path(source).is_file()
        )

        # FFmpeg 共通の出力引数を組み立てる。
        # 先頭で音声ストリームだけを選び、映像デコード（VRAM）を避ける。
        out_args: list = [
            "-map",
            "0:a:0",
            "-vn",
            "-f",
            "s16le",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-loglevel",
            "warning",
            "-blocksize",
            str(getattr(discord.FFmpegPCMAudio, "BLOCKSIZE", 8192)),
        ]
        # ユーザーが独自の audio filter を指定していなければ音量を動的に正規化する。
        options_tokens = shlex.split(options) if isinstance(options, str) and options.strip() else []
        if "-af" not in options_tokens and "-filter:a" not in options_tokens:
            out_args.extend(["-af", _DYNAMIC_NORMALIZER])
        # options（例: -vn）があれば分割して追加する
        if isinstance(options, str) and options.strip():
            # オプション文字列を分割する
            out_args.extend(shlex.split(options))
        # stdout へ PCM を出す
        out_args.append("pipe:1")

        # YouTube: yt-dlp → FFmpeg(pipe:0)
        if use_ytdlp_pipe and webpage_url:
            # yt-dlp CLI コマンドを組み立てる（抽出成功時の format / client / cookie を引き継ぐ）
            # 途中再開は --download-sections で先頭再取得を避ける
            ytdlp_cmd = build_ytdlp_pipe_command(
                webpage_url,
                player_clients=player_clients,
                format_spec=pipe_format,
                use_cookies=pipe_use_cookies,
                section_start_seconds=self.start_offset_seconds,
            )
            # yt-dlp を起動し stdout をパイプする（停止時は子プロセスもまとめて殺す）
            self._ytdlp_proc = _spawn_ytdlp(ytdlp_cmd, self._process_job)
            try:
                # stderrを常時排出してパイプ満杯とread()ブロックを防ぐ。
                self._ytdlp_stderr_pump = ChildProcessLogPump(
                    self._ytdlp_proc.stderr,
                    logger=logger,
                    level=logging.WARNING,
                    label="yt-dlp",
                    # FFmpegが先に閉じるskip/停止時の二次エラーはDEBUGへ下げる。
                    debug_markers=("broken pipe",),
                )
                # 子プロセスが出力を始める前に読み取りを開始する。
                self._ytdlp_stderr_pump.start()
                # パイプ再生であることをログする
                logger.info(
                    "Guild %s: Using yt-dlp pipe for '%s' (avoids googlevideo 403, offset=%.1fs)",
                    guild_id,
                    title,
                    self.start_offset_seconds,
                )
                # セクション指定済みなら FFmpeg 側 -ss は二重シークになるので付けない。
                # セクション未使用の短いオフセットだけ出力側 -ss に回す。
                seek_out_args: list = []
                # セクション開始を使っているか
                using_section = self.start_offset_seconds > 0.5
                # 残りの before_options（reconnect 等）はパイプ経路では使わない。
                if (
                    not using_section
                    and isinstance(before_options, str)
                    and before_options.strip()
                ):
                    # シェル風に分割する。
                    before_tokens = shlex.split(before_options)
                    # トークンを走査して -ss とその値だけ抜き出す。
                    i = 0
                    # 配列長まで進む。
                    while i < len(before_tokens):
                        # -ss なら次の秒数を出力側へ移す。
                        if before_tokens[i] == "-ss" and i + 1 < len(before_tokens):
                            # 出力側シーク引数を積む。
                            seek_out_args.extend(["-ss", before_tokens[i + 1]])
                            # -ss と値を消費する。
                            i += 2
                            # 次トークンへ。
                            continue
                        # その他の before オプションはパイプ経路では破棄する。
                        i += 1
                # 入力前にハードウェアデコードを切る。映像は yt-dlp の音声指定で入れない。
                ffmpeg_args: list = [
                    *_FFMPEG_PIPE_GUARD,
                    "-i",
                    "pipe:0",
                    *seek_out_args,
                    *out_args,
                ]
                # FFmpegAudio を pipe:0 / stdin=ytdlp.stdout で初期化する
                discord.FFmpegAudio.__init__(
                    self,
                    "pipe:0",
                    executable=executable,
                    args=ffmpeg_args,
                    stdin=self._ytdlp_proc.stdout,
                    stderr=subprocess.PIPE,
                )
                # FFmpeg stderr をポンプする
                self._start_ffmpeg_stderr_pump()
                # 親プロセス側の stdout ハンドルを閉じ、FFmpeg 側だけが読めるようにする
                if self._ytdlp_proc.stdout:
                    # 親の複製 FD を閉じる
                    self._ytdlp_proc.stdout.close()
                # パイプ再生の FFmpeg もジョブへ入れ、停止時に Deno と一緒に回収する
                self._assign_ffmpeg_to_job()
            except Exception:
                # 初期化途中の子プロセス・ログポンプ・stderrを確実に解放する
                self._cleanup_failed_pipe_initialization()
                # 呼び出し元が再生開始失敗を処理できるよう元の例外を再送出する
                raise
        else:
            # ローカルファイルや非 YouTube: 従来どおり直接 -i source。
            # こちらもハードウェアデコードは使わない。
            ffmpeg_args = list(_FFMPEG_FILE_GUARD)
            # before_options（reconnect / -ss）を先頭へ追加する
            if isinstance(before_options, str) and before_options.strip():
                # シェル風に分割する
                ffmpeg_args.extend(shlex.split(before_options))
            # 非 YouTube でヘッダーがあれば付与する（一部 CDN 向け）
            headers = {
                str(k): str(v)
                for k, v in (http_headers or {}).items()
                if v is not None and v != ""
            }
            if headers:
                # CRLF 区切りのヘッダーブロックを作る
                header_block = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
                # argv に直接渡す
                ffmpeg_args.extend(["-headers", header_block])
            # 入力を指定する
            ffmpeg_args.extend(["-i", source, *out_args])
            # FFmpegAudio を初期化する
            discord.FFmpegAudio.__init__(
                self,
                source,
                executable=executable,
                args=ffmpeg_args,
                stdin=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            # FFmpeg stderr をポンプする
            self._start_ffmpeg_stderr_pump()
            # 直接再生の FFmpeg もジョブへ入れる
            self._assign_ffmpeg_to_job()

        # FFmpegのPIDをログ出力
        pid = "N/A"
        try:
            if hasattr(self, "_process") and self._process:
                pid = self._process.pid
        except Exception:
            pass
        ytdlp_pid = self._ytdlp_proc.pid if self._ytdlp_proc else None
        logger.info(
            f"Guild {guild_id}: FFmpeg PID={pid} yt-dlp PID={ytdlp_pid} started for '{title}' "
            f"url={self._safe_stream_url[:150]}..."
        )

    def _assign_ffmpeg_to_job(self) -> None:
        """起動済み FFmpeg を再生ジョブへ入れる。"""
        # ジョブが無い環境では所属させない
        if self._process_job is None:
            # taskkill 側の回収に任せる
            return
        # discord.py が起動した FFmpeg
        ffmpeg_proc = getattr(self, "_process", None)
        # プロセスが無ければ何もしない
        if ffmpeg_proc is None:
            # 未起動
            return
        # 以後この FFmpeg もジョブ終了で止まる
        self._process_job.assign(getattr(ffmpeg_proc, "_handle", None))

    def _reap_process_job(self) -> None:
        """再生ジョブを終了し、Deno を含む子孫を回収する。"""
        # ジョブ参照を外してから終了する
        job = self._process_job
        # 二重回収を防ぐ
        self._process_job = None
        # ジョブが無い環境では taskkill に任せる
        if job is None:
            # 回収対象なし
            return
        # ジョブ内の yt-dlp / Deno / FFmpeg を止める
        job.terminate()
        # ハンドルを閉じて取り残しも終了させる
        job.close()

    def _cleanup_failed_pipe_initialization(self):
        """yt-dlp パイプ初期化の途中失敗で確保済みリソースを解放する。"""
        # Deno が残らないよう、個別 kill より先にジョブを閉じる
        self._reap_process_job()
        # 作成済みのyt-dlpプロセスをローカル変数で保持する
        ytdlp_proc = self._ytdlp_proc
        # 再利用されないよう先に状態参照をクリアする
        self._ytdlp_proc = None
        # プロセスが存在する場合だけ終了処理を行う
        if ytdlp_proc is not None:
            # deno や結合用 ffmpeg を残さないようツリーごと終了する
            _terminate_process_tree(ytdlp_proc)
        # 起動済みのstderrログポンプを停止する
        if self._ytdlp_stderr_pump is not None:
            try:
                # EOF待機スレッドを回収する
                self._ytdlp_stderr_pump.stop()
            except Exception:
                # ログポンプ停止の失敗はパイプハンドル解放を妨げない
                pass
            finally:
                # 再利用されないようログポンプ参照をクリアする
                self._ytdlp_stderr_pump = None
        # 子プロセスの停止後に親側パイプハンドルを解放する
        if ytdlp_proc is not None:
            try:
                # 親側に残ったstdoutハンドルを閉じる
                if ytdlp_proc.stdout is not None:
                    ytdlp_proc.stdout.close()
            except Exception:
                # stdoutが既に閉じられていてもstderr解放を続行する
                pass
            try:
                # 親側に残ったstderrハンドルを閉じる
                if ytdlp_proc.stderr is not None:
                    ytdlp_proc.stderr.close()
            except Exception:
                # stderrが既に閉じられていても一時ファイル解放を続行する
                pass
        # 初期化途中に起動したFFmpegプロセスも残さない
        ffmpeg_proc = getattr(self, "_process", None)
        # FFmpegプロセスが存在する場合だけ終了処理を行う
        if ffmpeg_proc is not None:
            # 初期化途中の ffmpeg もツリーごと止める
            _terminate_process_tree(ffmpeg_proc)
        # FFmpeg stderr ポンプを止める
        if self._ffmpeg_stderr_pump is not None:
            try:
                self._ffmpeg_stderr_pump.stop()
            except Exception:
                pass
            finally:
                self._ffmpeg_stderr_pump = None

    def get_produced_audio_seconds(self) -> float:
        """実 PCM を出した累積秒数を返す（起動時の無音パディングは含めない）。"""
        # 1 フレーム = 20ms
        return self._produced_audio_frames * 0.02

    def get_absolute_playback_seconds(self) -> float:
        """曲先頭からの絶対再生位置（開始オフセット + 本ソースの PCM 秒）。"""
        # 途中再開オフセットに今回出した秒を足す
        return self.start_offset_seconds + self.get_produced_audio_seconds()

    def request_stop(self) -> None:
        """skip / stop / seek による意図的停止を記録し、途中再開判定を抑止する。"""
        # 以降の read 終了処理で premature を立てない
        self._stop_requested = True

    def _mark_stream_failure_from_stderr(self, combined_err: str) -> None:
        """stderr テキストから 403 / 途中切断フラグを立てる。"""
        # 小文字化した結合エラー文字列
        text = (combined_err or "").lower()
        # Forbidden / HTTP 403
        if "403" in text or "forbidden" in text:
            # HTTP 403 失敗フラグを立てる
            self.http_forbidden_failure = True
            # 代替 client / 再開リトライ候補にも含める
            self.stream_retryable_failure = True
            # 以降のマーカー判定は不要
            return
        # 途中切断・不完全ヘッダ・再試行尽きなど
        if any(marker in text for marker in self._STREAM_CUT_MARKERS):
            # ストリーム再試行フラグを立てる
            self.stream_retryable_failure = True

    def _evaluate_premature_end(self, combined_err: str) -> None:
        """実音出力後の早期終了を判定し、再開用フラグを立てる。"""
        # 絶対再生位置（秒）
        played = self.get_absolute_playback_seconds()
        # stderr 由来の切断兆候（403 等）を先に拾う
        self._mark_stream_failure_from_stderr(combined_err)
        # メタデータ上の総時間
        duration = self.expected_duration
        # duration が分かるときは残時間を最優先（正常 EOF の stderr 誤爆を防ぐ）
        if isinstance(duration, (int, float)) and duration > 0:
            # 想定よりどれだけ手前で止まったか
            remaining = float(duration) - played
            # 終端付近の揺らぎを許容する閾値
            tolerance = max(
                self.EARLY_END_MIN_REMAINING_SEC,
                float(duration) * self.EARLY_END_MIN_REMAINING_RATIO,
            )
            # 終端付近なら正常終了（stderr マーカーがあっても再開しない）
            if remaining <= tolerance:
                # 途中切断ではない
                return
            # 残時間が大きい = 途中切断
            self.premature_stream_end = True
            # 再開対象にする
            self.stream_retryable_failure = True
            # 詳細を WARN に残す
            logger.warning(
                "Guild %s: Premature stream end for '%s' "
                "(played=%.1fs duration=%.1fs remaining=%.1fs)",
                self.guild_id,
                self.title,
                played,
                float(duration),
                remaining,
            )
            # duration 判定で確定
            return
        # duration 不明のときだけ stderr 切断マーカーで途中切断扱いする
        if self.stream_retryable_failure and not self.no_audio_failure:
            # 明示フラグを立てる
            self.premature_stream_end = True
            # ログに残す
            logger.warning(
                "Guild %s: Stream cut after audio for '%s' (played=%.1fs, stderr markers)",
                self.guild_id,
                self.title,
                played,
            )

    def _process_still_starting(self) -> bool:
        """FFmpeg / yt-dlp がまだ生存しているか（起動待ち判定用）。"""
        # パイプ入力役の yt-dlp が先に死んだら、以降の PCM は期待できない。
        # FFmpeg だけ生きて空 pipe を読む待ちを続けるとメモリと prime 時間が無駄になる。
        try:
            if self._ytdlp_proc is not None and self._ytdlp_proc.poll() is not None:
                # yt-dlp 終了済みなので起動待ち扱いにしない
                return False
        except Exception:
            # 生存確認自体が失敗したら起動中とはみなさない
            return False
        # FFmpeg 生存
        process_alive = False
        try:
            if hasattr(self, "_process") and self._process:
                process_alive = self._process.poll() is None
        except Exception:
            process_alive = False
        # yt-dlp 生存（パイプ未使用時は常に False）
        ytdlp_alive = False
        try:
            if self._ytdlp_proc is not None:
                ytdlp_alive = self._ytdlp_proc.poll() is None
        except Exception:
            ytdlp_alive = False
        return process_alive or ytdlp_alive

    def _normalize_pcm_frame(self, data: bytes) -> bytes:
        """Discord 20ms フレーム長へ揃える。"""
        # 不足はゼロ埋め
        if len(data) < _FRAME_BYTES:
            return data + b"\x00" * (_FRAME_BYTES - len(data))
        # 超過は切り捨て
        if len(data) > _FRAME_BYTES:
            return data[:_FRAME_BYTES]
        return data

    def prime_until_audio(self, timeout_sec: float = 20.0) -> bool:
        """
        Discord play 前に実 PCM 先頭フレームを待つ。

        起動直後の無音パディングを VC に流すと、Discord 側では数秒経過後に
        曲の 0 秒地点が始まるように聞こえるため、先に実音を確保してから play する。
        """
        # 既にプライム済み／出力済みなら成功扱い
        if self._primed_frame is not None or self._has_produced_audio:
            return True
        # 期限（単調時計）
        deadline = time.monotonic() + max(0.5, float(timeout_sec))
        # 期限まで FFmpeg を読む
        while time.monotonic() < deadline:
            # 生の FFmpeg 読み（自前の無音パディングは使わない）
            try:
                data = super().read()
            except Exception as read_err:
                logger.warning(
                    "Guild %s: prime read failed for '%s': %s",
                    self.guild_id,
                    self.title,
                    read_err,
                )
                break
            # 試行回数を進める
            self._read_count += 1
            # 実データが来たら先頭フレームとして保持する
            if data:
                # フレーム長を揃える
                frame = self._normalize_pcm_frame(data)
                # 次の read() で返す（この時点では Discord 未出力）
                self._primed_frame = frame
                # _has_produced_audio は実際に Discord へ渡した read() 側で立てる
                # （プライム待ち中に seek bar が PCM 0 秒扱いへ跳ねないようにする）
                logger.info(
                    "Guild %s: Primed first audio for '%s' after %s reads (~%sms)",
                    self.guild_id,
                    self.title,
                    self._read_count,
                    self._read_count * 20,
                )
                return True
            # プロセスが死んでいてデータも無いなら失敗
            if not self._process_still_starting():
                break
        # プライム失敗を NO audio 扱いにする
        self.no_audio_failure = True
        # stderr を拾ってリトライ判定材料にする
        stderr_output = self._read_stderr_file()
        ytdlp_err = self._read_ytdlp_stderr()
        # 結合テキストから失敗種別を立てる
        self._mark_stream_failure_from_stderr(f"{stderr_output}\n{ytdlp_err}")
        logger.warning(
            "Guild %s: Failed to prime audio for '%s' within %.1fs "
            "(reads=%s)\n  stderr=%s\n  ytdlp_stderr=%s",
            self.guild_id,
            self.title,
            timeout_sec,
            self._read_count,
            stderr_output,
            ytdlp_err,
        )
        return False

    def read(self) -> bytes:
        """
        PCMフレームを読み取る。
        FFmpegがストリームURL接続中でまだstdoutに書き込みを開始していない場合、
        discord.pyのFFmpegPCMAudio.read()は「3840バイト未満 → ソース終了」と判定してb''を返す。
        FFmpegプロセスがまだ生きている間は無音フレームを返して即終了を防止する。
        """
        # プライム済み先頭フレームがあればそれを返す
        if self._primed_frame is not None:
            # 一度だけ返す
            frame = self._primed_frame
            self._primed_frame = None
            # Discord へ実際に渡したので出力開始とみなす
            self._has_produced_audio = True
            # 位置カウント
            self._produced_audio_frames += 1
            return frame

        data = super().read()
        self._read_count += 1

        if data:
            if not self._has_produced_audio:
                logger.info(
                    f"Guild {self.guild_id}: FFmpeg for '{self.title}' started producing audio "
                    f"after {self._read_count} reads ({self._read_count * 20}ms)"
                )
            self._has_produced_audio = True
            # 実データフレームだけ位置に加算する
            self._produced_audio_frames += 1
            return data

        # --- 空データが返された ---

        # FFmpeg / yt-dlp 生存確認
        still_starting = self._process_still_starting()

        # 未プライム経路のフォールバック: 生きていて猶予内なら無音
        if (
            still_starting
            and not self._has_produced_audio
            and self._read_count <= self.STARTUP_GRACE_FRAMES
        ):
            if self._read_count % 50 == 0:  # 1秒ごとにログ出力
                logger.info(
                    f"Guild {self.guild_id}: FFmpeg/yt-dlp for '{self.title}' still starting up "
                    f"(read #{self._read_count}, {self._read_count * 20}ms elapsed)"
                )
            return self.SILENCE_FRAME

        # --- 本当にソース終了 ---
        stderr_output = self._read_stderr_file()
        ytdlp_err = self._read_ytdlp_stderr()
        # 失敗判定用に stderr を結合する
        combined_err = f"{stderr_output}\n{ytdlp_err}".lower()

        if not self._has_produced_audio:
            returncode = None
            try:
                if hasattr(self, "_process") and self._process:
                    returncode = self._process.poll()
            except Exception:
                pass

            # NO audio 失敗フラグを立てる（コールバック側でリトライ判定に使う）
            self.no_audio_failure = True
            # stderr から 403 / 途中切断フラグを立てる
            self._mark_stream_failure_from_stderr(combined_err)

            # フォーマット欠落等の再試行対象なので ERROR ではなく WARN に落とす
            logger.warning(
                f"Guild {self.guild_id}: FFmpeg for '{self.title}' produced NO audio!\n"
                f"  read_count={self._read_count}, returncode={returncode}, "
                f"still_starting={still_starting}\n"
                f"  url={self._safe_stream_url[:200]}\n"
                f"  stderr={stderr_output}\n"
                f"  ytdlp_stderr={ytdlp_err}"
            )
        elif self._stop_requested:
            # skip / stop / seek による停止。途中再開はしない
            logger.info(
                "Guild %s: FFmpeg for '%s' stopped by request after %s reads "
                "(absolute=%.1fs).",
                self.guild_id,
                self.title,
                self._read_count,
                self.get_absolute_playback_seconds(),
            )
        else:
            # 長時間曲などで CDN / パイプが途中切れしていないか判定する
            self._evaluate_premature_end(combined_err)
            # 途中切断なら WARN、そうでなければ通常終了ログ
            if self.premature_stream_end:
                # 再開経路へ渡すためのログ
                logger.warning(
                    "Guild %s: FFmpeg for '%s' ended early after %.1fs absolute "
                    "(reads=%s); will attempt mid-track resume",
                    self.guild_id,
                    self.title,
                    self.get_absolute_playback_seconds(),
                    self._read_count,
                )
            else:
                # 想定どおり末尾まで到達
                logger.info(
                    "Guild %s: FFmpeg for '%s' finished normally after %s reads "
                    "(absolute=%.1fs).",
                    self.guild_id,
                    self.title,
                    self._read_count,
                    self.get_absolute_playback_seconds(),
                )

        return b""

    def _start_ffmpeg_stderr_pump(self) -> None:
        """FFmpeg stderr をポンプして末尾だけ保持する。"""
        # プロセス
        proc = getattr(self, "_process", None)
        # stderr が無ければ何もしない
        if proc is None or proc.stderr is None:
            return
        # ポンプ
        self._ffmpeg_stderr_pump = ChildProcessLogPump(
            proc.stderr,
            logger=logger,
            level=logging.DEBUG,
            label=f"ffmpeg-{self.guild_id}",
        )
        # 開始
        self._ffmpeg_stderr_pump.start()

    def _read_stderr_file(self) -> str:
        """ポンプが保持する FFmpeg stderr 末尾を返す。"""
        try:
            if self._ffmpeg_stderr_pump is None:
                return "(no stderr pump)"
            snapshot = self._ffmpeg_stderr_pump.snapshot()
            return snapshot or "(empty)"
        except Exception as e:
            return f"(stderr pump read error: {e})"

    def _read_ytdlp_stderr(self) -> str:
        """ログポンプが保持するyt-dlp stderr末尾を返す。"""
        try:
            # パイプ未使用時は診断情報なしとする。
            if self._ytdlp_stderr_pump is None:
                # 非YouTube音源向けの既定値を返す。
                return "(no ytdlp stderr)"
            # ロック保護された末尾履歴を取得する。
            snapshot = self._ytdlp_stderr_pump.snapshot()
            # 空履歴は明示的な表示へ変換する。
            return snapshot or "(empty)"
        except Exception as e:
            return f"(ytdlp stderr read error: {e})"

    def cleanup(self):
        """FFmpeg / yt-dlp プロセスと一時ファイルのクリーンアップ"""
        # 外部停止扱いにして、kill 直後の空 read を途中切断と誤認しない
        self.request_stop()
        logger.info(f"Guild {self.guild_id}: Music FFmpeg process for '{self.title}' is being cleaned up.")
        # FFmpeg の wait より先に Deno ごと止める。wait が返らないと回収できないため。
        self._reap_process_job()
        # 先に FFmpeg を止める
        try:
            # __init__ が親クラス初期化前に落ちた場合は _process が無い
            if hasattr(self, "_process"):
                # 通常どおり FFmpegPCMAudio を解放する
                super().cleanup()
        finally:
            # yt-dlp パイププロセスを停止する
            if self._ytdlp_proc is not None:
                # 終了処理用にローカルへ退避する
                ytdlp_proc = self._ytdlp_proc
                try:
                    # yt-dlp だけでなく JS ランタイム等の子も終了する
                    _terminate_process_tree(ytdlp_proc)
                finally:
                    # プロセス終了後にstderr読取スレッドを回収する。
                    if self._ytdlp_stderr_pump is not None:
                        # EOF処理を短時間だけ待つ。
                        self._ytdlp_stderr_pump.stop()
                        # 再利用されないよう参照を消す。
                        self._ytdlp_stderr_pump = None
                    try:
                        # 失敗経路と同様に親側 stdout FD を閉じる
                        if ytdlp_proc.stdout is not None:
                            # ハンドルを解放する
                            ytdlp_proc.stdout.close()
                    except Exception:
                        # 既に閉じていても stderr 解放を続行する
                        pass
                    try:
                        # 失敗経路と同様に親側 stderr FD を閉じる
                        if ytdlp_proc.stderr is not None:
                            # ハンドルを解放する
                            ytdlp_proc.stderr.close()
                    except Exception:
                        # 既に閉じていても一時ファイル解放を続行する
                        pass
                    # 参照をクリアする
                    self._ytdlp_proc = None
            # FFmpeg stderr ポンプを止める
            try:
                if self._ffmpeg_stderr_pump is not None:
                    self._ffmpeg_stderr_pump.stop()
                    self._ffmpeg_stderr_pump = None
            except Exception:
                pass
            # ニコニコ等のローカルキャッシュを解放する
            if getattr(self, "_local_cache_path", None):
                # 参照が 0 なら削除
                release_nico_cache_file(self._local_cache_path)
                # 二重解放を防ぐ
                self._local_cache_path = None


class TTSAudioSource(discord.FFmpegPCMAudio):
    """TTS読み上げ用のFFmpegオーディオソース"""
    def __init__(self, source, *, text: str, guild_id: int, on_cleanup=None, **kwargs):
        # BytesIOの場合はpipe=Trueを強制
        if isinstance(source, io.BytesIO):
            kwargs['pipe'] = True

        tts_options = kwargs.get("options", "")
        tts_option_tokens = shlex.split(tts_options) if isinstance(tts_options, str) and tts_options.strip() else []
        if "-af" not in tts_option_tokens and "-filter:a" not in tts_option_tokens:
            kwargs["options"] = f"{tts_options} -af {_DYNAMIC_NORMALIZER}".strip()

        # BytesIOの参照を保持してクリーンアップ時にクローズ
        self._source_buffer = source if isinstance(source, io.BytesIO) else None
        # テキスト（ログ用、30文字以上は切り詰め）
        self.text = text if len(text) < 30 else text[:27] + "..."
        # ギルドID（ログ用）
        self.guild_id = guild_id
        self._on_cleanup = on_cleanup
        self._cleaned = False

        try:
            super().__init__(source, **kwargs)
        except Exception as e:
            logger.error(f"Guild {guild_id}: Failed to initialize TTSAudioSource: {e}")
            # 初期化失敗時にもバッファをクローズ
            if self._source_buffer:
                try:
                    self._source_buffer.close()
                except Exception:
                    pass
            raise

    def cleanup(self):
        """FFmpegプロセスとバッファのクリーンアップ"""
        logger.info(f"Guild {self.guild_id}: TTS FFmpeg process for '{self.text}' is being cleaned up.")
        try:
            super().cleanup()
        finally:
            # BytesIOバッファを明示的にクローズしてメモリを解放
            if self._source_buffer:
                try:
                    self._source_buffer.close()
                except Exception as e:
                    logger.warning(f"Guild {self.guild_id}: Failed to close TTS buffer: {e}")
                finally:
                    self._source_buffer = None
            # TTS queue workers wait for this signal before synthesizing the next utterance.
            callback = self._on_cleanup
            self._on_cleanup = None
            if callback is not None and not self._cleaned:
                self._cleaned = True
                try:
                    callback()
                except Exception as e:  # noqa: BLE001
                    logger.warning("Guild %s: TTS completion callback failed: %s", self.guild_id, e)
