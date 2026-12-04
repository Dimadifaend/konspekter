# -*- coding: utf-8 -*-
"""
Рукописный конспектер (Windows 10/11, локально и бесплатно).
Окно оформлено как экран телефона. Формат страницы: A5.
"""
import datetime
import json
import os
import queue
import random
import re
import threading
import tkinter as tk
import wave
from tkinter import messagebox, ttk

import numpy as np
import sounddevice as sd
from PIL import Image, ImageDraw, ImageFont, ImageTk

# ---------------- настройки программы ----------------
APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(APP_DIR, "conspects")
SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")

# размер окна "телефона" (если экран ноутбука низкий, уменьши PHONE_H, например до 600)
PHONE_W, PHONE_H = 360, 660
BEZEL = 10                   # толщина тёмной рамки телефона

SAMPLE_RATE = 16000          # частота записи
WHISPER_MODEL = "small"      # tiny / base / small / medium (меньше = быстрее, но хуже)
DPI = 300
FONT_PX = 56                 # размер почерка на странице
PAGE_W_MM, PAGE_H_MM = 148, 210   # формат А5

FONT_FILES = {               # встроенные шрифты Windows
    "Segoe Print": "segoepr.ttf",
    "Segoe Script": "segoesc.ttf",
    "Ink Free": "INKFREE.TTF",
}
INK_COLORS = {"Чёрный": (25, 25, 25), "Синий": (25, 60, 160)}
RULINGS = ["Клетка", "Линейка", "Чистый"]
DEFAULT_SETTINGS = {"font": "Segoe Print", "ink": "Синий", "ruling": "Линейка"}

PAPER = (253, 251, 245)
LINE_COLOR = (165, 200, 232)
MARGIN_COLOR = (230, 115, 115)

PHONE_BG = "#2b2b2b"
BG = "#f4f7f6"
GREEN = "#25c146"
GREEN_DARK = "#1f9e3a"
BLUE = "#9ecbe6"
BTN = "#b6ecd0"
HEAD_BG = "#c8f0f8"


# ---------------- настройки (сохраняются в JSON) ----------------
def load_settings():
    s = dict(DEFAULT_SETTINGS)
    if os.path.isfile(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, encoding="utf-8") as f:
                data = json.load(f)
            for key in DEFAULT_SETTINGS:
                if key in data:
                    s[key] = data[key]
        except (OSError, ValueError):
            pass
    return s


def save_settings(s):
    data = {key: s[key] for key in DEFAULT_SETTINGS}
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ---------------- рисование страницы ----------------
def mm(value):
    return int(round(value / 25.4 * DPI))


def load_font(name, size):
    folder = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    path = os.path.join(folder, FONT_FILES.get(name, ""))
    if not os.path.isfile(path):
        path = os.path.join(folder, "arial.ttf")
    return ImageFont.truetype(path, size)


def draw_paper(w, h, ruling, margin_x, line_h):
    img = Image.new("RGB", (w, h), PAPER)
    d = ImageDraw.Draw(img)
    if ruling == "Линейка":
        y = line_h
        while y < h:
            d.line([(0, y), (w, y)], fill=LINE_COLOR, width=2)
            y += line_h
    elif ruling == "Клетка":
        step = mm(5)
        for x in range(0, w, step):
            d.line([(x, 0), (x, h)], fill=LINE_COLOR, width=1)
        for y in range(0, h, step):
            d.line([(0, y), (w, y)], fill=LINE_COLOR, width=1)
    d.line([(margin_x, 0), (margin_x, h)], fill=MARGIN_COLOR, width=3)  # поле
    return img


def wrap_text(text, font, max_w):
    lines = []
    for para in text.split("\n"):
        words = para.split()
        if not words:
            lines.append("")
            continue
        cur = words[0]
        for word in words[1:]:
            candidate = cur + " " + word
            if font.getlength(candidate) <= max_w:
                cur = candidate
            else:
                lines.append(cur)
                cur = word
        lines.append(cur)
    return lines


def draw_handwritten(draw, line, x, y, font, ink):
    """Каждая буква чуть смещается, чтобы текст выглядел написанным от руки."""
    cx = float(x)
    for ch in line:
        if ch == " ":
            cx += font.getlength(" ")
            continue
        draw.text((round(cx + random.uniform(-1, 1)), round(y + random.uniform(-3, 3))),
                  ch, font=font, fill=ink, anchor="ls")
        cx += font.getlength(ch) + random.uniform(-1.5, 1.5)


def render_pages(title, text, s):
    w, h = mm(PAGE_W_MM), mm(PAGE_H_MM)
    ruling = s["ruling"]
    line_h = mm(10) if ruling == "Клетка" else mm(8)
    margin_x = mm(25)
    left, right = mm(32), w - mm(12)
    top, bottom = line_h * 3, h - mm(15)
    ink = INK_COLORS.get(s["ink"], INK_COLORS["Чёрный"])
    font = load_font(s["font"], FONT_PX)
    title_font = load_font(s["font"], FONT_PX + 16)

    pages = []
    img = draw_paper(w, h, ruling, margin_x, line_h)
    draw = ImageDraw.Draw(img)
    y = top
    if title:
        for tl in wrap_text(title, title_font, right - left):
            tw = title_font.getlength(tl)
            draw.text((int((w - tw) / 2), y), tl, font=title_font, fill=ink, anchor="ls")
            y += line_h
        y += line_h
    for line in wrap_text(text, font, right - left):
        if y > bottom:                       # начинаем новую страницу
            pages.append(img)
            img = draw_paper(w, h, ruling, margin_x, line_h)
            draw = ImageDraw.Draw(img)
            y = top
        draw_handwritten(draw, line, left, y, font, ink)
        y += line_h
    pages.append(img)
    return pages


# ---------------- запись звука ----------------
class Recorder:
    def __init__(self):
        self.chunks = []
        self.frames = 0
        self.paused = False
        self.stream = None
        self.rate = SAMPLE_RATE

    def _callback(self, indata, frames, time_info, status):
        if not self.paused:
            self.chunks.append(indata.copy())
            self.frames += frames

    def _open(self, rate):
        self.rate = rate
        self.stream = sd.InputStream(samplerate=rate, channels=1, dtype="int16",
                                     callback=self._callback)
        self.stream.start()

    def start(self):
        self.chunks, self.frames, self.paused = [], 0, False
        sd.query_devices(kind="input")       # выдаст ошибку, если микрофона нет
        try:
            self._open(SAMPLE_RATE)
        except Exception:
            # некоторые микрофоны не работают на 16 кГц: пишем на родной частоте
            native = int(sd.query_devices(kind="input")["default_samplerate"])
            self._open(native)

    def seconds(self):
        return self.frames / self.rate

    def stop(self):
        if self.stream is not None:
            self.stream.stop()
            self.stream.close()
            self.stream = None
        if not self.chunks:
            return np.zeros(0, dtype=np.int16)
        audio = np.concatenate(self.chunks).flatten()
        if self.rate != SAMPLE_RATE:         # пересчёт к 16 кГц
            n_new = int(len(audio) * SAMPLE_RATE / self.rate)
            audio = np.interp(np.linspace(0, len(audio) - 1, n_new),
                              np.arange(len(audio)), audio).astype(np.int16)
        return audio


def save_wav(path, audio):
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(audio.astype(np.int16).tobytes())


# ---------------- распознавание речи (локально) ----------------
_whisper_model = None


def get_model():
    global _whisper_model
    if _whisper_model is None:
        from faster_whisper import WhisperModel
        try:
            _whisper_model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
        except Exception as exc:
            raise RuntimeError(
                "Не удалось загрузить модель распознавания.\n"
                "При первом запуске нужен интернет (модель ~0,5 ГБ).\n\n" + str(exc)) from exc
    return _whisper_model


def transcribe(audio):
    model = get_model()
    segments, _info = model.transcribe(
        audio.astype(np.float32) / 32768.0,
        language="ru", vad_filter=True, beam_size=5)
    parts, prev_end = [], 0.0
    for seg in segments:
        chunk = seg.text.strip()
        if not chunk:
            continue
        if parts and seg.start - prev_end > 2.5:   # длинная пауза -> новый абзац
            parts.append("\n\n")
        parts.append(chunk + " ")
        prev_end = seg.end
    return "".join(parts).strip()


# ---------------- интерфейс ----------------
def make_button(parent, text, cmd, color, width=22, size=13):
    return tk.Button(parent, text=text, command=cmd, bg=color, activebackground=color,
                     font=("Segoe UI", size), width=width, relief="flat", cursor="hand2")


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Рукописный конспектер")
        self.configure(bg=PHONE_BG)
        self.resizable(False, False)
        x = (self.winfo_screenwidth() - PHONE_W) // 2
        y = max(0, (self.winfo_screenheight() - PHONE_H) // 3)
        self.geometry(f"{PHONE_W}x{PHONE_H}+{x}+{y}")
        self.protocol("WM_DELETE_WINDOW", self.on_close)

        self.settings = load_settings()
        self.recorder = Recorder()
        self.current = None        # {"name": ..., "folder": ...}
        self.audio = None
        self.text = ""             # текущий распознанный/отредактированный текст
        self.timer_id = None
        self.result_queue = None
        self._back = None

        # экран телефона: внутренняя область внутри тёмной рамки
        self.container = tk.Frame(self, bg=BG)
        self.container.pack(fill="both", expand=True, padx=BEZEL, pady=BEZEL)
        self.show_main()

    # ---- служебные методы ----
    def clear(self):
        if self.timer_id:
            self.after_cancel(self.timer_id)
            self.timer_id = None
        for w in self.container.winfo_children():
            w.destroy()

    def heading(self, text):
        tk.Label(self.container, text=text, font=("Segoe UI", 16, "bold"),
                 bg=HEAD_BG, padx=14, pady=4).pack(pady=(8, 8))

    def text_label(self, text, parent=None, size=13):
        return tk.Label(parent or self.container, text=text, font=("Segoe UI", size),
                        bg=BG, justify="center", wraplength=320)

    def btn(self, text, cmd, color=BTN, width=22, parent=None, size=13):
        return make_button(parent or self.container, text, cmd, color, width, size)

    def save_transcript(self):
        with open(os.path.join(self.current["folder"], "transcript.txt"),
                  "w", encoding="utf-8") as f:
            f.write(self.text)

    # ---- главный экран ----
    def show_main(self):
        self.clear()
        tk.Label(self.container, text="РУКОПИСНЫЙ\nКОНСПЕКТЕР", font=("Segoe UI", 18, "bold"),
                 bg=GREEN_DARK, fg="white", justify="center", padx=20, pady=18).pack(pady=(30, 12))
        self.text_label("Запишите лекцию и получите конспект в стиле тетради",
                        size=10).pack(pady=4)
        self.btn("НАЧАТЬ ЗАПИСЬ", self.start_recording, color=BLUE,
                 width=20, size=15).pack(pady=24, ipady=6)
        self.btn("Настройки оформления", self.show_settings, width=22).pack(pady=5)
        self.btn("Открыть папку конспектов", self.open_folder, width=22).pack(pady=5)
        self.btn("Выход", self.on_close, width=22).pack(pady=5)

    def open_folder(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        os.startfile(DATA_DIR)

    # ---- запись ----
    def start_recording(self):
        try:
            self.recorder.start()
        except Exception as exc:
            self.show_error("Устройство ввода не найдено.\nПодключите микрофон.\n\n"
                            f"(техническая информация: {exc})", self.start_recording)
            return
        self.show_recording()

    def show_recording(self):
        self.clear()
        self.heading("Запись лекции")
        row = tk.Frame(self.container, bg=BG)
        row.pack(pady=12)
        dot = tk.Canvas(row, width=22, height=22, bg=BG, highlightthickness=0)
        dot.create_oval(2, 2, 20, 20, fill="#e03a3e", outline="")
        dot.pack(side="left")
        self.status_lbl = tk.Label(row, text="Идет запись 00:00", font=("Segoe UI", 14), bg=BG)
        self.status_lbl.pack(side="left", padx=8)
        self.text_label("Говорите в микрофон.\nТекст появится после остановки записи.",
                        size=10).pack(pady=20)
        btns = tk.Frame(self.container, bg=BG)
        btns.pack(pady=50)
        self.pause_btn = self.btn("Пауза", self.toggle_pause, color="#e0e0e0",
                                  width=10, parent=btns)
        self.pause_btn.grid(row=0, column=0, padx=10)
        self.btn("Стоп", self.stop_recording, color="#dc3c40",
                 width=10, parent=btns).grid(row=0, column=1, padx=10)
        self.tick()

    def tick(self):
        secs = int(self.recorder.seconds())
        state = "Пауза" if self.recorder.paused else "Идет запись"
        self.status_lbl.config(text=f"{state} {secs // 60:02d}:{secs % 60:02d}")
        self.timer_id = self.after(500, self.tick)

    def toggle_pause(self):
        self.recorder.paused = not self.recorder.paused
        self.pause_btn.config(text="Продолжить" if self.recorder.paused else "Пауза")

    def stop_recording(self):
        self.audio = self.recorder.stop()
        if self.audio.size < SAMPLE_RATE:    # меньше секунды
            messagebox.showwarning("Запись", "Запись слишком короткая.")
            self.show_main()
            return
        self.show_name_screen()

    # ---- название записи ----
    def show_name_screen(self):
        self.clear()
        self.heading("Название записи")
        self.text_label("Введите название записи\n(например: Высшая математика)").pack(pady=(40, 10))
        self.name_entry = tk.Entry(self.container, font=("Segoe UI", 13), width=26, justify="center")
        self.name_entry.insert(0, "Лекция " + datetime.datetime.now().strftime("%d.%m.%Y"))
        self.name_entry.pack(pady=10, ipady=6)
        self.name_entry.focus_set()
        self.btn("Сохранить", self.process_audio, color=GREEN, width=16).pack(pady=30)
        self.btn("Отменить", self.show_main, width=16).pack()

    def process_audio(self):
        name = self.name_entry.get().strip() or "Лекция"
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M")
        safe = re.sub(r'[\\/:*?"<>|]+', "_", name)
        folder = os.path.join(DATA_DIR, f"{stamp}_{safe}")
        os.makedirs(folder, exist_ok=True)
        save_wav(os.path.join(folder, "lecture.wav"), self.audio)
        self.current = {"name": name, "folder": folder}
        self.start_transcription()

    # ---- распознавание ----
    def show_processing(self):
        self.clear()
        self.heading("Распознаю речь...")
        bar = ttk.Progressbar(self.container, mode="indeterminate", length=260)
        bar.pack(pady=60)
        bar.start(12)

    def start_transcription(self):
        self.show_processing()
        q = queue.Queue()
        self.result_queue = q
        audio = self.audio

        def work():
            try:
                q.put(("ok", transcribe(audio)))
            except Exception as exc:
                q.put(("err", str(exc)))

        threading.Thread(target=work, daemon=True).start()
        self.after(300, self.poll_result)

    def poll_result(self):
        try:
            status, payload = self.result_queue.get_nowait()
        except queue.Empty:
            self.after(300, self.poll_result)
            return
        if status == "err":
            self.show_error(f"Ошибка распознавания речи:\n{payload}", self.start_transcription)
            return
        self.text = payload
        self.save_transcript()
        self.show_result()
        if not payload:
            messagebox.showwarning("Текст не распознан",
                                   "В записи не найдено речи.\n"
                                   "Проверьте микрофон и попробуйте записать снова.")

    # ---- готовый конспект (фрейм 3) ----
    def show_result(self):
        self.clear()
        self.heading("Готовый конспект")
        self.preview = tk.Label(self.container, bg="#cccccc")
        self.preview.pack(pady=(4, 2))
        self.page_lbl = self.text_label("", size=10)
        self.page_lbl.pack()
        self.render_preview()

        self.btn("Редактировать", self.show_edit, width=22).pack(pady=4)
        self.btn("Сохранить", self.show_save, color="#d4ea7a", width=22).pack(pady=4)
        self.btn("Настройки оформления",
                 lambda: self.show_settings(back=self.show_result),
                 width=22).pack(pady=4)
        self.btn("В меню", self.show_main, width=22).pack(pady=4)

    def build_pages(self):
        return render_pages(f"Тема: {self.current['name']}", self.text, self.settings)

    def render_preview(self):
        pages = self.build_pages()
        thumb = pages[0].copy()
        thumb.thumbnail((190, 270))
        self._thumb = ImageTk.PhotoImage(thumb)   # ссылку обязательно храним
        self.preview.config(image=self._thumb)
        self.page_lbl.config(text=f"Страниц: {len(pages)}")

    # ---- редактирование (фрейм 6) ----
    def show_edit(self):
        self.clear()
        self.heading("Редактирование")
        box = tk.Frame(self.container, bg=BG)
        box.pack(padx=12, pady=6)
        self.editor = tk.Text(box, wrap="word", font=("Segoe UI", 12),
                              width=30, height=18, undo=True)
        sb = tk.Scrollbar(box, command=self.editor.yview)
        self.editor.config(yscrollcommand=sb.set)
        self.editor.pack(side="left", fill="y")
        sb.pack(side="left", fill="y")
        self.editor.insert("1.0", self.text)
        self.btn("Обновить", self.apply_edit, color=GREEN, width=22).pack(pady=10)
        self.btn("Назад", self.show_result, width=22).pack()

    def apply_edit(self):
        self.text = self.editor.get("1.0", "end").strip()
        self.save_transcript()
        self.show_result()

    # ---- сохранение (фрейм 5) ----
    def show_save(self):
        self.clear()
        self.heading("Сохранение")
        self.btn("Сохранить в PDF", self.save_pdf, color="#d4ea7a",
                 width=22, size=14).pack(pady=12, ipady=8)
        self.btn("Сохранить картинкой", self.save_png, color="#e6c48a",
                 width=22, size=14).pack(pady=12, ipady=8)
        self.btn("Печать", self.print_pdf, color=GREEN, width=22, size=14).pack(pady=12, ipady=8)
        self.btn("Назад", self.show_result, width=22).pack(pady=20)

    def export_pdf(self):
        pages = self.build_pages()
        path = os.path.join(self.current["folder"], "konspekt.pdf")
        pages[0].save(path, "PDF", resolution=DPI, save_all=True, append_images=pages[1:])
        return path

    def save_pdf(self):
        try:
            path = self.export_pdf()
        except OSError as e:
            messagebox.showerror("Ошибка", "Не удалось сохранить PDF.\n"
                                           "Возможно, файл открыт в другой программе. Закройте его.\n\n"
                                           f"{e}")
            return
        messagebox.showinfo("Готово", f"PDF сохранён:\n{path}")

    def save_png(self):
        pages = self.build_pages()
        try:
            for i, p in enumerate(pages, 1):
                p.save(os.path.join(self.current["folder"], f"konspekt_{i}.png"), dpi=(DPI, DPI))
        except OSError as e:
            messagebox.showerror("Ошибка", str(e))
            return
        messagebox.showinfo("Готово", f"Картинки сохранены в папку:\n{self.current['folder']}")

    def print_pdf(self):
        try:
            path = self.export_pdf()
            os.startfile(path)   # откроется PDF в программе по умолчанию
        except OSError as e:
            messagebox.showerror("Ошибка", f"Не удалось подготовить PDF для печати.\n\n{e}")
            return
        messagebox.showinfo("Печать",
                            "PDF открыт.\nНажмите Ctrl+P, выберите принтер, "
                            "формат A5, масштаб «По размеру страницы» или 100%.")

    # ---- настройки оформления (фрейм 4) ----
    def show_settings(self, back=None):
        self.clear()
        self._back = back if back else self.show_main
        self.heading("Настройки оформления")
        self.vars = {k: tk.StringVar(value=self.settings.get(k, DEFAULT_SETTINGS[k]))
                     for k in DEFAULT_SETTINGS}
        groups = [
            ("font", "Шрифт (почерк)", list(FONT_FILES)),
            ("ink", "Цвет чернил", list(INK_COLORS)),
            ("ruling", "Разлиновка", RULINGS),
        ]
        for key, title, values in groups:
            box = tk.LabelFrame(self.container, text=title, font=("Segoe UI", 11, "bold"),
                                bg=BG, padx=10, pady=4)
            box.pack(fill="x", padx=16, pady=4)
            for v in values:
                tk.Radiobutton(box, text=v, value=v, variable=self.vars[key], bg=BG,
                               activebackground=BG, font=("Segoe UI", 11),
                               anchor="w").pack(anchor="w")
        self.btn("Сохранить настройки", self.save_settings_and_back,
                 color=GREEN, width=22).pack(pady=(14, 6))
        self.btn("Назад", self._back, width=22).pack()

    def save_settings_and_back(self):
        for k, var in self.vars.items():
            self.settings[k] = var.get()
        save_settings(self.settings)
        self._back()

    # ---- экран ошибки (фрейм 8) ----
    def show_error(self, msg, retry):
        self.clear()
        tk.Label(self.container, text=msg, font=("Segoe UI", 12), bg="#bdbdbd",
                 padx=20, pady=16, justify="left", wraplength=300).pack(pady=90)
        self.btn("Повторить", retry, color="#5ccc2a", width=16).pack(pady=10)
        self.btn("В меню", self.show_main, width=16).pack()

    # ---- закрытие окна ----
    def on_close(self):
        if self.recorder.stream is not None:
            try:
                self.recorder.stop()
            except Exception:
                pass
        self.destroy()


if __name__ == "__main__":
    os.makedirs(DATA_DIR, exist_ok=True)
    App().mainloop()