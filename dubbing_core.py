"""
dubbing_core.py - logic của Dubbing Studio (không phụ thuộc GUI).

Luồng xử lý (lấy cảm hứng từ pyvideotrans, rút gọn lại):
  prepare -> ASR (Gemini) -> dịch (Gemini) -> [người dùng sửa] -> TTS (Gemini)
  -> căn thời gian (atempo) -> trộn audio -> làm mờ sub cũ + chèn sub mới -> xuất mp4
"""
import os
import re
import sys
import base64
import urllib.request
import urllib.error
import json
import math
import time
import wave
import hashlib
import random
import asyncio
import threading
import subprocess
import contextlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

import numpy as np

CORE_VERSION = "core v6 (dịch 3 bước: phân tích truyện -> dịch -> rà soát -> rút gọn)"
SR = 24000                      # Gemini TTS trả PCM 16-bit mono 24 kHz
CHUNK = 480                     # cắt video dài thành từng đoạn 8 phút cho ASR (timestamp đỡ lệch)
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# tên hiển thị -> (mã, tên tiếng Anh dùng trong prompt, số ký tự nói được mỗi giây)
TARGET_LANGS = {
    "Tiếng Việt": ("vi", "Vietnamese", 15),
    "English": ("en", "English", 15),
    "中文": ("zh", "Mandarin Chinese", 5),
    "日本語": ("ja", "Japanese", 7),
    "한국어": ("ko", "Korean", 7),
    "Français": ("fr", "French", 16),
    "Español": ("es", "Spanish", 16),
}
SOURCE_LANGS = ["Tự nhận diện", "Tiếng Việt", "English", "中文", "日本語", "한국어"]

# model text miễn phí (mỗi model có hạn mức riêng) dùng dự phòng khi model chính hết hạn mức ngày
DEFAULT_TEXT_FALLBACK = ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"]
VOICES_F = ["Kore", "Aoede", "Leda", "Zephyr", "Sulafat", "Despina", "Achernar", "Gacrux"]
VOICES_M = ["Charon", "Puck", "Orus", "Fenrir", "Algenib", "Iapetus", "Achird", "Alnilam"]

# Tag âm thanh chèn giữa lời thoại cho Gemini 3.8 TTS (theo prompting guide của Google: tag tiếng Anh trong <...>).
# Phụ đề và giọng Edge/model cũ luôn bỏ các tag này.
VOCAL_TAGS = ["argh", "breath", "heavy breath", "exhales", "cackle", "cheer", "chuckle", "chuckles", "cough", "cry",
              "gasp", "giggle", "groan", "growl", "grunt", "grr", "hiss", "laugh", "laughter", "moan", "pant", "pff",
              "phew", "scream", "shout", "shriek", "sigh", "sighs", "sneeze", "snicker", "snort", "sob",
              "throat-clearing", "tsk", "whimper", "whispers", "whispering", "yawn", "short pause", "long pause"]
DIRECTOR_TAGS = ["sigh", "laugh", "chuckle", "giggle", "gasp", "sob", "cry", "scream", "shout", "groan", "grunt",
                 "breath", "heavy breath", "exhales", "pant", "phew", "tsk", "snort", "whispers", "cough",
                 "short pause", "long pause"]
_TAG_RE = re.compile(r"\s*<\s*(?:" + "|".join(re.escape(t) for t in sorted(VOCAL_TAGS, key=len, reverse=True))
                     + r")\s*>\s*", re.I)


def strip_tags(text):
    """Bỏ tag âm thanh <sigh>, <short pause>... -> chữ sạch cho phụ đề / TTS không hỗ trợ tag."""
    return re.sub(r"\s{2,}", " ", _TAG_RE.sub(" ", text or "")).strip()


class Cancelled(Exception):
    pass


class QuotaExhausted(Exception):
    """Hết hạn mức (thường là quota theo NGÀY) - thử lại ngay không có tác dụng."""

    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


class ModelBusy(Exception):
    """Model đang quá tải (503) - chuyển sang model dự phòng thay vì chờ lâu."""


class ModelUnavailable(Exception):
    """Model không tồn tại / không hỗ trợ kiểu gọi nào -> bỏ qua model này, khỏi dò lại."""


def _dur_to_sec(txt):
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?", txt.strip())
    if not m or not any(m.groups()):
        return 0.0
    h, mi, se = m.groups()
    return int(h or 0) * 3600 + int(mi or 0) * 60 + float(se or 0)


def classify_error(msg):
    """Đọc thông điệp lỗi của Google -> (loại lỗi, thời gian chờ gợi ý, rpm nếu có)."""
    low = msg.lower()
    out = {"fatal": False, "rate": False, "daily": False, "retry_after": 0.0, "rpm": 0}
    if any(k in msg for k in ("API_KEY_INVALID", "API key not valid", "PERMISSION_DENIED")):
        out["fatal"] = True
        return out
    out["rate"] = any(k in low for k in ("429", "rate limit", "resource_exhausted", "too_many_requests", "quota"))
    if out["rate"]:
        m = re.search(r"retry(?:ing)?\s+in\s+((?:\d+h)?(?:\d+m)?(?:[\d.]+s)?)", low) or \
            re.search(r"retrydelay\W+((?:\d+h)?(?:\d+m)?(?:[\d.]+s)?)", low)
        if m:
            out["retry_after"] = _dur_to_sec(m.group(1))
        m = re.search(r"(\d+)\s*requests?\s*per\s*minute", low)
        if m:
            out["rpm"] = int(m.group(1))
        out["daily"] = ("per day" in low or "perday" in low or "daily" in low
                        or out["retry_after"] > 900)
        return out
    # lỗi không thể tự khỏi bằng cách thử lại
    if any(k in msg for k in ("NOT_FOUND", "INVALID_ARGUMENT", " 400", " 404")) or "not found" in low:
        out["fatal"] = True
    return out


_NET_WORDS = ("connect", "connection", "timed out", "timeout", "disconnected", "eof occurred", "unexpected_eof",
              "ssl", "reset by peer", "broken pipe", "temporarily unavailable", "unavailable", "deadline", "remoteprotocol",
              "network", "socket", "getaddrinfo", "nodename", "name resolution", "server error", " 500", " 502", " 503",
              " 504", "internal error", "overloaded", "incomplete")


def is_network_error(e):
    """Lỗi kết nối/mạng/máy chủ tạm thời - thử lại (với kết nối mới) là có thể khỏi."""
    name = type(e).__name__.lower()
    low = str(e).lower()
    return any(k in name for k in ("connect", "timeout", "network", "protocol", "ssl", "socket")) or \
        any(k in low for k in _NET_WORDS)


class Limiter:
    """Giãn cách các request tới cùng một model (dùng chung cho mọi luồng)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.next = 0.0
        self.interval = 0.0

    def set_rpm(self, rpm):
        if rpm > 0:
            self.interval = max(self.interval, 60.0 / rpm * 1.1)

    def cooldown(self, sec):
        with self.lock:
            self.next = max(self.next, time.time() + sec)

    def acquire(self, ctl):
        with self.lock:
            now = time.time()
            t = max(now, self.next)
            self.next = t + self.interval
        while True:
            ctl.check()
            left = t - time.time()
            if left <= 0:
                return
            time.sleep(min(0.5, left))


def cache_load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa
        return None


def cache_save(path, obj):
    try:
        with open(path + ".part", "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(path + ".part", path)
    except Exception:  # noqa
        pass


def video_sig(src):
    st = os.stat(src)
    return hashlib.md5(f"{os.path.abspath(src)}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()[:10]


def sleep_cancelable(ctl, sec):
    end = time.time() + sec
    while time.time() < end:
        ctl.check()
        time.sleep(min(0.5, end - time.time()))


# Giọng Edge (miễn phí, không cần key) dùng làm phương án cuối khi Gemini hết hạn mức: (nữ, nam)
EDGE_VOICES = {
    "Vietnamese": ("vi-VN-HoaiMyNeural", "vi-VN-NamMinhNeural"),
    "English": ("en-US-AriaNeural", "en-US-GuyNeural"),
    "Mandarin Chinese": ("zh-CN-XiaoxiaoNeural", "zh-CN-YunxiNeural"),
    "Japanese": ("ja-JP-NanamiNeural", "ja-JP-KeitaNeural"),
    "Korean": ("ko-KR-SunHiNeural", "ko-KR-InJoonNeural"),
    "French": ("fr-FR-DeniseNeural", "fr-FR-HenriNeural"),
    "Spanish": ("es-ES-ElviraNeural", "es-ES-AlvaroNeural"),
}


EDGE_PITCH = [0, -10, 8, -5, 12, -14, 4, -8]   # giọng thứ k trong VOICES_F/VOICES_M = giọng Edge đổi cao độ (Hz)

_edge_tried = False


def edge_available():
    """Có edge-tts chưa? Nếu thiếu thì thử tự cài đúng vào môi trường đang chạy app (1 lần)."""
    global _edge_tried
    try:
        import edge_tts  # noqa: F401
        return True
    except Exception:  # noqa
        pass
    if _edge_tried:
        return False
    _edge_tried = True
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "edge-tts"], capture_output=True,
                       creationflags=NO_WINDOW, timeout=300)
        import importlib
        importlib.invalidate_caches()
        import edge_tts  # noqa: F401
        return True
    except Exception:  # noqa
        return False


# Edge không hiểu mô tả phong cách -> mô phỏng bằng tốc độ (%), âm lượng (%), cao độ (Hz). Từ khoá tiếng Anh như style Gemini.
EDGE_STYLE_RULES = [
    (("whisper",), -10, -45, -4),
    (("quiet", "soft", "gentle", "tender"), -5, -20, -2),
    (("sad", "crying", "sob", "depressed", "heartbroken", "grief"), -15, -15, -6),
    (("tired", "exhausted", "sleepy", "weak", "weary"), -15, -10, -5),
    (("calm", "storytelling", "narrat", "warm", "relaxed", "steady", "serious"), -5, 0, -2),
    (("slow",), -18, 0, 0),
    (("angry", "furious", "rage", "shout", "yell", "scream"), 10, 30, 4),
    (("threat", "cold", "menac", "sinister"), -10, 0, -8),
    (("dramatic", "intense"), -5, 10, -3),
    (("excited", "cheerful", "happy", "joyful", "energetic", "upbeat", "enthusiastic"), 10, 10, 8),
    (("panic", "scared", "afraid", "nervous", "anxious", "urgent", "out of breath", "breathless"), 15, 5, 6),
    (("rapid", "fast", "quick", "hurried"), 20, 0, 0),
    (("casual", "friendly"), 3, 0, 2),
    (("sarcastic", "mocking", "teasing"), -5, 0, 3),
    (("surprised", "shocked", "amazed"), 5, 10, 8),
    (("loud",), 0, 30, 2),
]


def edge_prosody(style):
    """style tiếng Anh (vd 'angry tone, speaking rapidly') -> (rate %, volume %, pitch Hz) cho Edge TTS."""
    low = (style or "").lower()
    rate = vol = pitch = 0
    for words, r, v, p in EDGE_STYLE_RULES:
        if any(w in low for w in words):
            rate, vol, pitch = rate + r, vol + v, pitch + p
    return max(-35, min(45, rate)), max(-60, min(50, vol)), max(-20, min(20, pitch))


_PAUSE_RE = re.compile(r"<\s*(short|long)\s+pause\s*>", re.I)


def _speak_pieces(text, synth):
    """Tách lời thoại theo <short pause>/<long pause> -> chèn khoảng lặng thật; các tag khác bị bỏ.
    synth(text) -> PCM s16le mono 24 kHz."""
    pieces, last = [], 0
    for m in _PAUSE_RE.finditer(text or ""):
        pieces += [text[last:m.start()], 0.35 if m.group(1).lower() == "short" else 0.8]
        last = m.end()
    pieces.append((text or "")[last:])
    out = bytearray()
    for p in pieces:
        if isinstance(p, float):
            out += bytes(int(SR * p) * 2)
        else:
            t = strip_tags(p)
            if re.search(r"\w", t):
                seg = synth(t)
                if len(pieces) > 1:          # có khoảng lặng chèn thêm -> bỏ đoạn im lặng thừa ở 2 đầu
                    seg = trim_silence(np.frombuffer(seg, np.int16), pad=0.08).tobytes()
                out += seg
    if not out:
        raise RuntimeError("TTS không trả về audio")
    return bytes(out)


def edge_tts_pcm(text, voice, lang_name, style=""):
    """Đọc bằng Edge: phong cách -> tốc độ/âm lượng/cao độ; <short pause>/<long pause> -> khoảng lặng; tag khác bị bỏ."""
    return _speak_pieces(text, lambda t: _edge_one(t, voice, lang_name, style))


# --------------------------------------------------------------------------- VieNeu-TTS: giọng tự nhiên / clone giọng gốc (offline)
# Apache-2.0, chạy CPU bằng onnxruntime (không cần torch). Lần đầu tự cài gói 'vieneu' và tải model ~600 MB.
VIENEU_F = [("Trúc Ly", "Bắc · tự nhiên"), ("Ngọc Huyền", "Bắc · tự nhiên"), ("Đoan Trang", "Bắc · tự nhiên"),
            ("Ngọc Linh", "Bắc · kể chuyện"), ("Mai Anh", "Bắc · tin tức"), ("Ngọc Trân", "Trung · tự nhiên"),
            ("Thùy Dung", "Nam · tin tức"), ("Mỹ Duyên", "Nam · đọc truyện")]
VIENEU_M = [("Hải Đăng", "Bắc · tự nhiên"), ("Thiện Minh", "Bắc · kể chuyện"), ("Quang Sơn", "Trung · tự nhiên"),
            ("Thái Sơn", "Nam · kể chuyện"), ("Minh Đức", "Bắc · tin tức"), ("Phạm Tuyên", "Bắc · tự nhiên"),
            ("Xuân Vĩnh", "Bắc · tự nhiên"), ("Thanh Bình", "Bắc · kể chuyện")]
CLONE = "clone"                    # giá trị giọng đặc biệt: clone giọng gốc của nhân vật
_vieneu = None
_vieneu_lock = threading.Lock()     # engine CPU chạy từng câu một


def vieneu_preset_for(voice):
    """Tên giọng trong app (Kore, Charon...) -> (tên giọng mẫu VieNeu, mô tả)."""
    fem = voice in VOICES_F
    names, pool = (VOICES_F, VIENEU_F) if fem else (VOICES_M, VIENEU_M)
    k = names.index(voice) if voice in names else 0
    return pool[k % len(pool)]


def vieneu_available(log=None):
    try:
        import vieneu  # noqa: F401
        return True
    except Exception:  # noqa
        pass
    if log:
        log("   (lần đầu dùng VieNeu: đang cài gói 'vieneu' - vài trăm MB, có thể mất vài phút...)")
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "vieneu"], capture_output=True,
                       creationflags=NO_WINDOW, timeout=1800)
        import importlib
        importlib.invalidate_caches()
        import vieneu  # noqa: F401
        return True
    except Exception:  # noqa
        return False


_VIENEU_FILES = (("pnnbao-ump/VieNeu-TTS-v3-Turbo", "onnx_update/vieneu_prefill.onnx"),
                 ("pnnbao-ump/VieNeu-TTS-v3-Turbo", "denoiser.onnx"),
                 ("OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano-ONNX", "moss_audio_tokenizer_encode.onnx"))


def vieneu_cached():
    """Model VieNeu đã nằm trong cache HuggingFace của máy chưa (đã tải từ lần trước)."""
    try:
        from huggingface_hub import try_to_load_from_cache
        return all(isinstance(try_to_load_from_cache(r, f), str) for r, f in _VIENEU_FILES)
    except Exception:  # noqa
        return False


def vieneu_ready():
    return _vieneu is not None


def _vieneu_model(log=None):
    """Nạp VieNeu 1 lần cho cả phiên. Model đã có trên máy -> nạp OFFLINE (~2-3s, không hỏi mạng);
    chỉ lần đầu mới tải ~600 MB."""
    global _vieneu
    with _vieneu_lock:
        if _vieneu is None:
            if not vieneu_available(log):
                raise RuntimeError("Chưa cài được VieNeu (pip install vieneu)")
            import logging
            logging.getLogger("vieneu").setLevel(logging.WARNING)
            import huggingface_hub.constants as hc
            cached = vieneu_cached()
            if log:
                log("   (nạp model VieNeu có sẵn trên máy...)" if cached else
                    "   (lần đầu dùng VieNeu: đang tải model ~600 MB, mất 1-2 phút...)")
            old = hc.HF_HUB_OFFLINE
            if cached:
                hc.HF_HUB_OFFLINE = True      # không gửi ~15 yêu cầu kiểm tra bản mới lên HuggingFace mỗi lần mở
            from vieneu import Vieneu
            try:
                _vieneu = Vieneu()
            except Exception:  # noqa
                if not cached:
                    raise
                hc.HF_HUB_OFFLINE = old       # thiếu file nào đó -> cho tải bổ sung
                _vieneu = Vieneu()
            if log:
                log("   VieNeu sẵn sàng.")
        return _vieneu


def extract_speaker_ref(segs, speaker, src, workdir, max_len=8.0):
    """Cắt 3-8 giây giọng của một nhân vật từ video gốc làm mẫu để clone (ưu tiên các câu dài, rõ)."""
    out = os.path.join(workdir, f"ref_{re.sub(r'[^A-Za-z0-9_-]', '_', speaker)}.wav")
    if os.path.exists(out):
        return out
    mine = sorted((s for s in segs if s.speaker == speaker and s.end - s.start >= 1.0),
                  key=lambda s: s.end - s.start, reverse=True)
    if not mine:
        mine = [s for s in segs if s.speaker == speaker]
    if not mine:
        raise RuntimeError(f"Không có câu nào của {speaker} để làm giọng mẫu")
    parts, total = [], 0.0
    for s in mine:
        d = min(s.end - s.start, max_len - total)
        if d < 0.8:
            break
        parts.append(np.frombuffer(run(["ffmpeg", "-v", "error", "-ss", f"{s.start:.2f}", "-t", f"{d:.2f}", "-i", src,
                                        "-vn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]), np.int16))
        parts.append(np.zeros(int(0.15 * SR), np.int16))
        total += d + 0.15
        if total >= max_len - 0.8:
            break
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(np.concatenate(parts).tobytes())
    return out


def vieneu_tts_pcm(text, voice, lang_name, style="", log=None):
    """Đọc bằng VieNeu. voice: tên giọng trong app (-> giọng mẫu) hoặc 'clone:<đường dẫn wav mẫu>'."""
    if lang_name not in ("Vietnamese", "English"):
        raise RuntimeError(f"VieNeu chỉ đọc tiếng Việt/tiếng Anh, chưa đọc được {lang_name}")
    m = _vieneu_model(log)
    ref = voice[len(CLONE) + 1:] if str(voice).startswith(CLONE + ":") else None
    preset = None if ref else vieneu_preset_for(voice)[0]

    def synth(t):
        with _vieneu_lock:
            a = m.infer(t, ref_audio=ref) if ref else m.infer(t, voice=preset)
        a = np.clip(np.asarray(a, dtype=np.float32), -1, 1)
        return run(["ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(getattr(m, "sample_rate", 48000)), "-ac", "1",
                    "-i", "-", "-f", "s16le", "-ar", str(SR), "-ac", "1", "-"], input=a.tobytes())
    return _speak_pieces(text, synth)




def _edge_one(text, voice, lang_name, style=""):
    import edge_tts
    f, m = EDGE_VOICES.get(lang_name, EDGE_VOICES["English"])
    name = f if voice in VOICES_F else m
    # Edge chỉ có 1 giọng nữ + 1 giọng nam mỗi ngôn ngữ -> đổi cao độ theo từng nhân vật để nghe khác nhau
    pool = VOICES_F if voice in VOICES_F else VOICES_M
    k = pool.index(voice) if voice in pool else 0
    rate, vol, dp = edge_prosody(style)
    pitch = EDGE_PITCH[k % len(EDGE_PITCH)] + dp

    async def go():
        buf = bytearray()
        async for ch in edge_tts.Communicate(text, name, rate=f"{rate:+d}%", volume=f"{vol:+d}%",
                                             pitch=f"{pitch:+d}Hz").stream():
            if ch["type"] == "audio":
                buf += ch["data"]
        return bytes(buf)
    mp3, last = b"", None
    for attempt in range(4):              # dịch vụ Edge hay đóng kết nối ngẫu nhiên -> thử lại ngay vài lần
        try:
            mp3 = asyncio.run(go())
            if mp3:
                break
        except Exception as e:  # noqa
            last = e
        time.sleep(0.5 + attempt)
    if not mp3:
        raise RuntimeError(f"Edge TTS không trả về audio ({type(last).__name__ if last else 'rỗng'})")
    return run(["ffmpeg", "-v", "error", "-i", "-", "-f", "s16le", "-ar", str(SR), "-ac", "1", "-"], input=mp3)


class Ctl:
    """Cầu nối log / tiến độ / huỷ giữa core và GUI."""

    def __init__(self, log=print, progress=None):
        self.log = log
        self.progress = progress or (lambda frac, text="": None)
        self.cancel = threading.Event()

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()


@dataclass
class Seg:
    start: float
    end: float
    text: str
    speaker: str = "S1"
    gender: str = "male"
    emotion: str = ""
    trans: str = ""          # lời thoại: giọng đọc đúng câu này, phụ đề hiện câu này (bỏ tag <sigh>...)
    dub_start: float = -1.0  # lúc giọng lồng thực sự bắt đầu / kết thúc (để phụ đề hiện/ẩn theo giọng)
    dub_end: float = -1.0


# --------------------------------------------------------------------------- ffmpeg
def run(cmd, input=None, cwd=None):
    p = subprocess.run(cmd, input=input, cwd=cwd, capture_output=True, creationflags=NO_WINDOW)
    if p.returncode != 0:
        raise RuntimeError("ffmpeg/ffprobe lỗi:\n" + p.stderr.decode(errors="ignore")[-1500:])
    return p.stdout


def probe(path):
    try:
        out = run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                   "-show_entries", "stream=width,height:format=duration", "-of", "json", path])
    except FileNotFoundError:          # không có ffprobe (vd ffmpeg từ imageio-ffmpeg) -> đọc thông tin qua "ffmpeg -i"
        return _probe_ffmpeg(path)
    j = json.loads(out)
    s = j["streams"][0]
    return {"w": int(s["width"]), "h": int(s["height"]), "dur": float(j["format"]["duration"])}


def _probe_ffmpeg(path):
    p = subprocess.run(["ffmpeg", "-hide_banner", "-i", path], capture_output=True, creationflags=NO_WINDOW)
    err = p.stderr.decode(errors="ignore")
    d = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", err)
    v = re.search(r"Stream #[^\n]*Video:[^\n]*?(\d{2,5})x(\d{2,5})", err)
    if not (d and v):
        raise RuntimeError("Không đọc được thông tin video:\n" + err[-800:])
    dur = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3))
    return {"w": int(v.group(1)), "h": int(v.group(2)), "dur": dur}


def grab_frame(path, t, out_png):
    run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", path, "-frames:v", "1", out_png])
    return out_png


def decode_pcm(path, sr, channels=1):
    out = run(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", str(channels),
               "-ar", str(sr), "-f", "s16le", "-"])
    return np.frombuffer(out, np.int16)


# --------------------------------------------------------------------------- Gemini
def parse_json(text):
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"(\[.*\]|\{.*\})", t, flags=re.S)
        if m:
            return json.loads(m.group(1))
        raise


def parse_ts(v):
    if isinstance(v, (int, float)):
        return float(v)
    sec = 0.0
    for p in str(v).strip().replace(",", ".").split(":"):
        sec = sec * 60 + float(p)
    return sec


@contextlib.contextmanager
def _locked(lock, ctl):
    """Giữ khoá nhưng vẫn để nút Dừng có hiệu lực trong lúc chờ khoá."""
    while not lock.acquire(timeout=0.3):
        ctl.check()
    try:
        yield
    finally:
        lock.release()


class Gemini:
    _tts_modes = {}             # model -> kiểu gọi TTS đã chạy được (nhớ cho cả phiên)
    _dead = {}                  # model -> thời điểm được thử lại (khi vừa hết quota/không tồn tại)
    _limiters = {}
    _probe_lock = threading.Lock()
    _logged_version = False

    def __init__(self, api_key, text_model, tts_model, ctl, tts_fallback=(), use_edge=True):
        from google import genai
        from google.genai import types
        self.types = types
        self._genai = genai
        self.api_key = api_key
        self.client = self._make_client()
        try:
            from importlib.metadata import version
            sdk = version("google-genai")
        except Exception:  # noqa
            sdk = "?"
        if not Gemini._logged_version:
            Gemini._logged_version = True
            ctl.log(f"[{CORE_VERSION}] google-genai {sdk}")
        # Model text/ASR/dịch: có thể gõ nhiều model cách nhau bằng dấu phẩy; hết hạn mức model này tự chuyển sang model sau.
        tm = [x.strip() for x in re.split(r"[,;\n]", text_model or "") if x.strip()]
        # Chỉ dùng đúng model bạn nhập. Muốn có dự phòng thì gõ nhiều model cách nhau bằng dấu phẩy.
        # Hết hạn mức theo ngày -> app dừng, chờ nạp lại rồi bấm chạy tiếp (phần đã xong được lưu cache).
        self.text_chain = tm
        self.text_model = tm[0] if tm else text_model
        self.tts_model = tts_model
        if isinstance(tts_fallback, str):
            tts_fallback = [x.strip() for x in re.split(r"[,;\n]", tts_fallback)]
        self.tts_chain = []
        for m in [tts_model] + list(tts_fallback or []):
            if m and m not in self.tts_chain:
                self.tts_chain.append(m)
        self.use_edge = use_edge
        self.ctl = ctl

    HTTP_TIMEOUT_MS = 300_000     # mỗi request tối đa 5 phút, quá thì coi là lỗi mạng và thử lại

    def _make_client(self):
        t = self.types
        # TẮT vòng thử lại ngầm của SDK: SDK tự ngủ chờ khi gặp 429/503 mà không báo gì và không biết nút Dừng
        # -> app trông như treo. Để mọi lỗi quay về _retry (chờ có ghi nhật ký, bấm Dừng được).
        # http_status_codes=[599]: không thử lại theo mã HTTP nào; attempts=1: nhánh generate_content không thử lại.
        for opts in (lambda: t.HttpOptions(timeout=self.HTTP_TIMEOUT_MS,
                                           retry_options=t.HttpRetryOptions(attempts=1, http_status_codes=[599])),
                     lambda: t.HttpOptions(timeout=self.HTTP_TIMEOUT_MS)):
            try:
                return self._genai.Client(api_key=self.api_key, http_options=opts())
            except Exception:  # noqa  (SDK cũ không có các tuỳ chọn này)
                continue
        return self._genai.Client(api_key=self.api_key)

    def _call(self, fn):
        """Chạy 1 lời gọi mạng nhưng vẫn dừng được giữa chừng: bấm Dừng thì bỏ ngang request đang chờ
        (nó chạy nốt ở nền rồi tự hết), không bắt người dùng đợi tới khi máy chủ trả lời."""
        box, done = {}, threading.Event()

        def run():
            try:
                box["r"] = fn()
            except BaseException as e:  # noqa
                box["e"] = e
            finally:
                done.set()
        threading.Thread(target=run, daemon=True).start()
        while not done.wait(0.25):
            self.ctl.check()
        if "e" in box:
            raise box["e"]
        return box["r"]

    def _reset_client(self):
        """Sau lỗi kết nối: bỏ kết nối cũ (có thể đã hỏng) và tạo client mới."""
        try:
            self.client = self._make_client()
        except Exception:  # noqa
            pass

    @classmethod
    def limiter(cls, key):
        return cls._limiters.setdefault(key, Limiter())

    _hinted = False

    def _hint_models(self, err_text=""):
        if Gemini._hinted:
            return
        Gemini._hinted = True
        m = re.search(r"Did you mean '([^']+)'", err_text)
        if m:
            self.ctl.log(f"   Gợi ý từ Google: có thể bạn muốn dùng model '{m.group(1)}'")
        try:
            names = [x.name.split("/")[-1] for x in self.client.models.list()]
            tts = [n for n in names if "tts" in n.lower()]
            if tts:
                self.ctl.log("   Các model TTS key của bạn thấy được: " + ", ".join(tts))
        except Exception:  # noqa
            pass

    def _retry(self, fn, key="default", tries=5, busy_after=None):
        """Gọi fn có kiểm soát:
        - 429 theo phút: chờ đúng thời gian server báo, giãn cách các request về sau theo rpm đọc được.
        - 429 theo ngày: dừng ngay (QuotaExhausted), không phí công thử lại.
        - lỗi tạm thời (5xx, mạng...): chờ tăng dần có ngẫu nhiên.
        - lỗi không thể tự khỏi (key sai, model không tồn tại, tham số sai): ném ra ngay.
        """
        lim = Gemini.limiter(key)
        attempt = rl_waits = 0
        while True:
            lim.acquire(self.ctl)
            try:
                return self._call(fn)
            except Cancelled:
                raise
            except Exception as e:  # noqa
                msg = str(e)
                c = classify_error(msg)
                if c["fatal"]:
                    raise
                if c["rate"]:
                    lim.set_rpm(c["rpm"])
                    if c["daily"]:
                        raise QuotaExhausted(f"Model {key} đã hết hạn mức theo NGÀY ({msg[:160]})",
                                             c["retry_after"])
                    rl_waits += 1
                    if rl_waits > 8:
                        raise QuotaExhausted(f"Model {key} liên tục bị giới hạn tốc độ ({msg[:160]})", 60)
                    wait = min(90.0, (c["retry_after"] or 20.0) + random.uniform(1, 3))
                    lim.cooldown(wait)
                    self.ctl.log(f"   ! {key}: chạm giới hạn tốc độ"
                                 + (f" ({c['rpm']} request/phút)" if c["rpm"] else "")
                                 + f" -> chờ {wait:.0f}s")
                    continue
                attempt += 1
                low = msg.lower()
                busy = any(k in low for k in ("overloaded", "high demand", "503", "unavailable"))
                if busy and busy_after and attempt >= busy_after:
                    raise ModelBusy(msg[:200])
                net = is_network_error(e)
                limit = tries + 5 if net else tries      # mạng chập chờn: kiên nhẫn hơn (~4 phút)
                if attempt >= limit:
                    raise
                if net:
                    self._reset_client()
                    wait = (min(8.0, 2.0 * attempt) if busy else min(30.0, 3 * 2 ** (attempt - 1))) + random.uniform(0, 1.5)
                    self.ctl.log(f"   ! Lỗi kết nối ({type(e).__name__}: {msg[:90]}) -> kết nối lại, "
                                 f"thử lại sau {wait:.0f}s ({attempt}/{limit - 1})")
                else:
                    wait = min(60.0, 4 * 2 ** (attempt - 1)) + random.uniform(0, 2)
                    self.ctl.log(f"   ! {msg[:140]} -> thử lại sau {wait:.0f}s")
                sleep_cancelable(self.ctl, wait)

    def upload(self, path):
        f = self._retry(lambda: self.client.files.upload(file=path), key="files")
        name = f.name
        while True:
            self.ctl.check()
            f = self._retry(lambda: self.client.files.get(name=name), key="files")
            state = getattr(f.state, "name", str(f.state))
            if state == "ACTIVE":
                return f
            if state == "FAILED":
                raise RuntimeError("Gemini xử lý file thất bại")
            time.sleep(2)

    def delete(self, f):
        try:
            self.client.files.delete(name=f.name)
        except Exception:  # noqa
            pass

    def gen_json(self, parts, temperature=0.2):
        cfg = self.types.GenerateContentConfig(response_mime_type="application/json",
                                               temperature=temperature)
        last = None
        tried = []
        for mi, model in enumerate(self.text_chain):
            busy_after = 2 if mi < len(self.text_chain) - 1 else None    # còn model dự phòng -> quá tải thì chuyển sớm
            if time.time() < Gemini._dead.get(model, 0):
                tried.append(f"{model}: đang tạm ngưng")
                continue
            try:
                for k in range(3):
                    r = self._retry(lambda: self.client.models.generate_content(
                        model=model, contents=parts, config=cfg), key=model, busy_after=busy_after)
                    try:
                        return parse_json(r.text)
                    except ValueError:                      # JSON bị cắt/hỏng -> hỏi lại
                        self.ctl.log(f"   ! {model} trả JSON lỗi -> hỏi lại ({k + 1}/3)")
                raise RuntimeError(f"{model} liên tục trả JSON lỗi")
            except Cancelled:
                raise
            except ModelBusy:
                Gemini._dead[model] = time.time() + 120
                tried.append(f"{model}: quá tải")
                self.ctl.log(f"   ! {model} đang quá tải -> chuyển sang model dự phòng")
                continue
            except QuotaExhausted as e:
                Gemini._dead[model] = time.time() + min(e.retry_after or 600, 3600)
                tried.append(f"{model}: hết hạn mức")
                self.ctl.log(f"   ! {model} hết hạn mức -> chuyển model khác")
                last = e
            except Exception as e:  # noqa
                m = str(e)
                if any(k in m for k in ("NOT_FOUND", " 404", "not found")):
                    Gemini._dead[model] = time.time() + 6 * 3600
                    tried.append(f"{model}: không tồn tại")
                    self.ctl.log(f"   ! model '{model}' không dùng được -> bỏ qua")
                    last = e
                    continue
                raise
        raise QuotaExhausted("Mọi model text đều hết hạn mức/không dùng được (" + "; ".join(tried) + ")", 3600) from last

    def _edge(self, text, voice, lang_name, tries=4, style=""):
        last = None
        for i in range(tries):
            self.ctl.check()
            try:
                return edge_tts_pcm(text, voice, lang_name, style)
            except Cancelled:
                raise
            except Exception as e:  # noqa
                last = e
                if i < tries - 1:
                    wait = 2 * 2 ** i + random.uniform(0, 1)
                    self.ctl.log(f"   ! Edge TTS lỗi ({str(e)[:80]}) -> thử lại sau {wait:.0f}s")
                    sleep_cancelable(self.ctl, wait)
        raise RuntimeError(f"Edge TTS thất bại sau {tries} lần: {last}")

    def tts(self, text, voice, emotion="", lang_name=""):
        """Trả về PCM 16-bit mono 24 kHz. Thử lần lượt: model chính -> model dự phòng -> giọng Edge."""
        notes = []
        for model in self.tts_chain:
            if model.lower() == "vieneu":                  # giọng tự nhiên / clone giọng gốc, offline
                return vieneu_tts_pcm(text, voice, lang_name, emotion, log=self.ctl.log)
            if model.lower() in ("edge", "edge-tts"):      # đặt 'edge' trong ô Model TTS = dùng thẳng giọng Edge miễn phí
                if not edge_available():
                    raise RuntimeError("Chưa cài edge-tts: chạy  pip install edge-tts")
                return self._edge(text, voice, lang_name, style=emotion)
            until = Gemini._dead.get(model, 0)
            if time.time() < until:
                notes.append(f"{model}: đang tạm ngưng")
                continue
            try:
                return to_pcm24k(self._tts_raw(model, text, voice, emotion, lang_name))
            except Cancelled:
                raise
            except ModelUnavailable as e:
                if time.time() >= Gemini._dead.get(model, 0):
                    Gemini._dead[model] = time.time() + 6 * 3600
                    self.ctl.log(f"   ! Model TTS '{model}' không dùng được ({e}) -> bỏ qua model này")
                    self._hint_models(str(e))
                notes.append(f"{model}: không dùng được")
            except QuotaExhausted as e:
                Gemini._dead[model] = time.time() + min(e.retry_after or 600, 600)
                notes.append(f"{model}: hết hạn mức")
                self.ctl.log(f"   ! TTS {model} hết hạn mức -> chuyển sang phương án dự phòng")
            except Exception as e:  # noqa
                m = str(e)
                if classify_error(m)["fatal"] and any(k in m for k in ("API_KEY", "API key", "PERMISSION")):
                    raise
                if any(k in m for k in ("NOT_FOUND", " 404", "not found")):
                    Gemini._dead[model] = time.time() + 3600
                notes.append(f"{model}: {m[:80]}")
                self.ctl.log(f"   ! TTS {model} lỗi ({m[:100]}) -> thử phương án khác")
        if self.use_edge and edge_available():
            try:
                self.ctl.log("   (dùng giọng Edge dự phòng cho câu này)")
                return self._edge(text, voice, lang_name, style=emotion)
            except Exception as e:  # noqa
                notes.append(f"edge: {str(e)[:80]}")
        raise QuotaExhausted("Không còn phương án TTS nào dùng được (" + "; ".join(notes) + ")", 600)

    def _tts_raw(self, model, text, voice, emotion, lang_name):
        t = self.types
        new = tts_is_new_schema(model)   # Gemini 3.8+ : lời thoại thuần + speech_metadata
        if new:
            # Theo prompting guide Gemini 3.8 TTS: "text" là lời thoại nguyên văn (kèm tag <sigh>... nếu có),
            # cách đọc cả câu đặt ngắn gọn trong speech_metadata.style; không thêm chỉ dẫn meta (dễ làm trôi giọng).
            part = {"type": "text", "text": text}
            if (emotion or "").strip():
                part["annotations"] = [{"type": "speech_metadata", "style": emotion.strip()}]
            inp = [{"type": "user_input", "content": [part]}]
        else:
            inp = tts_prompt(strip_tags(text), emotion, lang_name)

        def via_interactions():
            it = self.client.interactions.create(
                model=model, input=inp, response_format={"type": "audio"},
                generation_config={"speech_config": [{"voice": voice}]})
            data = it.output_audio.data
            data = base64.b64decode(data) if isinstance(data, str) else data
            if not data:
                raise RuntimeError("TTS không trả về audio")
            return data

        def via_generate():  # chỉ cho model đời cũ (2.5 / 3.1)
            cfg = t.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=t.SpeechConfig(voice_config=t.VoiceConfig(
                    prebuilt_voice_config=t.PrebuiltVoiceConfig(voice_name=voice))))
            r = self.client.models.generate_content(model=model, contents=inp, config=cfg)
            data = r.candidates[0].content.parts[0].inline_data.data
            if not data:
                raise RuntimeError("TTS không trả về audio")
            return data

        def via_rest():
            body = json.dumps({"model": model, "input": inp,
                               "response_format": {"type": "audio"},
                               "generation_config": {"speech_config": [{"voice": voice}]}}).encode()
            req = urllib.request.Request(
                "https://generativelanguage.googleapis.com/v1beta/interactions", data=body, method="POST",
                headers={"x-goog-api-key": self.api_key, "Content-Type": "application/json",
                         "Api-Revision": "2026-05-20"})
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    resp = json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                raise RuntimeError(f"HTTP {e.code} {e.read().decode(errors='ignore')[:700]}")

            def find(o):
                if isinstance(o, dict):
                    if o.get("type") == "audio" and isinstance(o.get("data"), str):
                        return o["data"]
                    for v in o.values():
                        r_ = find(v)
                        if r_:
                            return r_
                elif isinstance(o, list):
                    for v in o:
                        r_ = find(v)
                        if r_:
                            return r_
                return None
            b64 = find(resp)
            if not b64:
                raise RuntimeError("TTS REST không trả về audio: " + json.dumps(resp)[:200])
            return base64.b64decode(b64)

        methods = {"interactions": via_interactions, "rest": via_rest}
        if not new:
            methods["generate"] = via_generate
        mode = Gemini._tts_modes.get(model)
        if mode in methods:
            return self._retry(methods[mode], key=model)
        with _locked(Gemini._probe_lock, self.ctl):  # chỉ 1 luồng dò kiểu gọi, các luồng khác chờ (Dừng được)
            mode = Gemini._tts_modes.get(model)
            if mode in methods:
                return self._retry(methods[mode], key=model)
            if time.time() < Gemini._dead.get(model, 0):
                raise ModelUnavailable("đã bị loại")
            order = (["interactions"] if hasattr(self.client, "interactions") else []) + \
                    [k for k in ("rest", "generate") if k in methods]
            last = None
            errs = []
            for name in order:
                Gemini.limiter(model).acquire(self.ctl)
                try:
                    data = self._call(methods[name])
                    Gemini._tts_modes[model] = name
                    self.ctl.log(f"   (TTS {model} dùng API: {name})")
                    return data
                except Cancelled:
                    raise
                except Exception as e:  # noqa
                    c = classify_error(str(e))
                    incompatible = isinstance(e, (AttributeError, TypeError)) or (c["fatal"] and not c["rate"])
                    if not incompatible:  # 429/5xx... -> kiểu này chạy được, xử lý chờ/thử lại ở _retry
                        Gemini._tts_modes[model] = name
                        if c["rate"]:
                            Gemini.limiter(model).set_rpm(c["rpm"])
                            if c["daily"]:
                                raise QuotaExhausted(f"Model {model} đã hết hạn mức theo NGÀY ({str(e)[:160]})",
                                                     c["retry_after"])
                            Gemini.limiter(model).cooldown(min(90.0, (c["retry_after"] or 20.0) + 2))
                        return self._retry(methods[name], key=model)
                    last = e
                    errs.append(str(e))
            raise ModelUnavailable("; ".join(x[:200] for x in errs[:3]))


def tts_is_new_schema(model):
    """Gemini 3.8 trở lên coi 'input' là lời thoại nguyên văn, hướng dẫn phong cách đưa vào speech_metadata."""
    m = re.search(r"gemini-(\d+)\.(\d+)", model or "")
    return bool(m) and (int(m.group(1)), int(m.group(2))) >= (3, 8)


def to_pcm24k(data):
    """Model đời 3.8 mặc định trả WAV có header, đời cũ trả PCM thô -> luôn đưa về PCM s16le mono 24 kHz."""
    if data[:4] == b"RIFF":
        return run(["ffmpeg", "-v", "error", "-i", "-", "-f", "s16le", "-ar", str(SR), "-ac", "1", "-"],
                   input=data)
    return data


# --------------------------------------------------------------------------- ASR
ASR_AUDIO = """Listen to this audio clip and transcribe every spoken line as subtitle segments.
Return a JSON array. Each item:
{{"start": "MM:SS.mmm", "end": "MM:SS.mmm", "text": "...", "speaker": "S1", "gender": "male" or "female", "emotion": "2-4 English words for the delivery, e.g. calm, angry shout, whispering, excited"}}
Rules:
- Timestamps are relative to the START OF THIS CLIP and must match when the voice really starts and stops.
- Split at natural pauses / sentence ends, each segment about 1-8 seconds.
- Keep the original language, do NOT translate. {lang_hint}
- The same person keeps the same speaker id (S1, S2, ...) through the clip.
- Skip parts with only music or noise.
- If a word is unclear, choose the most plausible word from the story context instead of skipping the line.
- Proper names, sect/place names and titles must be spelled consistently through the whole clip."""

ASR_VIDEO = """This video has hard-coded (burned-in) subtitles. Read the subtitle text exactly as displayed and
report when each subtitle appears and disappears. Also listen to the voice for gender and delivery.
Return a JSON array. Each item:
{{"start": "MM:SS.mmm", "end": "MM:SS.mmm", "text": "subtitle text", "speaker": "S1", "gender": "male" or "female", "emotion": "2-4 English words"}}
Rules: timestamps relative to the START OF THIS CLIP; merge a subtitle that spans several lines into one item;
ignore watermarks/logos/channel names; the same person keeps the same speaker id. {lang_hint}"""


def make_clip(src, kind, start, dur, out):
    if kind == "audio":
        run(["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", src,
             "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", out])
    else:
        run(["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", src,
             "-vf", "scale=-2:480,fps=10", "-c:v", "libx264", "-crf", "30", "-preset", "veryfast",
             "-c:a", "aac", "-b:a", "48k", out])


def transcribe(gem, src, info, mode, src_lang, workdir, ctl, user_ctx=""):
    """mode: 'audio' (nghe giọng) hoặc 'video' (đọc sub cứng trên hình)."""
    hint = "" if src_lang == "Tự nhận diện" else f"The spoken/subtitle language is {src_lang}."
    if user_ctx.strip():
        hint += ("\nStory background and names that may appear (use these exact spellings when you hear/read them):\n"
                 + user_ctx.strip()[:1500])
    prompt = (ASR_AUDIO if mode == "audio" else ASR_VIDEO).format(lang_hint=hint)
    n = max(1, math.ceil(info["dur"] / CHUNK))
    sig = video_sig(src)
    pk = hashlib.md5(prompt.encode()).hexdigest()[:8]
    def get_chunk(i):
        ctl.check()
        off = i * CHUNK
        ctl.log(f"[ASR] đoạn {i + 1}/{n} ({off:.0f}s - {min(off + CHUNK, info['dur']):.0f}s)")
        ck = os.path.join(workdir, f"asr_{sig}_{mode}_{pk}_{i}.json")
        data = cache_load(ck)
        if data is not None:
            ctl.log("   (dùng lại kết quả nghe đã lưu - muốn nghe lại thì xóa file asr_*.json trong thư mục _dub_work)")
            return data
        clip = os.path.join(workdir, f"clip_{i}.{'mp3' if mode == 'audio' else 'mp4'}")
        make_clip(src, mode, off, CHUNK, clip)
        f = gem.upload(clip)
        try:
            part = f
            if mode == "video":  # lấy mẫu dày hơn 1 fps mặc định để bắt đúng lúc sub hiện/tắt
                try:
                    t = gem.types
                    part = t.Part(file_data=t.FileData(file_uri=f.uri, mime_type=f.mime_type),
                                  video_metadata=t.VideoMetadata(fps=5))
                except Exception:  # noqa
                    part = f
            data = gem.gen_json([part, prompt])
        finally:
            gem.delete(f)
        cache_save(ck, data)
        return data

    results = [None] * n
    ctl.progress(0.05, f"Gemini đang nghe/đọc {n} đoạn")
    with ThreadPoolExecutor(max_workers=min(3, n)) as ex:     # video dài: nghe song song tối đa 3 đoạn 8 phút
        futs = {ex.submit(get_chunk, i): i for i in range(n)}
        for k, fut in enumerate(as_completed(futs), 1):
            results[futs[fut]] = fut.result()
            ctl.progress(0.05 + 0.4 * k / n, f"Gemini đã nghe xong {k}/{n} đoạn")
    segs = []
    for i, data in enumerate(results):
        off = i * CHUNK
        if isinstance(data, dict):
            data = next((v for v in data.values() if isinstance(v, list)), [])
        for d in data or []:
            try:
                text = str(d.get("text", "")).strip()
                if not text:
                    continue
                g = str(d.get("gender", "male")).lower()
                segs.append(Seg(parse_ts(d["start"]) + off, parse_ts(d["end"]) + off, text,
                                str(d.get("speaker", "S1")),
                                "female" if g.startswith(("f", "w")) else "male",
                                str(d.get("emotion", ""))))
            except Exception:  # noqa
                continue
    return clean_segments(segs, info["dur"])


def clean_segments(segs, total):
    segs = sorted((s for s in segs if s.text), key=lambda s: s.start)
    out = []
    for s in segs:
        s.start = max(0.0, min(s.start, total - 0.2))
        s.end = min(max(s.end, s.start + 0.4), total)
        if out and s.start < out[-1].end:
            out[-1].end = max(out[-1].start + 0.3, s.start)
        out.append(s)
    return out


def _voice_energy_db(x, hop=320, sr=16000, lo=250.0, hi=3800.0):
    """Năng lượng dải tần giọng nói (dB) theo khung 20 ms - ít bị nhạc nền trầm/cao lấn hơn RMS thường."""
    nfr = len(x) // hop
    out = np.empty(nfr, np.float32)
    freqs = np.fft.rfftfreq(hop, 1.0 / sr)
    band = (freqs >= lo) & (freqs <= hi)
    win = np.hanning(hop).astype(np.float32)
    for c0 in range(0, nfr, 20000):                      # xử lý từng khúc để không tốn RAM với video dài
        c1 = min(nfr, c0 + 20000)
        fr = x[c0 * hop:c1 * hop].reshape(c1 - c0, hop) * win
        e = (np.abs(np.fft.rfft(fr, axis=1)[:, band]) ** 2).sum(axis=1)
        out[c0:c1] = 10 * np.log10(e + 1e-10)
    k = 3                                                 # làm mượt 60 ms
    return np.convolve(out, np.ones(k) / k, mode="same").astype(np.float32)


def refine_with_audio(segs, src, ctl):
    """Bám điểm bắt đầu/kết thúc câu vào lúc giọng người THẬT SỰ cất lên/dứt (Gemini hay lệch ~0.2-0.5s).
    Chỉ dời khi thấy rõ một sườn lên (trước đó im hơn hẳn) - có nhạc nền liên tục thì giữ nguyên mốc của Gemini,
    tránh kéo câu sớm hơn khẩu hình."""
    try:
        x = decode_pcm(src, 16000).astype(np.float32) / 32768.0
        e = _voice_energy_db(x)
        fps = 50.0
        n = len(e)
        moved = 0
        for s in segs:
            f0 = int(s.start * fps)
            ctx = e[max(0, f0 - 75):min(n, f0 + 20)]
            if len(ctx) < 10:
                continue
            floor = float(np.percentile(ctx, 15))
            a0, a1 = max(8, int((s.start - 0.30) * fps)), min(n, int((s.start + 0.40) * fps))
            best = None
            for i in range(a0, a1):
                if e[i] > floor + 9 and e[i - 1] <= floor + 9 and float(e[i - 8:i].mean()) < floor + 5:
                    if best is None or abs(i - f0) < abs(best - f0):
                        best = i
            if best is not None:
                ns = max(0.0, best / fps - 0.02)
                if s.end - ns > 0.3:
                    moved += abs(ns - s.start) > 0.04
                    s.start = ns
            g0 = int(s.end * fps)
            b0, b1 = max(int(s.start * fps) + 10, int((s.end - 0.40) * fps)), min(n - 9, int((s.end + 0.30) * fps))
            last = None
            for i in range(b0, b1):
                if e[i] > floor + 9 and e[i + 1] <= floor + 9 and float(e[i + 1:i + 9].mean()) < floor + 5:
                    if last is None or abs(i - g0) < abs(last - g0):
                        last = i
            if last is not None and last / fps + 0.05 - s.start > 0.3:
                s.end = last / fps + 0.05
        for a, b in zip(segs, segs[1:]):
            if a.end > b.start:
                a.end = max(a.start + 0.3, b.start)
        ctl.log(f"   căn theo giọng thật: chỉnh mốc bắt đầu {moved}/{len(segs)} câu")
    except Exception as e:  # noqa
        ctl.log(f"   (bỏ qua bước căn biên theo âm thanh: {e})")
    return segs


# --------------------------------------------------------------------------- dịch
# Gợi ý văn phong theo thể loại. Đây là thứ quyết định bản dịch "đọc như người viết" hay "như máy dịch".
GENRES = {
    "Tự động": "",
    "Tiên hiệp / Kiếm hiệp / Hoạt hình Trung Quốc": (
        "Genre: Chinese xianxia / wuxia / donghua. Translate the way professional Vietnamese fan-subbers and "
        "official donghua dubs do:\n"
        "- Use Sino-Vietnamese (Hán-Việt) for character names, sect/clan/place names, titles, ranks, cultivation "
        "realms, techniques, weapons and treasures (e.g. 剑帝 -> Kiếm Đế, 天界仙宗 -> Thiên Giới Tiên Tông, "
        "收徒大典 -> đại điển thu đồ, 师尊 -> sư tôn, 前辈 -> tiền bối, 宗门 -> tông môn, 灵气 -> linh khí). "
        "NEVER translate such terms literally into plain Vietnamese and never leave them in pinyin.\n"
        "- Capitalize proper names; keep every name/term spelled identically on every line.\n"
        "- Choose pronouns from the relationship and rank: ta/ngươi, ta/ngài, huynh/đệ, sư huynh/sư đệ, "
        "sư tỷ/sư muội, tiền bối/vãn bối, bổn tọa, lão phu, các hạ, tại hạ... Keep each pair of characters "
        "consistent from beginning to end. Do not use modern pronouns like 'tôi/bạn/anh ấy' in ancient settings.\n"
        "- Tone: archaic, concise and dramatic, without modern slang. Idioms/four-character phrases become natural "
        "Vietnamese equivalents (Hán-Việt idioms are fine when Vietnamese readers know them)."),
    "Phim hiện đại / đời thường": (
        "Genre: modern drama / daily life. Natural conversational Vietnamese, pronouns chosen by age and "
        "relationship (anh/em/chị/cô/chú/cậu/tớ/mình...), no stiff literal phrasing."),
    "Hành động / Anime": (
        "Genre: action / anime. Punchy, energetic spoken lines; keep attack/technique names consistent; "
        "pronouns by relationship and tone."),
    "Thuyết minh / Review / Tin tức": (
        "Genre: narration / review / news. Clear, neutral, fluent narration style; accurate numbers, names and "
        "terminology; no filler."),
}


def _listify(data):
    if isinstance(data, dict):
        return next((v for v in data.values() if isinstance(v, list)), [])
    return data if isinstance(data, list) else []


def _parallel_json(gem, jobs, ctl, temperature, workers=3):
    """Chạy song song các lượt gọi JSON độc lập [(nhãn, prompt, file cache)] -> kết quả theo đúng thứ tự
    (lỗi thường trả về dưới dạng Exception; hết hạn mức / bị dừng thì ném ra)."""
    out = [None] * len(jobs)

    def one(k):
        ctl.check()
        _, prompt, ck = jobs[k]
        try:
            return _cached_json(gem, prompt, ck, ctl, temperature=temperature)
        except (Cancelled, QuotaExhausted):
            raise
        except Exception as e:  # noqa
            return e
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(jobs)))) as ex:
        futs = {ex.submit(one, k): k for k in range(len(jobs))}
        for fut in as_completed(futs):
            out[futs[fut]] = fut.result()
    return out


def _cached_json(gem, parts, ck, ctl, temperature=0.2):
    if ck:
        c = cache_load(ck)
        if c is not None:
            return c
    data = gem.gen_json(parts, temperature=temperature)
    if ck:
        cache_save(ck, data)
    return data


def analyze_story(gem, segs, src_lang, tgt_name, genre_guide, user_ctx, ctl, workdir=None):
    """Bước 0: đọc TOÀN BỘ lời thoại một lượt để rút ra tóm tắt, nhân vật, cách xưng hô và bảng thuật ngữ.
    Các batch dịch sau đó đều bám bảng này nên tên/thuật ngữ/xưng hô luôn nhất quán."""
    script = "\n".join(f"{i}|{s.speaker}|{s.text}" for i, s in enumerate(segs))[:60000]
    prompt = f"""You are the lead translator preparing to translate a full script into {tgt_name}.
Read the whole script below (format: id|speaker|text{', original language: ' + src_lang if src_lang != 'Tự nhận diện' else ''}).
The text comes from automatic speech recognition, so some words may be misheard: use the story context to
recognise the real names and terms. The speaker ids come from the voices and are reliable: never reassign a line
to another speaker.
Kinship self-reference: parents and elders often refer to THEMSELVES by their kinship term (Chinese 妈/爸/姐/哥/奶奶,
Vietnamese mẹ/bố/chị/anh). E.g. a mother saying "妈来跟你一起住" means "Mom (I) will come live with you", NOT a child
addressing their mother. Work out who is talking to whom from the speaker's role and the whole conversation.
{genre_guide}
Return ONE JSON object:
{{"synopsis": "3-5 sentences: setting, plot so far, tone",
  "characters": [{{"speaker": "S1", "name": "name if known (in {tgt_name} form) else ''", "gender": "male/female",
                  "role": "rank/relationship", "speech": "how they address others and are addressed in {tgt_name}"}}],
  "glossary": [{{"src": "term as in the script", "tgt": "fixed {tgt_name} rendering", "note": "type: person/place/sect/technique/title/item"}}],
  "fixes": [{{"wrong": "a misheard NAME or TERM exactly as written (a few characters)", "right": "the correct name/term"}}],
  "setting": "ancient_fantasy" or "modern"}}
Decide "setting" from the script itself: "ancient_fantasy" only for ancient/xianxia/wuxia/fantasy worlds; "modern" for present-day life
(school, dorm, office, city, phones...). For a modern story use everyday modern forms of address
(tôi/cậu/tớ/anh/chị/em/cô/bạn...), never archaic ones (ta/ngươi/bổn tọa).
Include EVERY recurring proper name, title, place, organisation, technique, item and special term in the glossary.
"fixes" is ONLY for misheard names/terms. Never rewrite sentences, never change pronouns (我/你/他/她...) and never
change who does what - a line that seems odd is usually kinship self-reference or casual speech, not an ASR error.
In "speech", state explicitly how the character refers to THEMSELVES and to each other main character in {tgt_name}
(e.g. "xưng mẹ, gọi con gái là con").
{('USER-SUPPLIED NOTES (authoritative, they override your guesses):' + chr(10) + user_ctx.strip()) if user_ctx.strip() else ''}
SCRIPT:
{script}"""
    ck = None
    if workdir:
        ck = os.path.join(workdir, "story_" + hashlib.md5(prompt.encode()).hexdigest()[:12] + ".json")
    data = _cached_json(gem, prompt, ck, ctl, temperature=0.1)
    if isinstance(data, list):
        data = data[0] if data and isinstance(data[0], dict) else {}
    return data if isinstance(data, dict) else {}


def story_block(info, user_ctx):
    """Chuyển kết quả analyze_story + ghi chú người dùng thành đoạn văn đưa vào prompt."""
    out = []
    if user_ctx.strip():
        out.append("USER NOTES (authoritative):\n" + user_ctx.strip()[:3000])
    if info.get("synopsis"):
        out.append("STORY: " + str(info["synopsis"]))
    chars = info.get("characters") or []
    if chars:
        out.append("CHARACTERS:\n" + "\n".join(
            f"- {c.get('speaker', '')}: {c.get('name', '')} ({c.get('gender', '')}, {c.get('role', '')}); "
            f"{c.get('speech', '')}" for c in chars if isinstance(c, dict)))
    gl = info.get("glossary") or []
    if gl:
        out.append("GLOSSARY (use exactly):\n" + "\n".join(
            f"- {g.get('src', '')} => {g.get('tgt', '')}" + (f"  [{g['note']}]" if g.get("note") else "")
            for g in gl if isinstance(g, dict)))
    # chỉ nhận "sửa" kiểu tên/thuật ngữ ngắn; bỏ mọi sửa dính đại từ hoặc cả câu (dễ đảo người nói/xưng hô)
    pron = set("我你他她您咱俺它们") | {"I ", "you", "he ", "she "}
    fx = [f for f in (info.get("fixes") or []) if isinstance(f, dict)
          and len(str(f.get("wrong", ""))) <= 12 and len(str(f.get("right", ""))) <= 12
          and not any(p in str(f.get("wrong", "")) + str(f.get("right", "")) for p in pron)]
    if fx:
        out.append("LIKELY MISHEARD WORDS (read them as the right-hand term):\n" + "\n".join(
            f"- {f.get('wrong', '')} => {f.get('right', '')}" for f in fx if isinstance(f, dict)))
    return "\n\n".join(out)


def speaker_notes(info):
    """S1 -> "Mẹ (mẹ); xưng mẹ, gọi con" để mỗi câu dịch/rà soát biết ai đang nói và xưng hô thế nào."""
    out = {}
    for c in info.get("characters") or []:
        if isinstance(c, dict) and c.get("speaker"):
            parts = [str(c.get("name", "")).strip(), f"({c.get('role', '')})" if c.get("role") else "",
                     f"{c.get('gender', '')}".strip()]
            note = " ".join(p for p in parts if p)
            if c.get("speech"):
                note += f"; {c['speech']}"
            out[str(c["speaker"])] = note[:160]
    return out


def translate(gem, segs, src_lang, tgt_name, cps, ctl, batch=25, workdir=None,
              genre="Tự động", user_ctx="", careful=True, max_speed=1.3, expressive=False, shorten=False):
    """Dịch 4 bước: (0) phân tích truyện + bảng thuật ngữ -> (1) dịch sát nghĩa có ngữ cảnh ->
    (2) rà soát lại từng câu so với nguyên bản -> (3) chỉ rút gọn những câu thật sự quá dài so với khung thời gian."""
    n = len(segs)
    src_txt = f"from {src_lang} " if src_lang != "Tự nhận diện" else ""

    # ---- bước 0
    ctl.progress(0.50, "Gemini đọc cả kịch bản để lập bảng tên/thuật ngữ")
    ctl.log("[Dịch 0/3] đọc toàn bộ kịch bản -> tóm tắt, nhân vật, xưng hô, bảng thuật ngữ")
    try:
        info = analyze_story(gem, segs, src_lang, tgt_name, "", user_ctx, ctl, workdir)
    except (Cancelled, QuotaExhausted):
        raise
    except Exception as e:  # noqa
        ctl.log(f"   ! không lập được bảng thuật ngữ ({str(e)[:100]}) -> dịch không có bảng")
        info = {}
    # Thể loại: "Tự động" -> theo bối cảnh Gemini nhận ra; chọn tay mà sai bối cảnh (vd chọn tiên hiệp cho phim hiện đại) -> sửa lại
    setting = str(info.get("setting", "")).lower()
    keys = list(GENRES)
    if genre == "Tự động" or (setting == "modern" and genre == keys[1]):
        if genre != "Tự động":
            ctl.log("   ! kịch bản là bối cảnh HIỆN ĐẠI, không dùng văn phong tiên hiệp -> tự đổi sang 'Phim hiện đại'")
        genre = keys[1] if setting == "ancient_fantasy" else keys[2]
    genre_guide = GENRES.get(genre, "")
    if tgt_name != "Vietnamese":
        genre_guide = genre_guide.replace("Vietnamese", tgt_name)
    ctl.log(f"   thể loại áp dụng: {genre}")
    ctx_block = story_block(info, user_ctx)
    who = speaker_notes(info)
    ctl.log(f"   bảng thuật ngữ: {len(info.get('glossary') or [])} mục, {len(info.get('characters') or [])} nhân vật")

    # ---- bước 1: dịch
    net_failed = []
    for b0 in range(0, n, batch):
        ctl.check()
        ctl.progress(0.52 + 0.28 * b0 / max(1, n), "Gemini đang dịch")
        chunk = segs[b0:b0 + batch]
        items = [{"id": b0 + i, "speaker": s.speaker, "spoken_by": who.get(s.speaker, ""), "emotion": s.emotion,
                  "text": s.text, "seconds": round(s.end - s.start, 1)} for i, s in enumerate(chunk)]
        ck = None
        got = {}
        if workdir:
            key = hashlib.md5((json.dumps(items, ensure_ascii=False) + tgt_name + src_lang + genre
                               + ctx_block).encode()).hexdigest()[:12]
            ck = os.path.join(workdir, f"tr2_{key}.json")
            c = cache_load(ck)
            if isinstance(c, dict):
                got = {int(k): v for k, v in c.items()}
        if all(it["id"] in got for it in items):
            ctl.log("   (dùng lại bản dịch đã lưu)")
        for attempt in range(3):
            need = [it for it in items if it["id"] not in got]
            if not need:
                break
            before = "\n".join(f"- {segs[j].text}  =>  {segs[j].trans}" for j in range(max(0, b0 - 8), b0)
                               if segs[j].trans) or "(none)"
            after = "\n".join(f"- {segs[j].text}" for j in range(b0 + len(chunk), min(n, b0 + len(chunk) + 4))) or "(none)"
            prompt = f"""You are an award-winning film subtitle/dubbing translator. Translate the lines {src_txt}into {tgt_name}.
{genre_guide}

{ctx_block}

QUALITY RULES
- Meaning first: translate what the character MEANS in this scene, not word by word. No omissions, no additions.
- The source text may contain speech-recognition errors; use the story and glossary to read it correctly.
- Names, titles and terms: follow the GLOSSARY exactly, identical on every line.
- Pronouns/forms of address: each line is spoken BY the character in "spoken_by". Use exactly that character's
  self-reference and the way they address the listener (from CHARACTERS), consistent for each pair of speakers.
  Example: a mother talking to her child says "mẹ" for herself and "con" for the child; the child says "con"/"mẹ".
- Kinship self-reference: a parent/elder may call THEMSELVES 妈/爸/姐/哥 (= "mẹ/bố/chị/anh" meaning "I"), so a line
  by the mother that starts with 妈 is usually her talking about herself, not a child calling "Mom".
- Each line is spoken aloud by a voice actor, so write natural, fluent spoken {tgt_name}. "seconds" is the time slot:
  prefer concise wording, but never lose key meaning (a later pass shortens lines that are really too long).
- Lines are consecutive; use the neighbouring lines to resolve pronouns and incomplete sentences.
- Return ONLY a JSON array [{{"id": <same id>, "text": "<translation>"}}] with exactly the ids given.

Previous lines (source => translation, context only):
{before}
Next lines (source, context only):
{after}

Translate these lines:
{json.dumps(need, ensure_ascii=False)}"""
            try:
                data = _listify(gem.gen_json(prompt, temperature=0.3))
            except (Cancelled, QuotaExhausted):
                raise
            except Exception as e:  # noqa
                if not is_network_error(e):
                    raise
                ctl.log(f"   ! đoạn {b0 + 1}-{b0 + len(chunk)}: mất kết nối kéo dài ({str(e)[:80]}) -> tạm bỏ qua, dịch tiếp đoạn sau")
                net_failed.append(f"{b0 + 1}-{b0 + len(chunk)}")
                break
            ids = {it["id"] for it in need}
            for d in data:
                try:
                    i_, t_ = int(d["id"]), str(d["text"]).strip()
                except Exception:  # noqa
                    continue
                if i_ in ids and t_:
                    got[i_] = t_
            if attempt < 2 and any(it["id"] not in got for it in items):
                ctl.log(f"   ! Gemini bỏ sót {sum(it['id'] not in got for it in items)} câu -> hỏi lại")
        if ck and all(it["id"] in got for it in items):
            cache_save(ck, got)
        for i, s in enumerate(chunk):
            s.trans = got.get(b0 + i) or s.text
        miss = sum(1 for i in range(len(chunk)) if b0 + i not in got)
        if miss:
            ctl.log(f"   ! {miss} câu chưa dịch được, tạm giữ nguyên bản gốc - sửa tay ở bảng bên phải")
        ctl.log(f"[Dịch 1/3] {min(b0 + batch, n)}/{n} câu")

    if net_failed:
        raise RuntimeError(f"Mất kết nối khi dịch các đoạn câu {', '.join(net_failed)}. Các đoạn khác đã dịch và lưu lại — "
                           "kiểm tra mạng rồi bấm ① lần nữa, app chỉ dịch tiếp phần còn thiếu.")

    # ---- bước 2: rà soát
    if careful and n:
        review_translation(gem, segs, src_lang, tgt_name, genre_guide, ctx_block, ctl, workdir, who=who)

    # ---- bước 3 (tuỳ chọn): rút gọn câu quá dài. Mặc định TẮT: giữ đủ nghĩa, giọng đọc nhanh hơn để kịp.
    if shorten:
        fit_lengths(gem, segs, tgt_name, cps, max_speed, ctx_block, ctl, workdir)
    else:
        ctl.log("[Dịch 3/3] giữ nguyên bản dịch đủ nghĩa (không rút gọn) - câu dài sẽ được đọc nhanh hơn cho kịp")

    # ---- bước 4: đạo diễn lồng tiếng (cách đọc + tag âm thanh cho Gemini TTS)
    if expressive and n:
        direct_performance(gem, segs, tgt_name, ctx_block, ctl, workdir)
    return segs


def _norm_words(t):
    return re.sub(r"[\W_]+", "", strip_tags(t).lower())


def direct_performance(gem, segs, tgt_name, ctx_block, ctl, workdir=None, batch=40):
    """Đặt cách đọc ngắn (speech_metadata.style) cho từng câu và chèn vài tag âm thanh (<sigh>, <laugh>...) đúng chỗ.
    Lời thoại giữ nguyên từng chữ - nếu Gemini đổi chữ thì chỉ lấy phần style, bỏ phần tag."""
    n = len(segs)
    tags = ", ".join(f"<{t}>" for t in DIRECTOR_TAGS)
    styled = tagged = 0
    ctl.log("[Dịch 4/4] đạo diễn lồng tiếng: cảm xúc từng câu + tiếng thở/cười/thở dài")
    jobs = []
    for b0 in range(0, n, batch):
        lo, hi = max(0, b0 - 3), min(n, b0 + batch + 3)
        rows = [{"id": j, "speaker": segs[j].speaker, "source": segs[j].text, "line": segs[j].trans,
                 "emotion_hint": segs[j].emotion, "seconds": round(segs[j].end - segs[j].start, 1),
                 "direct": b0 <= j < b0 + batch} for j in range(lo, hi)]
        prompt = f"""You are the voice director of a {tgt_name} film dub performed by an expressive text-to-speech actor.
{ctx_block[:3000]}

For every row with "direct": true return:
- "style": how the whole line is delivered, 1-5 plain English words, e.g. "angry tone", "whispers", "sarcastic",
  "sad, quiet", "cheerful and excited", "out of breath", "panicked", "cold and threatening", "calm".
  Use "" when the line is neutral. NEVER put age, gender, names, accents or instructions in style.
- "speak": "line" with EXACTLY the same words in the same order, optionally adding inline vocal tags where the scene
  clearly calls for a human sound. Allowed tags (keep them in English, angle brackets): {tags}.
  Place a tag where the sound happens (start, middle or end). At most 2 tags per line, most lines need none.
  You may add "..." for hesitation or "--" for a cut-off. No sound effects, no stage directions, no other changes.
Judge the delivery from "emotion_hint" (heard in the original audio), the story and the neighbouring lines.
Rows with "direct": false are context only.
Return ONLY a JSON array [{{"id": <id>, "style": "...", "speak": "..."}}].
{json.dumps(rows, ensure_ascii=False)}"""
        ck = os.path.join(workdir, "dir_" + hashlib.md5(prompt.encode()).hexdigest()[:12] + ".json") if workdir else None
        jobs.append((b0, prompt, ck))
    ctl.progress(0.96, "Gemini đặt cảm xúc cho lời thoại")
    for (b0, _, _), data in zip(jobs, _parallel_json(gem, jobs, ctl, 0.3)):
        if isinstance(data, Exception):
            ctl.log(f"   ! đạo diễn đoạn {b0 + 1}-{min(n, b0 + batch)} lỗi ({str(data)[:90]}) -> giữ cách đọc gốc")
            continue
        data = _listify(data)
        for d in data:
            try:
                j = int(d["id"])
            except Exception:  # noqa
                continue
            if not (b0 <= j < min(n, b0 + batch)):
                continue
            st = re.sub(r"\s+", " ", str(d.get("style", ""))).strip(" .")[:60]
            if st:
                segs[j].emotion = st
                styled += 1
            sp = str(d.get("speak", "")).strip()
            if sp and sp != segs[j].trans and _norm_words(sp) == _norm_words(segs[j].trans):
                segs[j].trans = sp
                tagged += _TAG_RE.search(sp) is not None
    ctl.log(f"   {styled} câu có cách đọc riêng, {tagged} câu có tag âm thanh (tag không hiện trên phụ đề)")


def _bad_pronoun_fix(old, new, reason, spoken_by):
    """Chặn kiểu 'sửa' đảo người nói / xưng hô ngược (lỗi hay gặp khi câu mở đầu bằng 妈/爸)."""
    if re.search(r"perspective|revers|swap|flip|who is speaking|speaker'?s? (identity|role)|góc nhìn|đảo", reason, re.I):
        return "đảo người nói/xưng hô"
    m = re.search(r"xưng\s+([^\s,;/()]+)", spoken_by or "", re.I)
    if m:
        me = m.group(1).lower()
        def calls_self(t):          # người nói lại GỌI người khác bằng chính từ tự xưng của mình: "Mẹ, ..." / "Mẹ ơi"
            return re.match(rf"\s*{re.escape(me)}\s*(,|ơi\b)", t.lower()) is not None
        if me not in ("tôi", "ta", "mình") and calls_self(new) and not calls_self(old):
            return f"người nói xưng '{me}' mà lại gọi người khác là '{me}'"
    return ""


def review_translation(gem, segs, src_lang, tgt_name, genre_guide, ctx_block, ctl, workdir=None, batch=30, who=None):
    """Người rà soát thứ hai: so từng câu dịch với nguyên bản, chỉ trả về những câu CẦN sửa."""
    n = len(segs)
    total_fix = 0
    jobs = []
    for b0 in range(0, n, batch):
        lo, hi = max(0, b0 - 3), min(n, b0 + batch + 3)
        rows = [{"id": j, "speaker": segs[j].speaker, "spoken_by": (who or {}).get(segs[j].speaker, ""),
                 "source": segs[j].text, "translation": segs[j].trans,
                 "review": b0 <= j < b0 + batch} for j in range(lo, hi)]
        prompt = f"""You are the senior editor who proofreads a {tgt_name} translation against its source.
{genre_guide}

{ctx_block}

For every row with "review": true, compare "translation" with "source" and fix ONLY real problems:
1. mistranslation, wrong meaning, reversed meaning, missing or added information;
2. a name/title/term that differs from the GLOSSARY or is inconsistent with other rows;
3. pronouns/forms of address that do not fit the character in "spoken_by" talking to their listener
   (e.g. a mother must say "mẹ" for herself and "con" to her child, never the reverse);
4. literal, stiff, machine-like phrasing that a native speaker would never say aloud;
5. a source word that is probably a speech-recognition error and was translated wrongly because of it
   (names/terms only - never flip who is speaking or the I/you perspective; parents often call themselves 妈/爸).
Rows with "review": false are context only. Do NOT rewrite lines that are already correct and natural.
The translator already used "spoken_by" for pronouns. Change a pronoun ONLY when the line plainly contradicts how
"spoken_by" refers to themselves/the listener. NEVER "reverse the perspective" because a line starts with 妈/爸/姐:
that is the parent/elder talking about THEMSELVES ("妈来跟你住" = "mẹ đến ở với con").
Keep corrected lines about as short as the original translation.
Return ONLY a JSON array of corrections [{{"id": <id>, "text": "<corrected translation>", "reason": "<very short, English>"}}];
return [] if nothing needs fixing.
{json.dumps(rows, ensure_ascii=False)}"""
        ck = os.path.join(workdir, "rv_" + hashlib.md5(prompt.encode()).hexdigest()[:12] + ".json") if workdir else None
        jobs.append((b0, prompt, ck))
    ctl.progress(0.82, "Gemini rà soát bản dịch")
    for (b0, _, _), data in zip(jobs, _parallel_json(gem, jobs, ctl, 0.1)):
        if isinstance(data, Exception):
            ctl.log(f"   ! rà soát đoạn {b0 + 1}-{min(n, b0 + batch)} lỗi ({str(data)[:90]}) -> giữ bản dịch gốc")
            continue
        data = _listify(data)
        for d in data:
            try:
                j, t_ = int(d["id"]), str(d["text"]).strip()
            except Exception:  # noqa
                continue
            if b0 <= j < min(n, b0 + batch) and t_ and t_ != segs[j].trans:
                why = _bad_pronoun_fix(segs[j].trans, t_, str(d.get("reason", "")), (who or {}).get(segs[j].speaker, ""))
                if why:
                    ctl.log(f"   bỏ qua sửa #{j + 1} ({why}): {t_[:50]}")
                    continue
                ctl.log(f"   sửa #{j + 1}: {segs[j].trans[:45]} -> {t_[:45]}  ({str(d.get('reason', ''))[:50]})")
                segs[j].trans = t_
                total_fix += 1
    ctl.log(f"[Dịch 2/3] rà soát xong, đã sửa {total_fix} câu")


def fit_lengths(gem, segs, tgt_name, cps, max_speed, ctx_block, ctl, workdir=None):
    """Chỉ những câu đọc không kịp khung thời gian (kể cả khi tăng tốc) mới bị yêu cầu rút gọn, giữ nguyên ý chính."""
    bad = []
    for i, s in enumerate(segs):
        gap = (segs[i + 1].start - s.end) if i + 1 < len(segs) else 1.0
        slot = (s.end - s.start) + min(max(0.0, gap), 0.35)
        limit = slot * cps * max(1.0, max_speed) * 0.95
        if len(s.trans) > limit + 3:
            bad.append({"id": i, "text": s.trans, "max_chars": int(limit), "source": s.text})
    if not bad:
        ctl.log("[Dịch 3/3] mọi câu đều vừa khung thời gian")
        return
    ctl.log(f"[Dịch 3/3] {len(bad)} câu quá dài so với khung thời gian -> rút gọn, giữ ý chính")
    for b0 in range(0, len(bad), 30):
        ctl.check()
        part = bad[b0:b0 + 30]
        prompt = f"""Shorten these {tgt_name} dubbing lines so each is at most "max_chars" characters.
Keep the full core meaning, names and tone, and keep the speaker's pronouns/forms of address exactly
(e.g. "mẹ"/"con" must stay as they are); drop only filler and repeated words; stay natural when spoken.
Use the source only to check the meaning. Keep glossary terms unchanged.
{ctx_block[:3500]}
Return ONLY a JSON array [{{"id": <id>, "text": "<shortened>"}}].
{json.dumps(part, ensure_ascii=False)}"""
        try:
            data = _listify(gem.gen_json(prompt, temperature=0.2))
        except (Cancelled, QuotaExhausted):
            raise
        except Exception as e:  # noqa
            ctl.log(f"   ! rút gọn lỗi ({str(e)[:90]}) -> giữ nguyên, app sẽ tăng tốc đọc")
            continue
        for d in data:
            try:
                j, t_ = int(d["id"]), str(d["text"]).strip()
            except Exception:  # noqa
                continue
            if t_ and 0 <= j < len(segs):
                segs[j].trans = t_


# --------------------------------------------------------------------------- giọng đọc
def assign_voices(segs, male, female):
    """Mỗi speaker 1 giọng riêng, chọn theo giới tính Gemini nhận ra."""
    cnt = defaultdict(Counter)
    for s in segs:
        cnt[s.speaker][s.gender] += 1
    pools = {"male": [male] + [v for v in VOICES_M if v != male],
             "female": [female] + [v for v in VOICES_F if v != female]}
    idx = {"male": 0, "female": 0}
    mp = {}
    for sp in sorted(cnt):
        g = cnt[sp].most_common(1)[0][0]
        mp[sp] = pools[g][idx[g] % len(pools[g])]
        idx[g] += 1
    return mp


def trim_silence(x, pad=0.04):
    if not len(x):
        return x
    nz = np.nonzero(np.abs(x) > 300)[0]
    if not len(nz):
        return x
    p = int(pad * SR)
    return x[max(0, nz[0] - p): nz[-1] + p]


def atempo(x, speed):
    out = run(["ffmpeg", "-v", "error", "-f", "s16le", "-ar", str(SR), "-ac", "1", "-i", "-",
               "-filter:a", f"atempo={speed:.4f}", "-f", "s16le", "-"], input=x.tobytes())
    return np.frombuffer(out, np.int16)


def fit_to_slot(x, slot, gap_after, max_speed):
    """Co câu đọc cho vừa khung thời gian của câu gốc, KHÔNG đổi chữ. Trả về (audio, đã_bị_cắt).
    1) đọc nhanh tối đa max_speed trong khung câu (+ tối đa 0.35s khoảng lặng sau);
    2) vẫn dài -> dùng hết khoảng lặng tới câu sau và cho nhanh thêm tối đa 20%;
    3) vẫn dài -> cắt đuôi (báo trong nhật ký)."""
    x = trim_silence(x)
    dur = len(x) / SR
    gap = max(0.0, gap_after)
    allow = slot + min(gap, 0.35)
    speed = 1.0
    if dur > allow:
        speed = dur / allow
        if speed > max_speed:
            wide = slot + gap + 0.2
            speed = min(max(dur / wide, max_speed), max_speed * 1.2)
    if speed > 1.02:
        x = atempo(x, speed)
    hard = int((slot + gap + 0.25) * SR)
    cut = False
    if len(x) > hard:
        x = x[:hard].copy()
        fade = min(len(x), int(0.04 * SR))
        x[-fade:] = (x[-fade:] * np.linspace(1, 0, fade)).astype(np.int16)
        cut = True
    return x, cut


def tts_prompt(text, emotion, lang_name):
    notes = f"Speak in {lang_name}, naturally, like a voice actor dubbing a film."
    if emotion:
        notes += f" Delivery: {emotion}."
    return ("Synthesize speech. Read ONLY the transcript, do not read these notes aloud.\n"
            f"### DIRECTOR'S NOTES\n{notes}\n#### TRANSCRIPT\n{text}")


def line_styles(segs, tgt_name, style_extra="", auto_rapid=True):
    """Cách đọc cuối cùng của từng câu = cảm xúc riêng + phong cách chung + 'speaking rapidly' nếu câu chật khung."""
    cps = next((c for _, name, c in TARGET_LANGS.values() if name == tgt_name), 15)
    out = []
    for i, s in enumerate(segs):
        gap = (segs[i + 1].start - s.end) if i + 1 < len(segs) else 1.0
        slot = (s.end - s.start) + min(max(0.0, gap), 0.35)
        parts = [(s.emotion or "").strip(), (style_extra or "").strip()]
        if auto_rapid and slot > 0 and len(strip_tags(s.trans)) / slot > cps * 1.05 \
                and "rapid" not in " ".join(parts).lower():
            parts.append("speaking rapidly")
        seen, keep = set(), []
        for p in parts:
            if p and p.lower() not in seen:
                seen.add(p.lower())
                keep.append(p)
        out.append(", ".join(keep))
    return out


def build_dub(gem, segs, voice_map, tgt_name, total, max_speed, orig_src, orig_vol,
              workdir, threads, out_wav, ctl, style_extra="", auto_rapid=True, orig_gap_vol=1.0, offset=0.0):
    """orig_vol: tiếng gốc lúc đang có lời lồng; orig_gap_vol: tiếng gốc ở đoạn không có lời lồng (tự giảm/tăng mượt);
    offset: dời toàn bộ giọng lồng (giây, + là muộn hơn)."""
    styles = line_styles(segs, tgt_name, style_extra, auto_rapid)
    cache = os.path.join(workdir, "tts_cache")
    os.makedirs(cache, exist_ok=True)
    abort = threading.Event()
    failed = []

    def cache_path(i):
        s = segs[i]
        key = hashlib.md5(f"{gem.tts_model}|{voice_map[s.speaker]}|{styles[i]}|{s.trans}".encode()).hexdigest()
        return os.path.join(cache, key + ".pcm")

    def one(i):
        if abort.is_set():
            raise Cancelled()
        fp = cache_path(i)
        if os.path.exists(fp):
            return i, np.fromfile(fp, np.int16)
        ctl.check()
        s = segs[i]
        try:
            raw = gem.tts(s.trans, voice_map[s.speaker], styles[i], tgt_name)
        except (Cancelled, QuotaExhausted):
            raise
        except Exception as e:  # noqa
            failed.append(i + 1)
            ctl.log(f"   ! câu #{i + 1} đọc lỗi ({str(e)[:100]}) -> để trống, chạy lại bước 2 sẽ thử lại câu này")
            return i, np.zeros(0, np.int16)
        tmp = fp + ".part"                      # ghi tạm rồi đổi tên: không bao giờ có file cache dở dang
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, fp)
        return i, np.frombuffer(raw, np.int16)

    pcm = {}
    ex = ThreadPoolExecutor(max_workers=max(1, threads))
    try:
        futs = [ex.submit(one, i) for i in range(len(segs))]
        try:
            for k, fut in enumerate(as_completed(futs), 1):
                i, x = fut.result()
                pcm[i] = x
                ctl.progress(0.05 + 0.6 * k / len(segs), f"Đọc câu {k}/{len(segs)}")
                vn = str(voice_map[segs[i].speaker])
                vn = "clone " + segs[i].speaker if vn.startswith(CLONE + ":") else vn
                ctl.log(f"[TTS] {k}/{len(segs)}  (#{i + 1}) {vn}: {segs[i].trans[:50]}")
        except QuotaExhausted as e:
            abort.set()
            for f in futs:
                f.cancel()
            done = sum(os.path.exists(cache_path(i)) for i in range(len(segs)))
            raise QuotaExhausted(
                f"{e}\nĐã lưu {done}/{len(segs)} câu. Bấm chạy lại bước 2 (sau khi hết hạn mức, đổi API key, "
                f"bật thanh toán hoặc bật giọng dự phòng Edge) sẽ làm tiếp từ chỗ đang dở, không đọc lại câu đã xong.",
                e.retry_after) from None
        except BaseException:
            abort.set()
            for f in futs:
                f.cancel()
            raise
    finally:
        ex.shutdown(wait=False, cancel_futures=True)     # bấm Dừng: không đợi các câu đang đọc dở

    if failed and len(failed) >= max(1, len(segs) // 4):
        raise RuntimeError(
            f"Giọng đọc lỗi {len(failed)}/{len(segs)} câu nên KHÔNG xuất video (sẽ bị câm/thiếu tiếng). "
            "Xem dòng lỗi '!' ở trên, sửa nguyên nhân rồi bấm lại bước 2 (câu đã đọc xong được giữ).")
    if failed:
        ctl.log(f"⚠ {len(failed)} câu chưa có tiếng (#{', #'.join(map(str, sorted(failed)))}). Bấm chạy lại bước 2 để đọc bù, các câu đã xong được giữ nguyên.")
    timeline = np.zeros(int((total + 1) * SR), dtype=np.float32)
    FR = 240                                             # khung 10 ms cho đường giảm âm tiếng gốc
    duck = np.zeros(len(timeline) // FR + 1, bool)
    for i, s in enumerate(segs):
        gap = (segs[i + 1].start - s.end) if i + 1 < len(segs) else 1.0
        x, cut = fit_to_slot(pcm[i], s.end - s.start, max(0.0, gap), max_speed)
        if cut:
            ctl.log(f"   ! câu #{i + 1} quá dài, đọc nhanh hết mức vẫn không kịp nên bị cắt đuôi - sửa ngắn câu này "
                    "hoặc tăng 'Tăng tốc giọng tối đa' rồi chạy lại bước 2")
        a = max(0, int((s.start + offset) * SR))
        seg_f = x.astype(np.float32) / 32768.0
        b = min(len(timeline), a + len(seg_f))
        s.dub_start, s.dub_end = -1.0, -1.0
        if b > a:
            timeline[a:b] += seg_f[:b - a]
            s.dub_start, s.dub_end = a / SR, b / SR
            duck[max(0, (a - int(0.12 * SR)) // FR):(b + int(0.20 * SR)) // FR + 1] = True
        ctl.progress(0.65 + 0.15 * (i + 1) / len(segs), "Căn thời gian")
    if orig_vol > 0 or orig_gap_vol > 0:
        env = np.where(duck, orig_vol, orig_gap_vol).astype(np.float32)
        k = 15                                           # chuyển mức mượt trong ~150 ms
        env = np.convolve(np.pad(env, (k // 2, k - k // 2 - 1), mode="edge"), np.ones(k) / k, mode="valid")
        o = decode_pcm(orig_src, SR).astype(np.float32) / 32768.0
        m = min(len(o), len(timeline)) // FR * FR
        o = o[:m].reshape(-1, FR) * env[:m // FR, None]
        timeline[:m] += o.reshape(-1)
    out = (np.clip(timeline, -1, 1) * 32767).astype(np.int16)
    with wave.open(out_wav, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(out.tobytes())
    return out_wav


# --------------------------------------------------------------------------- phụ đề + video
def _ass_time(t):
    cs = int(round(t * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _ass_color(hexc):
    h = hexc.lstrip("#")
    return f"&H00{h[4:6]}{h[2:4]}{h[0:2]}".upper().replace("&H", "&H")


def _ass_c(hexc):
    h = (hexc or "#FFFFFF").lstrip("#")
    return f"&H{h[4:6]}{h[2:4]}{h[0:2]}&".upper()


def _is_cjk(ch):
    return ord(ch) >= 0x2E80


def _text_width(t, size):
    """Ước lượng bề rộng chữ: chữ Hán/Nhật/Hàn ~1 em, chữ Latin ~0.52 em."""
    return sum(1.0 if _is_cjk(c) else 0.52 for c in t) * size


def fit_font(t, size, w):
    """Cỡ chữ để câu vừa 1 dòng trong bề rộng w (co tối đa còn 68%)."""
    est = _text_width(t, size)
    return max(int(size * 0.68), int(size * w * 0.96 / est)) if est > w * 0.96 else size


CJK_FONT = "Microsoft YaHei" if os.name == "nt" else ("PingFang SC" if sys.platform == "darwin" else "Noto Sans CJK SC")


def sub_text(s):
    """Chữ phụ đề của 1 câu: bản dịch đủ nghĩa (nếu có) hoặc lời lồng tiếng, luôn bỏ tag <sigh>..."""
    return strip_tags(s.trans or s.text)


def _clean_ass(t):
    return (t or "").replace("{", "(").replace("}", ")").replace("\n", " ").replace("\\", "/").strip()


_FONT_FILE_CACHE = {}


def find_font_file(name, bold=True):
    """Đường dẫn file font (ưu tiên bản đậm, vì phụ đề dùng chữ đậm) để đo bề rộng chữ giống libass."""
    key = (name, bold)
    if key in _FONT_FILE_CACHE:
        return _FONT_FILE_CACHE[key]
    n = (name or "Arial").strip()
    variants = ([f"{n} Bold", f"{n}bd", f"{n.lower()}bd", f"{n}-Bold", f"{n.replace(' ', '')}-Bold"] if bold else []) + \
        [n, n.lower(), n.replace(" ", "")]
    dirs = [os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "Windows", "Fonts"),
            "/System/Library/Fonts/Supplemental", "/System/Library/Fonts", "/Library/Fonts",
            os.path.expanduser("~/Library/Fonts"), "/usr/share/fonts/truetype/msttcorefonts", "/usr/share/fonts/truetype/dejavu"]
    found = None
    for v in variants:
        for d in dirs:
            for ext in (".ttf", ".TTF", ".otf", ".ttc"):
                p = os.path.join(d, v + ext)
                if os.path.exists(p):
                    found = p
                    break
            if found:
                break
        if found:
            break
    _FONT_FILE_CACHE[key] = found
    return found


_MEASURE_CACHE = {}


def text_px_width(t, font, size):
    """Bề rộng (px) libass vẽ câu t với cỡ chữ size. libass đặt (ascent+descent) của font = size,
    nên đo bằng PIL rồi quy đổi theo tỉ lệ đó (đã đối chiếu với ffmpeg/libass: sai lệch ~1%)."""
    path = find_font_file(font)
    if not path:
        return _text_width(t, size)
    f = _MEASURE_CACHE.get(path)
    if f is None:
        from PIL import ImageFont
        f = _MEASURE_CACHE[path] = ImageFont.truetype(path, 1000)
    asc, desc = f.getmetrics()
    k = size / float(asc + desc)
    latin = "".join(c for c in t if not _is_cjk(c))
    return f.getlength(latin) * k + sum(1 for c in t if _is_cjk(c)) * size


def layout_sub(t, font, size, w):
    """Cỡ chữ + chia dòng để câu vừa bề rộng w: co chữ tối đa còn 68%, vẫn dài thì xuống 2 dòng."""
    limit = w * 0.96
    width = text_px_width(t, font, size)
    if width <= limit:
        return size, [t]
    fs = max(int(size * 0.68), int(size * limit / width))
    if text_px_width(t, font, fs) <= limit:
        return fs, [t]
    words = t.split(" ")
    if len(words) < 2:
        return fs, [t]
    best = min(range(1, len(words)), key=lambda k: abs(len(" ".join(words[:k])) - len(" ".join(words[k:]))))
    lines = [" ".join(words[:best]), " ".join(words[best:])]
    fs2 = max(int(size * 0.68), min(size, int(size * limit / max(text_px_width(x, font, size) for x in lines))))
    return fs2, lines


def sub_times(segs):
    """Thời gian hiện phụ đề: theo lúc giọng lồng thực sự bắt đầu/kết thúc (nếu đã lồng tiếng), ẩn ngay khi
    đọc xong câu; không chồng lên câu sau."""
    out = []
    for s in segs:
        if s.dub_end > s.dub_start >= 0:
            out.append([s.dub_start, max(s.dub_end, s.dub_start + 0.3)])
        else:
            out.append([s.start, s.end])
    for a, b in zip(out, out[1:]):
        if a[1] > b[0] - 0.02:
            a[1] = max(a[0] + 0.2, b[0] - 0.02)
    return out


def make_ass(segs, W, H, region, font, size_pct, color, out_path, style="box", box_opacity=0.8,
             bilingual=False, border_color="#FFFFFF", border_px=2.0):
    """style="box": chữ trên hộp nền đen (độ đậm box_opacity) có viền border_color dày border_px (theo video 1080p);
    style="outline": chữ viền đen. bilingual: giữ phụ đề cũ (region = vị trí của nó), phụ đề dịch đặt ngay PHÍA TRÊN."""
    x, y, w, h = region
    size = max(8, int(H * size_pct / 100))
    cx, cy = x + w // 2, y + h // 2
    head = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 2",
            "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
            "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,"
            "Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,"
            "MarginV,Encoding"]
    if style == "box":
        head += [f"Style: Default,{font},{size},{_ass_color(color)},&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,"
                 f"0,0,1,0,0,5,0,0,0,1",
                 "Style: Box,Arial,20,&H00000000,&H000000FF,&H00FFFFFF,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1"]
    else:
        head.append(f"Style: Default,{font},{size},{_ass_color(color)},&H000000FF,&H00000000,&H64000000,-1,0,0,0,100,"
                    f"100,0,0,1,{max(2, round(size / 9))},{max(1, round(size / 24))},5,0,0,0,1")
    lines = head + ["", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text"]
    pad = max(3, round(size / 5))
    bw = max(1, round(float(border_px) * H / 1080)) if float(border_px) > 0 else 0
    alpha = max(0, min(255, int(round((1 - float(box_opacity)) * 255))))
    gap = max(4, round(size * 0.25))
    for s, (t0, t1) in zip(segs, sub_times(segs)):
        t = _clean_ass(sub_text(s))
        if not t:
            continue
        fs, rows = layout_sub(t, font, size, w)
        text = "\\N".join(rows)
        when = f"{_ass_time(t0)},{_ass_time(t1)}"
        if style == "box":
            bx_w = int(max(text_px_width(r, font, fs) for r in rows) + 2 * pad)
            bx_h = int(len(rows) * fs + 2 * pad)
            if bilingual:                         # mép dưới (kể cả viền) nằm ngay trên phụ đề cũ
                y0 = max(bw, y - gap - bw - bx_h)
            else:
                y0 = int(cy - bx_h / 2)
            x0 = int(cx - bx_w / 2)
            border = f"\\bord{bw}\\3c{_ass_c(border_color)}\\3a&H00&" if bw else "\\bord0"
            lines.append(f"Dialogue: 0,{when},Box,,0,0,0,,{{\\an7\\pos({x0},{y0})\\p1{border}\\shad0"
                         f"\\1c&H000000&\\1a&H{alpha:02X}&}}m 0 0 l {bx_w} 0 {bx_w} {bx_h} 0 {bx_h}{{\\p0}}")
            lines.append(f"Dialogue: 1,{when},Default,,0,0,0,,{{\\an5\\pos({cx},{y0 + bx_h // 2})\\fs{fs}}}{text}")
        elif bilingual:
            lines.append(f"Dialogue: 0,{when},Default,,0,0,0,,{{\\an2\\pos({cx},{max(fs, y - gap)})\\fs{fs}}}{text}")
        else:
            lines.append(f"Dialogue: 0,{when},Default,,0,0,0,,{{\\an5\\pos({cx},{cy})\\fs{fs}}}{text}")
    with open(out_path, "w", encoding="utf-8-sig") as f:
        f.write("\n".join(lines) + "\n")


def write_srt(segs, path):
    def ts(t):
        ms = int(round(t * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    with open(path, "w", encoding="utf-8") as f:
        for i, (s, (t0, t1)) in enumerate(zip(segs, sub_times(segs)), 1):
            f.write(f"{i}\n{ts(t0)} --> {ts(t1)}\n{sub_text(s)}\n\n")


def _even_box(r, W, H):
    x, y, w, h = [int(v) for v in r]
    x, y = max(0, x // 2 * 2), max(0, y // 2 * 2)
    w, h = min(W - x, w) // 2 * 2, min(H - y, h) // 2 * 2
    return x, y, max(2, w), max(2, h)


def render_video(src, out, info, workdir, ctl, *, blur_regions, sub_region, ass_name,
                 do_blur, do_sub, dub_wav=None, blur_sigma=25, cover=0.35, orig_vol=1.0):
    """orig_vol: hệ số âm lượng tiếng gốc khi KHÔNG lồng tiếng (khi lồng tiếng thì đã trộn sẵn trong dub_wav)."""
    W, H = info["w"], info["h"]
    chain, cur = [], "[0:v]"
    if do_blur:
        for i, r in enumerate(blur_regions):
            x, y, w, h = _even_box(r, W, H)
            chain += [f"{cur}split[m{i}][b{i}]",
                      f"[b{i}]crop={w}:{h}:{x}:{y},gblur=sigma={blur_sigma}[bl{i}]",
                      f"[m{i}][bl{i}]overlay={x}:{y}[v{i}]"]
            cur = f"[v{i}]"
        if cover > 0 and sub_region:
            x, y, w, h = _even_box(sub_region, W, H)
            chain.append(f"{cur}drawbox={x}:{y}:{w}:{h}:color=black@{cover}:t=fill[vc]")
            cur = "[vc]"
    chain.append(f"{cur}ass={ass_name}[vout]" if do_sub else f"{cur}null[vout]")  # ass_name là đường dẫn tương đối trong workdir
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", src]
    if dub_wav:
        cmd += ["-i", dub_wav]
    cmd += ["-filter_complex", ";".join(chain), "-map", "[vout]"]
    if dub_wav:
        cmd += ["-map", "1:a"]
    else:
        cmd += ["-map", "0:a?"]
        if abs(float(orig_vol) - 1.0) > 1e-3:
            cmd += ["-af", f"volume={max(0.0, float(orig_vol)):.3f}"]
    cmd += ["-c:v", "libx264", "-crf", "20", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-shortest", out]
    ctl.log("[Xuất] ffmpeg đang ghép video...")
    try:
        run(cmd, cwd=workdir)
    except RuntimeError:
        if "-af" not in cmd:
            raise
        i = cmd.index("-af")                      # video không có tiếng -> bỏ bộ lọc âm lượng rồi chạy lại
        run(cmd[:i] + cmd[i + 2:], cwd=workdir)
    return out


# --------------------------------------------------------------------------- tự dò vùng sub (Gemini nhìn hình)
def detect_sub_box(gem, src, info, workdir):
    t = gem.types
    parts = []
    for k, frac in enumerate((0.15, 0.4, 0.65, 0.85)):
        p = grab_frame(src, info["dur"] * frac, os.path.join(workdir, f"det_{k}.png"))
        with open(p, "rb") as f:
            parts.append(t.Part.from_bytes(data=f.read(), mime_type="image/png"))
    parts.append("These are frames from one video. Return the single bounding box that covers where the "
                 "burned-in SUBTITLE text appears across the frames (ignore watermarks, logos, channel names). "
                 'JSON only: {"box_2d": [ymin, xmin, ymax, xmax]} with coordinates normalized to 0-1000, '
                 'or {"box_2d": null} if there are no burned-in subtitles.')
    d = gem.gen_json(parts, temperature=0.0)
    if isinstance(d, list):
        d = d[0]
    b = d.get("box_2d")
    if not b:
        return None
    y0, x0, y1, x1 = [float(v) / 1000 for v in b]
    padx, pady = 0.02, 0.01
    x0, x1 = max(0, x0 - padx), min(1, x1 + padx)
    y0, y1 = max(0, y0 - pady), min(1, y1 + pady)
    W, H = info["w"], info["h"]
    return int(x0 * W), int(y0 * H), int((x1 - x0) * W), int((y1 - y0) * H)
