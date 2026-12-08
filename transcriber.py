"""The transcribe tab (the "转录 / 录音" tab in app.py): drag-and-drop audio -> English text with
OpenAI Whisper, plus playback, 60/90 s recording and saving audio.
This file is a module only; start the program with: python app.py

Requirements:
    pip install -U av numpy tkinterdnd2 sounddevice
    Decoding, playback and format conversion use PyAV (no ffmpeg command-line tools).
    Transcription needs faster-whisper (pip install faster-whisper; openai-whisper also
    works): in this Python if it's installed, otherwise another Python on the computer
    that has it is used (see intensive_listening.find_external_python) - that's how the
    packaged .app works.
"""
import bisect
import importlib
import inspect
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import types
import wave
from tkinter import filedialog, messagebox, ttk

import av
import numpy as np
from tkinterdnd2 import DND_FILES

import app_paths
import audio_io
import intensive_listening
import ui_style
from i18n import tr

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".wma",
              ".webm", ".mp4", ".mkv", ".mov"}
DROP_HINT = tr("把音频或视频文件拖到这里（或点这里选择），然后点「开始转录」")
NO_WINDOW = intensive_listening.NO_WINDOW   # hide the helper Python's console on Windows
REC_DIR = app_paths.RECORDINGS_DIR
REC_LENGTHS = (60, 90)   # seconds
REC_CUSTOM_MINUTES = (0.5, 60.0)   # range for 「自定」, in minutes
TEXT_SIZES = (9, 36)   # range of the transcript font size


# Run by an external Python that has Whisper (when this one doesn't, e.g. the packaged .app):
# reads 16 kHz mono .npy audio, prints JSON lines: ["progress", phase, pct] and
# ["seg", start, end, text]. Cancel = the app kills the process.
TRANSCRIBE_HELPER = intensive_listening.FW_LOADER + r"""
import inspect, json, types, warnings
warnings.filterwarnings("ignore")
import numpy as np

def emit(*a):
    print(json.dumps(a), flush=True)

audio_path, name = sys.argv[1:3]
audio = np.load(audio_path)
try:
    model = load_fw(name)
except ImportError:
    model = None
if model:   # faster-whisper: segments come one by one, progress = how far into the audio
    emit("progress", "转录中", 0)
    segs, info = model.transcribe(audio, language="en", beam_size=1)
    for s in segs:
        emit("progress", "转录中", min(100.0, 100.0 * s.end / max(info.duration, 1e-6)))
        emit("seg", s.start, s.end, s.text.strip())
    sys.exit()

import torch, whisper, whisper.transcribe

class Bar:   # tqdm stand-in that reports progress
    def __init__(self, *a, total=None, unit="", **k):
        self.total, self.n, self.last = total or 0, 0, -1
        self.phase = "转录中" if unit == "frames" else "下载模型"
    def update(self, n=1):
        self.n += n
        if self.total:
            pct = min(100.0, 100.0 * self.n / self.total)
            if int(pct) != self.last:
                self.last = int(pct)
                emit("progress", self.phase, pct)
    def __enter__(self): return self
    def __exit__(self, *e): return False
    def __getattr__(self, name): return lambda *a, **k: None

for mod in (whisper, sys.modules["whisper.transcribe"]):  # attribute is the function
    t = getattr(mod, "tqdm", None)
    if inspect.ismodule(t):
        mod.tqdm = types.SimpleNamespace(tqdm=Bar)
    elif t is not None:
        mod.tqdm = Bar

device = "cuda" if torch.cuda.is_available() else "cpu"
model = whisper.load_model(name, device=device)
emit("progress", "转录中", 0)
r = model.transcribe(audio, language="en", task="transcribe",
                     verbose=False, fp16=device == "cuda")
for s in r["segments"]:
    emit("seg", s["start"], s["end"], s["text"].strip())
"""


class Cancelled(Exception):
    pass


# Words ending in "." that don't end a sentence
ABBREVIATIONS = {"mr.", "mrs.", "ms.", "dr.", "st.", "prof.", "jr.", "sr.", "vs.", "etc.",
                 "e.g.", "i.e.", "u.s.", "u.k.", "a.m.", "p.m.", "no.", "mt.", "gen.", "sen.", "rep."}


def ends_sentence(text):
    """True when text ends with . ? ! (quotes and brackets after it are allowed),
    but not when the last word is a short form such as "Mr." or "St."."""
    t = text.rstrip().rstrip("\"')]»”’")
    if not t or t[-1] not in ".?!…":
        return False
    if t[-1] == "." and t.split()[-1].lower().lstrip("\"'(“‘") in ABBREVIATIONS:
        return False
    return True


def merge_sentences(segments, max_gap=2.0, max_len=30.0):
    """Join Whisper's short, caption-sized segments into whole sentences.
    segments: list of (start, end, text). A sentence ends at . ? !; a long pause
    (over max_gap seconds) or a sentence over max_len seconds also starts a new line,
    so text without punctuation doesn't grow forever."""
    out = []
    cur = None     # [start, end, text] being built
    for start, end, text in segments:
        text = text.strip()
        if not text:
            continue
        if cur and (start - cur[1] > max_gap or end - cur[0] > max_len):
            out.append(tuple(cur))
            cur = None
        if cur:
            cur[1] = end
            cur[2] += " " + text
        else:
            cur = [start, end, text]
        if ends_sentence(text):
            out.append(tuple(cur))
            cur = None
    if cur:
        out.append(tuple(cur))
    return out


def media_duration(path):
    """Length in seconds (0.0 if unknown)."""
    with av.open(path) as c:
        if c.duration:
            return c.duration / av.time_base
        s = c.streams.audio[0]
        return float(s.duration * s.time_base) if s.duration else 0.0


class Player:
    """Plays any file PyAV can read: PyAV decodes to PCM, sounddevice plays it."""
    SR, CH = 44100, 2   # output sample rate, channels (int16)

    def __init__(self):
        self.path = None
        self.duration = 0.0
        self._start = 0.0         # position (sec) where the current decode run began
        self._frames = 0          # frames written since _start
        self._thread = None
        self._stop = threading.Event()
        self._paused = threading.Event()
        self.ended = False
        self.error = None

    @property
    def playing(self):
        return bool(self._thread and self._thread.is_alive() and not self._paused.is_set())

    @property
    def position(self):
        return min(self._start + self._frames / self.SR, self.duration or float("inf"))

    def load(self, path):
        self.stop()
        self.path, self._start, self._frames = path, 0.0, 0
        try:
            self.duration = media_duration(path)
        except Exception:
            self.duration = 0.0   # unknown; the app fills it in from the transcript

    def play(self, pos=None, paused=False):
        if not self.path:
            return
        if pos is None:
            if self._thread and self._thread.is_alive():   # resume from pause
                self._paused.clear()
                return
            pos = 0.0 if self.ended else self.position
        self.stop()
        self._start, self._frames = max(0.0, pos), 0
        self.ended, self.error = False, None
        self._stop = threading.Event()   # one per run, so a slow old thread can't resume
        if paused:
            self._paused.set()
        else:
            self._paused.clear()
        self._thread = threading.Thread(target=self._run,
                                        args=(self.path, self._start, self._stop), daemon=True)
        self._thread.start()

    def pause(self):
        self._paused.set()

    def seek(self, pos):
        if self._thread and self._thread.is_alive():
            self.play(pos, paused=self._paused.is_set())
        else:
            self._start, self._frames, self.ended = max(0.0, pos), 0, False

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None

    def _pcm(self, path, start, stop):
        """Yield int16 interleaved PCM bytes from `start` seconds to the end."""
        with av.open(path) as c:
            stream = c.streams.audio[0]
            if start > 0:   # lands on a packet at or before `start`; the rest is trimmed below
                c.seek(int(start / stream.time_base), stream=stream)
            rs = av.AudioResampler(format="s16", layout="stereo", rate=self.SR)
            skip = None     # output frames still to drop before `start`
            for frame in c.decode(stream):
                if stop.is_set():
                    return
                if skip is None:
                    t = frame.time
                    skip = max(0, round((start - t) * self.SR)) if t is not None else 0
                for out in rs.resample(frame):
                    data = out.to_ndarray().reshape(-1, self.CH)
                    if skip:
                        drop = min(skip, len(data))
                        data, skip = data[drop:], skip - drop
                    if len(data):
                        yield data.tobytes()
            for out in rs.resample(None):   # flush
                yield out.to_ndarray().reshape(-1, self.CH).tobytes()

    def _run(self, path, start, stop):
        frame_bytes = 2 * self.CH
        pcm = self._pcm(path, start, stop)
        try:
            try:
                import sounddevice as sd
            except ImportError:
                raise RuntimeError(tr("没有安装 sounddevice，请运行："
                                   "pip install sounddevice")) from None
            # If opening fails, re-initialize audio and try once more; while playing, nobody else may re-initialize (see audio_io)
            with audio_io.call(sd.RawOutputStream, samplerate=self.SR, channels=self.CH,
                               dtype="int16") as stream, audio_io.in_use():
                while not stop.is_set():
                    if self._paused.is_set():
                        if stream.active:
                            stream.stop()
                        stop.wait(0.05)
                        continue
                    if not stream.active:
                        stream.start()
                    data = next(pcm, None)
                    if data is None:
                        if not stop.is_set():
                            self.ended = True
                        break
                    stream.write(data)
                    if stop.is_set():   # a newer run owns _frames now
                        break
                    self._frames += len(data) // frame_bytes
        except Exception as e:
            if not stop.is_set():
                self.error = str(e)
        finally:
            pcm.close()   # closes the file


OUT_CODECS = {".wav": "pcm_s16le", ".mp3": "libmp3lame", ".m4a": "aac", ".flac": "flac"}


def convert_audio(src, dst):
    """Re-encode the first audio stream of `src` into `dst` (format from the extension)."""
    ext = os.path.splitext(dst)[1].lower()
    if ext not in OUT_CODECS:
        raise ValueError(tr("不支持的格式：{ext}，请用 wav / mp3 / m4a / flac", ext=ext or tr("（没有扩展名）")))
    tmp = dst + ".part" + ext   # write aside first so a failure doesn't leave half a file
    try:
        with av.open(src) as inp, av.open(tmp, "w") as out:
            ins = inp.streams.audio[0]
            rate = ins.rate or 44100
            if ext == ".mp3" and rate not in (32000, 44100, 48000):
                rate = 44100            # MP3 only allows a few sample rates
            layout = "mono" if ins.channels == 1 else "stereo"
            st = out.add_stream(OUT_CODECS[ext], rate=rate, layout=layout)
            if ext in (".mp3", ".m4a"):
                st.bit_rate = 192000
            cc = st.codec_context
            rs = av.AudioResampler(format=cc.codec.audio_formats[0].name, layout=layout,
                                   rate=rate, frame_size=cc.frame_size or None)

            def write(frames):
                for f in frames:
                    f.pts = None        # let the encoder number the packets
                    out.mux(st.encode(f))

            for frame in inp.decode(ins):
                write(rs.resample(frame))
            write(rs.resample(None))
            out.mux(st.encode(None))    # flush the encoder
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


class Recorder:
    """Records the default microphone to a mono WAV, stopping itself after `limit` seconds.
    Audio goes to the file while recording (via a writer thread), so long recordings
    don't pile up in memory."""
    SR = 44100

    def __init__(self):
        self._stream = None
        self._queue = None
        self._writer = None
        self._wav = None
        self.frames = 0
        self.limit = 0
        self.path = None

    @property
    def active(self):
        return self._stream is not None          # started and not yet finished

    @property
    def elapsed(self):
        return self.frames / self.SR

    @property
    def time_up(self):
        return self.active and self.frames >= self.limit * self.SR

    def start(self, seconds, path):
        import sounddevice as sd
        self.frames = 0
        self.limit, self.path = seconds, path
        max_frames = int(seconds * self.SR)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        wav = wave.open(path, "wb")
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(self.SR)
        q = queue.Queue()

        def callback(indata, frames, time_info, status):
            take = min(frames, max_frames - self.frames)
            if take > 0:
                q.put(bytes(indata)[:take * 2])   # int16 mono = 2 bytes/frame
                self.frames += take
            if self.frames >= max_frames:
                raise sd.CallbackStop

        def write():   # disk writes stay out of the audio callback
            while (chunk := q.get()) is not None:
                wav.writeframes(chunk)

        try:
            # If opening fails, re-initialize audio and try once more (see audio_io)
            self._stream = audio_io.call(sd.RawInputStream, samplerate=self.SR, channels=1,
                                         dtype="int16", callback=callback)
        except Exception:
            wav.close()
            os.remove(path)
            raise
        audio_io.busy_begin()  # While recording, nobody else may re-initialize audio
        self._wav, self._queue = wav, q
        self._writer = threading.Thread(target=write, daemon=True)
        self._writer.start()
        self._stream.start()

    def finish(self):
        """Stop (if still running), finish the WAV and return its path (None if empty)."""
        if not self._stream:
            return None
        try:
            self._stream.stop()
            self._stream.close()
        except Exception:  # The mic went away mid-recording: still save what was recorded
            audio_io.log.exception("Error while stopping recording")
        finally:
            audio_io.busy_end()
        self._stream = None
        self._queue.put(None)      # tell the writer it's done, then wait for it
        self._writer.join()
        self._wav.close()
        self._wav = self._queue = self._writer = None
        if not self.frames:
            os.remove(self.path)
            return None
        return self.path


class App:
    def __init__(self, root, parent=None, settings=None):
        """parent: a frame to build into (e.g. a tab in app.py); None = own window.
        settings: the settings dict shared with 精听 (settings.json): the Whisper model
        (chosen in ⚙ 设置) and the recording length live there."""
        self.root = root
        self.settings = settings if settings is not None else intensive_listening.load_settings()
        self.get_model = lambda: self.settings["whisper_model"]
        self.embedded = parent is not None
        parent = parent or root
        if not self.embedded:
            root.title(tr("转录 / 录音 - Whisper"))
            root.geometry("760x580")
        self.base_title = root.title()
        self._worker_thread = None

        self._models = intensive_listening._whisper_models  # loaded models, shared with 精听
        self._busy = False
        self._cancel = threading.Event()
        self._events = queue.Queue()
        self._patched = False
        self.current_file = None
        self.segments = []         # list of (start_sec, end_sec, text)
        self.player = Player()
        self._seeking = False      # True while the user drags the seek slider
        self._cur_line = None      # transcript line highlighted for playback
        self.recorder = Recorder()

        ui_style.apply(root)
        P = ui_style.PAD
        BW = 11   # Width of the left-most button in each row, so the three rows line up
        # Transcript fonts: changing these Font objects resizes the text at once
        size = self.settings["text_size"]
        self.text_font = tkfont.Font(root, family=ui_style.TEXT_FONT, size=size)
        self.ts_font = tkfont.Font(root, family=ui_style.TEXT_FONT, size=max(size - 2, TEXT_SIZES[0]))

        # --- top bar ---
        top = self.top = ttk.Frame(parent, padding=(P, P, P, P))
        top.pack(fill="x")
        self.open_btn = ttk.Button(top, text=tr("打开文件…"), command=self.browse)
        self.open_btn.pack(side="left")
        self.ts_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(top, text=tr("显示时间戳"), variable=self.ts_var,
                        command=self.render).pack(side="left", padx=12)
        # Text size: A- / A+ (also Ctrl + mouse wheel, Ctrl + = / Ctrl + - in the text)
        ttk.Button(top, text="A−", width=2, style="Small.TButton", takefocus=False,
                   command=lambda: self.change_text_size(-1)).pack(side="left")
        ttk.Button(top, text="A+", width=2, style="Small.TButton", takefocus=False,
                   command=lambda: self.change_text_size(1)).pack(side="left", padx=(0, 12))
        # The recognition model is chosen only in ⚙ 设置 (shared with the subtitles); here we just show which one is in use
        self.model_label = ttk.Label(top, style="Hint.TLabel")
        self.model_label.pack(side="left")
        self.save_audio_btn = ttk.Button(top, text=tr("保存音频…"), command=self.save_audio)
        self.save_audio_btn.pack(side="right")
        ttk.Button(top, text=tr("保存文字…"), command=self.save).pack(side="right", padx=4)
        ttk.Button(top, text=tr("复制文字"), command=self.copy).pack(side="right")

        # --- drop zone ---
        self.drop = ui_style.drop_zone(parent, DROP_HINT)
        self.drop.pack(fill="x", padx=P)
        self.drop.bind("<Button-1>", lambda e: None if self._busy or self.recorder.active
                       else self.browse())
        for w in (self.drop, parent):
            w.drop_target_register(DND_FILES)
            w.dnd_bind("<<Drop>>", self.on_drop)

        # --- recorder ---
        rec = ttk.Frame(parent, padding=(P, P, P, 0))
        rec.pack(fill="x")
        self.rec_btn = ttk.Button(rec, text=tr("● 录音"), width=BW, command=self.toggle_record)
        self.rec_btn.pack(side="left")
        # Length: 60 / 90 s, or "自定 N 分钟" (custom N minutes); the choice is saved in settings.json
        choice = str(self.settings["rec_length"])
        choices = [str(n) for n in REC_LENGTHS] + ["custom"]
        self.rec_choice = tk.StringVar(value=choice if choice in choices else choices[0])
        self.rec_radios = [ttk.Radiobutton(rec, text=tr("{n} 秒", n=n), value=str(n),
                                           variable=self.rec_choice) for n in REC_LENGTHS]
        self.rec_radios.append(ttk.Radiobutton(rec, text=tr("自定"), value="custom",
                                               variable=self.rec_choice))
        for r in self.rec_radios:
            r.pack(side="left", padx=(10, 0))
        lo, hi = REC_CUSTOM_MINUTES
        self.rec_min_var = tk.StringVar(value=f"{self.settings['rec_custom_min']:g}")
        self.rec_min_spin = ttk.Spinbox(rec, from_=lo, to=hi, increment=0.5, width=5,
                                        textvariable=self.rec_min_var,
                                        command=self._on_rec_minutes)
        self.rec_min_spin.pack(side="left", padx=(4, 2))
        self.rec_min_spin.bind("<Return>", lambda e: self._on_rec_minutes())
        self.rec_min_spin.bind("<FocusOut>", lambda e: self._on_rec_minutes())
        ttk.Label(rec, text=tr("分钟")).pack(side="left")
        self.rec_radios.append(self.rec_min_spin)   # disabled together while recording
        self.rec_dot = tk.Label(rec, text="", fg=ui_style.REC, width=6, anchor="w",
                                font=(ui_style.FONT, 10, "bold"))
        self.rec_dot.pack(side="left", padx=(8, 0))
        self.auto_tx = tk.BooleanVar(value=True)
        ttk.Checkbutton(rec, text=tr("录完自动转录"),
                        variable=self.auto_tx).pack(side="right")
        self.rec_time = tk.StringVar(value="00:00 / 01:00")
        ttk.Label(rec, textvariable=self.rec_time, width=16, anchor="e").pack(side="right")
        self.rec_bar = ttk.Progressbar(rec, mode="determinate", maximum=100)
        self.rec_bar.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.rec_choice.trace_add("write", lambda *a: self._on_rec_choice())

        # --- start / cancel + progress ---
        ctl = ttk.Frame(parent, padding=(P, P, P, 0))
        ctl.pack(fill="x")
        self.start_btn = ttk.Button(ctl, text=tr("开始转录"), width=BW, command=self.start)
        self.start_btn.pack(side="left")
        self.cancel_btn = ttk.Button(ctl, text=tr("取消"), width=8, command=self.cancel)
        self.cancel_btn.pack(side="left", padx=(4, 12))
        self.pct = tk.StringVar(value="0%")
        ttk.Label(ctl, textvariable=self.pct, width=13, anchor="e").pack(side="right")
        self.progress = ttk.Progressbar(ctl, mode="determinate", maximum=100)
        self.progress.pack(side="left", fill="x", expand=True, padx=(0, 6))

        # --- audio player ---
        ply = ttk.Frame(parent, padding=(P, P, P, 0))
        ply.pack(fill="x")
        self.play_btn = ttk.Button(ply, text=tr("▶ 播放"), width=BW, command=self.toggle_play)
        self.play_btn.pack(side="left")
        self.stop_btn = ttk.Button(ply, text=tr("■ 停止"), width=8, command=self.stop_play)
        self.stop_btn.pack(side="left", padx=(4, 12))
        self.time_var = tk.StringVar(value="00:00 / 00:00")
        ttk.Label(ply, textvariable=self.time_var, width=13, anchor="e").pack(side="right")
        self.seek_var = tk.DoubleVar(value=0)
        self.seek = ttk.Scale(ply, from_=0, to=1, variable=self.seek_var,
                              command=self._on_seek_drag)
        self.seek.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.seek.bind("<ButtonPress-1>", lambda e: setattr(self, "_seeking", True))
        self.seek.bind("<ButtonRelease-1>", self._on_seek_release)

        # --- output text ---
        frame = ttk.Frame(parent, padding=(P, P, P, 4))
        frame.pack(fill="both", expand=True)
        self.text = tk.Text(frame, wrap="word", font=self.text_font, undo=True,
                            relief="flat", padx=8, pady=6, spacing1=2, spacing3=2,
                            highlightthickness=1, highlightbackground=ui_style.DROP_BORDER,
                            highlightcolor=ui_style.ACCENT)
        sb = ttk.Scrollbar(frame, command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        self.text.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.text.tag_configure("ts", foreground=ui_style.ACCENT, underline=True,
                                font=self.ts_font)
        self.text.tag_configure("now", background="#fff3b0")
        # click a timestamp (or double-click any line) to play from there
        self.text.tag_bind("ts", "<Button-1>", self._on_text_click)
        self.text.tag_bind("ts", "<Enter>", lambda e: self.text.config(cursor="hand2"))
        self.text.tag_bind("ts", "<Leave>", lambda e: self.text.config(cursor="xterm"))
        self.text.bind("<Double-Button-1>", self._on_text_click)
        self.text.bind("<Control-MouseWheel>",
                       lambda e: self.change_text_size(1 if e.delta > 0 else -1) or "break")
        for keys, step in (("<Control-equal>", 1), ("<Control-plus>", 1), ("<Control-minus>", -1)):
            self.text.bind(keys, lambda e, step=step: self.change_text_size(step) or "break")

        # --- status bar ---
        self.status = tk.StringVar(value=tr("拖入或录一段音频开始"))
        ttk.Label(parent, textvariable=self.status, foreground=ui_style.OK,
                  padding=(P, 0, P, P)).pack(fill="x")

        self._update_buttons()
        if not self.embedded:
            root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self._poll)

    def shutdown(self):
        self.player.stop()
        self.recorder.finish()   # keep whatever was recorded so far

    def on_close(self):
        self.shutdown()
        self.root.destroy()

    # ---------- recording ----------
    def toggle_record(self):
        if self.recorder.active:
            self._finish_record()   # stopped early by the user
            return
        if self._busy:
            return
        self.player.stop()          # don't record our own playback
        name = time.strftime("rec_%Y%m%d_%H%M%S.wav")
        self._on_rec_minutes()      # take a custom length that was typed but not confirmed
        seconds = self.rec_seconds()
        try:
            self.recorder.start(seconds, os.path.join(REC_DIR, name))
        except Exception as e:
            messagebox.showerror(tr("录音失败"), tr("打不开麦克风：\n{e}", e=e))
            return
        self.status.set(tr("正在录音（{t}，到时间自动停止；点「停止录音」可提前结束）", t=self.fmt_time(seconds)))
        self._update_buttons()

    def rec_seconds(self):
        """The chosen recording length in seconds."""
        if self.rec_choice.get() == "custom":
            return int(round(self.settings["rec_custom_min"] * 60))
        return int(self.rec_choice.get())

    def _on_rec_choice(self):
        self.settings["rec_length"] = self.rec_choice.get()
        intensive_listening.save_settings(self.settings)
        self._refresh_recorder()

    def _on_rec_minutes(self):
        """Custom minutes edited: clamp, remember, and pick 「自定」 if the value changed."""
        lo, hi = REC_CUSTOM_MINUTES
        old = self.settings["rec_custom_min"]
        try:
            minutes = round(min(hi, max(lo, float(self.rec_min_var.get()))) * 2) / 2
        except ValueError:
            minutes = old            # not a number: put the old value back
        self.rec_min_var.set(f"{minutes:g}")
        if minutes != old:
            self.settings["rec_custom_min"] = minutes
            if self.rec_choice.get() != "custom":
                self.rec_choice.set("custom")   # saves via _on_rec_choice
            else:
                intensive_listening.save_settings(self.settings)
        self._refresh_recorder()

    def _finish_record(self):
        try:
            path = self.recorder.finish()
        except Exception as e:
            messagebox.showerror(tr("录音失败"), str(e))
            path = None
        self._update_buttons()
        if not path:
            self.status.set(tr("录音已停止，没有录到声音"))
            return
        self.select(path)
        self.status.set(tr("录好了 {t}，已存到 {path}", t=self.fmt_time(self.recorder.elapsed), path=path))
        if self.auto_tx.get():
            self.start()

    def _refresh_recorder(self):
        r = self.recorder
        total = r.limit if r.active else self.rec_seconds()
        done = r.elapsed if r.active else 0
        self.rec_time.set(f"{self.fmt_time(done)} / {self.fmt_time(total)}")
        self.rec_bar["value"] = 100 * done / total if total else 0
        self.rec_btn.config(text=tr("■ 停止录音") if r.active else tr("● 录音"),
                            state="disabled" if self._busy and not r.active else "normal")
        for rb in self.rec_radios:
            rb.config(state="disabled" if r.active else "normal")
        # blinking red dot while recording (dot toggles every 0.5s, "REC" stays)
        if r.active:
            dot = "●" if int(time.time() * 2) % 2 == 0 else "  "
            self.rec_dot.config(text=tr("{dot} 录音中", dot=dot))
            self.root.title(tr("● 录音中 - {title}", title=self.base_title))
        elif self.rec_dot.cget("text"):
            self.rec_dot.config(text="")
            self.root.title(self.base_title)

    # ---------- playback ----------
    def toggle_play(self):
        if not self.player.path:
            return
        if self.player.playing:
            self.player.pause()
        else:
            self.player.play()
        self._refresh_player()

    def stop_play(self):
        self.player.stop()
        self.player.seek(0)
        self._refresh_player()

    def play_from(self, sec):
        self.player.play(sec)
        self._refresh_player()

    def _on_seek_drag(self, value):
        if self._seeking:  # show the target time while dragging
            self.time_var.set(f"{self.fmt_time(float(value))} / "
                              f"{self.fmt_time(self.player.duration)}")

    def _on_seek_release(self, event):
        self._seeking = False
        self.player.seek(self.seek_var.get())
        self._refresh_player()

    def _on_text_click(self, event):
        line = int(self.text.index(f"@{event.x},{event.y}").split(".")[0])
        if 1 <= line <= len(self.segments):   # one segment per line
            self.play_from(self.segments[line - 1][0])
            return "break"

    def _refresh_player(self):
        p = self.player
        if p.error:
            self.status.set(tr("播放出错：{err}", err=p.error))
            p.error = None
        has_file = bool(p.path)
        self.play_btn.config(text=tr("❚❚ 暂停") if p.playing else tr("▶ 播放"),
                             state="normal" if has_file else "disabled")
        self.stop_btn.config(state="normal" if has_file else "disabled")
        self.seek.config(to=max(p.duration, 1))
        pos = p.position
        if not self._seeking:
            self.seek_var.set(pos)
            self.time_var.set(f"{self.fmt_time(pos)} / {self.fmt_time(p.duration)}")
        self._highlight(pos if (p.playing or pos > 0) else None)

    def _highlight(self, pos):
        line = None
        if pos is not None and self.segments:
            i = bisect.bisect_right([s[0] for s in self.segments], pos) - 1
            if i >= 0 and pos <= self.segments[i][1] + 0.5:
                line = i + 1
        if line == self._cur_line:
            return
        self.text.tag_remove("now", "1.0", "end")
        if line:
            self.text.tag_add("now", f"{line}.0", f"{line}.end")
            if self.player.playing:
                self._show_line(line)
        self._cur_line = line

    def _show_line(self, line):
        """Scroll so the whole of a (possibly wrapped) line is visible. see() would only
        show its first row, so a long sentence at the bottom was cut off. When the line
        isn't fully visible, put the line before it at the top: the current sentence then
        has the previous one above it and room for the next ones below."""
        t = self.text
        t.update_idletasks()
        bottom = t.winfo_height() - int(t.cget("pady")) - int(t.cget("highlightthickness"))

        def fully_visible():
            # dlineinfo gives only the visible part of a cut-off row, so measure the
            # whole line's height (all its wrapped rows) with count ... ypixels
            first = t.dlineinfo(f"{line}.0")
            if not first or first[1] < 0:
                return False
            height = t.count(f"{line}.0", f"{line + 1}.0", "ypixels")
            height = height[0] if isinstance(height, tuple) else (height or 0)
            return first[1] + height <= bottom

        if fully_visible():
            return
        t.yview(f"{max(line - 1, 1)}.0")
        if not fully_visible():          # window too short for both lines: current one on top
            t.yview(f"{line}.0")

    # ---------- timestamps ----------
    @staticmethod
    def fmt_time(sec):
        sec = int(sec)
        h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
        return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

    def insert_segment(self, seg):
        start, end, text = seg
        if self.ts_var.get():
            self.text.insert("end", f"[{self.fmt_time(start)} - {self.fmt_time(end)}] ", "ts")
        self.text.insert("end", text + "\n")

    def render(self):
        """Redraw all segments (used when the timestamp toggle changes)."""
        self.text.delete("1.0", "end")
        for seg in self.segments:
            self.insert_segment(seg)
        self._cur_line = None   # re-apply playback highlight on next tick

    # ---------- input ----------
    def on_drop(self, event):
        files = self.root.tk.splitlist(event.data)  # handles paths with spaces
        if files:
            self.select(files[0])

    def browse(self):
        path = filedialog.askopenfilename(
            filetypes=[(tr("音频/视频"), " ".join("*" + e for e in sorted(AUDIO_EXTS))),
                       (tr("所有文件"), "*.*")])
        if path:
            self.select(path)

    def select(self, path):
        """Pick a file; transcription only begins when Start is clicked."""
        if self._busy:
            self.status.set(tr("正在转录，先点「取消」再换文件"))
            return
        if self.recorder.active:
            self.status.set(tr("正在录音，先停止录音再换文件"))
            return
        if not os.path.isfile(path):
            messagebox.showerror(tr("错误"), tr("不是文件：\n{path}", path=path))
            return
        if os.path.splitext(path)[1].lower() not in AUDIO_EXTS:
            if not messagebox.askyesno(tr("未知类型"),
                                       tr("这看起来不像音频文件，还是要用它吗？")):
                return
        self.current_file = path
        self.player.load(path)
        self.segments = []
        self.text.delete("1.0", "end")
        self._cur_line = None
        self._show_file(tr("点「开始转录」把它转成文字"))
        self._set_progress(0)
        self.status.set(tr("文件已就绪，可以播放，或点「开始转录」"))
        self._update_buttons()

    # ---------- start / cancel ----------
    def _update_buttons(self):
        locked = self._busy or self.recorder.active
        self.start_btn.config(state="normal" if self.current_file and not locked
                              else "disabled")
        self.cancel_btn.config(state="normal" if self._busy else "disabled")
        self.open_btn.config(state="disabled" if locked else "normal")
        self.save_audio_btn.config(state="normal" if self.current_file and
                                   not self.recorder.active else "disabled")
        self._refresh_recorder()

    def _set_progress(self, pct):
        self.progress["value"] = pct
        self.pct.set(f"{int(pct)}%")

    def start(self):
        if self._busy or not self.current_file:
            return
        self._busy = True
        self._cancel.clear()
        self.segments = []
        self.text.delete("1.0", "end")
        self._cur_line = None
        self._set_progress(0)
        self._update_buttons()
        self._worker_thread = threading.Thread(
            target=self._worker, args=(self.current_file, self.get_model()), daemon=True)
        self._worker_thread.start()

    def cancel(self):
        if self._busy:
            self._cancel.set()
            self.cancel_btn.config(state="disabled")
            self.status.set(tr("正在取消……"))

    # ---------- whisper progress hook ----------
    def _make_bar_class(self):
        """A tqdm stand-in: Whisper reports progress to it, and it raises on cancel.
        Only our own worker thread is tracked, so other Whisper users in the same
        process (e.g. the 精听 subtitles in app.py) are left alone."""
        app = self

        class Bar:
            def __init__(self, *args, total=None, unit="", **kwargs):
                self.total = total or 0
                self.n = 0
                self.mine = threading.current_thread() is app._worker_thread
                # "frames" = transcription, "iB" = model download
                self.phase = "转录中" if unit == "frames" else "下载模型"

            def update(self, n=1):
                if not self.mine:
                    return
                if app._cancel.is_set():
                    raise Cancelled()
                self.n += n
                if self.total:
                    app._events.put(("progress", (self.phase,
                                                  min(100.0, 100.0 * self.n / self.total))))

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def __getattr__(self, name):  # close(), set_description(), ... -> no-op
                return lambda *a, **k: None

        return Bar

    def _patch_whisper(self):
        if self._patched:
            return
        bar = self._make_bar_class()
        for name in ("whisper", "whisper.transcribe"):
            mod = importlib.import_module(name)
            t = getattr(mod, "tqdm", None)
            if inspect.ismodule(t):          # `import tqdm` style
                mod.tqdm = types.SimpleNamespace(tqdm=bar)
            elif t is not None:              # `from tqdm import tqdm` style
                mod.tqdm = bar
        self._patched = True

    def change_text_size(self, step):
        """Make the transcript text bigger or smaller by step points and remember the size."""
        size = min(max(self.text_font.cget("size") + step, TEXT_SIZES[0]), TEXT_SIZES[1])
        self.text_font.configure(size=size)
        self.ts_font.configure(size=max(size - 2, TEXT_SIZES[0]))
        if size != self.settings["text_size"]:
            self.settings["text_size"] = size
            intensive_listening.save_settings(self.settings)

    # ---------- work ----------
    def _worker(self, path, model_name):
        try:
            self._events.put(("status", tr("正在读取音频……")))
            # Whisper wants 16 kHz mono float32; decoding here means it never calls ffmpeg
            audio = intensive_listening.load_audio(path, layout="mono", rate=16000)[0][:, 0]
            if self._cancel.is_set():
                raise Cancelled()
            try:
                segments = self._transcribe_here(audio, model_name)
            except ImportError:
                # the packaged .app has no Whisper (torch alone is 1GB+):
                # hand the audio to a Python on this computer that has it
                segments = self._transcribe_external(audio, model_name)
            for seg in merge_sentences(segments):
                self._events.put(("seg", seg))
            self._events.put(("done", tr("转录完成：{name}", name=os.path.basename(path))))
        except Cancelled:
            self._events.put(("cancelled", tr("已取消")))
        except Exception as e:  # show any failure (no Whisper, bad file...)
            self._events.put(("error", str(e)))

    def _transcribe_here(self, audio, model_name):
        """Whisper in this process (raises ImportError when it isn't installed).
        The loaded models are shared with 精听 subtitles, so wait until they're free."""
        lock = intensive_listening.MODEL_LOCK
        if not lock.acquire(blocking=False):
            self._events.put(("status", tr("精听字幕正在用识别模型，等它识别完就开始……")))
            while not lock.acquire(timeout=0.2):
                if self._cancel.is_set():
                    raise Cancelled()
        try:
            return self._transcribe_here_locked(audio, model_name)
        finally:
            lock.release()

    def _transcribe_here_locked(self, audio, model_name):
        """faster-whisper first (much faster on CPU), else openai-whisper."""
        try:
            return self._transcribe_fw(audio, model_name)
        except ImportError:
            pass
        import torch
        import whisper

        self._patch_whisper()
        if model_name not in self._models:
            self._events.put(("status", tr("正在加载模型 {model}（第一次使用会先下载）……", model=model_name)))
            device = "cuda" if torch.cuda.is_available() else "cpu"
            self._models[model_name] = whisper.load_model(model_name, device=device)
        model = self._models[model_name]
        if self._cancel.is_set():
            raise Cancelled()

        self._events.put(("progress", ("转录中", 0)))
        result = model.transcribe(audio, language="en", task="transcribe",
                                  verbose=False, fp16=(model.device.type == "cuda"))
        return [(s["start"], s["end"], s["text"].strip()) for s in result["segments"]]

    def _transcribe_fw(self, audio, model_name):
        key = ("fw", model_name)
        if key not in self._models:
            self._events.put(("status", tr("正在加载模型 {model}（第一次使用会先下载）……", model=model_name)))
            self._models[key] = intensive_listening.load_fw(model_name)
        model = self._models[key]
        if self._cancel.is_set():
            raise Cancelled()

        self._events.put(("progress", ("转录中", 0)))
        segs, info = model.transcribe(audio, language="en", beam_size=1)
        out = []
        for s in segs:    # decoded lazily, one segment at a time
            if self._cancel.is_set():
                raise Cancelled()
            out.append((s.start, s.end, s.text.strip()))
            self._events.put(("progress", ("转录中",
                                           min(100.0, 100.0 * s.end / max(info.duration, 1e-6)))))
        return out

    def _transcribe_external(self, audio, model_name):
        """Run TRANSCRIBE_HELPER in another Python; it streams JSON lines back on stdout."""
        self._events.put(("status", tr("这个程序里没有 Whisper，正在找装了 Whisper 的 Python……")))
        py = intensive_listening.find_external_python()
        if not py:
            raise RuntimeError(tr("转录需要 Whisper：在终端运行 {cmd}，然后再点「开始转录」", cmd=intensive_listening.INSTALL_HINT))
        if self._cancel.is_set():
            raise Cancelled()
        self._events.put(("status", tr("正在加载模型 {model}（用 {py}；第一次使用会先下载）……", model=model_name, py=py)))
        segments = []
        with tempfile.TemporaryDirectory() as d:
            audio_path = os.path.join(d, "audio.npy")
            np.save(audio_path, audio.astype(np.float32))
            with open(os.path.join(d, "stderr.txt"), "w+b") as err:
                proc = subprocess.Popen([py, "-c", TRANSCRIBE_HELPER, audio_path, model_name],
                                        stdout=subprocess.PIPE, stderr=err,
                                        stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)

                def kill_on_cancel():   # readline() below blocks, so cancel from here
                    while proc.poll() is None:
                        if self._cancel.wait(0.1):
                            proc.kill()
                            return
                threading.Thread(target=kill_on_cancel, daemon=True).start()

                for line in proc.stdout:
                    try:
                        kind, *data = json.loads(line)
                    except ValueError:
                        continue        # something else printed to stdout
                    if kind == "progress":
                        self._events.put(("progress", tuple(data)))
                    elif kind == "seg":
                        segments.append(tuple(data))
                proc.wait()
                if self._cancel.is_set():
                    raise Cancelled()
                if proc.returncode != 0:
                    err.seek(0)
                    lines = err.read().decode("utf-8", "replace").strip().splitlines()
                    raise RuntimeError(f"{os.path.basename(py)}: {lines[-1] if lines else tr('未知错误')}")
        return segments

    def _poll(self):
        try:
            while True:
                kind, msg = self._events.get_nowait()
                if kind == "status":
                    self.status.set(msg)
                elif kind == "alert":
                    self.status.set(tr("出错了"))
                    messagebox.showerror(tr("错误"), msg)
                elif kind == "saved":
                    self._switch_to_saved(msg)
                elif kind == "progress":
                    phase, pct = msg
                    self._set_progress(pct)
                    if not self._cancel.is_set():
                        self.status.set(tr("{phase}…… {pct:.0f}%", phase=tr(phase), pct=pct))
                elif kind == "seg":
                    self.segments.append(msg)
                    self.insert_segment(msg)
                    self.text.see("end")
                else:  # done / cancelled / error
                    self._busy = False
                    if kind == "done":
                        self._set_progress(100)
                        self._show_file(tr("已转录"))
                        if not self.player.duration and self.segments:
                            self.player.duration = self.segments[-1][1]
                    elif kind == "cancelled":
                        self._set_progress(0)
                    self.status.set(msg if kind != "error" else tr("出错了"))
                    self._update_buttons()
                    if kind == "error":
                        messagebox.showerror(tr("转录失败"), msg)
        except queue.Empty:
            pass
        if self.recorder.time_up:
            self._finish_record()       # auto-stop at 60s / 90s
        elif self.recorder.active:
            self._refresh_recorder()
        self._refresh_player()
        model_text = tr("模型 {m}", m=self.get_model())   # follows changes made in ⚙ 设置
        if self.model_label.cget("text") != model_text:
            self.model_label.config(text=model_text)
        self.root.after(100, self._poll)

    # ---------- output ----------
    def copy(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.text.get("1.0", "end").strip())
        self.status.set(tr("文字已复制到剪贴板"))

    def save(self):
        content = self.text.get("1.0", "end").strip()
        if not content:
            return
        initial = (os.path.splitext(os.path.basename(self.current_file))[0] + ".txt"
                   if self.current_file else "transcript.txt")
        path = filedialog.asksaveasfilename(defaultextension=".txt",
                                            initialfile=initial,
                                            filetypes=[(tr("文本"), "*.txt")])
        if path:
            with open(path, "w", encoding="utf-8") as f:
                f.write(content + "\n")
            self.status.set(tr("文字已保存：{path}", path=path))

    def save_audio(self):
        """Save the current audio (e.g. a recording) - copied, or converted by extension."""
        src = self.current_file
        if not src or self.recorder.active:
            return
        ext = os.path.splitext(src)[1].lower()
        types_ = [("WAV", "*.wav"), ("MP3", "*.mp3"), ("M4A / AAC", "*.m4a"),
                  ("FLAC", "*.flac")]
        types_.sort(key=lambda t: t[1] != "*" + ext)   # original format first
        dst = filedialog.asksaveasfilename(initialfile=os.path.basename(src),
                                           defaultextension=ext, filetypes=types_)
        if not dst:
            return
        if os.path.abspath(dst).lower() == os.path.abspath(src).lower():
            self.status.set(tr("这就是原文件，不用再存"))
            return
        self.status.set(tr("正在保存音频 → {name}……", name=os.path.basename(dst)))
        threading.Thread(target=self._save_audio_worker, args=(src, dst),
                         daemon=True).start()

    def _save_audio_worker(self, src, dst):
        try:
            if os.path.splitext(dst)[1].lower() == os.path.splitext(src)[1].lower():
                shutil.copy2(src, dst)
            else:   # different format -> convert it with PyAV
                convert_audio(src, dst)
            self._events.put(("saved", dst))
        except Exception as e:
            self._events.put(("alert", tr("音频没能保存：\n{e}", e=e)))

    def _switch_to_saved(self, dst):
        """After Save audio, the saved copy becomes the current file (transcript kept)."""
        p = self.player
        pos, was_playing = p.position, p.playing
        self.current_file = dst
        p.load(dst)
        if was_playing:
            p.play(pos)
        else:
            p.seek(pos)
        self._show_file(tr("已另存") + (tr("，已转录") if self.segments else ""))
        self.status.set(tr("音频已保存：{dst}", dst=dst))
        self._update_buttons()

    def _show_file(self, note):
        """Drop zone shows the current file name, its folder, and a short state note."""
        path = self.current_file
        folder = os.path.dirname(os.path.abspath(path))
        if len(folder) > 60:   # Keep only the end of a very deep path, so it doesn't fill the drop zone
            folder = "…" + folder[-59:]
        self.drop.config(text=tr("{name}\n{folder}\n（{note}）", name=os.path.basename(path), folder=folder, note=note))
