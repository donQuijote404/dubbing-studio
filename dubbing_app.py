"""
Dubbing Studio - làm mờ sub cứng, chèn sub mới, lồng tiếng bằng Gemini.
Chạy:  python dubbing_app.py
"""
import os
import sys
import json
import re
import queue
import tempfile
import threading
import traceback
import subprocess
import wave
from collections import Counter

import customtkinter as ctk
import tkinter as tk
from tkinter import filedialog, messagebox, colorchooser
from PIL import Image, ImageTk, ImageDraw, ImageFilter, ImageFont, ImageColor

import dubbing_core as core

if tk.TkVersion >= 9 and sys.version_info < (3, 12):
    # Python 3.10/3.11 + Tk 9 (vd Python của uv trên macOS): Menu.delete trên menu rỗng ném TclError
    # -> CTkOptionMenu không tạo được. Bỏ qua lỗi vô hại này.
    _menu_delete = tk.Menu.delete

    def _safe_menu_delete(self, index1, index2=None):
        try:
            _menu_delete(self, index1, index2)
        except tk.TclError:
            pass
    tk.Menu.delete = _safe_menu_delete

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
CW, CH = 640, 360  # kích thước khung xem trước tối đa (tự co theo cửa sổ)
TOOLS_W = 230      # bề rộng cột công cụ cạnh khung xem trước

TAB_TR, TAB_VOICE, TAB_SUB, TAB_API = "Dịch", "Giọng đọc", "Phụ đề", "API"
BT_SEGS, BT_LOG = "Danh sách câu", "Nhật ký"
VOICE_ONE, VOICE_MULTI = "Một giọng cho tất cả", "Mỗi nhân vật một giọng"
SUB_BOX, SUB_OUTLINE = "Nền đen", "Viền chữ"
DRAW_SUB, DRAW_EXTRA = "sub", "extra"
MODES = ["Nghe giọng nói (audio)", "Đọc sub cứng trên hình (video)"]

MUTED = ("gray40", "gray62")
WARN = ("#b45309", "#f59e0b")
ORANGE, RED = "#ff9800", "#ff3b3b"
GREEN, GREEN_H = "#16a34a", "#15803d"
DANGER, DANGER_H = "#dc2626", "#b91c1c"

VOICE_LABELS = {**{x: f"{x} · nữ" for x in core.VOICES_F}, **{x: f"{x} · nam" for x in core.VOICES_M}}
ENGINE_GEMINI, ENGINE_EDGE, ENGINE_MIX = "Chỉ Gemini", "Chỉ Edge (miễn phí)", "Gemini, hết hạn mức thì dùng Edge"
ENGINE_VIENEU = "Giọng tự nhiên / clone giọng gốc (VieNeu)"
ENGINES = [ENGINE_GEMINI, ENGINE_EDGE, ENGINE_MIX, ENGINE_VIENEU]
LOCAL_ENGINES = (ENGINE_EDGE, ENGINE_VIENEU)      # không cần API key để nghe thử
CLONE_LABEL = "🎭 Clone giọng gốc"
DEFAULT_TTS = "gemini-3.8-flash-lite-tts"
STYLE_PRESETS = {               # phong cách chung (cụm tiếng Anh ngắn cho speech_metadata.style)
    "Không thêm (khuyến nghị)": "",
    "Thuyết minh / kể chuyện": "calm storytelling",
    "Review phim sôi nổi": "energetic, upbeat",
    "Kịch tính, căng thẳng": "dramatic, intense",
    "Nhẹ nhàng, ấm áp": "warm, gentle",
    "Tự nhiên, thân mật": "casual, friendly",
}
SAMPLES = {"vi": "Xin chào, đây là giọng đọc thử cho video của bạn.",
           "en": "Hello, this is a voice sample for your video."}
ASS_FONT_EM = 0.89   # cỡ chữ ASS ~ chiều cao dòng; quy ra cỡ em của PIL để xem trước gần đúng


def mmss(t):
    return f"{int(t // 60):02d}:{t % 60:05.2f}"


def pct(x):
    return f"{float(x) * 100:.0f}%"


_FONTS = {}


def load_font(name, px):
    """Tìm font theo tên cho khung xem trước (Windows / macOS / Linux), không có thì dùng font mặc định."""
    px = max(6, int(px))
    key = (name, px)
    if key in _FONTS:
        return _FONTS[key]
    names = [name, name + ".ttf", name.lower() + ".ttf", name.replace(" ", "") + ".ttf"]
    dirs = [os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"), "/Library/Fonts",
            "/System/Library/Fonts/Supplemental", "/System/Library/Fonts",
            os.path.expanduser("~/Library/Fonts"), "/usr/share/fonts/truetype/dejavu"]
    cands = names + [os.path.join(d, n) for d in dirs for n in names] + \
        ["arial.ttf", "/System/Library/Fonts/Supplemental/Arial.ttf", "DejaVuSans.ttf"]
    font = None
    bold = core.find_font_file(name)          # phụ đề dùng chữ đậm -> xem trước bằng bản đậm nếu có
    cands = ([bold] if bold else []) + cands
    for c in cands:
        try:
            font = ImageFont.truetype(c, px)
            break
        except Exception:  # noqa
            continue
    if font is None:
        try:
            font = ImageFont.load_default(px)
        except TypeError:
            font = ImageFont.load_default()
    if len(_FONTS) > 300:
        _FONTS.clear()
    _FONTS[key] = font
    return font


def load_cjk_font(px):
    """Font chữ Hán cho khung xem trước (Windows: YaHei, macOS: PingFang/Hiragino/STHeiti, Linux: Noto CJK)."""
    px = max(6, int(px))
    key = ("__cjk__", px)
    if key in _FONTS:
        return _FONTS[key]
    windir = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    for c in (os.path.join(windir, "msyh.ttc"), "msyh.ttc", os.path.join(windir, "simhei.ttf"),
              "/System/Library/Fonts/PingFang.ttc", "/System/Library/Fonts/Hiragino Sans GB.ttc",
              "/System/Library/Fonts/STHeiti Medium.ttc", "/System/Library/Fonts/STHeiti Light.ttc",
              "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "NotoSansCJK-Regular.ttc"):
        try:
            _FONTS[key] = ImageFont.truetype(c, px)
            return _FONTS[key]
        except Exception:  # noqa
            continue
    return load_font("Arial", px)


def play_file(p):
    if os.name == "nt":
        import winsound
        winsound.PlaySound(p, winsound.SND_FILENAME)
    elif sys.platform == "darwin":
        subprocess.Popen(["afplay", p])
    else:
        subprocess.Popen(["xdg-open", p])


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        self.title("Dubbing Studio — Dịch · Phụ đề · Lồng tiếng")
        self.geometry("1400x900")
        self.minsize(1220, 780)

        self.f_h1 = ctk.CTkFont(size=20, weight="bold")
        self.f_h2 = ctk.CTkFont(size=14, weight="bold")
        self.f_bold = ctk.CTkFont(weight="bold")
        self.f_small = ctk.CTkFont(size=12)

        self.q = queue.Queue()
        self.ctl = None
        self.video = None
        self.info = None
        self.workdir = None
        self.frame_img = None       # khung hình gốc (kích thước video)
        self.base_small = None      # khung hình đã thu nhỏ vừa canvas
        self.tkimg = None
        self.scale = 1.0
        self.ox = self.oy = 0
        self.cw, self.ch = CW, CH
        self.sub_region = None      # (x, y, w, h) theo pixel video - nơi chèn sub mới
        self.extra_regions = []     # các vùng làm mờ thêm (watermark...)
        self.draft = None
        self.drag0 = None
        self.segs = []
        self.entries = []
        self.voice_map = {}         # speaker -> giọng (chế độ mỗi nhân vật một giọng)
        self.last_out = None
        self._save_job = None
        self._pv_job = None
        self._shown_voice_card = None
        self._value_updaters = []
        self._voice_menus = []      # (menu, giới tính, hàm lấy giọng) - làm mới nhãn khi đổi bộ đọc/ngôn ngữ

        self.show_fx = tk.BooleanVar(value=True)
        self.draw_mode = tk.StringVar(value=DRAW_SUB)
        self.show_key = tk.BooleanVar(value=False)

        self._make_vars()
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)
        self._build_header()
        self._build_settings()
        self._build_workspace()
        self._load_cfg()
        for k, var in self.vars.items():          # tự lưu mỗi khi đổi bất kỳ ô nào (kể cả API key)
            var.trace_add("write", lambda *_, k=k: self._on_var(k))
        self._update_hints()
        self.redraw()
        self.after(800, self._warm_vieneu)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll)

    # ------------------------------------------------------------------ biến cấu hình
    def _make_vars(self):
        self.vars = {
            "api_key": tk.StringVar(), "text_model": tk.StringVar(value="gemini-3.5-flash-lite"),
            "tts_model": tk.StringVar(value="gemini-3.8-flash-lite-tts"),
            "tts_fallback": tk.StringVar(value="gemini-3.1-flash-tts-preview, gemini-2.5-flash-preview-tts"),
            "tts_edge": tk.BooleanVar(value=True),          # cũ, chỉ để đọc config cũ -> tts_engine
            "tts_engine": tk.StringVar(value=ENGINE_GEMINI),
            "src_lang": tk.StringVar(value=core.SOURCE_LANGS[0]),
            "tgt_lang": tk.StringVar(value="Tiếng Việt"),
            "mode": tk.StringVar(value=MODES[0]),
            "genre": tk.StringVar(value=list(core.GENRES)[0]), "careful": tk.BooleanVar(value=True),
            "shorten": tk.BooleanVar(value=False),
            "context": tk.StringVar(value=""),
            "do_blur": tk.BooleanVar(value=True), "do_sub": tk.BooleanVar(value=True),
            "do_dub": tk.BooleanVar(value=True),
            "voice_mode": tk.StringVar(value=VOICE_ONE), "single_voice": tk.StringVar(value="Charon"),
            "male": tk.StringVar(value="Charon"), "female": tk.StringVar(value="Kore"),
            "expressive": tk.BooleanVar(value=True), "voice_style": tk.StringVar(value=""),
            "auto_rapid": tk.BooleanVar(value=True),
            "max_speed": tk.DoubleVar(value=1.4), "orig_vol": tk.DoubleVar(value=0.3),
            "orig_gap_vol": tk.DoubleVar(value=1.0), "dub_offset": tk.DoubleVar(value=0.0),
            "threads": tk.IntVar(value=2),
            "blur": tk.DoubleVar(value=25), "cover": tk.DoubleVar(value=0.28),
            "sub_style": tk.StringVar(value=SUB_BOX), "box_opacity": tk.DoubleVar(value=0.8),
            "box_border": tk.DoubleVar(value=2.0), "border_color": tk.StringVar(value="#FFFFFF"),
            "font": tk.StringVar(value="Arial"), "size": tk.DoubleVar(value=5.5),
            "color": tk.StringVar(value="#FFFFFF"),
            "bilingual": tk.BooleanVar(value=False),
        }

    # ------------------------------------------------------------------ khối giao diện dùng chung
    def _section(self, parent, title, hint=None, pack=True):
        card = ctk.CTkFrame(parent, corner_radius=10)
        if pack:
            card.pack(fill="x", pady=(0, 10))
        ctk.CTkLabel(card, text=title, font=self.f_h2, anchor="w").pack(fill="x", padx=12, pady=(10, 0))
        if hint:
            ctk.CTkLabel(card, text=hint, font=self.f_small, text_color=MUTED, anchor="w",
                         justify="left", wraplength=330).pack(fill="x", padx=12)
        body = ctk.CTkFrame(card, fg_color="transparent")
        body.pack(fill="x", padx=12, pady=(6, 12))
        body.grid_columnconfigure(1, weight=1)
        return (card, body) if not pack else body

    def _row(self, body, label, widget):
        r = body.grid_size()[1]
        ctk.CTkLabel(body, text=label, anchor="w", width=112).grid(row=r, column=0, sticky="w", pady=3)
        widget.grid(row=r, column=1, sticky="ew", pady=3)
        return widget

    def _full(self, body, widget, pady=3, padx=0):
        widget.grid(row=body.grid_size()[1], column=0, columnspan=2, sticky="ew", pady=pady, padx=padx)
        return widget

    def _hint(self, body, text, padx=0):
        return self._full(body, ctk.CTkLabel(body, text=text, font=self.f_small, text_color=MUTED, anchor="w",
                                             justify="left", wraplength=300), pady=(0, 2), padx=padx)

    def _slider(self, body, label, var, lo, hi, fmt, steps=None):
        r = body.grid_size()[1]
        ctk.CTkLabel(body, text=label, anchor="w").grid(row=r, column=0, sticky="w", pady=(6, 0))
        val = ctk.CTkLabel(body, text="", anchor="e", font=self.f_bold)
        val.grid(row=r, column=1, sticky="e", pady=(6, 0))
        s = ctk.CTkSlider(body, from_=lo, to=hi, variable=var, number_of_steps=steps)
        s.grid(row=r + 1, column=0, columnspan=2, sticky="ew", pady=(2, 4))

        def upd(*_):
            try:
                val.configure(text=fmt(var.get()))
            except (tk.TclError, ValueError):
                pass
        var.trace_add("write", upd)
        upd()
        return s

    # ---- giọng: nhãn hiển thị theo bộ đọc (Gemini: tên giọng; Edge: giọng Edge thật + cao độ)
    def _is_edge(self):
        return self.vars["tts_engine"].get() == ENGINE_EDGE

    def _voice_label(self, voice):
        if not voice:
            return ""
        eng = self.vars["tts_engine"].get()
        if voice == core.CLONE:
            return CLONE_LABEL if eng == ENGINE_VIENEU else "🎭 Clone (chỉ VieNeu)"
        if eng == ENGINE_VIENEU:
            name, desc = core.vieneu_preset_for(voice)
            return f"{'♀' if voice in core.VOICES_F else '♂'} {name} · {desc.split(' · ')[0]}"
        if not self._is_edge():
            return VOICE_LABELS.get(voice, voice)
        lang = core.TARGET_LANGS.get(self.vars["tgt_lang"].get(), ("", "English", 0))[1]
        f, m = core.EDGE_VOICES.get(lang, core.EDGE_VOICES["English"])
        fem = voice in core.VOICES_F
        pool = core.VOICES_F if fem else core.VOICES_M
        k = pool.index(voice) if voice in pool else 0
        p = core.EDGE_PITCH[k % len(core.EDGE_PITCH)]
        name = (f if fem else m).split("-")[-1].replace("Neural", "")
        tone = "chuẩn" if p == 0 else (f"trầm {p}Hz" if p < 0 else f"cao +{p}Hz")
        return f"{'♀' if fem else '♂'} {name} · {tone}"

    def _voice_options(self, gender=None):
        voices = core.VOICES_F if gender == "female" else core.VOICES_M if gender == "male" \
            else core.VOICES_F + core.VOICES_M
        if gender is None and self.vars["tts_engine"].get() == ENGINE_VIENEU:
            voices = [core.CLONE] + list(voices)
        labels = [self._voice_label(x) for x in voices]
        return labels, dict(zip(labels, voices))

    def _voice_menu(self, parent, gender, get_voice, set_voice, width=140):
        def pick(lb):
            set_voice(self._voice_options(gender)[1][lb])
        om = ctk.CTkOptionMenu(parent, values=self._voice_options(gender)[0], width=width, command=pick,
                               dynamic_resizing=False)
        om.set(self._voice_label(get_voice()))
        self._voice_menus.append((om, gender, get_voice))
        return om

    def _voice_pick(self, parent, gender, get_voice, set_voice):
        f = ctk.CTkFrame(parent, fg_color="transparent")
        self._voice_menu(f, gender, get_voice, set_voice).pack(side="left", fill="x", expand=True)
        ctk.CTkButton(f, text="▶", width=34, command=lambda: self.preview_voice(get_voice())).pack(side="left", padx=(6, 0))
        return f

    def _refresh_voice_menus(self):
        alive = []
        for om, gender, get_voice in self._voice_menus:
            try:
                if not om.winfo_exists():
                    continue
                om.configure(values=self._voice_options(gender)[0])
                om.set(self._voice_label(get_voice()))
                alive.append((om, gender, get_voice))
            except tk.TclError:
                pass
        self._voice_menus = alive
        self._fill_speakers()
        if self.vars["tts_engine"].get() != ENGINE_VIENEU and self.vars["single_voice"].get() == core.CLONE:
            self.vars["single_voice"].set("Charon")
            self.om_single.set(self._voice_label("Charon"))

    # ------------------------------------------------------------------ thanh tiêu đề
    def _build_header(self):
        hdr = ctk.CTkFrame(self, corner_radius=0, height=62)
        hdr.grid(row=0, column=0, columnspan=2, sticky="ew")
        ctk.CTkLabel(hdr, text="🎬  Dubbing Studio", font=self.f_h1).pack(side="left", padx=(18, 10), pady=12)
        ctk.CTkLabel(hdr, text="Dịch  ·  Phụ đề  ·  Lồng tiếng video bằng Gemini", text_color=MUTED).pack(side="left")
        ctk.CTkButton(hdr, text="📁  Chọn video...", width=150, height=36, font=self.f_bold,
                      command=self.pick_video).pack(side="right", padx=(8, 18))
        self.lbl_video = ctk.CTkLabel(hdr, text="Chưa chọn video", text_color=MUTED, anchor="e")
        self.lbl_video.pack(side="right", padx=8)
        self.lbl_keywarn = ctk.CTkLabel(hdr, text="", text_color=WARN, cursor="hand2", font=self.f_bold)
        self.lbl_keywarn.pack(side="right", padx=8)
        self.lbl_keywarn.bind("<Button-1>", lambda e: self.tabs.set(TAB_API))

    # ------------------------------------------------------------------ cột cài đặt (trái)
    def _build_settings(self):
        v = self.vars
        self.tabs = ctk.CTkTabview(self, width=410, corner_radius=12)
        self.tabs.grid(row=1, column=0, sticky="ns", padx=(12, 6), pady=(6, 12))
        pages = {}
        for name in (TAB_TR, TAB_VOICE, TAB_SUB, TAB_API):
            self.tabs.add(name)
            pg = ctk.CTkScrollableFrame(self.tabs.tab(name), fg_color="transparent", width=370)
            pg.pack(fill="both", expand=True)
            pages[name] = pg

        # ---- Dịch
        pg = pages[TAB_TR]
        b = self._section(pg, "Ngôn ngữ")
        self._row(b, "Ngôn ngữ gốc", ctk.CTkOptionMenu(b, variable=v["src_lang"], values=core.SOURCE_LANGS))
        self._row(b, "Dịch sang", ctk.CTkOptionMenu(b, variable=v["tgt_lang"], values=list(core.TARGET_LANGS)))
        b = self._section(pg, "Lấy lời thoại từ",
                          "• Nghe giọng nói: video có người nói.\n• Đọc sub cứng: video đã có chữ in sẵn trên hình.")
        self._full(b, ctk.CTkOptionMenu(b, variable=v["mode"], values=MODES))
        b = self._section(pg, "Chất lượng dịch")
        self._row(b, "Thể loại", ctk.CTkOptionMenu(b, variable=v["genre"], values=list(core.GENRES)))
        self._full(b, ctk.CTkCheckBox(b, text="Dịch kỹ: rà soát lại từng câu\n(chính xác hơn, tốn thêm lượt gọi)",
                                      variable=v["careful"], onvalue=True, offvalue=False), pady=(6, 0))
        self._full(b, ctk.CTkCheckBox(b, text="Rút gọn câu quá dài cho kịp lồng tiếng\n(lời thoại và phụ đề cùng ngắn đi)",
                                      variable=v["shorten"], onvalue=True, offvalue=False), pady=(6, 0))
        self._hint(b, "Nên tắt: giữ bản dịch đủ nghĩa, giọng đọc nói đúng câu phụ đề; câu dài được đọc nhanh hơn "
                      "(chỉnh 'Tăng tốc giọng tối đa' ở tab Giọng đọc).", padx=(28, 0))
        b = self._section(pg, "Bối cảnh · tên nhân vật · thuật ngữ",
                          "Mỗi dòng 1 mục, ví dụ:\n剑帝 = Kiếm Đế\n苏凌 = Tô Lăng, nam chính, xưng 'ta' gọi 'ngươi'")
        self.txt_ctx = ctk.CTkTextbox(b, height=150)
        self._full(b, self.txt_ctx)
        self.txt_ctx.bind("<KeyRelease>", lambda e: v["context"].set(self.txt_ctx.get("1.0", "end").strip()))

        # ---- Giọng đọc
        pg = pages[TAB_VOICE]
        b = self._section(pg, "Lồng tiếng")
        self._full(b, ctk.CTkSwitch(b, text="Lồng tiếng mới (đọc bản dịch)", variable=v["do_dub"],
                                    onvalue=True, offvalue=False))
        b = self._section(pg, "Bộ đọc giọng")
        for val, desc in ((ENGINE_GEMINI, "Giọng tự nhiên, có cảm xúc. Tốn hạn mức API Gemini."),
                          (ENGINE_EDGE, "Miễn phí, không lo hạn mức. Mỗi ngôn ngữ 1 giọng nam + 1 nữ "
                                        "(đổi cao độ để khác nhau), đọc đều, không cảm xúc."),
                          (ENGINE_MIX, "Dùng Gemini; câu nào hết hạn mức thì đọc bằng Edge."),
                          (ENGINE_VIENEU, "Giọng tiếng Việt tự nhiên (20+ giọng mẫu Bắc/Trung/Nam) hoặc 🎭 clone giọng "
                                          "gốc của từng nhân vật từ video. Chạy trên máy, không cần mạng. Lần đầu tự cài "
                                          "(vài trăm MB) và tải model ~600 MB.")):
            self._full(b, ctk.CTkRadioButton(b, text=val, variable=v["tts_engine"], value=val, font=self.f_bold),
                       pady=(8, 0))
            self._hint(b, desc, padx=(28, 0))

        b = self._section(pg, "Cách chia giọng đọc")
        for val, desc in ((VOICE_ONE, "Cả video dùng chung 1 giọng (hợp với thuyết minh, review)."),
                          (VOICE_MULTI, "Tự nhận ra từng người nói, mỗi nhân vật 1 giọng riêng.")):
            self._full(b, ctk.CTkRadioButton(b, text=val, variable=v["voice_mode"], value=val, font=self.f_bold),
                       pady=(8, 0))
            self._hint(b, desc, padx=(28, 0))
        self.voice_holder = ctk.CTkFrame(pg, fg_color="transparent")
        self.voice_holder.pack(fill="x")

        self.card_one, b = self._section(self.voice_holder, "Giọng đọc chung", pack=False)
        self.om_single = self._voice_menu(b, None, v["single_voice"].get, v["single_voice"].set, width=200)
        self._row(b, "Giọng", self.om_single)
        self._full(b, ctk.CTkButton(b, text="▶  Nghe thử", command=lambda: self.preview_voice(v["single_voice"].get())),
                   pady=(6, 0))

        self.card_multi, b = self._section(
            self.voice_holder, "Giọng từng nhân vật",
            "Giọng mặc định dùng để tự chia theo giới tính. Sau bước ① có thể đổi giọng riêng cho từng nhân vật.",
            pack=False)
        self._row(b, "Nam mặc định", self._voice_pick(b, "male", v["male"].get, v["male"].set))
        self._row(b, "Nữ mặc định", self._voice_pick(b, "female", v["female"].get, v["female"].set))
        self.spk_box = ctk.CTkFrame(b, fg_color=("gray86", "gray20"), corner_radius=8)
        self._full(b, self.spk_box, pady=(10, 0))
        self.btn_reassign = ctk.CTkButton(b, text="↺  Chia lại tự động", fg_color="transparent", border_width=1,
                                          text_color=("gray10", "gray90"), command=self._reassign_voices)
        self._full(b, self.btn_reassign, pady=(8, 0))
        self.btn_clone_all = ctk.CTkButton(b, text="🎭  Clone giọng gốc cho tất cả nhân vật", command=self._clone_all)
        self._full(b, self.btn_clone_all, pady=(6, 0))
        self._fill_speakers()

        b = self._section(pg, "Phong cách đọc", "Gemini 3.8 TTS hiểu trực tiếp; Edge mô phỏng bằng tốc độ/âm lượng/cao độ.")
        self.lbl_style_note = self._hint(b, "")
        self._full(b, ctk.CTkSwitch(b, text="Diễn cảm theo ngữ cảnh", variable=v["expressive"], onvalue=True,
                                    offvalue=False, font=self.f_bold))
        self._hint(b, "Ở bước ①, Gemini (model dịch) đặt cách đọc cho từng câu (giận dữ, thì thầm, mỉa mai…) và chèn tiếng "
                      "người như <sigh>, <laugh>, <gasp>, <short pause> vào lời thoại. Tag KHÔNG hiện trên phụ đề; "
                      "sửa/xoá được ở bảng câu. Đổi công tắc này cần chạy lại bước ①.")
        self.om_style = ctk.CTkOptionMenu(b, values=list(STYLE_PRESETS) + ["Tự nhập…"], command=self._pick_style)
        self._row(b, "Phong cách chung", self.om_style)
        self._row(b, "Mô tả (EN)", ctk.CTkEntry(b, textvariable=v["voice_style"], placeholder_text="vd: calm storytelling"))
        self._hint(b, "Cụm tiếng Anh ngắn, áp dụng cho mọi câu. Google khuyên để trống, chỉ thêm khi cần chỉnh; "
                      "không ghi tuổi/giới tính/giọng vùng miền (hãy chọn giọng khác).")
        self._full(b, ctk.CTkCheckBox(b, text="Câu dài so với khung thời gian\n→ bảo giọng đọc nhanh hơn\n"
                                              "(tự nhiên hơn tua nhanh âm thanh)", variable=v["auto_rapid"],
                                      onvalue=True, offvalue=False), pady=(6, 0))

        b = self._section(pg, "Âm thanh")
        self.sl_under = self._slider(b, "Tiếng gốc lúc đang lồng tiếng", v["orig_vol"], 0, 1, pct, 20)
        self._slider(b, "Tiếng gốc lúc không có lời lồng", v["orig_gap_vol"], 0, 2, pct, 40)
        self.lbl_vol_hint = self._hint(b, "")
        self._slider(b, "Dời giọng lồng", v["dub_offset"], -0.5, 0.5,
                     lambda x: "khớp mốc" if abs(float(x)) < 0.01 else
                     f"{float(x):+.2f}s ({'muộn' if float(x) > 0 else 'sớm'} hơn)", 20)
        self._hint(b, "Giọng lồng vào sớm hơn khẩu hình → kéo sang phải (+); vào muộn → kéo sang trái (−).")
        self._slider(b, "Tăng tốc giọng tối đa", v["max_speed"], 1.0, 1.8, lambda x: f"{float(x):.2f}x", 16)
        self._hint(b, "Câu dịch dài hơn khung thời gian sẽ được đọc nhanh hơn, tối đa mức này.")
        self.seg_threads = ctk.CTkSegmentedButton(b, values=["1", "2", "3", "4"],
                                                  command=lambda x: v["threads"].set(int(x)))
        self._row(b, "Số luồng đọc", self.seg_threads)

        # ---- Phụ đề
        pg = pages[TAB_SUB]
        b = self._section(pg, "Phụ đề mới")
        self._full(b, ctk.CTkSwitch(b, text="Chèn phụ đề mới", variable=v["do_sub"], onvalue=True, offvalue=False))
        self._row(b, "Kiểu", ctk.CTkSegmentedButton(b, values=[SUB_BOX, SUB_OUTLINE], variable=v["sub_style"]))
        self.sl_box = self._slider(b, "Độ đậm nền đen", v["box_opacity"], 0.2, 1.0, pct, 16)
        self.sl_border = self._slider(b, "Viền khung nền", v["box_border"], 0, 6,
                                      lambda x: "tắt" if float(x) < 0.5 else f"{float(x):.0f} px", 6)
        bf = ctk.CTkFrame(b, fg_color="transparent")
        ctk.CTkEntry(bf, textvariable=v["border_color"], width=78).pack(side="left", padx=(0, 6))
        for name, hexc in (("Trắng", "#FFFFFF"), ("Vàng", "#FFE14D"), ("Xám", "#9CA3AF")):
            ctk.CTkButton(bf, text=name, width=46, fg_color="transparent", border_width=1,
                          text_color=("gray10", "gray90"),
                          command=lambda h=hexc: v["border_color"].set(h)).pack(side="left", padx=(0, 4))
        self._row(b, "Màu viền", bf)
        self._slider(b, "Cỡ chữ", v["size"], 3, 9, lambda x: f"{float(x):.1f}% chiều cao", 24)
        self._row(b, "Font", ctk.CTkEntry(b, textvariable=v["font"]))
        cf = ctk.CTkFrame(b, fg_color="transparent")
        self.btn_swatch = ctk.CTkButton(cf, text="", width=30, height=28, border_width=1, command=self.pick_color)
        self.btn_swatch.pack(side="left")
        ctk.CTkEntry(cf, textvariable=v["color"], width=78).pack(side="left", padx=6)
        for name, hexc in (("Trắng", "#FFFFFF"), ("Vàng", "#FFE14D")):
            ctk.CTkButton(cf, text=name, width=46, fg_color="transparent", border_width=1,
                          text_color=("gray10", "gray90"),
                          command=lambda h=hexc: v["color"].set(h)).pack(side="left", padx=(0, 4))
        self._row(b, "Màu chữ", cf)

        b = self._section(pg, "Song ngữ", "Giữ nguyên phụ đề cũ trên video, chỉ thêm phụ đề dịch ngay phía trên nó.")
        self._full(b, ctk.CTkSwitch(b, text="Phụ đề song ngữ (giữ phụ đề cũ)", variable=v["bilingual"], onvalue=True,
                                    offvalue=False, font=self.f_bold))
        self._hint(b, "Khung cam = vị trí phụ đề cũ (vẽ ôm sát hoặc bấm ✨ Tự dò). Phụ đề cũ KHÔNG bị làm mờ/phủ tối; "
                      "vùng che thêm (đỏ) vẫn làm mờ như thường.")

        b = self._section(pg, "Che chữ cũ",
                          "Vẽ vùng trên khung xem trước bên phải. Vùng phụ đề (cam) và vùng che thêm (đỏ) đều bị làm mờ.")
        self._full(b, ctk.CTkSwitch(b, text="Làm mờ chữ cũ", variable=v["do_blur"], onvalue=True, offvalue=False))
        self.lbl_blur_note = self._hint(b, "")
        self._slider(b, "Độ mờ", v["blur"], 8, 60, lambda x: f"{float(x):.0f}", 52)
        self._slider(b, "Phủ tối vùng phụ đề", v["cover"], 0, 0.9, pct, 18)

        # ---- API
        pg = pages[TAB_API]
        b = self._section(pg, "Gemini API key", "Lấy key tại aistudio.google.com/apikey — key được lưu trong config.json.")
        self.ent_key = ctk.CTkEntry(b, textvariable=v["api_key"], show="•")
        self._full(b, self.ent_key)
        self._full(b, ctk.CTkCheckBox(b, text="Hiện key", variable=self.show_key,
                                      command=lambda: self.ent_key.configure(show="" if self.show_key.get() else "•")))
        b = self._section(pg, "Model", "Model TTS chỉ dùng khi bộ đọc giọng là Gemini (chọn ở tab Giọng đọc).")
        self._row(b, "Model ASR/dịch", ctk.CTkEntry(b, textvariable=v["text_model"]))
        self._row(b, "Model TTS", ctk.CTkEntry(b, textvariable=v["tts_model"]))
        self._row(b, "TTS dự phòng", ctk.CTkEntry(b, textvariable=v["tts_fallback"]))

    # ------------------------------------------------------------------ vùng làm việc (phải)
    def _build_workspace(self):
        ws = ctk.CTkFrame(self, fg_color="transparent")
        ws.grid(row=1, column=1, sticky="nsew", padx=(6, 12), pady=(6, 12))
        ws.grid_columnconfigure(0, weight=1)
        ws.grid_rowconfigure(2, weight=1)

        # ---- xem trước
        pv = ctk.CTkFrame(ws, corner_radius=12)
        pv.grid(row=0, column=0, sticky="ew")
        pv.grid_columnconfigure(1, minsize=TOOLS_W)
        pv.bind("<Configure>", self._on_pv_resize)
        head = ctk.CTkFrame(pv, fg_color="transparent")
        head.grid(row=0, column=0, columnspan=2, sticky="ew", padx=12, pady=(10, 6))
        ctk.CTkLabel(head, text="Xem trước", font=self.f_h2).pack(side="left")
        ctk.CTkCheckBox(head, text="Hiện kết quả (làm mờ + phụ đề)", variable=self.show_fx,
                        command=self._schedule_preview).pack(side="left", padx=18)
        self.lbl_time = ctk.CTkLabel(head, text="--:-- / --:--", text_color=MUTED)
        self.lbl_time.pack(side="right")

        self.canvas = tk.Canvas(pv, width=CW, height=CH, bg="#0b0d12", highlightthickness=0, cursor="crosshair")
        self.canvas.grid(row=1, column=0, padx=(12, 8))
        self.canvas.bind("<ButtonPress-1>", self._down)
        self.canvas.bind("<B1-Motion>", self._move)
        self.canvas.bind("<ButtonRelease-1>", self._up)
        self.slider_t = ctk.CTkSlider(pv, from_=0, to=1, command=self._on_seek)
        self.slider_t.set(0.3)
        self.slider_t.grid(row=2, column=0, sticky="ew", padx=12, pady=(6, 12))
        self.slider_t.bind("<ButtonRelease-1>", lambda e: self.refresh_frame())

        tools = ctk.CTkFrame(pv, fg_color="transparent", width=TOOLS_W)
        tools.grid(row=1, column=1, rowspan=2, sticky="nsew", padx=(4, 12), pady=(0, 12))
        ctk.CTkLabel(tools, text="Kéo chuột trên hình để vẽ:", font=self.f_bold, anchor="w").pack(fill="x")
        for val, text, color, desc in (
                (DRAW_SUB, "Vùng phụ đề mới", ORANGE, "Chữ cũ ở đây bị làm mờ,\nphụ đề mới đặt vào giữa khung."),
                (DRAW_EXTRA, "Vùng che thêm", RED, "Logo, watermark, tên kênh…\nchỉ làm mờ.")):
            ctk.CTkRadioButton(tools, text=text, variable=self.draw_mode, value=val, fg_color=color,
                               hover_color=color, font=self.f_bold).pack(anchor="w", pady=(10, 0))
            ctk.CTkLabel(tools, text=desc, font=self.f_small, text_color=MUTED, justify="left",
                         anchor="w").pack(anchor="w", padx=(28, 0))
        ctk.CTkButton(tools, text="✨  Tự dò vùng phụ đề", command=self.auto_detect).pack(fill="x", pady=(16, 4))
        for text, cmd in (("Xoá các vùng che thêm", self.clear_extra), ("↺  Vùng phụ đề mặc định", self.reset_sub_region)):
            ctk.CTkButton(tools, text=text, command=cmd, fg_color="transparent", border_width=1,
                          text_color=("gray10", "gray90")).pack(fill="x", pady=4)
        self.lbl_regions = ctk.CTkLabel(tools, text="", font=self.f_small, text_color=MUTED, justify="left", anchor="w",
                                        wraplength=TOOLS_W - 10)
        self.lbl_regions.pack(fill="x", pady=(10, 0))

        # ---- nút chạy
        act = ctk.CTkFrame(ws, corner_radius=12)
        act.grid(row=1, column=0, sticky="ew", pady=10)
        btns = ctk.CTkFrame(act, fg_color="transparent")
        btns.pack(fill="x")
        self.btn1 = ctk.CTkButton(btns, text="①  Phân tích & Dịch", height=42, width=180, font=self.f_bold,
                                  command=self.step1)
        self.btn1.pack(side="left", padx=(12, 6), pady=(12, 6))
        self.btn2 = ctk.CTkButton(btns, text="②  Lồng tiếng & Xuất video", height=42, width=230, font=self.f_bold,
                                  fg_color=GREEN, hover_color=GREEN_H, state="disabled", command=self.step2)
        self.btn2.pack(side="left", padx=6)
        self.btn_stop = ctk.CTkButton(btns, text="■  Dừng", width=86, height=42, fg_color=DANGER,
                                      hover_color=DANGER_H, state="disabled", command=self.stop)
        self.btn_stop.pack(side="left", padx=6)
        self.btn_open = ctk.CTkButton(btns, text="📂  Mở file đã xuất", width=150, height=42, fg_color="transparent",
                                      border_width=1, text_color=("gray10", "gray90"), state="disabled",
                                      command=self.open_output)
        self.btn_open.pack(side="right", padx=12)
        pf = ctk.CTkFrame(act, fg_color="transparent")
        pf.pack(fill="x", padx=12, pady=(0, 10))
        self.prog = ctk.CTkProgressBar(pf, width=160)
        self.prog.set(0)
        self.prog.pack(side="right", fill="x", expand=True, padx=(12, 0))
        self.lbl_prog = ctk.CTkLabel(pf, text="Sẵn sàng — chọn video để bắt đầu", anchor="w", width=320)
        self.lbl_prog.pack(side="left")

        # ---- danh sách câu + nhật ký
        self.btabs = ctk.CTkTabview(ws, corner_radius=12)
        self.btabs.grid(row=2, column=0, sticky="nsew")
        self.btabs.add(BT_SEGS)
        self.btabs.add(BT_LOG)
        self.seg_frame = ctk.CTkScrollableFrame(self.btabs.tab(BT_SEGS), fg_color="transparent")
        self.seg_frame.pack(fill="both", expand=True)
        self.seg_frame.grid_columnconfigure(3, weight=1)
        self.seg_frame.grid_columnconfigure(4, weight=2)
        self.seg_frame.grid_columnconfigure(5, weight=0)
        self.log_box = ctk.CTkTextbox(self.btabs.tab(BT_LOG), font=ctk.CTkFont(family="Consolas", size=12))
        self.log_box.pack(fill="both", expand=True)
        self._fill_segs()

    # ------------------------------------------------------------------ config
    def _load_cfg(self):
        v = self.vars
        d = {}
        try:
            with open(CONFIG, encoding="utf-8") as f:
                d = json.load(f)
            for k, var in v.items():
                if k in d:
                    try:
                        var.set(d[k])
                    except (tk.TclError, ValueError):
                        pass
        except Exception:  # noqa
            pass
        if v["text_model"].get() in ("gemini-2.5-flash", "gemini-3.5-flash"):
            v["text_model"].set("gemini-3.5-flash-lite")
        if v["genre"].get() not in core.GENRES:
            v["genre"].set(list(core.GENRES)[0])
        if v["tts_model"].get() in ("gemini-2.5-flash-preview-tts", "gemini-3.1-flash-tts-preview"):
            v["tts_model"].set("gemini-3.8-flash-lite-tts")
        if v["mode"].get() not in MODES:
            v["mode"].set(MODES[0])
        if v["voice_mode"].get() not in (VOICE_ONE, VOICE_MULTI):
            v["voice_mode"].set(VOICE_MULTI)
        if v["sub_style"].get() not in (SUB_BOX, SUB_OUTLINE):
            v["sub_style"].set(SUB_BOX)
        if v["single_voice"].get() not in VOICE_LABELS and v["single_voice"].get() != core.CLONE:
            v["single_voice"].set("Charon")
        if "tts_engine" not in d:           # config cũ: 'edge' trong ô Model TTS / ô tick Edge dự phòng
            legacy_edge = v["tts_model"].get().strip().lower() in ("edge", "edge-tts")
            v["tts_engine"].set(ENGINE_EDGE if legacy_edge else ENGINE_MIX if v["tts_edge"].get() else ENGINE_GEMINI)
        if v["tts_engine"].get() not in ENGINES:      # vd bộ đọc Piper cũ đã bỏ -> dùng VieNeu (cũng chạy trên máy)
            v["tts_engine"].set(ENGINE_VIENEU if "Piper" in v["tts_engine"].get() else ENGINE_GEMINI)
        if v["tts_model"].get().strip().lower() in ("", "edge", "edge-tts"):
            v["tts_model"].set(DEFAULT_TTS)
        if not v["api_key"].get():
            v["api_key"].set(os.environ.get("GEMINI_API_KEY", ""))
        self.txt_ctx.delete("1.0", "end")
        self.txt_ctx.insert("1.0", v["context"].get())
        self._refresh_voice_menus()
        self._sync_style_menu()
        self.seg_threads.set(str(v["threads"].get()))

    def _on_var(self, key):
        if key in ("tts_engine", "tgt_lang"):
            self._refresh_voice_menus()
        if key == "tts_engine":
            self._warm_vieneu()
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = self.after(600, self._save_cfg)
        if key in ("do_blur", "do_sub", "blur", "cover", "sub_style", "box_opacity", "font", "size", "color", "box_border", "border_color",
                   "bilingual"):
            self._schedule_preview()
        self._update_hints()

    def _on_close(self):
        self._save_cfg()
        self.destroy()

    def _save_cfg(self):
        self._save_job = None
        try:
            d = {}
            for k, var in self.vars.items():
                try:
                    d[k] = var.get()
                except (tk.TclError, ValueError):
                    pass
            with open(CONFIG, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
        except Exception:  # noqa
            pass

    def _update_hints(self):
        v = self.vars
        try:
            under, gap = float(v["orig_vol"].get()), float(v["orig_gap_vol"].get())
        except (tk.TclError, ValueError):
            under, gap = 0.0, 1.0
        dub = bool(v["do_dub"].get())
        if dub:
            if under < 0.03 and gap < 0.03:
                t = "⚠ Tắt hẳn tiếng gốc — chỉ còn giọng lồng."
            else:
                a = ("tắt tiếng gốc" if under < 0.03 else
                     "nghe giọng gốc nhân vật nhỏ phía sau" if under <= 0.45 else "tiếng gốc to, dễ lấn giọng lồng")
                t = (("⚠ " if under > 0.45 else "") + f"Lúc có lời lồng: {a}. Đoạn không có lời lồng: "
                     f"tiếng gốc {gap * 100:.0f}% (nhạc, hiệu ứng, câu không dịch).")
        else:
            t = (("⚠ " if gap < 0.05 else "") + f"Không lồng tiếng: cả video dùng mức 'lúc không có lời lồng' = "
                 f"{gap * 100:.0f}%." + (" Video sẽ gần như câm." if gap < 0.05 else ""))
        self.sl_under.configure(state="normal" if dub else "disabled")
        self.lbl_vol_hint.configure(text=t, text_color=WARN if t.startswith("⚠") else MUTED)
        self.btn2.configure(text="②  Lồng tiếng & Xuất video" if dub else "②  Xuất video")

        mode = v["voice_mode"].get()
        if mode != self._shown_voice_card:
            self._shown_voice_card = mode
            self.card_one.pack_forget()
            self.card_multi.pack_forget()
            (self.card_one if mode == VOICE_ONE else self.card_multi).pack(fill="x", pady=(0, 10))

        self.sl_box.configure(state="normal" if v["sub_style"].get() == SUB_BOX else "disabled")
        self.sl_border.configure(state="normal" if v["sub_style"].get() == SUB_BOX else "disabled")
        bi = bool(v["bilingual"].get())
        self.lbl_blur_note.configure(text="Đang bật song ngữ: phụ đề cũ được giữ nguyên, chỉ làm mờ vùng che thêm (đỏ)."
                                     if bi else "", text_color=("#1d4ed8", "#60a5fa"))
        if bi != getattr(self, "_shown_bi", None):
            self._shown_bi = bi
            self.redraw()
        eng = v["tts_engine"].get()
        note = {ENGINE_EDGE: "Đang dùng Edge: phong cách được mô phỏng bằng tốc độ/âm lượng/cao độ (giận → nhanh, to; "
                             "thì thầm → nhỏ, chậm; buồn → chậm, trầm…). <short pause>/<long pause> thành khoảng lặng; "
                             "tiếng cười, thở dài bị bỏ.",
                ENGINE_VIENEU: "Đang dùng VieNeu: cách đọc theo giọng mẫu (clone thì giống giọng gốc), không đổi theo "
                               "cảm xúc từng câu; <short pause>/<long pause> thành khoảng lặng."}.get(eng, "")
        self.lbl_style_note.configure(text=note, text_color=("#1d4ed8", "#60a5fa"))
        try:
            c = "#%02x%02x%02x" % ImageColor.getrgb(v["color"].get().strip())[:3]
            self.btn_swatch.configure(fg_color=c, hover_color=c)
        except Exception:  # noqa
            pass
        self.lbl_keywarn.configure(text="" if v["api_key"].get().strip() else "⚠ Chưa nhập API key")
        self._sync_style_menu()

    def _pick_style(self, label):
        if label in STYLE_PRESETS:
            self.vars["voice_style"].set(STYLE_PRESETS[label])

    def _sync_style_menu(self):
        cur = (self.vars["voice_style"].get() or "").strip()
        lb = next((k for k, x in STYLE_PRESETS.items() if x == cur), "Tự nhập…")
        if self.om_style.get() != lb:
            self.om_style.set(lb)

    def pick_color(self):
        c = colorchooser.askcolor(color=self.vars["color"].get(), title="Màu chữ phụ đề")
        if c and c[1]:
            self.vars["color"].set(c[1].upper())

    # ------------------------------------------------------------------ video / vùng
    def pick_video(self):
        p = filedialog.askopenfilename(filetypes=[("Video", "*.mp4 *.mkv *.mov *.avi *.webm"), ("All", "*.*")])
        if not p:
            return
        try:
            self.info = core.probe(p)
        except Exception as e:  # noqa
            messagebox.showerror("Lỗi", f"Không đọc được video (đã cài ffmpeg/ffprobe chưa?)\n{e}")
            return
        self.video = p
        base = os.path.splitext(p)[0]
        self.workdir = base + "_dub_work"
        os.makedirs(self.workdir, exist_ok=True)
        W, H = self.info["w"], self.info["h"]
        self.lbl_video.configure(text=f"🎞  {os.path.basename(p)}   ·   {W}×{H}   ·   {mmss(self.info['dur'])}",
                                 text_color=("gray10", "gray90"))
        self.reset_sub_region(redraw=False)
        self.extra_regions = []
        self.segs, self.entries, self.voice_map = [], [], {}
        self.last_out = None
        self.btn_open.configure(state="disabled")
        self._busy(False)
        self._fill_segs()
        self._fill_speakers()
        self.lbl_prog.configure(text="Đã chọn video — bấm ① để lấy lời thoại và dịch")
        self.prog.set(0)
        self.slider_t.set(0.3)
        self._on_seek(0.3)
        self.refresh_frame()

    def reset_sub_region(self, redraw=True):
        if not self.info:
            return
        W, H = self.info["w"], self.info["h"]
        self.sub_region = (int(W * 0.10), int(H * 0.80), int(W * 0.80), int(H * 0.10))
        if redraw:
            self._schedule_preview()

    def _on_seek(self, x):
        if self.info:
            self.lbl_time.configure(text=f"{mmss(self.info['dur'] * float(x))} / {mmss(self.info['dur'])}")

    def refresh_frame(self):
        if not self.video:
            return
        t = self.info["dur"] * self.slider_t.get()
        try:
            png = core.grab_frame(self.video, min(t, max(0.0, self.info["dur"] - 0.1)),
                                  os.path.join(self.workdir, "preview.png"))
            self.frame_img = Image.open(png).convert("RGB")
        except Exception as e:  # noqa
            self._log(f"Không lấy được khung hình: {e}")
            return
        self._rescale()

    def _rescale(self):
        if self.frame_img is None:
            self.redraw()
            return
        W, H = self.frame_img.size
        self.scale = min(self.cw / W, self.ch / H)
        w, h = max(1, int(W * self.scale)), max(1, int(H * self.scale))
        self.ox, self.oy = (self.cw - w) // 2, (self.ch - h) // 2
        self.base_small = self.frame_img.resize((w, h), Image.LANCZOS)
        self._render_preview()

    def _on_pv_resize(self, e):
        cw = max(360, min(CW, e.width - TOOLS_W - 44))
        if abs(cw - self.cw) < 6:
            return
        self.cw, self.ch = cw, int(cw * 9 / 16)
        self.canvas.configure(width=self.cw, height=self.ch)
        self._rescale()

    def _schedule_preview(self, *_):
        if self._pv_job:
            self.after_cancel(self._pv_job)
        self._pv_job = self.after(120, self._render_preview)

    def _render_preview(self):
        self._pv_job = None
        if self.base_small is None:
            self.redraw()
            return
        img = self.base_small.copy()
        if self.show_fx.get():
            try:
                img = self._apply_fx(img)
            except Exception:  # noqa  (đang gõ dở giá trị...)
                pass
        self.tkimg = ImageTk.PhotoImage(img)
        self.redraw()

    def _sub_of(self, i):
        """Chữ phụ đề câu i theo bảng đang sửa (= đúng câu giọng đọc, bỏ tag <sigh>...)."""
        s = self.segs[i]
        if i < len(self.entries):
            txt = self.entries[i][0].get().strip()
        else:
            txt = core.sub_text(s)
        return core.strip_tags(txt or s.text)

    def _current_text(self):
        """(phụ đề, câu gốc) đang hiển thị ở thời điểm xem trước; không có câu nào thì dùng câu mẫu."""
        if self.info and self.segs:
            t = self.info["dur"] * self.slider_t.get()
            for i, s in enumerate(self.segs):
                if s.start <= t <= s.end:
                    return self._sub_of(i), s.text.strip()
            return self._sub_of(0), self.segs[0].text.strip()
        return "Phụ đề mẫu hiển thị như thế này", "这是原文字幕示例"

    def _apply_fx(self, img):
        """Mô phỏng gần đúng kết quả ffmpeg: làm mờ, phủ tối, phụ đề mới."""
        v = {k: x.get() for k, x in self.vars.items()}
        s = self.scale
        dw, dh = img.size

        def sc(r):
            x, y, w, h = r
            return (max(0, int(x * s)), max(0, int(y * s)), min(dw, int((x + w) * s)), min(dh, int((y + h) * s)))
        if v["do_blur"]:
            rad = max(1.0, float(v["blur"]) * s)
            bi = bool(v["bilingual"])
            for r in ([self.sub_region] if self.sub_region and not bi else []) + self.extra_regions:
                box = sc(r)
                if box[2] - box[0] > 2 and box[3] - box[1] > 2:
                    img.paste(img.crop(box).filter(ImageFilter.GaussianBlur(rad)), box[:2])
            if float(v["cover"]) > 0 and self.sub_region and not bi:
                img = img.convert("RGBA")
                ov = Image.new("RGBA", img.size, (0, 0, 0, 0))
                ImageDraw.Draw(ov).rectangle(sc(self.sub_region), fill=(0, 0, 0, int(255 * float(v["cover"]))))
                img = Image.alpha_composite(img, ov)
        if v["do_sub"] and self.sub_region:
            img = img.convert("RGBA")
            ov = Image.new("RGBA", img.size, (0, 0, 0, 0))
            d = ImageDraw.Draw(ov)
            x, y, w, h = self.sub_region
            size = max(8, int(self.info["h"] * float(v["size"]) / 100))
            text, _ = self._current_text()
            fname = v["font"].strip() or "Arial"
            fsz, rows = core.layout_sub(text, fname, size, w)
            font = load_font(fname, fsz * s * ASS_FONT_EM)

            def rgb(c, dflt):
                try:
                    return ImageColor.getrgb(c.strip())[:3]
                except Exception:  # noqa
                    return dflt
            col = rgb(v["color"], (255, 255, 255))
            cx = x + w / 2
            gap = max(4, round(size * 0.25))
            if v["sub_style"] == SUB_BOX:      # cùng cách tính với make_ass
                pad = max(3, round(size / 5))
                bw = max(1, round(float(v["box_border"]) * self.info["h"] / 1080)) if float(v["box_border"]) >= 0.5 else 0
                bx_w = max(core.text_px_width(r, fname, fsz) for r in rows) + 2 * pad
                bx_h = len(rows) * fsz + 2 * pad
                y0 = max(bw, y - gap - bw - bx_h) if v["bilingual"] else (y + h / 2) - bx_h / 2
                x0 = cx - bx_w / 2
                X0, Y0, X1, Y1 = x0 * s, y0 * s, (x0 + bx_w) * s, (y0 + bx_h) * s
                if bw:                          # 4 dải viền quanh khung (không đè lên lòng khung)
                    o, bc = bw * s, rgb(v["border_color"], (255, 255, 255)) + (255,)
                    for rr in ((X0 - o, Y0 - o, X1 + o, Y0), (X0 - o, Y1, X1 + o, Y1 + o),
                               (X0 - o, Y0, X0, Y1), (X1, Y0, X1 + o, Y1)):
                        d.rectangle(rr, fill=bc)
                d.rectangle((X0, Y0, X1, Y1), fill=(0, 0, 0, int(255 * float(v["box_opacity"]))))
                for i, r in enumerate(rows):
                    d.text((cx * s, (y0 + pad + fsz * (i + 0.5)) * s), r, font=font, fill=col + (255,), anchor="mm")
            else:
                n = len(rows)
                top = (max(fsz, y - gap) - n * fsz) if v["bilingual"] else (y + h / 2) - n * fsz / 2
                for i, r in enumerate(rows):
                    d.text((cx * s, (top + fsz * (i + 0.5)) * s), r, font=font, fill=col + (255,), anchor="mm",
                           stroke_width=max(1, round(max(2, round(size / 9)) * s)), stroke_fill=(0, 0, 0, 255))
            img = Image.alpha_composite(img, ov)
        return img.convert("RGB")

    def redraw(self):
        c = self.canvas
        c.delete("all")
        if self.tkimg:
            c.create_image(self.ox, self.oy, image=self.tkimg, anchor="nw")
        else:
            c.create_text(self.cw / 2, self.ch / 2 - 12, text="🎬", fill="#4b5563", font=("", 34))
            c.create_text(self.cw / 2, self.ch / 2 + 30, text="Bấm  “📁 Chọn video...”  ở góc trên để bắt đầu",
                          fill="#9ca3af", font=("", 13))
        s = self.scale

        def rect(r, color, label=None, dash=None):
            x, y, w, h = r
            x0, y0 = self.ox + x * s, self.oy + y * s
            c.create_rectangle(x0, y0, x0 + w * s, y0 + h * s, outline=color, width=2, dash=dash)
            if label:
                above = y0 > 16
                c.create_text(x0 + 3, y0 - 2 if above else y0 + 2, text=label, fill=color,
                              anchor="sw" if above else "nw", font=("", 10, "bold"))
        if self.sub_region:
            rect(self.sub_region, ORANGE, "Phụ đề cũ (giữ nguyên) — phụ đề dịch ở trên" if self.vars["bilingual"].get()
                 else "Phụ đề mới")
        for i, r in enumerate(self.extra_regions, 1):
            rect(r, RED, f"Che {i}")
        if self.draft:
            rect(self.draft, "#ffffff", None, (4, 3))
        n = len(self.extra_regions)
        self.lbl_regions.configure(text=("Vùng phụ đề: " + ("đã đặt" if self.sub_region else "chưa có") +
                                         f"\nVùng che thêm: {n}") if self.info else "")

    def _to_video(self, ex, ey):
        W, H = self.info["w"], self.info["h"]
        return (min(max((ex - self.ox) / self.scale, 0), W), min(max((ey - self.oy) / self.scale, 0), H))

    def _down(self, e):
        if self.info:
            self.drag0 = self._to_video(e.x, e.y)

    def _move(self, e):
        if self.drag0:
            x1, y1 = self._to_video(e.x, e.y)
            x0, y0 = self.drag0
            self.draft = (min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
            self.redraw()

    def _up(self, e):
        if not self.drag0:
            return
        self.drag0 = None
        d, self.draft = self.draft, None
        if d and d[2] > 8 and d[3] > 8:
            r = tuple(int(x) for x in d)
            if self.draw_mode.get() == DRAW_SUB:
                self.sub_region = r
            else:
                self.extra_regions.append(r)
            self._schedule_preview()
        self.redraw()

    def clear_extra(self):
        self.extra_regions = []
        self._schedule_preview()

    def auto_detect(self):
        if not self.video:
            return messagebox.showinfo("Chưa có video", "Chọn video trước.")
        key = self.vars["api_key"].get().strip()
        if not key:
            self.tabs.set(TAB_API)
            return messagebox.showinfo("Thiếu API key", "Nhập Gemini API key trước (tab API).")

        def work():
            try:
                gem = self._gemini(self._snapshot(), core.Ctl(log=lambda m: self.q.put(("log", m))))
                box = core.detect_sub_box(gem, self.video, self.info, self.workdir)
                self.q.put(("box", box))
            except Exception as e:  # noqa
                self.q.put(("log", f"Dò vùng sub lỗi: {e}"))
        self._log("Gemini đang tìm vùng sub cứng...")
        self.lbl_prog.configure(text="Gemini đang tìm vùng phụ đề cứng...")
        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------------ giọng đọc
    def _speaker_info(self):
        info = {}
        for i, s in enumerate(self.segs):
            d = info.setdefault(s.speaker, {"g": Counter(), "n": 0, "sample": ""})
            d["g"][s.gender] += 1
            d["n"] += 1
            if not d["sample"]:
                d["sample"] = core.strip_tags((self.entries[i][0].get().strip() if i < len(self.entries) else "")
                                              or s.trans or s.text)
        return dict(sorted(info.items(), key=lambda kv: -kv[1]["n"]))

    def _voices_file(self):
        return os.path.join(self.workdir, "voices.json") if self.workdir else None

    def _init_voice_map(self):
        auto = core.assign_voices(self.segs, self.vars["male"].get(), self.vars["female"].get())
        saved = {}
        try:
            with open(self._voices_file(), encoding="utf-8") as f:
                saved = json.load(f)
        except Exception:  # noqa
            pass
        self.voice_map = {sp: saved[sp] if saved.get(sp) in VOICE_LABELS or saved.get(sp) == core.CLONE else auto[sp]
                          for sp in auto}
        self._save_voice_map()

    def _save_voice_map(self):
        try:
            with open(self._voices_file(), "w", encoding="utf-8") as f:
                json.dump(self.voice_map, f, ensure_ascii=False, indent=1)
        except Exception:  # noqa
            pass

    def _set_spk_voice(self, sp, voice):
        self.voice_map[sp] = voice
        self._save_voice_map()

    def _warm_vieneu(self):
        """Đang chọn VieNeu -> nạp sẵn model ở nền để bấm ② / nghe thử là dùng được ngay."""
        if self.vars["tts_engine"].get() != ENGINE_VIENEU or core.vieneu_ready() or getattr(self, "_vieneu_warming", False):
            return
        self._vieneu_warming = True

        def work():
            try:
                core._vieneu_model(log=lambda m: self.q.put(("log", m)))
            except Exception as e:  # noqa
                self.q.put(("log", f"Không nạp được VieNeu: {e}"))
            finally:
                self._vieneu_warming = False
        threading.Thread(target=work, daemon=True).start()

    def _clone_all(self):
        if not self.segs:
            return
        self.voice_map = {sp: core.CLONE for sp in self._speaker_info()}
        self._save_voice_map()
        self._fill_speakers()

    def _main_speaker(self):
        info = self._speaker_info()
        return next(iter(info)) if info else None

    def _reassign_voices(self):
        if not self.segs:
            return
        self.voice_map = core.assign_voices(self.segs, self.vars["male"].get(), self.vars["female"].get())
        self._save_voice_map()
        self._fill_speakers()

    def _fill_speakers(self):
        for w in self.spk_box.winfo_children():
            w.destroy()
        self._voice_menus = [t for t in self._voice_menus if t[0].winfo_exists()]
        if not self.segs:
            ctk.CTkLabel(self.spk_box, text="Chạy bước ① để hiện danh sách nhân vật ở đây.",
                         font=self.f_small, text_color=MUTED).pack(padx=10, pady=12)
            self.btn_reassign.configure(state="disabled")
            self.btn_clone_all.configure(state="disabled")
            return
        self.btn_reassign.configure(state="normal")
        self.btn_clone_all.configure(state="normal" if self.vars["tts_engine"].get() == ENGINE_VIENEU else "disabled")
        for sp, d in self._speaker_info().items():
            g = d["g"].most_common(1)[0][0]
            row = ctk.CTkFrame(self.spk_box, fg_color="transparent")
            row.pack(fill="x", padx=10, pady=(8, 0))
            row.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(row, text=f"{sp} {'♀' if g == 'female' else '♂'}  ·  {d['n']} câu", font=self.f_bold,
                         anchor="w").grid(row=0, column=0, sticky="w")
            om = self._voice_menu(row, None, lambda sp=sp: self.voice_map.get(sp),
                                  lambda x, sp=sp: self._set_spk_voice(sp, x), width=170)
            om.grid(row=0, column=1, sticky="e")
            ctk.CTkButton(row, text="▶", width=30,
                          command=lambda sp=sp, t=d["sample"]: self.preview_voice(self.voice_map.get(sp), t, sp=sp)
                          ).grid(row=0, column=2, padx=(4, 0))
            if d["sample"]:
                smp = d["sample"] if len(d["sample"]) <= 70 else d["sample"][:68] + "…"
                ctk.CTkLabel(row, text=f"“{smp}”", font=self.f_small, text_color=MUTED, anchor="w",
                             justify="left", wraplength=300).grid(row=1, column=0, columnspan=3, sticky="w")
        ctk.CTkFrame(self.spk_box, height=8, fg_color="transparent").pack()

    def _resolve_voice_map(self, v):
        if v["voice_mode"] == VOICE_ONE:
            return {s.speaker: v["single_voice"] for s in self.segs}
        auto = core.assign_voices(self.segs, v["male"], v["female"])
        return {sp: self.voice_map.get(sp) or auto[sp] for sp in auto}

    def preview_voice(self, voice, text=None, sp=None):
        if not voice:
            return
        v = self._snapshot()
        edge = v["tts_engine"] == ENGINE_EDGE
        vieneu = v["tts_engine"] == ENGINE_VIENEU
        if voice == core.CLONE and not (vieneu and self.segs and self.video):
            return messagebox.showinfo("Clone giọng", "Clone giọng gốc cần bộ đọc VieNeu và đã chạy bước ① "
                                                      "(để biết đoạn nào là giọng của nhân vật).")
        sp = sp or self._main_speaker()
        segs, video, workdir = list(self.segs), self.video, self.workdir
        if v["tts_engine"] not in LOCAL_ENGINES and not v["api_key"].strip():
            self.tabs.set(TAB_API)
            return messagebox.showinfo("Thiếu API key", "Nhập Gemini API key trước (tab API).")
        code, lang_name, _ = core.TARGET_LANGS[v["tgt_lang"]]
        text = text or SAMPLES.get(code, "Hello, this is a voice sample for your video.")
        self._log(f"▶ Nghe thử {self._voice_label(voice)}: {text[:60]}")

        def work():
            try:
                if vieneu:
                    vv = voice
                    if voice == core.CLONE:
                        vv = core.CLONE + ":" + core.extract_speaker_ref(segs, sp, video, workdir)
                    raw = core.vieneu_tts_pcm(text, vv, lang_name, log=lambda m: self.q.put(("log", m)))
                elif edge:
                    if not core.edge_available():
                        raise RuntimeError("Chưa cài edge-tts (pip install edge-tts)")
                    raw = core.edge_tts_pcm(text, voice, lang_name, (v["voice_style"] or "").strip())
                else:
                    gem = self._gemini(v, core.Ctl(log=lambda m: self.q.put(("log", m))))
                    raw = gem.tts(text, voice, (v["voice_style"] or "").strip(), lang_name)
                p = os.path.join(tempfile.gettempdir(), f"voice_preview_{re.sub(r'[^A-Za-z0-9]', '_', str(voice))}.wav")
                with wave.open(p, "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(core.SR)
                    w.writeframes(raw)
                play_file(p)
            except Exception as e:  # noqa
                self.q.put(("log", f"Nghe thử lỗi: {e}"))
        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------------ pipeline
    def _snapshot(self):
        d = {}
        for k, x in self.vars.items():
            try:
                d[k] = x.get()
            except (tk.TclError, ValueError):
                d[k] = None
        return d

    @staticmethod
    def _gemini(v, ctl):
        if v["tts_engine"] == ENGINE_EDGE:
            tts_model, fallback, use_edge = "edge", "", True
        elif v["tts_engine"] == ENGINE_VIENEU:
            tts_model, fallback, use_edge = "vieneu", "", False
        else:
            tts_model = (v["tts_model"] or "").strip()
            if tts_model.lower() in ("", "edge", "edge-tts"):
                tts_model = DEFAULT_TTS
            fallback = ", ".join(x.strip() for x in re.split(r"[,;\n]", v["tts_fallback"] or "")
                                 if x.strip() and x.strip().lower() not in ("edge", "edge-tts"))
            use_edge = v["tts_engine"] == ENGINE_MIX
        return core.Gemini(v["api_key"].strip(), v["text_model"], tts_model, ctl,
                           tts_fallback=fallback, use_edge=use_edge)

    def _check_ready(self):
        if not self.video:
            messagebox.showinfo("Chưa có video", "Bấm “📁 Chọn video...” trước.")
            return False
        if not self.vars["api_key"].get().strip():
            self.tabs.set(TAB_API)
            messagebox.showinfo("Thiếu API key", "Nhập Gemini API key (tab API).")
            return False
        self._save_cfg()
        return True

    def _new_ctl(self):
        self.ctl = core.Ctl(log=lambda m: self.q.put(("log", m)),
                            progress=lambda f, t="": self.q.put(("prog", f, t)))
        return self.ctl

    def _busy(self, on):
        self.btn1.configure(state="disabled" if on else "normal")
        self.btn2.configure(state="disabled" if on or not self.segs else "normal")
        self.btn_stop.configure(state="normal" if on else "disabled")

    def step1(self):
        if not self._check_ready():
            return
        self._busy(True)
        self.btabs.set(BT_LOG)
        v = self._snapshot()
        ctl = self._new_ctl()

        def work():
            try:
                gem = self._gemini(v, ctl)
                mode = "audio" if v["mode"].startswith("Nghe") else "video"
                code, tgt, cps = core.TARGET_LANGS[v["tgt_lang"]]
                ctl.log(f"== Bước 1: lấy thoại ({mode}) -> dịch sang {tgt}")
                segs = core.transcribe(gem, self.video, self.info, mode, v["src_lang"], self.workdir, ctl,
                                       user_ctx=v["context"])
                if not segs:
                    raise RuntimeError("Gemini không trả về câu nào. Thử đổi 'Lấy thoại từ' hoặc kiểm tra video có tiếng/sub.")
                if mode == "audio":
                    segs = core.refine_with_audio(segs, self.video, ctl)
                ctl.log(f"[ASR] {len(segs)} câu")
                core.translate(gem, segs, v["src_lang"], tgt, cps, ctl, workdir=self.workdir, genre=v["genre"],
                               user_ctx=v["context"], careful=bool(v["careful"]), max_speed=float(v["max_speed"]),
                               expressive=bool(v["expressive"]), shorten=bool(v["shorten"]))
                ctl.progress(1.0, "Xong bước ① — kiểm tra/sửa bản dịch rồi bấm ②")
                self.q.put(("segs", segs))
            except core.Cancelled:
                self.q.put(("log", "Đã dừng."))
            except core.QuotaExhausted as e:
                self.q.put(("log", f"⚠ DỪNG VÌ HẾT HẠN MỨC: {e}"))
            except Exception as e:  # noqa
                if core.is_network_error(e) or "Mất kết nối" in str(e):
                    self.q.put(("log", f"⚠ LỖI KẾT NỐI: {e}\nKiểm tra mạng rồi bấm lại — phần đã xong được lưu, "
                                       "app chỉ làm tiếp phần còn thiếu."))
                    self.q.put(("status", "⚠ Lỗi kết nối — kiểm tra mạng rồi bấm lại để làm tiếp"))
                else:
                    self.q.put(("log", f"LỖI: {e}\n{traceback.format_exc()[-600:]}"))
                    self.q.put(("status", "⚠ Có lỗi — xem tab Nhật ký"))
            finally:
                self.q.put(("idle",))
        threading.Thread(target=work, daemon=True).start()

    def step2(self):
        if not self.segs or not self._check_ready():
            return
        for ent, emo, s in self.entries:
            s.trans = ent.get().strip() or s.text
            s.emotion = emo.get().strip()
        v = self._snapshot()
        if not self.sub_region:
            self.reset_sub_region(redraw=False)
        sub_region, extras = self.sub_region, list(self.extra_regions)
        vm = self._resolve_voice_map(v)
        main_sp = self._main_speaker()
        bi = bool(v["bilingual"])
        vm_desc = ", ".join(f"{k}→{self._voice_label(x)}" for k, x in vm.items())
        self._busy(True)
        self.btabs.set(BT_LOG)
        ctl = self._new_ctl()

        def work():
            try:
                code, tgt, _ = core.TARGET_LANGS[v["tgt_lang"]]
                base = os.path.splitext(self.video)[0]
                out = f"{base}_dub_{code}.mp4"
                segs = self.segs
                dub = None
                ctl.log("== Bước 2: " + ("lồng tiếng + " if v["do_dub"] else "") + "xuất video")
                for s_ in segs:                      # phụ đề hiện/ẩn theo giọng lồng của LẦN này (không lồng -> theo gốc)
                    s_.dub_start, s_.dub_end = -1.0, -1.0
                if v["do_dub"]:
                    gem = self._gemini(v, ctl)
                    if any(x == core.CLONE for x in vm.values()):
                        if v["tts_engine"] == ENGINE_VIENEU:
                            ctl.log("Cắt giọng mẫu của từng nhân vật để clone...")
                            for sp_, x in list(vm.items()):
                                if x == core.CLONE:
                                    src_sp = main_sp if v["voice_mode"] == VOICE_ONE else sp_
                                    vm[sp_] = core.CLONE + ":" + core.extract_speaker_ref(segs, src_sp, self.video,
                                                                                          self.workdir)
                        else:
                            auto = core.assign_voices(segs, v["male"], v["female"])
                            vm.update({sp_: auto[sp_] for sp_, x in vm.items() if x == core.CLONE})
                    ctl.log(f"Bộ đọc: {v['tts_engine']} · "
                            + ("Một giọng cho tất cả: " if v["voice_mode"] == VOICE_ONE else "Giọng theo nhân vật: ")
                            + vm_desc)
                    dub = core.build_dub(gem, segs, vm, tgt, self.info["dur"], v["max_speed"], self.video,
                                         float(v["orig_vol"]), self.workdir, int(v["threads"]),
                                         os.path.join(self.workdir, "dub.wav"), ctl,
                                         style_extra=(v["voice_style"] or "").strip(), auto_rapid=bool(v["auto_rapid"]),
                                         orig_gap_vol=float(v["orig_gap_vol"]), offset=float(v["dub_offset"]))
                ctl.progress(0.85, "Ghép video bằng ffmpeg")
                core.make_ass(segs, self.info["w"], self.info["h"], sub_region, v["font"], v["size"],
                              v["color"], os.path.join(self.workdir, "subs.ass"),
                              style="box" if v["sub_style"] == SUB_BOX else "outline",
                              box_opacity=float(v["box_opacity"]), bilingual=bi,
                              border_color=v["border_color"], border_px=float(v["box_border"]))
                core.write_srt(segs, f"{base}_dub_{code}.srt")
                core.render_video(self.video, out, self.info, self.workdir, ctl,
                                  blur_regions=([] if bi else [sub_region]) + extras, sub_region=sub_region,
                                  ass_name="subs.ass", do_blur=v["do_blur"], do_sub=v["do_sub"],
                                  dub_wav=dub, blur_sigma=int(v["blur"]), cover=0.0 if bi else float(v["cover"]),
                                  orig_vol=float(v["orig_gap_vol"]))
                ctl.progress(1.0, "Hoàn tất ✔")
                ctl.log(f"✔ Xong: {out}")
                self.q.put(("done", out))
            except core.Cancelled:
                self.q.put(("log", "Đã dừng."))
            except core.QuotaExhausted as e:
                self.q.put(("log", f"⚠ DỪNG VÌ HẾT HẠN MỨC: {e}"))
            except Exception as e:  # noqa
                if core.is_network_error(e) or "Mất kết nối" in str(e):
                    self.q.put(("log", f"⚠ LỖI KẾT NỐI: {e}\nKiểm tra mạng rồi bấm lại — phần đã xong được lưu, "
                                       "app chỉ làm tiếp phần còn thiếu."))
                    self.q.put(("status", "⚠ Lỗi kết nối — kiểm tra mạng rồi bấm lại để làm tiếp"))
                else:
                    self.q.put(("log", f"LỖI: {e}\n{traceback.format_exc()[-600:]}"))
                    self.q.put(("status", "⚠ Có lỗi — xem tab Nhật ký"))
            finally:
                self.q.put(("idle",))
        threading.Thread(target=work, daemon=True).start()

    def stop(self):
        if self.ctl:
            self.ctl.cancel.set()
            self.lbl_prog.configure(text="Đang dừng...")

    def open_output(self):
        p = self.last_out
        if not p or not os.path.exists(p):
            return
        if os.name == "nt":
            subprocess.Popen(f'explorer /select,"{os.path.normpath(p)}"')
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", p])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(p)])

    # ------------------------------------------------------------------ cập nhật UI từ thread
    def _log(self, msg):
        self.log_box.insert("end", msg + "\n")
        self.log_box.see("end")

    def _fill_segs(self):
        for w in self.seg_frame.winfo_children():
            w.destroy()
        self.entries = []
        if not self.segs:
            ctk.CTkLabel(self.seg_frame, text="Chưa có câu nào. Chọn video rồi bấm ① — lời thoại gốc và bản dịch sẽ hiện ở đây;\n"
                                              "sửa bản dịch trực tiếp ở cột bên phải trước khi bấm ②.",
                         text_color=MUTED, justify="left").grid(row=0, column=0, columnspan=6, sticky="w", padx=8, pady=16)
            return
        for c, t in enumerate(("#", "Thời gian", "Người nói", "Câu gốc", f"Lời thoại ({len(self.segs)} câu)",
                               "Cách đọc")):
            ctk.CTkLabel(self.seg_frame, text=t, font=self.f_bold, text_color=MUTED, anchor="w").grid(
                row=0, column=c, sticky="w", padx=4, pady=(0, 4))
        for i, s in enumerate(self.segs, 1):
            g = "♀" if s.gender == "female" else "♂"
            ctk.CTkLabel(self.seg_frame, text=str(i), width=28, anchor="e", text_color=MUTED).grid(row=i, column=0, padx=4)
            ctk.CTkLabel(self.seg_frame, text=f"{mmss(s.start)} → {mmss(s.end)}", font=self.f_small,
                         anchor="w").grid(row=i, column=1, sticky="w", padx=4)
            ctk.CTkLabel(self.seg_frame, text=f"{s.speaker} {g}", anchor="w").grid(row=i, column=2, sticky="w", padx=4)
            ctk.CTkLabel(self.seg_frame, text=s.text, wraplength=180, anchor="w", justify="left",
                         text_color=MUTED).grid(row=i, column=3, sticky="w", padx=4)
            ent = ctk.CTkEntry(self.seg_frame)
            ent.insert(0, s.trans)
            ent.grid(row=i, column=4, sticky="ew", padx=4, pady=2)
            emo = ctk.CTkEntry(self.seg_frame, width=110, placeholder_text="bình thường")
            if s.emotion:
                emo.insert(0, s.emotion)
            emo.grid(row=i, column=5, sticky="ew", padx=4, pady=2)
            self.entries.append((ent, emo, s))

    def _poll(self):
        try:
            while True:
                m = self.q.get_nowait()
                k = m[0]
                if k == "log":
                    self._log(m[1])
                elif k == "prog":
                    self.prog.set(m[1])
                    self.lbl_prog.configure(text=m[2])
                elif k == "segs":
                    self.segs = m[1]
                    self._fill_segs()
                    self._init_voice_map()
                    self._fill_speakers()
                    self.btabs.set(BT_SEGS)
                    self._schedule_preview()
                elif k == "box":
                    if m[1]:
                        self.sub_region = tuple(int(x) for x in m[1])
                        self._schedule_preview()
                        self._log("Đã đặt vùng sub theo Gemini - kéo lại nếu chưa vừa.")
                        self.lbl_prog.configure(text="Đã đặt vùng phụ đề theo Gemini")
                    else:
                        self._log("Gemini không thấy sub cứng trong các khung mẫu.")
                        self.lbl_prog.configure(text="Không thấy phụ đề cứng — tự vẽ vùng nếu cần")
                elif k == "done":
                    self.last_out = m[1]
                    self.btn_open.configure(state="normal")
                    if messagebox.askyesno("Xong", f"Đã xuất:\n{m[1]}\n\nMở thư mục chứa file?"):
                        self.open_output()
                elif k == "status":
                    self.lbl_prog.configure(text=m[1])
                elif k == "idle":
                    self._busy(False)
        except queue.Empty:
            pass
        self.after(100, self._poll)


if __name__ == "__main__":
    App().mainloop()
