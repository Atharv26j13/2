import math
import os
import subprocess
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import wave

import numpy as np
from scipy import signal
import sounddevice as sd

try:
    import soundfile as sf
    HAS_SOUNDFILE = True
except ImportError:
    HAS_SOUNDFILE = False

try:
    import cv2
    HAS_CV2 = True
except ImportError:
    HAS_CV2 = False

try:
    from PIL import Image, ImageTk
    HAS_PIL = True
except ImportError:
    HAS_PIL = False


SAMPLE_RATE = 44100
CHANNELS = 1
VIDEO_FPS = 20
TEXT_BLACKISH_BROWN = "#1a120b"

THEMES = {
    "dark": {
        "bg": "#181512",
        "panel": "#c8b89f",
        "panel_alt": "#b5a284",
        "border": "#4a3826",
        "fg": TEXT_BLACKISH_BROWN,
        "fg_muted": "#2e2014",
        "accent": "#e06d2b",
        "accent_hover": "#c4581a",
        "rec": "#d93829",
        "rec_hover": "#b32619",
        "success": "#3b8d57",
        "wave_bg": "#120f0c",
        "wave_line": "#f59e0b",
        "wave_peak": "#ef4444",
        "vinyl_body": "#0e0c0a",
        "vinyl_groove": "#2b251f",
        "vinyl_label_idle": "#4a3b2c",
    },
    "light": {
        "bg": "#f4ede0",
        "panel": "#fffaf0",
        "panel_alt": "#ece2cf",
        "border": "#6e5234",
        "fg": TEXT_BLACKISH_BROWN,
        "fg_muted": "#3a2818",
        "accent": "#c85a17",
        "accent_hover": "#a3460d",
        "rec": "#c82333",
        "rec_hover": "#a11926",
        "success": "#267a45",
        "wave_bg": "#e8decb",
        "wave_line": "#b45309",
        "wave_peak": "#b91c1c",
        "vinyl_body": "#1c1815",
        "vinyl_groove": "#3a322b",
        "vinyl_label_idle": "#7c5e3c",
    },
}


class AudioProcessor:
    """Real-time noise suppression and post-recording voice filters."""

    def __init__(self, sample_rate: int = SAMPLE_RATE):
        self.fs = sample_rate
        self.noise_rms = 0.004
        self.anc_enabled = True
        self._gain_smooth = 1.0
        self._hp_sos = signal.butter(4, 85.0, btype="highpass", fs=self.fs, output="sos")
        self._hp_zi = signal.sosfilt_zi(self._hp_sos) * 0.0

    def reset_stream_state(self):
        self._gain_smooth = 1.0
        self._hp_zi = signal.sosfilt_zi(self._hp_sos) * 0.0

    def calibrate_noise_floor(self, audio_chunk: np.ndarray):
        rms = float(np.sqrt(np.mean(np.square(audio_chunk)))) if audio_chunk.size else 0.0
        self.noise_rms = max(0.0005, min(0.08, rms * 1.45))

    def process_realtime_anc(self, chunk: np.ndarray) -> np.ndarray:
        x = np.asarray(chunk, dtype=np.float32).flatten()
        if x.size == 0 or not self.anc_enabled:
            return x

        filtered, self._hp_zi = signal.sosfilt(self._hp_sos, x, zi=self._hp_zi)
        filtered = filtered.astype(np.float32)

        rms = float(np.sqrt(np.mean(np.square(filtered))))
        threshold = max(self.noise_rms * 1.35, 1e-4)

        if rms < threshold:
            ratio = max(0.05, rms / threshold)
            target_gain = ratio ** 1.5
        else:
            target_gain = 1.0

        alpha = 0.25
        self._gain_smooth = (1.0 - alpha) * self._gain_smooth + alpha * target_gain
        return (filtered * self._gain_smooth).astype(np.float32)

    def apply_voice_filter(self, audio: np.ndarray, filter_name: str) -> np.ndarray:
        y = np.asarray(audio, dtype=np.float32).flatten()
        if y.size == 0 or filter_name == "None (Raw)":
            return y

        if filter_name == "Clear":
            hp = signal.butter(4, 90.0, btype="highpass", fs=self.fs, output="sos")
            lp = signal.butter(4, 14000.0, btype="lowpass", fs=self.fs, output="sos")
            bp = signal.butter(2, [2500.0, 6500.0], btype="bandpass", fs=self.fs, output="sos")
            base = signal.sosfiltfilt(lp, signal.sosfiltfilt(hp, y))
            presence = signal.sosfiltfilt(bp, y)
            return self._peak_normalize(base + 0.35 * presence, target_peak=0.92)

        if filter_name == "Grainy":
            step = 5
            crushed = np.repeat(y[::step], step)[: len(y)]
            levels = 28.0
            quantized = np.round(crushed * levels) / levels
            bp = signal.butter(3, [320.0, 4200.0], btype="bandpass", fs=self.fs, output="sos")
            grit = signal.sosfiltfilt(bp, quantized)

            rng = np.random.default_rng(42)
            impulses = (rng.random(len(y)) < 0.0004).astype(np.float32) * rng.uniform(-0.08, 0.08, size=len(y))
            crackle_sos = signal.butter(2, [1200.0, 7000.0], btype="bandpass", fs=self.fs, output="sos")
            crackle = signal.sosfiltfilt(crackle_sos, impulses)

            return self._peak_normalize(0.78 * grit + 0.22 * y + crackle, target_peak=0.88)

        if filter_name == "Echo":
            delay_samples = int(0.28 * self.fs)
            decay = 0.38
            out = y.copy().astype(np.float64)
            for tap in range(1, 4):
                offset = tap * delay_samples
                gain = decay ** tap
                if offset < len(out):
                    out[offset:] += gain * y[: len(out) - offset]
            return self._peak_normalize(out.astype(np.float32), target_peak=0.92)

        if filter_name == "Radio":
            bp = signal.butter(4, [350.0, 3100.0], btype="bandpass", fs=self.fs, output="sos")
            band = signal.sosfiltfilt(bp, y)
            sat = np.tanh(band * 2.2) / np.tanh(2.2)
            return self._peak_normalize(sat.astype(np.float32), target_peak=0.90)

        if filter_name == "Warm Broadcast":
            hp = signal.butter(2, 75.0, btype="highpass", fs=self.fs, output="sos")
            lp = signal.butter(3, 9500.0, btype="lowpass", fs=self.fs, output="sos")
            warm = signal.sosfiltfilt(lp, signal.sosfiltfilt(hp, y))
            soft = np.tanh(warm * 1.35) / np.tanh(1.35)
            return self._peak_normalize(soft.astype(np.float32), target_peak=0.92)

        return y

    @staticmethod
    def _peak_normalize(audio: np.ndarray, target_peak: float = 0.92) -> np.ndarray:
        peak = float(np.max(np.abs(audio))) if audio.size else 0.0
        if peak > 1e-6:
            return (audio * (target_peak / peak)).astype(np.float32)
        return audio.astype(np.float32)


class VideoFilterEngine:
    """Applies matching retro/broadcast visual filters to BGR webcam frames."""

    def __init__(self):
        self._prev_frame: np.ndarray | None = None
        self._rng = np.random.default_rng(108)

    def reset(self):
        self._prev_frame = None

    def apply_filter(self, bgr_frame: np.ndarray, filter_name: str) -> np.ndarray:
        if not HAS_CV2 or bgr_frame is None or bgr_frame.size == 0 or filter_name == "None (Raw)":
            return bgr_frame

        frame = bgr_frame.astype(np.float32)

        if filter_name == "Clear":
            blurred = cv2.GaussianBlur(frame, (0, 0), sigmaX=1.2)
            sharp = cv2.addWeighted(frame, 1.35, blurred, -0.35, 0)
            out = (sharp - 127.5) * 1.08 + 127.5
            return np.clip(out, 0, 255).astype(np.uint8)

        if filter_name == "Grainy":
            h, w, _ = frame.shape
            grain = self._rng.normal(0.0, 22.0, size=(h, w, 1)).astype(np.float32)
            sepia_kernel = np.array(
                [
                    [0.131, 0.534, 0.272],
                    [0.168, 0.686, 0.349],
                    [0.189, 0.769, 0.393],
                ],
                dtype=np.float32,
            )
            sepia = cv2.transform(frame, sepia_kernel)
            blended = 0.65 * sepia + 0.35 * frame + grain
            out = self._apply_vignette(blended, strength=0.45)
            return np.clip(out, 0, 255).astype(np.uint8)

        if filter_name == "Echo":
            if self._prev_frame is None or self._prev_frame.shape != frame.shape:
                self._prev_frame = frame.copy()
                return np.clip(frame, 0, 255).astype(np.uint8)
            echoed = 0.62 * frame + 0.38 * self._prev_frame
            self._prev_frame = echoed.copy()
            return np.clip(echoed, 0, 255).astype(np.uint8)

        if filter_name == "Radio":
            crt = frame.copy()
            crt[::3, :, :] *= 0.62
            crt[:, :, 0] *= 0.85
            crt[:, :, 1] *= 1.06
            out = self._apply_vignette(crt, strength=0.35)
            return np.clip(out, 0, 255).astype(np.uint8)

        if filter_name == "Warm Broadcast":
            glow = cv2.GaussianBlur(frame, (0, 0), sigmaX=6.0)
            warm = frame.copy()
            warm[:, :, 2] *= 1.08
            warm[:, :, 1] *= 1.03
            out = 0.82 * warm + 0.18 * glow
            return np.clip(out, 0, 255).astype(np.uint8)

        return np.clip(frame, 0, 255).astype(np.uint8)

    @staticmethod
    def _apply_vignette(frame_f32: np.ndarray, strength: float = 0.4) -> np.ndarray:
        h, w, _ = frame_f32.shape
        y_grid, x_grid = np.ogrid[:h, :w]
        cy, cx = h / 2.0, w / 2.0
        norm_dist = np.sqrt(((x_grid - cx) / max(cx, 1.0)) ** 2 + ((y_grid - cy) / max(cy, 1.0)) ** 2)
        mask = np.clip(1.0 - strength * (norm_dist ** 1.6), 0.35, 1.0)[:, :, np.newaxis]
        return frame_f32 * mask


def load_audio_file(filepath: str, target_sr: int = SAMPLE_RATE) -> np.ndarray:
    if HAS_SOUNDFILE:
        data, sr = sf.read(filepath, dtype="float32", always_2d=True)
        mono = np.mean(data, axis=1)
    else:
        with wave.open(filepath, "rb") as wf:
            sr = wf.getframerate()
            n_channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            frames = wf.readframes(wf.getnframes())
        if sampwidth == 2:
            raw = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
        elif sampwidth == 4:
            raw = np.frombuffer(frames, dtype=np.int32).astype(np.float32) / 2147483648.0
        else:
            raw = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        mono = np.mean(raw.reshape(-1, n_channels), axis=1) if n_channels > 1 else raw

    if sr != target_sr and len(mono) > 1:
        new_len = max(1, int(round(len(mono) * target_sr / sr)))
        mono = signal.resample(mono, new_len).astype(np.float32)

    return mono.astype(np.float32)


def save_wav_file(filepath: str, audio: np.ndarray, sr: int = SAMPLE_RATE):
    clipped = np.clip(audio, -1.0, 1.0)
    if HAS_SOUNDFILE:
        sf.write(filepath, clipped, sr)
    else:
        pcm16 = (clipped * 32767.0).astype(np.int16)
        with wave.open(filepath, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(pcm16.tobytes())


class RetroPodcastStudioApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("RETROCAST 1978 — Analog Podcast & Video Studio")
        self.root.geometry("1120x740")
        self.root.minsize(980, 660)

        self.theme_name = "dark"
        self.theme = THEMES[self.theme_name]

        self.processor = AudioProcessor(SAMPLE_RATE)
        self.video_filter_engine = VideoFilterEngine()

        # Audio recording & mixing state
        self.is_recording = False
        self.is_calibrating = False
        self.recorded_chunks: list[np.ndarray] = []
        self.record_start_time: float | None = None
        self.stream: sd.InputStream | None = None
        self._lock = threading.Lock()

        # Live loudness & soundwave history
        self.current_loudness = 0.0
        self.wave_history = [0.02] * 56

        # Video recording state & wall-clock frame sync
        self.video_enabled_var = tk.BooleanVar(value=False)
        self.video_cap = None
        self.video_writer = None
        self.video_temp_path: str | None = None
        self.video_frames_written = 0
        self._last_filtered_frame: np.ndarray | None = None
        self._video_photo = None
        self._video_job: str | None = None

        # Background voice soundboard
        self.voice_slots: list[dict] = []
        self.triggered_events: list[tuple[int, np.ndarray]] = []
        self.final_mix: np.ndarray | None = None

        # Disk animation state
        self.disk_angle = 0.0
        self._anim_job: str | None = None

        self._setup_styles()
        self._build_ui()
        self._seed_default_voice_slots()
        self.apply_theme()
        self._tick_ui_loops()

    def _setup_styles(self):
        self.style = ttk.Style()
        self.style.theme_use("clam")

    def _build_ui(self):
        self.header_frame = tk.Frame(self.root, padx=18, pady=10, bd=2, relief=tk.RIDGE)
        self.header_frame.pack(fill=tk.X, padx=14, pady=(12, 6))

        self.title_lbl = tk.Label(
            self.header_frame,
            text="📻 RETROCAST // ANALOG STUDIO",
            font=("Courier New", 16, "bold"),
            fg=TEXT_BLACKISH_BROWN,
        )
        self.title_lbl.pack(side=tk.LEFT)

        self.theme_btn = tk.Button(
            self.header_frame,
            text="☀ Light Mode",
            command=self.toggle_theme,
            font=("Courier New", 9, "bold"),
            fg=TEXT_BLACKISH_BROWN,
            relief=tk.RAISED,
            bd=2,
            padx=10,
            pady=4,
            cursor="hand2",
        )
        self.theme_btn.pack(side=tk.RIGHT, padx=(10, 0))

        self.status_lbl = tk.Label(
            self.header_frame,
            text="STANDBY — Calibrate room noise or press RECORD",
            font=("Courier New", 10, "bold"),
            fg=TEXT_BLACKISH_BROWN,
        )
        self.status_lbl.pack(side=tk.RIGHT)

        self.main_frame = tk.Frame(self.root)
        self.main_frame.pack(fill=tk.BOTH, expand=True, padx=14, pady=(4, 12))
        self.main_frame.columnconfigure(0, weight=5)
        self.main_frame.columnconfigure(1, weight=6)
        self.main_frame.rowconfigure(0, weight=1)

        self.left_card = tk.Frame(self.main_frame, padx=14, pady=12, bd=2, relief=tk.GROOVE)
        self.left_card.grid(row=0, column=0, sticky="nsew", padx=(0, 7))

        self.deck_title = tk.Label(
            self.left_card,
            text="[ TURNTABLE & ANC DECK ]",
            font=("Courier New", 11, "bold"),
            fg=TEXT_BLACKISH_BROWN,
        )
        self.deck_title.pack(anchor="w")

        top_left = tk.Frame(self.left_card)
        top_left.pack(fill=tk.X, pady=(8, 6))

        self.disk_canvas = tk.Canvas(top_left, width=185, height=185, highlightthickness=0)
        self.disk_canvas.pack(side=tk.LEFT)

        right_meter = tk.Frame(top_left)
        right_meter.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(10, 0))

        self.timer_lbl = tk.Label(
            right_meter,
            text="00:00.0",
            font=("Courier New", 20, "bold"),
            fg=TEXT_BLACKISH_BROWN,
        )
        self.timer_lbl.pack(anchor="w")

        self.loudness_lbl = tk.Label(
            right_meter,
            text="LOUDNESS:  0%",
            font=("Courier New", 10, "bold"),
            fg=TEXT_BLACKISH_BROWN,
        )
        self.loudness_lbl.pack(anchor="w", pady=(2, 6))

        self.rec_btn = tk.Button(
            right_meter,
            text="● RECORD",
            command=self.toggle_recording,
            font=("Courier New", 10, "bold"),
            fg=TEXT_BLACKISH_BROWN,
            relief=tk.RAISED,
            bd=2,
            padx=12,
            pady=7,
            cursor="hand2",
        )
        self.rec_btn.pack(fill=tk.X, pady=(0, 5))

        self.calib_btn = tk.Button(
            right_meter,
            text="CALIBRATE NOISE",
            command=self.calibrate_noise,
            font=("Courier New", 9, "bold"),
            fg=TEXT_BLACKISH_BROWN,
            relief=tk.RAISED,
            bd=2,
            padx=10,
            pady=5,
            cursor="hand2",
        )
        self.calib_btn.pack(fill=tk.X)

        self.wave_title = tk.Label(
            self.left_card,
            text="[ LIVE LOUDNESS SOUNDWAVE ]",
            font=("Courier New", 10, "bold"),
            fg=TEXT_BLACKISH_BROWN,
        )
        self.wave_title.pack(anchor="w", pady=(8, 4))

        self.wave_canvas = tk.Canvas(self.left_card, height=96, highlightthickness=2, relief=tk.SUNKEN)
        self.wave_canvas.pack(fill=tk.X)

        self.anc_box = tk.Frame(self.left_card, padx=10, pady=8, bd=1, relief=tk.SOLID)
        self.anc_box.pack(fill=tk.X, pady=(10, 0))

        self.anc_var = tk.BooleanVar(value=True)
        self.anc_chk = tk.Checkbutton(
            self.anc_box,
            text="ACTIVE NOISE CANCELLING (ANC)",
            variable=self.anc_var,
            command=self._on_anc_toggle,
            font=("Courier New", 10, "bold"),
            fg=TEXT_BLACKISH_BROWN,
            cursor="hand2",
        )
        self.anc_chk.pack(anchor="w")

        self.noise_floor_lbl = tk.Label(
            self.anc_box,
            text=f"Noise Floor RMS: {self.processor.noise_rms:.4f}",
            font=("Courier New", 9),
            fg=TEXT_BLACKISH_BROWN,
        )
        self.noise_floor_lbl.pack(anchor="w", pady=(2, 0))

        self.right_col = tk.Frame(self.main_frame)
        self.right_col.grid(row=0, column=1, sticky="nsew", padx=(7, 0))
        self.right_col.columnconfigure(0, weight=1)
        self.right_col.rowconfigure(1, weight=1)

        self.video_card = tk.Frame(self.right_col, padx=12, pady=10, bd=2, relief=tk.GROOVE)
        self.video_card.grid(row=0, column=0, sticky="ew", pady=(0, 8))

        vid_top = tk.Frame(self.video_card)
        vid_top.pack(fill=tk.X)

        self.vid_chk = tk.Checkbutton(
            vid_top,
            text="OPTIONAL VIDEO RECORDING (WEBCAM)",
            variable=self.video_enabled_var,
            command=self._on_video_toggle,
            font=("Courier New", 10, "bold"),
            fg=TEXT_BLACKISH_BROWN,
            cursor="hand2",
        )
        self.vid_chk.pack(side=tk.LEFT)

        self.vid_status_lbl = tk.Label(
            vid_top,
            text="VIDEO: OFF",
            font=("Courier New", 9, "bold"),
            fg=TEXT_BLACKISH_BROWN,
        )
        self.vid_status_lbl.pack(side=tk.RIGHT)

        self.video_canvas = tk.Canvas(self.video_card, height=130, highlightthickness=2, relief=tk.SUNKEN)
        self.video_canvas.pack(fill=tk.X, pady=(6, 0))

        self.voices_card = tk.Frame(self.right_col, padx=12, pady=10, bd=2, relief=tk.GROOVE)
        self.voices_card.grid(row=1, column=0, sticky="nsew")

        voices_top = tk.Frame(self.voices_card)
        voices_top.pack(fill=tk.X)

        self.voices_title = tk.Label(
            voices_top,
            text="[ BACKGROUND VOICE SOUNDBOARD ]",
            font=("Courier New", 10, "bold"),
            fg=TEXT_BLACKISH_BROWN,
        )
        self.voices_title.pack(side=tk.LEFT)

        self.upload_btn = tk.Button(
            voices_top,
            text="+ UPLOAD VOICE",
            command=self.upload_voice,
            font=("Courier New", 9, "bold"),
            fg=TEXT_BLACKISH_BROWN,
            relief=tk.RAISED,
            bd=2,
            padx=8,
            pady=3,
            cursor="hand2",
        )
        self.upload_btn.pack(side=tk.RIGHT)

        self.voices_grid = tk.Frame(self.voices_card)
        self.voices_grid.pack(fill=tk.BOTH, expand=True, pady=(6, 0))

        self.export_card = tk.Frame(self.right_col, padx=12, pady=10, bd=2, relief=tk.GROOVE)
        self.export_card.grid(row=2, column=0, sticky="ew", pady=(8, 0))

        filter_row = tk.Frame(self.export_card)
        filter_row.pack(fill=tk.X, pady=(0, 8))

        self.filter_lbl = tk.Label(
            filter_row,
            text="AUDIO & VIDEO FILTER:",
            font=("Courier New", 9, "bold"),
            fg=TEXT_BLACKISH_BROWN,
        )
        self.filter_lbl.pack(side=tk.LEFT, padx=(0, 8))

        self.filter_var = tk.StringVar(value="Clear")
        filter_options = ["None (Raw)", "Clear", "Grainy", "Echo", "Radio", "Warm Broadcast"]
        self.filter_combo = ttk.Combobox(
            filter_row,
            textvariable=self.filter_var,
            values=filter_options,
            state="readonly",
            width=18,
            font=("Courier New", 9, "bold"),
        )
        self.filter_combo.pack(side=tk.LEFT)

        self.preview_btn = tk.Button(
            filter_row,
            text="▶ PREVIEW AUDIO",
            command=self.preview_podcast,
            font=("Courier New", 9, "bold"),
            fg=TEXT_BLACKISH_BROWN,
            relief=tk.RAISED,
            bd=2,
            padx=8,
            pady=4,
            cursor="hand2",
        )
        self.preview_btn.pack(side=tk.RIGHT)

        export_row = tk.Frame(self.export_card)
        export_row.pack(fill=tk.X)

        self.export_btn = tk.Button(
            export_row,
            text="💾 EXPORT PODCAST",
            command=self.export_podcast,
            font=("Courier New", 10, "bold"),
            fg=TEXT_BLACKISH_BROWN,
            relief=tk.RAISED,
            bd=2,
            padx=12,
            pady=6,
            cursor="hand2",
        )
        self.export_btn.pack(side=tk.LEFT)

        self.stop_audio_btn = tk.Button(
            export_row,
            text="■ STOP PLAYBACK",
            command=sd.stop,
            font=("Courier New", 9, "bold"),
            fg=TEXT_BLACKISH_BROWN,
            relief=tk.RAISED,
            bd=2,
            padx=8,
            pady=6,
            cursor="hand2",
        )
        self.stop_audio_btn.pack(side=tk.RIGHT)

    def toggle_theme(self):
        self.theme_name = "light" if self.theme_name == "dark" else "dark"
        self.theme = THEMES[self.theme_name]
        self.apply_theme()

    def apply_theme(self):
        t = self.theme
        fg_color = TEXT_BLACKISH_BROWN

        self.root.configure(bg=t["bg"])
        self.main_frame.configure(bg=t["bg"])
        self.right_col.configure(bg=t["bg"])

        for frame in (
            self.header_frame,
            self.left_card,
            self.video_card,
            self.voices_card,
            self.export_card,
            self.voices_grid,
        ):
            frame.configure(bg=t["panel"], highlightbackground=t["border"])

        for sub in (
            self.header_frame.winfo_children()
            + self.left_card.winfo_children()
            + self.video_card.winfo_children()
            + self.voices_card.winfo_children()
            + self.export_card.winfo_children()
        ):
            if isinstance(sub, tk.Frame):
                sub.configure(bg=t["panel"])

        self.anc_box.configure(bg=t["panel_alt"], highlightbackground=t["border"])

        for lbl in (
            self.title_lbl,
            self.status_lbl,
            self.deck_title,
            self.timer_lbl,
            self.loudness_lbl,
            self.wave_title,
            self.noise_floor_lbl,
            self.vid_status_lbl,
            self.voices_title,
            self.filter_lbl,
        ):
            parent_bg = t["panel_alt"] if lbl.master == self.anc_box else t["panel"]
            lbl.configure(bg=parent_bg, fg=fg_color)

        for chk in (self.anc_chk, self.vid_chk):
            parent_bg = t["panel_alt"] if chk.master == self.anc_box else t["panel"]
            chk.configure(
                bg=parent_bg,
                fg=fg_color,
                selectcolor=t["panel"],
                activebackground=parent_bg,
                activeforeground=fg_color,
            )

        self.theme_btn.configure(
            text="☀ LIGHT MODE" if self.theme_name == "dark" else "🌙 DARK MODE",
            bg=t["panel_alt"],
            fg=fg_color,
            activebackground=t["border"],
            activeforeground=fg_color,
        )

        self.rec_btn.configure(
            bg=t["rec_hover"] if self.is_recording else t["rec"],
            fg=fg_color,
            activebackground=t["rec_hover"],
            activeforeground=fg_color,
        )

        for btn in (self.calib_btn, self.upload_btn, self.preview_btn, self.stop_audio_btn):
            btn.configure(
                bg=t["panel_alt"],
                fg=fg_color,
                activebackground=t["border"],
                activeforeground=fg_color,
            )

        self.export_btn.configure(
            bg=t["success"],
            fg=fg_color,
            activebackground=t["success"],
            activeforeground=fg_color,
        )

        self.style.configure(
            "TCombobox",
            fieldbackground=t["panel_alt"],
            background=t["panel_alt"],
            foreground=fg_color,
            arrowcolor=fg_color,
        )

        self.disk_canvas.configure(bg=t["panel"])
        self.wave_canvas.configure(bg=t["wave_bg"], highlightbackground=t["border"])
        self.video_canvas.configure(bg=t["wave_bg"], highlightbackground=t["border"])

        for slot in self.voice_slots:
            has_audio = slot["audio"] is not None
            slot["frame"].configure(bg=t["panel_alt"], highlightbackground=t["border"])
            slot["trig_btn"].configure(
                bg=t["accent"] if has_audio else t["panel"],
                fg=fg_color,
                activebackground=t["accent_hover"],
                activeforeground=fg_color,
            )
            slot["load_btn"].configure(
                bg=t["panel"],
                fg=fg_color,
                activebackground=t["border"],
                activeforeground=fg_color,
            )

        self._draw_record_disk(self.disk_angle)
        self._draw_soundwave()
        if not (self.video_enabled_var.get() and HAS_CV2):
            self._draw_video_placeholder("WEBCAM STANDBY" if not self.video_enabled_var.get() else "STARTING CAMERA...")

    def _seed_default_voice_slots(self):
        for i in range(1, 5):
            self._add_voice_slot(f"SLOT {i} [EMPTY]", None, None)

    def _add_voice_slot(self, label: str, path: str | None, audio: np.ndarray | None):
        t = self.theme
        idx = len(self.voice_slots)
        slot_frame = tk.Frame(self.voices_grid, padx=6, pady=6, bd=1, relief=tk.SOLID, bg=t["panel_alt"])
        slot_frame.grid(row=idx // 2, column=idx % 2, sticky="nsew", padx=4, pady=4)
        self.voices_grid.columnconfigure(0, weight=1)
        self.voices_grid.columnconfigure(1, weight=1)

        trig_btn = tk.Button(
            slot_frame,
            text=label,
            command=lambda i=idx: self.trigger_voice_slot(i),
            font=("Courier New", 9, "bold"),
            fg=TEXT_BLACKISH_BROWN,
            relief=tk.RAISED,
            bd=2,
            pady=7,
            wraplength=160,
            cursor="hand2",
        )
        trig_btn.pack(fill=tk.X)

        load_btn = tk.Button(
            slot_frame,
            text="LOAD CLIP",
            command=lambda i=idx: self.upload_voice(slot_index=i),
            font=("Courier New", 8, "bold"),
            fg=TEXT_BLACKISH_BROWN,
            relief=tk.FLAT,
            pady=2,
            cursor="hand2",
        )
        load_btn.pack(fill=tk.X, pady=(3, 0))

        self.voice_slots.append(
            {
                "name": label,
                "path": path,
                "audio": audio,
                "frame": slot_frame,
                "trig_btn": trig_btn,
                "load_btn": load_btn,
            }
        )

    def upload_voice(self, slot_index: int | None = None):
        filetypes = [("Audio Files", "*.wav *.flac *.ogg *.mp3"), ("WAV Files", "*.wav"), ("All Files", "*.*")]
        filepath = filedialog.askopenfilename(title="Select Background Voice Audio", filetypes=filetypes)
        if not filepath:
            return

        try:
            audio = load_audio_file(filepath, SAMPLE_RATE)
        except Exception as exc:
            messagebox.showerror("Load Error", f"Could not load audio file:\n{exc}")
            return

        name = os.path.splitext(os.path.basename(filepath))[0]
        if slot_index is not None and 0 <= slot_index < len(self.voice_slots):
            slot = self.voice_slots[slot_index]
            slot["name"] = name
            slot["path"] = filepath
            slot["audio"] = audio
            slot["trig_btn"].config(text=f"🔊 {name}")
            self.apply_theme()
        else:
            for i, slot in enumerate(self.voice_slots):
                if slot["audio"] is None:
                    self.upload_voice(slot_index=i)
                    return
            self._add_voice_slot(f"🔊 {name}", filepath, audio)
            self.apply_theme()

        self.status_lbl.config(text=f"LOADED VOICE: {name.upper()}")

    def trigger_voice_slot(self, index: int):
        slot = self.voice_slots[index]
        audio = slot["audio"]
        if audio is None or len(audio) == 0:
            self.upload_voice(slot_index=index)
            return

        sd.play(audio, SAMPLE_RATE)

        with self._lock:
            if self.is_recording and self.record_start_time is not None:
                elapsed = max(0.0, time.perf_counter() - self.record_start_time)
                start_sample = int(elapsed * SAMPLE_RATE)
                self.triggered_events.append((start_sample, audio.copy()))

        self.status_lbl.config(text=f"PLAYED VOICE: {slot['name'].upper()}")

    def _on_anc_toggle(self):
        self.processor.anc_enabled = self.anc_var.get()
        state_str = "ON" if self.processor.anc_enabled else "OFF"
        self.status_lbl.config(text=f"ANC {state_str}")

    def _on_video_toggle(self):
        enabled = self.video_enabled_var.get()
        if enabled and not HAS_CV2:
            self.video_enabled_var.set(False)
            messagebox.showwarning(
                "OpenCV Missing",
                "Install `opencv-python` and `pillow` to use optional video recording.",
            )
            return

        if enabled:
            self._open_camera()
        else:
            self._close_camera(release_writer=True)

    def _open_camera(self):
        if not HAS_CV2 or self.video_cap is not None:
            return
        cap = cv2.VideoCapture(0)
        if not cap.isOpened():
            self.video_enabled_var.set(False)
            self.vid_status_lbl.config(text="VIDEO: NO CAM")
            messagebox.showerror("Camera Error", "Could not access webcam (device 0).")
            return
        self.video_cap = cap
        self.video_filter_engine.reset()
        self.vid_status_lbl.config(text="VIDEO: READY")
        self._poll_video_frame()

    def _close_camera(self, release_writer: bool = False):
        if self._video_job is not None:
            self.root.after_cancel(self._video_job)
            self._video_job = None

        if release_writer and self.video_writer is not None:
            self.video_writer.release()
            self.video_writer = None

        if self.video_cap is not None:
            self.video_cap.release()
            self.video_cap = None

        if not self.video_enabled_var.get():
            self.vid_status_lbl.config(text="VIDEO: OFF")
            self._draw_video_placeholder("WEBCAM STANDBY")

    def _sync_video_writer_to_clock(self, filtered_frame: np.ndarray):
        """Write frames at true wall-clock VIDEO_FPS pace so video does not run fast."""
        if self.video_writer is None or self.record_start_time is None:
            return
        elapsed = max(0.0, time.perf_counter() - self.record_start_time)
        target_frames = max(1, int(round(elapsed * VIDEO_FPS)))
        frame_to_write = filtered_frame
        while self.video_frames_written < target_frames:
            self.video_writer.write(frame_to_write)
            self.video_frames_written += 1
        self._last_filtered_frame = filtered_frame.copy()

    def _poll_video_frame(self):
        if not self.video_enabled_var.get() or self.video_cap is None:
            return

        ret, frame = self.video_cap.read()
        if ret and HAS_CV2:
            filtered = self.video_filter_engine.apply_filter(frame, self.filter_var.get())

            if self.is_recording and self.video_writer is not None:
                self._sync_video_writer_to_clock(filtered)

            if HAS_PIL:
                cw = max(self.video_canvas.winfo_width(), 240)
                ch = max(self.video_canvas.winfo_height(), 120)
                rgb = cv2.cvtColor(filtered, cv2.COLOR_BGR2RGB)
                pil_img = Image.fromarray(rgb)
                pil_img.thumbnail((cw, ch))
                self._video_photo = ImageTk.PhotoImage(pil_img)
                self.video_canvas.delete("all")
                self.video_canvas.create_image(cw // 2, ch // 2, image=self._video_photo, anchor=tk.CENTER)

        self._video_job = self.root.after(int(1000 / VIDEO_FPS), self._poll_video_frame)

    def _draw_video_placeholder(self, text: str):
        t = self.theme
        self.video_canvas.delete("all")
        w = max(self.video_canvas.winfo_width(), 240)
        h = max(self.video_canvas.winfo_height(), 120)
        self.video_canvas.create_text(
            w // 2,
            h // 2,
            text=text,
            fill="#f7efe2",
            font=("Courier New", 10, "bold"),
        )

    def calibrate_noise(self):
        if self.is_recording:
            messagebox.showinfo("Recording Active", "Stop recording before calibrating ambient noise.")
            return

        self.is_calibrating = True
        self.calib_btn.config(state=tk.DISABLED, text="CALIBRATING...")
        self.status_lbl.config(text="SILENCE FOR 1.5S — CALIBRATING NOISE FLOOR...")

        def _run_calib():
            try:
                samples = int(1.5 * SAMPLE_RATE)
                rec = sd.rec(samples, samplerate=SAMPLE_RATE, channels=CHANNELS, dtype="float32")
                sd.wait()
                self.processor.calibrate_noise_floor(rec)
                self.root.after(0, self._finish_calibration)
            except Exception as exc:
                self.root.after(0, lambda: self._fail_calibration(str(exc)))

        threading.Thread(target=_run_calib, daemon=True).start()

    def _finish_calibration(self):
        self.is_calibrating = False
        self.calib_btn.config(state=tk.NORMAL, text="CALIBRATE NOISE")
        self.noise_floor_lbl.config(text=f"Noise Floor RMS: {self.processor.noise_rms:.4f}")
        self.status_lbl.config(text="NOISE FLOOR CALIBRATED")

    def _fail_calibration(self, msg: str):
        self.is_calibrating = False
        self.calib_btn.config(state=tk.NORMAL, text="CALIBRATE NOISE")
        messagebox.showerror("Calibration Error", msg)

    def toggle_recording(self):
        if not self.is_recording:
            self.start_recording()
        else:
            self.stop_recording()

    def start_recording(self):
        if self.is_calibrating:
            return

        start_ts = time.perf_counter()
        self.video_frames_written = 0
        self._last_filtered_frame = None

        if self.video_enabled_var.get() and HAS_CV2:
            if self.video_cap is None:
                self._open_camera()
            if self.video_cap is not None:
                ret, sample_frame = self.video_cap.read()
                if ret:
                    filtered_sample = self.video_filter_engine.apply_filter(sample_frame, self.filter_var.get())
                    fh, fw, _ = filtered_sample.shape
                    tmp_file = tempfile.NamedTemporaryFile(suffix=".avi", delete=False)
                    self.video_temp_path = tmp_file.name
                    tmp_file.close()
                    fourcc = cv2.VideoWriter_fourcc(*"MJPG")
                    self.video_writer = cv2.VideoWriter(self.video_temp_path, fourcc, VIDEO_FPS, (fw, fh))
                    self.video_writer.write(filtered_sample)
                    self.video_frames_written = 1
                    self._last_filtered_frame = filtered_sample.copy()
                    self.vid_status_lbl.config(text="VIDEO: REC")

        with self._lock:
            self.recorded_chunks = []
            self.triggered_events = []
            self.final_mix = None
            self.is_recording = True
            self.record_start_time = start_ts

        self.processor.reset_stream_state()
        self.apply_theme()
        self.rec_btn.config(text="■ STOP REC")
        self.status_lbl.config(text="ON AIR — RECORDING PODCAST...")

        def _audio_callback(indata, frames, time_info, status):
            raw_rms = float(np.sqrt(np.mean(np.square(indata[:, 0])))) if indata.size else 0.0
            processed = self.processor.process_realtime_anc(indata[:, 0])
            proc_rms = float(np.sqrt(np.mean(np.square(processed)))) if processed.size else 0.0
            loudness = min(1.0, max(raw_rms, proc_rms) * 8.5)

            with self._lock:
                self.current_loudness = loudness
                if self.is_recording:
                    self.recorded_chunks.append(processed.copy())

        try:
            self.stream = sd.InputStream(
                samplerate=SAMPLE_RATE,
                channels=CHANNELS,
                dtype="float32",
                callback=_audio_callback,
            )
            self.stream.start()
            self._animate_disk()
        except Exception as exc:
            self.is_recording = False
            self.rec_btn.config(text="● RECORD")
            self.apply_theme()
            messagebox.showerror("Microphone Error", f"Could not start recording:\n{exc}")

    def stop_recording(self):
        with self._lock:
            self.is_recording = False
            self.current_loudness = 0.0

        if self._anim_job is not None:
            self.root.after_cancel(self._anim_job)
            self._anim_job = None

        if self.stream is not None:
            self.stream.stop()
            self.stream.close()
            self.stream = None

        if self.video_writer is not None:
            if self._last_filtered_frame is not None and self.record_start_time is not None:
                elapsed = max(0.0, time.perf_counter() - self.record_start_time)
                target_frames = max(self.video_frames_written, int(round(elapsed * VIDEO_FPS)))
                while self.video_frames_written < target_frames:
                    self.video_writer.write(self._last_filtered_frame)
                    self.video_frames_written += 1
            self.video_writer.release()
            self.video_writer = None

        if self.video_enabled_var.get() and self.video_cap is not None:
            self.vid_status_lbl.config(text="VIDEO: READY")

        self.rec_btn.config(text="● RECORD")
        self.apply_theme()
        self._build_mix()
        self.status_lbl.config(text="RECORDING COMPLETE — READY TO EXPORT")

    def _build_mix(self):
        with self._lock:
            voice_track = (
                np.concatenate(self.recorded_chunks).astype(np.float32)
                if self.recorded_chunks
                else np.zeros(SAMPLE_RATE, dtype=np.float32)
            )
            events = list(self.triggered_events)

        filtered_voice = self.processor.apply_voice_filter(voice_track, self.filter_var.get())

        total_len = len(filtered_voice)
        for start_idx, clip in events:
            total_len = max(total_len, start_idx + len(clip))

        mix = np.zeros(total_len, dtype=np.float32)
        mix[: len(filtered_voice)] += filtered_voice

        for start_idx, clip in events:
            end_idx = min(total_len, start_idx + len(clip))
            if start_idx < total_len:
                mix[start_idx:end_idx] += 0.65 * clip[: end_idx - start_idx]

        self.final_mix = self._peak_normalize(mix, target_peak=0.92)

    @staticmethod
    def _peak_normalize(audio: np.ndarray, target_peak: float = 0.92) -> np.ndarray:
        peak = float(np.max(np.abs(audio))) if audio.size else 0.0
        if peak > 1e-6:
            return (audio * (target_peak / peak)).astype(np.float32)
        return audio.astype(np.float32)

    def preview_podcast(self):
        if self.is_recording:
            messagebox.showinfo("Recording Active", "Stop recording first to preview the mix.")
            return
        if not self.recorded_chunks:
            messagebox.showinfo("Nothing Recorded", "Record a podcast first.")
            return

        self._build_mix()
        assert self.final_mix is not None
        sd.stop()
        sd.play(self.final_mix, SAMPLE_RATE)
        self.status_lbl.config(text=f"PREVIEWING [{self.filter_var.get().upper()}]")

    def export_podcast(self):
        if self.is_recording:
            messagebox.showinfo("Recording Active", "Stop recording before exporting.")
            return
        if not self.recorded_chunks:
            messagebox.showinfo("Nothing Recorded", "Record a podcast before exporting.")
            return

        self._build_mix()
        assert self.final_mix is not None

        has_video = self.video_temp_path is not None and os.path.exists(self.video_temp_path)
        if has_video:
            out_path = filedialog.asksaveasfilename(
                title="Export Podcast Episode",
                defaultextension=".mp4",
                initialfile="retrocast_episode.mp4",
                filetypes=[("MP4 Video", "*.mp4"), ("AVI Video", "*.avi"), ("WAV Audio", "*.wav")],
            )
        else:
            out_path = filedialog.asksaveasfilename(
                title="Export Podcast Audio",
                defaultextension=".wav",
                initialfile="retrocast_episode.wav",
                filetypes=[("WAV Audio", "*.wav")],
            )

        if not out_path:
            return

        try:
            if has_video and out_path.lower().endswith((".mp4", ".avi")):
                wav_tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
                wav_path = wav_tmp.name
                wav_tmp.close()
                save_wav_file(wav_path, self.final_mix, SAMPLE_RATE)

                muxed = False
                try:
                    cmd = [
                        "ffmpeg",
                        "-y",
                        "-r",
                        str(VIDEO_FPS),
                        "-i",
                        self.video_temp_path,
                        "-i",
                        wav_path,
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-shortest",
                        out_path,
                    ]
                    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    muxed = True
                except Exception:
                    muxed = False

                if muxed:
                    self.status_lbl.config(text=f"EXPORTED VIDEO PODCAST: {os.path.basename(out_path)}")
                    messagebox.showinfo("Export Complete", f"Exported video podcast to:\n{out_path}")
                else:
                    fallback_wav = os.path.splitext(out_path)[0] + "_audio.wav"
                    fallback_vid = os.path.splitext(out_path)[0] + "_video.avi"
                    save_wav_file(fallback_wav, self.final_mix, SAMPLE_RATE)
                    if HAS_CV2:
                        os.replace(self.video_temp_path, fallback_vid)
                        self.video_temp_path = fallback_vid
                    self.status_lbl.config(text="EXPORTED SEPARATE AUDIO & VIDEO FILES")
                    messagebox.showinfo(
                        "Exported (Separate Tracks)",
                        f"`ffmpeg` wasn't found for muxing, so saved both tracks:\n\nAudio: {fallback_wav}\nVideo: {fallback_vid}",
                    )
            else:
                save_wav_file(out_path, self.final_mix, SAMPLE_RATE)
                self.status_lbl.config(text=f"EXPORTED AUDIO: {os.path.basename(out_path)}")
                messagebox.showinfo("Export Complete", f"Podcast saved to:\n{out_path}")
        except Exception as exc:
            messagebox.showerror("Export Failed", f"Could not export file:\n{exc}")

    def _animate_disk(self):
        if not self.is_recording:
            return
        self.disk_angle = (self.disk_angle + 8.0) % 360.0
        self._draw_record_disk(self.disk_angle)
        self._anim_job = self.root.after(30, self._animate_disk)

    def _draw_record_disk(self, angle_deg: float):
        t = self.theme
        c = self.disk_canvas
        c.delete("all")

        cx, cy = 92, 92
        outer_r = 78

        c.create_oval(
            cx - outer_r,
            cy - outer_r,
            cx + outer_r,
            cy + outer_r,
            fill=t["vinyl_body"],
            outline=t["border"],
            width=2,
        )

        for r in range(34, outer_r - 5, 7):
            c.create_oval(cx - r, cy - r, cx + r, cy + r, outline=t["vinyl_groove"], width=1)

        rad = math.radians(angle_deg)
        gx = cx + (outer_r - 9) * math.cos(rad)
        gy = cy + (outer_r - 9) * math.sin(rad)
        c.create_line(cx, cy, gx, gy, fill=t["accent"], width=2)

        label_r = 29
        label_fill = t["rec"] if self.is_recording else t["vinyl_label_idle"]
        c.create_oval(
            cx - label_r,
            cy - label_r,
            cx + label_r,
            cy + label_r,
            fill=label_fill,
            outline=TEXT_BLACKISH_BROWN,
            width=2,
        )
        c.create_text(
            cx,
            cy - 4,
            text="REC" if self.is_recording else "LP 33",
            fill="#fffaf0",
            font=("Courier New", 8, "bold"),
        )
        c.create_text(cx, cy + 8, text="RPM", fill="#fffaf0", font=("Courier New", 7, "bold"))
        c.create_oval(cx - 4, cy - 4, cx + 4, cy + 4, fill=t["panel"], outline=TEXT_BLACKISH_BROWN)

    def _draw_soundwave(self):
        t = self.theme
        c = self.wave_canvas
        c.delete("all")

        w = max(c.winfo_width(), 260)
        h = max(c.winfo_height(), 90)
        mid_y = h / 2.0

        c.create_line(0, mid_y, w, mid_y, fill=t["border"], dash=(3, 3))

        n_bars = len(self.wave_history)
        step_x = w / max(n_bars, 1)
        bar_w = max(3.0, step_x * 0.62)

        for i, amp in enumerate(self.wave_history):
            bar_h = max(4.0, amp * (h - 14))
            x0 = i * step_x + (step_x - bar_w) * 0.5
            x1 = x0 + bar_w
            y0 = mid_y - bar_h / 2.0
            y1 = mid_y + bar_h / 2.0
            color = t["wave_peak"] if amp > 0.72 else t["wave_line"]
            c.create_rectangle(x0, y0, x1, y1, fill=color, outline="")

    def _tick_ui_loops(self):
        with self._lock:
            loudness = self.current_loudness
            recording = self.is_recording
            start_t = self.record_start_time

        if recording and start_t is not None:
            elapsed = time.perf_counter() - start_t
            mins = int(elapsed // 60)
            secs = elapsed % 60
            self.timer_lbl.config(text=f"{mins:02d}:{secs:04.1f}")
            ripple = loudness * (0.75 + 0.25 * math.sin(time.perf_counter() * 24.0))
            next_val = max(0.03, min(1.0, ripple))
        else:
            next_val = 0.02

        self.wave_history.pop(0)
        self.wave_history.append(next_val)
        self.loudness_lbl.config(text=f"LOUDNESS: {int(round(loudness * 100)):3d}%")
        self._draw_soundwave()

        self.root.after(60, self._tick_ui_loops)


def main():
    root = tk.Tk()
    app = RetroPodcastStudioApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()