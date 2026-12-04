"""
Mini DJ Studio
A simple multitrack voice recorder and DJ-style mixer for macOS/Windows/Linux.

Install:
    python3 -m pip install numpy sounddevice soundfile librosa

Run:
    python3 mini_dj_studio.py

Notes:
- The tempo control changes playback speed (and therefore pitch), like a basic DJ deck.
- Voice fitting uses librosa time-stretching to preserve pitch.
- Imported tracks start together. Enable Loop on a track to repeat it.
"""

import time
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import sounddevice as sd
import soundfile as sf
import librosa


SAMPLE_RATE = 44100
CHANNELS = 2
BLOCK_SIZE = 1024
BASE_BPM = 120.0
COUNTDOWN_SECONDS = 4

BG_MAIN = "#0a0a0a"
BG_PANEL = "#141414"
BG_CARD = "#1b1b1b"
BG_CARD_SELECTED = "#242938"
BG_INPUT = "#222222"
FG_PRIMARY = "#ffffff"
FG_MUTED = "#b0b0b0"
ACCENT_BLUE = "#3b82f6"
ACCENT_GREEN = "#22c55e"
ACCENT_RED = "#ef4444"
ACCENT_AMBER = "#f59e0b"


@dataclass
class AudioTrack:
    name: str
    audio: np.ndarray
    enabled: bool = True
    volume: float = 1.0
    loop: bool = True
    position: float = 0.0
    is_voice: bool = False


def to_stereo(audio):
    """Convert audio to float32 stereo at the app's sample rate."""
    audio = np.asarray(audio, dtype=np.float32)

    if audio.ndim == 1:
        audio = np.column_stack((audio, audio))
    elif audio.ndim == 2:
        if audio.shape[1] == 1:
            audio = np.repeat(audio, 2, axis=1)
        elif audio.shape[1] > 2:
            audio = audio[:, :2]

    if audio.size == 0:
        raise ValueError("The audio file is empty.")

    return np.ascontiguousarray(audio, dtype=np.float32)


class MiniDJStudio:
    def __init__(self, root):
        self.root = root
        self.root.title("Mini DJ Studio")
        self.root.geometry("1080x780")
        self.root.minsize(880, 640)
        self.root.configure(bg=BG_MAIN, highlightthickness=0, bd=0)

        self.tracks = []
        self.lock = threading.RLock()
        self.stream = None
        self.playing = False
        self.counting_down = False
        self.recording = False
        self.recording_thread = None
        self.countdown_job = None
        self.record_start_time = None
        self.record_duration = 0.0
        self.blink_visible = False
        self.blink_job = None
        self.bpm = BASE_BPM
        self.selected_index = None

        self._build_interface()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self._refresh_status()

    def _build_interface(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(
            ".",
            background=BG_MAIN,
            foreground=FG_PRIMARY,
            bordercolor=BG_MAIN,
            lightcolor=BG_MAIN,
            darkcolor=BG_MAIN,
            focuscolor=BG_MAIN
        )
        style.configure("TFrame", background=BG_MAIN, relief="flat", borderwidth=0)
        style.configure("Panel.TFrame", background=BG_PANEL, relief="flat", borderwidth=0)
        style.configure("Card.TFrame", background=BG_CARD, relief="flat", borderwidth=0)
        style.configure("SelectedCard.TFrame", background=BG_CARD_SELECTED, relief="flat", borderwidth=0)

        style.configure(
            "TLabelframe",
            background=BG_PANEL,
            foreground=FG_PRIMARY,
            bordercolor=BG_PANEL,
            lightcolor=BG_PANEL,
            darkcolor=BG_PANEL,
            relief="flat",
            borderwidth=0
        )
        style.configure(
            "TLabelframe.Label",
            background=BG_PANEL,
            foreground=FG_PRIMARY,
            font=("Helvetica", 11, "bold")
        )

        style.configure("TLabel", background=BG_PANEL, foreground=FG_PRIMARY, font=("Helvetica", 10))
        style.configure("Main.TLabel", background=BG_MAIN, foreground=FG_PRIMARY, font=("Helvetica", 10))
        style.configure("Muted.TLabel", background=BG_PANEL, foreground=FG_MUTED, font=("Helvetica", 9))
        style.configure("MainMuted.TLabel", background=BG_MAIN, foreground=FG_MUTED, font=("Helvetica", 9))
        style.configure("Card.TLabel", background=BG_CARD, foreground=FG_PRIMARY, font=("Helvetica", 10, "bold"))
        style.configure("CardMuted.TLabel", background=BG_CARD, foreground=FG_MUTED, font=("Helvetica", 9))
        style.configure("SelectedCard.TLabel", background=BG_CARD_SELECTED, foreground=FG_PRIMARY, font=("Helvetica", 10, "bold"))
        style.configure("SelectedCardMuted.TLabel", background=BG_CARD_SELECTED, foreground=FG_MUTED, font=("Helvetica", 9))

        style.configure("Title.TLabel", background=BG_MAIN, foreground=FG_PRIMARY, font=("Helvetica", 22, "bold"))
        style.configure("Section.TLabel", background=BG_MAIN, foreground=FG_PRIMARY, font=("Helvetica", 13, "bold"))

        style.configure(
            "TButton",
            background=BG_INPUT,
            foreground=FG_PRIMARY,
            bordercolor=BG_INPUT,
            lightcolor=BG_INPUT,
            darkcolor=BG_INPUT,
            focuscolor=BG_INPUT,
            focusthickness=0,
            relief="flat",
            borderwidth=0,
            padding=(10, 6),
            font=("Helvetica", 10)
        )
        style.map(
            "TButton",
            background=[("active", "#2e2e2e"), ("pressed", "#3a3a3a")],
            foreground=[("disabled", "#777777")]
        )

        style.configure(
            "Action.TButton",
            background=ACCENT_BLUE,
            foreground=FG_PRIMARY,
            bordercolor=ACCENT_BLUE,
            lightcolor=ACCENT_BLUE,
            darkcolor=ACCENT_BLUE,
            focuscolor=ACCENT_BLUE,
            focusthickness=0,
            relief="flat",
            borderwidth=0,
            padding=(12, 7),
            font=("Helvetica", 10, "bold")
        )
        style.map(
            "Action.TButton",
            background=[("active", "#2563eb"), ("pressed", "#1d4ed8")]
        )

        style.configure(
            "Record.TButton",
            background=ACCENT_RED,
            foreground=FG_PRIMARY,
            bordercolor=ACCENT_RED,
            lightcolor=ACCENT_RED,
            darkcolor=ACCENT_RED,
            focuscolor=ACCENT_RED,
            focusthickness=0,
            relief="flat",
            borderwidth=0,
            padding=(12, 7),
            font=("Helvetica", 10, "bold")
        )
        style.map(
            "Record.TButton",
            background=[("active", "#dc2626"), ("pressed", "#b91c1c")]
        )

        style.configure(
            "TCheckbutton",
            background=BG_PANEL,
            foreground=FG_PRIMARY,
            indicatorcolor=BG_INPUT,
            bordercolor=BG_PANEL,
            lightcolor=BG_PANEL,
            darkcolor=BG_PANEL,
            focuscolor=BG_PANEL,
            focusthickness=0,
            relief="flat",
            borderwidth=0,
            indicatorrelief="flat"
        )
        style.map("TCheckbutton", indicatorcolor=[("selected", ACCENT_BLUE)])

        style.configure(
            "Card.TCheckbutton",
            background=BG_CARD,
            foreground=FG_PRIMARY,
            indicatorcolor=BG_INPUT,
            bordercolor=BG_CARD,
            lightcolor=BG_CARD,
            darkcolor=BG_CARD,
            focuscolor=BG_CARD,
            focusthickness=0,
            relief="flat",
            borderwidth=0,
            indicatorrelief="flat"
        )
        style.map("Card.TCheckbutton", indicatorcolor=[("selected", ACCENT_BLUE)])

        style.configure(
            "SelectedCard.TCheckbutton",
            background=BG_CARD_SELECTED,
            foreground=FG_PRIMARY,
            indicatorcolor=BG_INPUT,
            bordercolor=BG_CARD_SELECTED,
            lightcolor=BG_CARD_SELECTED,
            darkcolor=BG_CARD_SELECTED,
            focuscolor=BG_CARD_SELECTED,
            focusthickness=0,
            relief="flat",
            borderwidth=0,
            indicatorrelief="flat"
        )
        style.map("SelectedCard.TCheckbutton", indicatorcolor=[("selected", ACCENT_BLUE)])

        style.configure(
            "TEntry",
            fieldbackground=BG_INPUT,
            foreground=FG_PRIMARY,
            insertcolor=FG_PRIMARY,
            bordercolor=BG_INPUT,
            lightcolor=BG_INPUT,
            darkcolor=BG_INPUT,
            focuscolor=BG_INPUT,
            relief="flat",
            borderwidth=0
        )

        style.configure(
            "Horizontal.TScale",
            background=BG_PANEL,
            troughcolor=BG_INPUT,
            bordercolor=BG_PANEL,
            lightcolor=BG_PANEL,
            darkcolor=BG_PANEL,
            focuscolor=BG_PANEL,
            relief="flat",
            borderwidth=0
        )

        style.configure(
            "Vertical.TScrollbar",
            background=BG_INPUT,
            troughcolor=BG_PANEL,
            bordercolor=BG_PANEL,
            lightcolor=BG_PANEL,
            darkcolor=BG_PANEL,
            arrowcolor=FG_PRIMARY,
            relief="flat",
            borderwidth=0
        )

        main = ttk.Frame(self.root, padding=16)
        main.pack(fill="both", expand=True)

        # Header
        header = ttk.Frame(main)
        header.pack(fill="x", pady=(0, 12))
        ttk.Label(header, text="MINI DJ STUDIO", style="Title.TLabel").pack(side="left")

        status_box = ttk.Frame(header)
        status_box.pack(side="right", anchor="s")
        self.status_label = ttk.Label(
            status_box, text="● READY", style="Main.TLabel",
            foreground=ACCENT_GREEN, font=("Helvetica", 11, "bold")
        )
        self.status_label.pack(side="right")

        # Transport & Tempo
        transport = ttk.LabelFrame(main, text="Playback & Tempo", padding=12)
        transport.pack(fill="x", pady=(0, 10))

        transport_buttons = ttk.Frame(transport, style="Panel.TFrame")
        transport_buttons.pack(side="left")
        ttk.Button(
            transport_buttons, text="▶ Play", style="Action.TButton",
            command=self.play
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            transport_buttons, text="Ⅱ Pause",
            command=self.pause
        ).pack(side="left", padx=5)
        ttk.Button(
            transport_buttons, text="■ Stop",
            command=self.stop
        ).pack(side="left", padx=5)
        ttk.Button(
            transport_buttons, text="↺ Reset",
            command=self.reset_positions
        ).pack(side="left", padx=5)

        tempo_frame = ttk.Frame(transport, style="Panel.TFrame")
        tempo_frame.pack(side="right", fill="x", expand=True, padx=(28, 0))

        tempo_top = ttk.Frame(tempo_frame, style="Panel.TFrame")
        tempo_top.pack(fill="x")
        ttk.Label(tempo_top, text="Deck Speed / Pitch", style="Muted.TLabel").pack(side="left")
        self.bpm_label = ttk.Label(
            tempo_top, text="120 BPM (1.00x)",
            font=("Helvetica", 10, "bold")
        )
        self.bpm_label.pack(side="right")

        self.bpm_var = tk.DoubleVar(value=BASE_BPM)
        self.bpm_scale = ttk.Scale(
            tempo_frame, from_=60, to=180, variable=self.bpm_var,
            command=self.change_tempo
        )
        self.bpm_scale.pack(fill="x", pady=(4, 2))

        tempo_ticks = ttk.Frame(tempo_frame, style="Panel.TFrame")
        tempo_ticks.pack(fill="x")
        ttk.Label(tempo_ticks, text="60 BPM", style="Muted.TLabel").pack(side="left")
        ttk.Label(tempo_ticks, text="120 BPM", style="Muted.TLabel").pack(side="left", padx=(140, 0))
        ttk.Label(tempo_ticks, text="180 BPM", style="Muted.TLabel").pack(side="right")

        # Voice Recorder with 4-second countdown and flashing red circle every second
        recording = ttk.LabelFrame(main, text="Voice Recorder", padding=12)
        recording.pack(fill="x", pady=(0, 10))

        record_top = ttk.Frame(recording, style="Panel.TFrame")
        record_top.pack(fill="x")

        ttk.Label(record_top, text="Record length (s):").pack(side="left")
        self.record_length_var = tk.StringVar(value="8")
        ttk.Entry(record_top, textvariable=self.record_length_var, width=7).pack(
            side="left", padx=(6, 16)
        )

        ttk.Label(record_top, text="Target fit length (s):").pack(side="left")
        self.target_length_var = tk.StringVar(value="8")
        ttk.Entry(record_top, textvariable=self.target_length_var, width=7).pack(
            side="left", padx=(6, 16)
        )

        # Countdown + flashing red indicator + timer
        indicator_box = ttk.Frame(record_top, style="Panel.TFrame")
        indicator_box.pack(side="left", padx=10)

        self.rec_canvas = tk.Canvas(
            indicator_box, width=22, height=22,
            bg=BG_PANEL, highlightthickness=0, bd=0, relief="flat"
        )
        self.rec_canvas.pack(side="left", padx=(0, 6))
        self.rec_circle = self.rec_canvas.create_oval(
            3, 3, 19, 19, fill=BG_INPUT, outline=BG_INPUT, width=0
        )
        self.rec_timer_label = ttk.Label(
            indicator_box, text="Idle", style="Muted.TLabel",
            font=("Helvetica", 10, "bold")
        )
        self.rec_timer_label.pack(side="left")

        ttk.Button(
            record_top, text="● Record Voice", style="Record.TButton",
            command=self.start_recording
        ).pack(side="right")

        record_bottom = ttk.Frame(recording, style="Panel.TFrame")
        record_bottom.pack(fill="x", pady=(8, 0))
        ttk.Label(
            record_bottom,
            text=f"Starts with a {COUNTDOWN_SECONDS}s countdown, then stretches or trims your voice to fit the target length.",
            style="Muted.TLabel"
        ).pack(side="left")
        self.record_label = ttk.Label(record_bottom, text="", style="Muted.TLabel")
        self.record_label.pack(side="right")

        # Track Controls
        track_header = ttk.Frame(main)
        track_header.pack(fill="x", pady=(4, 6))
        ttk.Label(track_header, text="Mixer Tracks", style="Section.TLabel").pack(side="left")

        ttk.Button(
            track_header, text="+ Import Audio", style="Action.TButton",
            command=self.import_tracks
        ).pack(side="right")
        ttk.Button(
            track_header, text="Fit Voice to Target",
            command=self.fit_selected_voice
        ).pack(side="right", padx=(0, 7))
        ttk.Button(
            track_header, text="Remove Track",
            command=self.remove_selected
        ).pack(side="right", padx=(0, 7))

        # Scrollable Track List (no outlines)
        list_container = ttk.Frame(main, style="Panel.TFrame")
        list_container.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(
            list_container, bg=BG_PANEL, highlightthickness=0, bd=0, relief="flat"
        )
        scrollbar = ttk.Scrollbar(
            list_container, orient="vertical", command=self.canvas.yview
        )
        self.track_area = ttk.Frame(self.canvas, style="Panel.TFrame")
        self.track_area.bind(
            "<Configure>",
            lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        )
        self.canvas_window = self.canvas.create_window(
            (0, 0), window=self.track_area, anchor="nw"
        )
        self.canvas.configure(yscrollcommand=scrollbar.set)
        self.canvas.bind(
            "<Configure>",
            lambda e: self.canvas.itemconfigure(self.canvas_window, width=e.width)
        )
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel, add="+")
        self.canvas.bind_all("<Button-4>", self._on_mousewheel, add="+")
        self.canvas.bind_all("<Button-5>", self._on_mousewheel, add="+")

        self.canvas.pack(side="left", fill="both", expand=True, padx=4, pady=4)
        scrollbar.pack(side="right", fill="y", pady=4, padx=(0, 4))

        # Footer / Export
        footer = ttk.Frame(main)
        footer.pack(fill="x", pady=(10, 0))
        ttk.Label(
            footer,
            text="Tip: Click 'Select' on a track to highlight it for voice fitting or removal. Loop repeats tracks continuously.",
            style="MainMuted.TLabel"
        ).pack(side="left")
        ttk.Button(
            footer, text="Export Mix as WAV", style="Action.TButton",
            command=self.export_mix
        ).pack(side="right")

    def _on_mousewheel(self, event):
        if not self.canvas.winfo_exists():
            return
        if event.num == 4:
            self.canvas.yview_scroll(-1, "units")
        elif event.num == 5:
            self.canvas.yview_scroll(1, "units")
        elif event.delta:
            steps = int(-event.delta / 120) if abs(event.delta) >= 120 else (-1 if event.delta > 0 else 1)
            self.canvas.yview_scroll(steps, "units")

    def _refresh_status(self):
        if self.recording:
            self.status_label.config(text="● RECORDING", foreground=ACCENT_RED)
        elif self.counting_down:
            self.status_label.config(text="⏳ COUNTDOWN", foreground=ACCENT_AMBER)
        elif self.playing:
            self.status_label.config(text="▶ PLAYING", foreground=ACCENT_GREEN)
        else:
            self.status_label.config(text="● READY", foreground=FG_MUTED)
        self.root.after(250, self._refresh_status)

    def _cancel_countdown(self):
        if self.countdown_job is not None:
            self.root.after_cancel(self.countdown_job)
            self.countdown_job = None
        self.counting_down = False

    def _start_red_blink(self):
        self._stop_red_blink()
        self.blink_visible = True
        self._update_blink_step()

    def _update_blink_step(self):
        if not self.recording:
            self._stop_red_blink()
            return

        color = ACCENT_RED if self.blink_visible else BG_INPUT
        self.rec_canvas.itemconfig(self.rec_circle, fill=color, outline=color)

        elapsed = 0.0
        if self.record_start_time is not None:
            elapsed = min(self.record_duration, time.monotonic() - self.record_start_time)
        self.rec_timer_label.config(
            text=f"{elapsed:.0f}s / {self.record_duration:.0f}s",
            foreground=ACCENT_RED if self.blink_visible else FG_PRIMARY
        )

        self.blink_visible = not self.blink_visible
        # Toggle once every second (1000 ms)
        self.blink_job = self.root.after(1000, self._update_blink_step)

    def _stop_red_blink(self):
        if self.blink_job is not None:
            self.root.after_cancel(self.blink_job)
            self.blink_job = None
        self.blink_visible = False
        self.rec_canvas.itemconfig(self.rec_circle, fill=BG_INPUT, outline=BG_INPUT)
        self.rec_timer_label.config(text="Idle", foreground=FG_MUTED)

    def _add_track(self, track):
        with self.lock:
            self.tracks.append(track)
            self.selected_index = len(self.tracks) - 1
        self._render_tracks()

    def import_tracks(self):
        paths = filedialog.askopenfilenames(
            title="Choose audio tracks",
            filetypes=[
                ("Audio files", "*.wav *.aiff *.aif *.flac *.ogg"),
                ("All files", "*.*")
            ]
        )
        if not paths:
            return

        added = 0
        errors = []
        for path in paths:
            try:
                audio, rate = sf.read(path, dtype="float32", always_2d=True)
                if rate != SAMPLE_RATE:
                    audio = librosa.resample(
                        audio.T, orig_sr=rate, target_sr=SAMPLE_RATE, axis=-1
                    ).T
                audio = to_stereo(audio)
                self._add_track(AudioTrack(Path(path).name, audio))
                added += 1
            except Exception as exc:
                errors.append(f"{Path(path).name}: {exc}")

        if errors:
            messagebox.showwarning(
                "Some files could not be imported",
                "\n".join(errors[:5])
            )
        if added:
            self.record_label.config(text=f"Imported {added} track(s).")

    def start_recording(self):
        if self.recording or self.counting_down:
            return
        try:
            seconds = float(self.record_length_var.get())
            target = float(self.target_length_var.get())
            if not (0.5 <= seconds <= 300 and 0.5 <= target <= 300):
                raise ValueError
        except ValueError:
            messagebox.showerror(
                "Invalid duration",
                "Enter recording and target lengths between 0.5 and 300 seconds."
            )
            return

        self.counting_down = True
        self._run_countdown_step(COUNTDOWN_SECONDS, seconds, target)

    def _run_countdown_step(self, remaining, seconds, target):
        if not self.counting_down:
            return

        if remaining > 0:
            self.rec_canvas.itemconfig(self.rec_circle, fill=ACCENT_AMBER, outline=ACCENT_AMBER)
            self.rec_timer_label.config(text=f"Starting in {remaining}s", foreground=ACCENT_AMBER)
            self.record_label.config(text=f"Get ready — recording starts in {remaining}...")
            self.countdown_job = self.root.after(
                1000, lambda: self._run_countdown_step(remaining - 1, seconds, target)
            )
            return

        self.countdown_job = None
        self.counting_down = False
        self.recording = True
        self.record_duration = seconds
        self.record_start_time = time.monotonic()
        self.record_label.config(text="Recording — speak into your microphone...")
        self._start_red_blink()

        self.recording_thread = threading.Thread(
            target=self._record_worker, args=(seconds, target), daemon=True
        )
        self.recording_thread.start()

    def _record_worker(self, seconds, target):
        try:
            recording = sd.rec(
                int(seconds * SAMPLE_RATE),
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="float32"
            )
            sd.wait()
            voice = recording[:, 0]

            self.root.after(0, lambda: self.record_label.config(text="Fitting voice length..."))

            # librosa rate > 1 makes audio shorter; rate < 1 makes it longer.
            stretch_rate = len(voice) / (target * SAMPLE_RATE)
            stretched = librosa.effects.time_stretch(voice, rate=stretch_rate)
            wanted = int(target * SAMPLE_RATE)

            # Correct tiny algorithmic length differences to hit the exact target.
            if len(stretched) > wanted:
                stretched = stretched[:wanted]
            elif len(stretched) < wanted:
                stretched = np.pad(stretched, (0, wanted - len(stretched)))

            audio = to_stereo(stretched)
            self.root.after(0, lambda: self._finish_recording(audio))
        except Exception as exc:
            self.root.after(0, lambda: self._recording_failed(str(exc)))

    def _finish_recording(self, audio):
        self.recording = False
        self.record_start_time = None
        self._stop_red_blink()
        name = f"Voice recording {len(self.tracks) + 1}"
        self._add_track(AudioTrack(name, audio, is_voice=True))
        self.record_label.config(
            text=f"Added voice track ({len(audio) / SAMPLE_RATE:.2f}s)."
        )

    def _recording_failed(self, error):
        self.recording = False
        self.record_start_time = None
        self._stop_red_blink()
        self.record_label.config(text="Recording failed.")
        messagebox.showerror("Recording error", error)

    def _render_tracks(self):
        for child in self.track_area.winfo_children():
            child.destroy()

        if not self.tracks:
            ttk.Label(
                self.track_area,
                text="No tracks yet. Import audio or record your voice to get started.",
                style="Muted.TLabel",
                padding=28
            ).pack(anchor="center")
            return

        for index, track in enumerate(self.tracks):
            is_selected = (index == self.selected_index)
            frame_style = "SelectedCard.TFrame" if is_selected else "Card.TFrame"
            title_style = "SelectedCard.TLabel" if is_selected else "Card.TLabel"
            sub_style = "SelectedCardMuted.TLabel" if is_selected else "CardMuted.TLabel"
            check_style = "SelectedCard.TCheckbutton" if is_selected else "Card.TCheckbutton"

            row = ttk.Frame(self.track_area, style=frame_style, padding=10)
            row.pack(fill="x", pady=4, padx=4)

            enabled_var = tk.BooleanVar(value=track.enabled)
            volume_var = tk.DoubleVar(value=track.volume)
            loop_var = tk.BooleanVar(value=track.loop)

            check = ttk.Checkbutton(
                row, variable=enabled_var, style=check_style,
                command=lambda i=index, v=enabled_var: self.set_enabled(i, v.get())
            )
            check.pack(side="left", padx=(2, 10))

            title_frame = ttk.Frame(row, style=frame_style)
            title_frame.pack(side="left", fill="x", expand=True)

            badge = "  [VOICE]" if track.is_voice else ""
            prefix = "▸ " if is_selected else ""
            ttk.Label(title_frame, text=f"{prefix}{track.name}{badge}", style=title_style).pack(anchor="w")

            duration = len(track.audio) / SAMPLE_RATE
            state_txt = "Active" if track.enabled else "Muted"
            ttk.Label(
                title_frame,
                text=f"{duration:.2f}s  •  {state_txt}",
                style=sub_style
            ).pack(anchor="w")

            ttk.Checkbutton(
                row, text="Loop", variable=loop_var, style=check_style,
                command=lambda i=index, v=loop_var: self.set_loop(i, v.get())
            ).pack(side="left", padx=10)

            vol_box = ttk.Frame(row, style=frame_style)
            vol_box.pack(side="left", fill="x", expand=True, padx=(4, 12))

            vol_pct_label = ttk.Label(
                vol_box, text=f"Vol: {int(round(track.volume * 100))}%",
                style=sub_style
            )
            vol_pct_label.pack(anchor="w")

            volume = ttk.Scale(
                vol_box, from_=0, to=1.5, variable=volume_var,
                command=lambda value, i=index, lbl=vol_pct_label: self._on_volume_slide(i, float(value), lbl)
            )
            volume.pack(fill="x")

            btn_text = "Selected" if is_selected else "Select"
            ttk.Button(
                row, text=btn_text,
                command=lambda i=index: self.select_track(i)
            ).pack(side="right", padx=(4, 0))

    def _on_volume_slide(self, index, value, label_widget):
        self.set_volume(index, value)
        label_widget.config(text=f"Vol: {int(round(value * 100))}%")

    def set_enabled(self, index, value):
        with self.lock:
            if index < len(self.tracks):
                self.tracks[index].enabled = value
        self._render_tracks()

    def set_loop(self, index, value):
        with self.lock:
            if index < len(self.tracks):
                self.tracks[index].loop = value

    def set_volume(self, index, value):
        with self.lock:
            if index < len(self.tracks):
                self.tracks[index].volume = value

    def select_track(self, index):
        self.selected_index = index
        if index < len(self.tracks):
            self.record_label.config(text=f"Selected: {self.tracks[index].name}")
        self._render_tracks()

    def remove_selected(self):
        if self.selected_index is None or self.selected_index >= len(self.tracks):
            messagebox.showinfo("Select a track", "Click 'Select' on a track first.")
            return
        with self.lock:
            del self.tracks[self.selected_index]
            if not self.tracks:
                self.selected_index = None
            else:
                self.selected_index = min(self.selected_index, len(self.tracks) - 1)
        self._render_tracks()

    def fit_selected_voice(self):
        if self.selected_index is None or self.selected_index >= len(self.tracks):
            messagebox.showinfo("Select a voice track", "Click 'Select' on a voice track first.")
            return
        try:
            target = float(self.target_length_var.get())
            if not 0.5 <= target <= 300:
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid duration", "Enter a target from 0.5 to 300 seconds.")
            return

        with self.lock:
            track = self.tracks[self.selected_index]
            if not track.is_voice:
                messagebox.showinfo(
                    "Voice track required",
                    "The selected track is not marked as a voice recording."
                )
                return
            source = track.audio.copy()

        def worker():
            mono = source.mean(axis=1)
            rate = len(mono) / (target * SAMPLE_RATE)
            stretched = librosa.effects.time_stretch(mono, rate=rate)
            wanted = int(target * SAMPLE_RATE)
            stretched = stretched[:wanted]
            if len(stretched) < wanted:
                stretched = np.pad(stretched, (0, wanted - len(stretched)))
            fitted = to_stereo(stretched)

            def finish():
                with self.lock:
                    if self.selected_index is not None and self.selected_index < len(self.tracks):
                        self.tracks[self.selected_index].audio = fitted
                        self.tracks[self.selected_index].position = 0.0
                self._render_tracks()
                self.record_label.config(text=f"Voice fitted to {target:g} seconds.")

            self.root.after(0, finish)

        self.record_label.config(text="Processing voice...")
        threading.Thread(target=worker, daemon=True).start()

    def change_tempo(self, _value=None):
        self.bpm = float(self.bpm_var.get())
        ratio = self.bpm / BASE_BPM
        self.bpm_label.config(text=f"{self.bpm:.0f} BPM ({ratio:.2f}x)")

    def _audio_callback(self, outdata, frames, time_info, status):
        output = np.zeros((frames, CHANNELS), dtype=np.float32)
        rate = self.bpm / BASE_BPM

        with self.lock:
            for track in self.tracks:
                if not track.enabled or track.volume <= 0:
                    continue

                audio = track.audio
                length = len(audio)
                if length == 0:
                    continue

                positions = track.position + np.arange(frames, dtype=np.float64) * rate

                if track.loop:
                    positions %= length
                    left = positions.astype(np.int64)
                    right = (left + 1) % length
                    frac = (positions - left).astype(np.float32)[:, None]
                    chunk = audio[left] * (1.0 - frac) + audio[right] * frac
                    track.position = (track.position + frames * rate) % length
                else:
                    valid = positions < length
                    if not np.any(valid):
                        continue
                    clipped = np.minimum(positions, length - 1)
                    left = clipped.astype(np.int64)
                    right = np.minimum(left + 1, length - 1)
                    frac = (clipped - left).astype(np.float32)[:, None]
                    chunk = audio[left] * (1.0 - frac) + audio[right] * frac
                    chunk[~valid] = 0
                    track.position += frames * rate

                output += chunk * track.volume

        # Soft clipping prevents harsh digital overload when many tracks are layered.
        output = np.tanh(output)
        outdata[:] = output

    def play(self):
        if self.recording or self.counting_down:
            messagebox.showinfo("Recording", "Wait for the countdown and recording to finish.")
            return
        with self.lock:
            if not self.tracks:
                messagebox.showinfo("No tracks", "Import audio or record your voice first.")
                return
        try:
            if self.stream is None:
                self.stream = sd.OutputStream(
                    samplerate=SAMPLE_RATE,
                    channels=CHANNELS,
                    dtype="float32",
                    blocksize=BLOCK_SIZE,
                    callback=self._audio_callback
                )
                self.stream.start()
            elif not self.stream.active:
                self.stream.start()
            self.playing = True
        except Exception as exc:
            messagebox.showerror("Playback error", str(exc))

    def pause(self):
        if self.stream is not None and self.stream.active:
            self.stream.stop()
        self.playing = False

    def stop(self):
        self.pause()
        self.reset_positions()

    def reset_positions(self):
        with self.lock:
            for track in self.tracks:
                track.position = 0.0

    def export_mix(self):
        with self.lock:
            active = [t for t in self.tracks if t.enabled and t.volume > 0]
            if not active:
                messagebox.showinfo("Nothing to export", "Turn on at least one track.")
                return
            copies = [
                (t.audio.copy(), t.volume, t.loop)
                for t in active
            ]

        path = filedialog.asksaveasfilename(
            title="Export finished mix",
            defaultextension=".wav",
            filetypes=[("WAV audio", "*.wav")]
        )
        if not path:
            return

        self.record_label.config(text="Rendering mix...")
        tempo_rate = self.bpm / BASE_BPM

        def worker():
            try:
                non_loop_lengths = [
                    len(audio) / tempo_rate
                    for audio, _volume, loop in copies if not loop
                ]
                if non_loop_lengths:
                    total_seconds = max(non_loop_lengths)
                else:
                    total_seconds = max(len(a) for a, _, _ in copies) / SAMPLE_RATE / tempo_rate

                total_frames = max(1, int(total_seconds * SAMPLE_RATE))
                mix = np.zeros((total_frames, CHANNELS), dtype=np.float32)

                for audio, volume, loop in copies:
                    source_positions = np.arange(total_frames, dtype=np.float64) * tempo_rate
                    if loop:
                        source_positions %= len(audio)
                        valid = np.ones(total_frames, dtype=bool)
                    else:
                        valid = source_positions < len(audio)
                        source_positions = np.minimum(source_positions, len(audio) - 1)

                    left = source_positions.astype(np.int64)
                    right = np.minimum(left + 1, len(audio) - 1)
                    frac = (source_positions - left).astype(np.float32)[:, None]
                    rendered = audio[left] * (1.0 - frac) + audio[right] * frac
                    rendered[~valid] = 0
                    mix += rendered * volume

                mix = np.tanh(mix)
                sf.write(path, mix, SAMPLE_RATE, subtype="PCM_16")
                self.root.after(
                    0, lambda: self.record_label.config(text=f"Exported: {Path(path).name}")
                )
            except Exception as exc:
                self.root.after(0, lambda: messagebox.showerror("Export error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def close(self):
        self._cancel_countdown()
        self._stop_red_blink()
        try:
            if self.stream is not None:
                self.stream.stop()
                self.stream.close()
        except Exception:
            pass
        self.root.destroy()


def main():
    root = tk.Tk()
    MiniDJStudio(root)
    root.mainloop()


if __name__ == "__main__":
    main()