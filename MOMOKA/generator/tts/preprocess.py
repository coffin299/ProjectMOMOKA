import re
from typing import Optional

from .english_reading import apply_english_reading

# 全角記号から半角記号への変換マッピング（句読点・感嘆符・疑問符はイントネーション維持のため除外）
FULLWIDTH_TO_HALFWIDTH = {
    '：': ':',
    '；': ';',
    '（': '(',
    '）': ')',
    '［': '[',
    '］': ']',
    '｛': '{',
    '｝': '}',
    '＜': '<',
    '＞': '>',
    '＆': '&',
    '＊': '*',
    '＠': '@',
    '＃': '#',
    '＄': '$',
    '％': '%',
    '＾': '^',
    '＿': '_',
    '＝': '=',
    '＋': '+',
    '－': '-',
    '／': '/',
    '＼': '\\',
    '｜': '|',
    '～': '~',
    '｀': '`',
    '＂': '"',
    '＇': "'",
}

# TTS で問題になりやすい記号のみを除去する正規表現（句読点 ! ? . , は抑揚維持のため残す）
_STRIP_SYMBOLS_RE = re.compile(r'[:;()[\]{}<>&*@#$%^_=+\-/\\|~`"\']')


def normalize_text(text: str, dictionary_dir: Optional[str] = None) -> str:
    """Normalize Japanese text for TTS.

    - Strips URLs
    - Converts non-punctuation fullwidth symbols to halfwidth
    - Rewrites English words as katakana via kanalizer
    - Preserves punctuation for natural intonation while removing noisy symbols
    - Collapses whitespace
    """
    # 後方互換のため dictionary_dir 引数は維持する（OpenJTalk 処理は合成エンジン側に委譲）
    _ = dictionary_dir
    # 空文字はそのまま返す
    if not text:
        return ''

    # URL をスペースへ置換して読み上げから除外する
    text = re.sub(r'https?://\S+', ' ', text)

    # 句読点以外の全角記号を半角へ揃える
    for fullwidth, halfwidth in FULLWIDTH_TO_HALFWIDTH.items():
        text = text.replace(fullwidth, halfwidth)

    # 記号を消す前に英単語を kanalizer のカタカナ読みへ置換する
    text = apply_english_reading(text)

    # 句読点以外の不要記号をスペースへ置換する
    text = _STRIP_SYMBOLS_RE.sub(' ', text)

    # 連続空白を単一スペースへ正規化する
    text = re.sub(r'\s+', ' ', text).strip()

    return text


