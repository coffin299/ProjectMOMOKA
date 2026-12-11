import io
import math
import struct
from typing import Iterable

try:
    import numpy as np  # type: ignore
except Exception:  # pragma: no cover - optional runtime dep
    np = None


def encode_wav_from_pcm16(pcm16_bytes: bytes, sample_rate: int = 48000) -> bytes:
    """モノラル PCM16 リトルエンディアンバイト列に WAV ヘッダを付与して返す。"""
    # 出力バッファを用意する
    buf = io.BytesIO()
    # モノラル 1ch 固定
    num_channels = 1
    # 1 秒あたりのバイト数（16bit = 2bytes）
    byte_rate = sample_rate * num_channels * 2
    # 1 サンプルフレームあたりのバイト数
    block_align = num_channels * 2
    # データチャンクサイズ
    subchunk2_size = len(pcm16_bytes)
    # RIFF チャンク全体サイズ
    chunk_size = 36 + subchunk2_size

    # RIFF ヘッダを書き込む
    buf.write(b'RIFF')
    buf.write(struct.pack('<I', chunk_size))
    buf.write(b'WAVE')

    # fmt チャンクを書き込む
    buf.write(b'fmt ')
    buf.write(struct.pack('<I', 16))
    buf.write(struct.pack('<H', 1))
    buf.write(struct.pack('<H', num_channels))
    buf.write(struct.pack('<I', sample_rate))
    buf.write(struct.pack('<I', byte_rate))
    buf.write(struct.pack('<H', block_align))
    buf.write(struct.pack('<H', 16))

    # data チャンクを書き込む
    buf.write(b'data')
    buf.write(struct.pack('<I', subchunk2_size))
    buf.write(pcm16_bytes)

    return buf.getvalue()


def encode_wav_from_floats(samples: Iterable[float], sample_rate: int = 48000) -> bytes:
    """Encode mono float samples (-1..1) or NumPy arrays into PCM16 WAV bytes.

    NumPy 配列の場合はベクタ演算で一括変換し、Python ループの負荷を回避する。
    """
    # NumPy 配列なら一括で PCM16 バイト列へ変換する
    if np is not None and isinstance(samples, np.ndarray):
        # 空配列なら空データチャンクの WAV を返す
        if samples.size == 0:
            return encode_wav_from_pcm16(b'', sample_rate)
        # 既に int16 ならリトルエンディアンへ揃えてそのままバイト化する
        if samples.dtype == np.int16:
            return encode_wav_from_pcm16(samples.astype('<i2', copy=False).tobytes(), sample_rate)
        # 浮動小数点等は [-1.0, 1.0] へクリップして int16 へ量子化する
        clamped = np.clip(samples.astype(np.float32, copy=False), -1.0, 1.0)
        pcm16 = (clamped * 32767.0).astype('<i2')
        return encode_wav_from_pcm16(pcm16.tobytes(), sample_rate)

    # 非 NumPy のイテラブルは互換維持のため逐次パックする
    data_bytes = bytearray()
    for s in samples:
        s_clamped = max(-1.0, min(1.0, float(s)))
        data_bytes += struct.pack('<h', int(s_clamped * 32767))

    return encode_wav_from_pcm16(bytes(data_bytes), sample_rate)


def generate_placeholder_tone(duration_sec: float = 0.35, sample_rate: int = 48000, freq: float = 880.0):
    total = int(duration_sec * sample_rate)
    for i in range(total):
        yield 0.2 * math.sin(2.0 * math.pi * freq * (i / sample_rate))


