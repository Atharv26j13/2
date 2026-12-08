import os
import cv2
import time
import wave
import queue
import shutil
import threading
import subprocess
import tempfile
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, colorchooser

import numpy as np
import sounddevice as sd
from PIL import Image, ImageTk
import speech_recognition as sr


APP_TITLE = "VIDEO STUDIO"
FPS = 24
AUDIO_RATE = 44100
AUDIO_CHANNELS = 1
FILTER_OPTIONS = ["Normal", "Grayscale", "Sepia", "Vintage", "Cool", "Warm", "Invert", "Blur"]
POSITION_OPTIONS = ["Bottom", "Top", "Above head", "Left side", "Right side", "Centre"]
STYLE_OPTIONS = ["Bold outline", "White box", "Minimal", "Neon", "Social media"]


class VideoStudio:
    def __init__(self, root):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1300x880")
        self.root.minsize(1040, 740)
        self.root.configure(bg="#111318")

        self.cap = None
        self.camera_running = False
        self.recording = False
        self.paused = False
        self.video_writer = None
        self.record_start = 0
        self.paused_total = 0
        self.pause_started = None
        self.record_frame_index = 0
        self.recorded_duration = 0.0
        self.current_frame = None

        self.audio_chunks = []
        self.audio_lock = threading.Lock()
        self.audio_stream = None
        self.input_device_map = {}
        self.selected_input_device = tk.StringVar(value="Default")
        self.monitor_enabled = tk.BooleanVar(value=True)
        self.monitor_stop_event = threading.Event()
        self.monitor_thread = None

        self.caption_queue = queue.Queue()
        self.caption_text = ""
        self.caption_language = tk.StringVar(value="en-US")
        self.caption_enabled = tk.BooleanVar(value=True)
        self.caption_position = tk.StringVar(value="Bottom")
        self.caption_style = tk.StringVar(value="Bold outline")
        self.caption_size = tk.IntVar(value=32)
        self.caption_color = "#FFFFFF"

        self.filter_name = tk.StringVar(value="Normal")
        self.brightness = tk.DoubleVar(value=1.0)
        self.contrast = tk.DoubleVar(value=1.0)
        self.zoom_level = tk.DoubleVar(value=1.0)

        self.export_orientation = tk.StringVar(value="Landscape 16:9")
        self.export_quality = tk.StringVar(value="High (1080p)")

        # Manual Post-Edit state
        self.trim_start = tk.DoubleVar(value=0.0)
        self.trim_end = tk.DoubleVar(value=0.0)
        self.post_edit_enabled = tk.BooleanVar(value=True)
        self.post_filter_name = tk.StringVar(value="Normal")
        self.post_brightness = tk.DoubleVar(value=1.0)
        self.post_contrast = tk.DoubleVar(value=1.0)
        self.post_zoom_level = tk.DoubleVar(value=1.0)
        self.post_caption_var = tk.StringVar(value="")
        self.post_caption_enabled = tk.BooleanVar(value=True)
        self.post_caption_position = tk.StringVar(value="Bottom")
        self.post_caption_style = tk.StringVar(value="Bold outline")
        self.playback_running = False
        self.playback_cap = None

        self.audio_tracks = []
        self.temp_dir = tempfile.mkdtemp(prefix="video_studio_")
        self.video_path = os.path.join(self.temp_dir, "recording.mp4")
        self.audio_path = os.path.join(self.temp_dir, "microphone.wav")
        self.face_cascade = cv2.CascadeClassifier(
            cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        )

        self._load_input_devices()
        self._build_ui()
        self.export_orientation.trace_add("write", lambda *_: self._update_orientation_ui())
        self._update_orientation_ui()
        self._start_camera()
        self.root.after(100, self._update_preview)
        self.root.after(100, self._poll_caption_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _load_input_devices(self):
        self.input_device_map = {"Default": None}
        try:
            devices = sd.query_devices()
            for idx, dev in enumerate(devices):
                if dev.get("max_input_channels", 0) > 0:
                    label = f"{idx}: {dev['name']}"
                    self.input_device_map[label] = idx
        except Exception:
            pass

    def _get_selected_input_device_index(self):
        return self.input_device_map.get(self.selected_input_device.get(), None)

    def _build_ui(self):
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TNotebook", background="#111318", borderwidth=0)
        style.configure("TNotebook.Tab", background="#252a35", foreground="white",
                        padding=(10, 8), font=("Arial", 9, "bold"))
        style.map("TNotebook.Tab", background=[("selected", "#39445a")])
        style.configure("TCombobox", fieldbackground="#252a35",
                        background="#252a35", foreground="white")
        style.configure("Horizontal.TScale", background="#20242d")

        header = tk.Frame(self.root, bg="#191d25", height=58)
        header.pack(fill="x")
        tk.Label(header, text="●  VIDEO STUDIO", bg="#191d25", fg="#f4f6fb",
                 font=("Arial", 17, "bold")).pack(side="left", padx=20, pady=14)

        self.orientation_badge = tk.Label(
            header, text="LANDSCAPE 16:9", bg="#283246", fg="#8ec5fc",
            font=("Arial", 9, "bold"), padx=10, pady=4
        )
        self.orientation_badge.pack(side="left", padx=8)

        self.status_label = tk.Label(header, text="● CAMERA READY", bg="#191d25",
                                     fg="#70d6a0", font=("Arial", 9, "bold"))
        self.status_label.pack(side="right", padx=20)

        main = tk.Frame(self.root, bg="#111318")
        main.pack(fill="both", expand=True, padx=15, pady=12)

        preview_panel = tk.Frame(main, bg="#191d25", padx=12, pady=12)
        preview_panel.pack(side="left", fill="both", expand=True, padx=(0, 12))

        preview_top = tk.Frame(preview_panel, bg="#191d25")
        preview_top.pack(fill="x", pady=(0, 8))
        tk.Label(preview_top, text="LIVE PREVIEW", bg="#191d25", fg="#aeb8c9",
                 font=("Arial", 9, "bold")).pack(side="left")
        self.preview_mode_label = tk.Label(
            preview_top, text="Mode: Landscape 16:9  |  Zoom: 1.0x",
            bg="#191d25", fg="#70d6a0", font=("Arial", 9, "bold")
        )
        self.preview_mode_label.pack(side="right")

        self.preview = tk.Label(preview_panel, bg="#08090c", text="Starting camera...",
                                fg="white", font=("Arial", 14))
        self.preview.pack(fill="both", expand=True)

        control_panel = tk.Frame(main, bg="#191d25", width=400, padx=12, pady=12)
        control_panel.pack(side="right", fill="y")
        control_panel.pack_propagate(False)

        self.timer_label = tk.Label(control_panel, text="00:00", bg="#191d25",
                                    fg="white", font=("Arial", 25, "bold"))
        self.timer_label.pack(pady=(2, 10))

        buttons = tk.Frame(control_panel, bg="#191d25")
        buttons.pack(fill="x", pady=(0, 12))
        self.record_button = tk.Button(buttons, text="●  RECORD", command=self.start_recording,
                                       bg="#d94b5b", fg="white", activebackground="#b83b4a",
                                       relief="flat", font=("Arial", 10, "bold"), padx=11, pady=10)
        self.record_button.pack(side="left", fill="x", expand=True, padx=(0, 5))
        self.pause_button = tk.Button(buttons, text="Ⅱ  PAUSE", command=self.toggle_pause,
                                      state="disabled", bg="#343c4b", fg="white",
                                      relief="flat", font=("Arial", 10, "bold"), padx=9, pady=10)
        self.pause_button.pack(side="left", fill="x", expand=True, padx=5)
        self.stop_button = tk.Button(buttons, text="■  STOP", command=self.stop_recording,
                                     state="disabled", bg="#343c4b", fg="white",
                                     relief="flat", font=("Arial", 10, "bold"), padx=9, pady=10)
        self.stop_button.pack(side="left", fill="x", expand=True, padx=(5, 0))

        self.notebook = ttk.Notebook(control_panel)
        self.notebook.pack(fill="both", expand=True)

        captions_tab = tk.Frame(self.notebook, bg="#20242d", padx=12, pady=10)
        filters_tab = tk.Frame(self.notebook, bg="#20242d", padx=12, pady=10)
        audio_tab = tk.Frame(self.notebook, bg="#20242d", padx=12, pady=10)
        post_tab = tk.Frame(self.notebook, bg="#20242d", padx=12, pady=10)
        export_tab = tk.Frame(self.notebook, bg="#20242d", padx=12, pady=10)

        self.notebook.add(captions_tab, text="CAPTIONS")
        self.notebook.add(filters_tab, text="FILTERS")
        self.notebook.add(audio_tab, text="AUDIO")
        self.notebook.add(post_tab, text="POST-EDIT")
        self.notebook.add(export_tab, text="EXPORT")

        self._build_captions_tab(captions_tab)
        self._build_filters_tab(filters_tab)
        self._build_audio_tab(audio_tab)
        self._build_post_edit_tab(post_tab)
        self._build_export_tab(export_tab)

        footer = tk.Frame(self.root, bg="#191d25", height=34)
        footer.pack(fill="x", side="bottom")
        tk.Label(footer, text="Record • Zoom & Style • Monitor & Mix • Manual Post-Edit • Export",
                 bg="#191d25", fg="#788397", font=("Arial", 9)).pack(pady=8)

    def _section_label(self, parent, text):
        tk.Label(parent, text=text, bg=parent["bg"], fg="#f0f3f8",
                 font=("Arial", 9, "bold")).pack(anchor="w", pady=(6, 3))

    def _update_orientation_ui(self):
        orient = self.export_orientation.get()
        short = "PORTRAIT 9:16" if orient.startswith("Portrait") else "LANDSCAPE 16:9"
        self.orientation_badge.config(text=short)
        active_zoom = self.post_zoom_level.get() if self.playback_running else self.zoom_level.get()
        self.preview_mode_label.config(
            text=f"Mode: {orient}  |  Zoom: {active_zoom:.1f}x"
        )

    def _build_captions_tab(self, tab):
        tk.Checkbutton(tab, text="Enable live captions", variable=self.caption_enabled,
                       bg=tab["bg"], fg="white", selectcolor="#343c4b",
                       activebackground=tab["bg"], activeforeground="white").pack(anchor="w")
        self._section_label(tab, "CAPTION POSITION")
        ttk.Combobox(tab, textvariable=self.caption_position,
                     values=POSITION_OPTIONS, state="readonly").pack(fill="x")
        self._section_label(tab, "CAPTION STYLE")
        ttk.Combobox(tab, textvariable=self.caption_style,
                     values=STYLE_OPTIONS, state="readonly").pack(fill="x")
        self._section_label(tab, "RECOGNITION LANGUAGE")
        ttk.Combobox(tab, textvariable=self.caption_language,
                     values=["en-US", "en-GB", "hi-IN", "es-ES", "fr-FR", "de-DE",
                             "it-IT", "pt-BR", "ja-JP", "ko-KR", "zh-CN", "ar-SA"],
                     state="readonly").pack(fill="x")
        self._section_label(tab, "TEXT SIZE")
        tk.Scale(tab, from_=18, to=54, variable=self.caption_size, orient="horizontal",
                 bg=tab["bg"], fg="white", highlightthickness=0,
                 troughcolor="#414b5d").pack(fill="x")
        tk.Button(tab, text="Choose caption colour", command=self.choose_caption_color,
                  bg="#39445a", fg="white", relief="flat", pady=7).pack(fill="x", pady=6)
        self.caption_status = tk.Label(tab, text="Captions clear. Ready to record.",
                                       bg=tab["bg"], fg="#aeb8c9",
                                       wraplength=330, justify="left")
        self.caption_status.pack(anchor="w", pady=4)

    def _build_filters_tab(self, tab):
        self._section_label(tab, "ZOOM IN / ZOOM OUT")
        tk.Scale(
            tab, from_=1.0, to=3.0, resolution=0.1, variable=self.zoom_level,
            orient="horizontal", bg=tab["bg"], fg="white",
            highlightthickness=0, troughcolor="#414b5d",
            command=lambda *_: self._update_orientation_ui()
        ).pack(fill="x")
        tk.Button(tab, text="Reset Zoom (1.0x)", command=self._reset_live_zoom,
                  bg="#39445a", fg="white", relief="flat", pady=5).pack(fill="x", pady=(3, 5))

        self._section_label(tab, "VIDEO FILTER")
        ttk.Combobox(tab, textvariable=self.filter_name,
                     values=FILTER_OPTIONS, state="readonly").pack(fill="x")
        self._section_label(tab, "BRIGHTNESS")
        tk.Scale(tab, from_=0.3, to=2.0, resolution=0.1, variable=self.brightness,
                 orient="horizontal", bg=tab["bg"], fg="white",
                 highlightthickness=0, troughcolor="#414b5d").pack(fill="x")
        self._section_label(tab, "CONTRAST")
        tk.Scale(tab, from_=0.3, to=2.5, resolution=0.1, variable=self.contrast,
                 orient="horizontal", bg=tab["bg"], fg="white",
                 highlightthickness=0, troughcolor="#414b5d").pack(fill="x")

    def _reset_live_zoom(self):
        self.zoom_level.set(1.0)
        self._update_orientation_ui()

    def _build_audio_tab(self, tab):
        self._section_label(tab, "MICROPHONE INPUT DEVICE")
        dev_row = tk.Frame(tab, bg=tab["bg"])
        dev_row.pack(fill="x")
        self.mic_combo = ttk.Combobox(
            dev_row, textvariable=self.selected_input_device,
            values=list(self.input_device_map.keys()), state="readonly"
        )
        self.mic_combo.pack(side="left", fill="x", expand=True, padx=(0, 4))
        tk.Button(dev_row, text="↻", command=self.refresh_input_devices,
                  bg="#39445a", fg="white", relief="flat", padx=8).pack(side="right")

        tk.Checkbutton(
            tab, text="Hear added audio tracks while recording",
            variable=self.monitor_enabled, bg=tab["bg"], fg="white",
            selectcolor="#343c4b", activebackground=tab["bg"],
            activeforeground="white"
        ).pack(anchor="w", pady=(6, 6))

        self.mic_level_label = tk.Label(
            tab, text="Mic status: Ready (always mixed into final export)",
            bg=tab["bg"], fg="#70d6a0", font=("Arial", 8), wraplength=330, justify="left"
        )
        self.mic_level_label.pack(anchor="w", pady=(0, 6))

        tk.Button(tab, text="+  ADD AUDIO TRACK", command=self.add_audio_track,
                  bg="#39445a", fg="white", relief="flat", pady=8).pack(fill="x")
        self.audio_list = tk.Frame(tab, bg=tab["bg"])
        self.audio_list.pack(fill="both", expand=True, pady=6)
        self.audio_note = tk.Label(tab, text="No extra audio tracks added.",
                                   bg=tab["bg"], fg="#8793a7", wraplength=330)
        self.audio_note.pack(anchor="w")

    def refresh_input_devices(self):
        current = self.selected_input_device.get()
        self._load_input_devices()
        vals = list(self.input_device_map.keys())
        self.mic_combo["values"] = vals
        if current in vals:
            self.selected_input_device.set(current)
        else:
            self.selected_input_device.set("Default")

    def _build_post_edit_tab(self, tab):
        canvas = tk.Canvas(tab, bg=tab["bg"], highlightthickness=0)
        scrollbar = ttk.Scrollbar(tab, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=tab["bg"])

        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw", width=335)
        canvas.configure(yscrollcommand=scrollbar.set)

        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        tk.Checkbutton(
            inner, text="Apply post-edit changes on export",
            variable=self.post_edit_enabled, bg=tab["bg"], fg="white",
            selectcolor="#343c4b", activebackground=tab["bg"],
            activeforeground="white"
        ).pack(anchor="w")

        self.post_info_label = tk.Label(
            inner, text="Record a video first to trim and manually edit.",
            bg=tab["bg"], fg="#aeb8c9", wraplength=325, justify="left"
        )
        self.post_info_label.pack(anchor="w", pady=(4, 4))

        tk.Button(inner, text="Sync Controls From Live Settings",
                  command=self.sync_post_from_live,
                  bg="#39445a", fg="white", relief="flat", pady=5).pack(fill="x", pady=(0, 4))

        self._section_label(inner, "TRIM START (SECONDS)")
        self.trim_start_scale = tk.Scale(
            inner, from_=0.0, to=10.0, resolution=0.1, variable=self.trim_start,
            orient="horizontal", bg=tab["bg"], fg="white",
            highlightthickness=0, troughcolor="#414b5d"
        )
        self.trim_start_scale.pack(fill="x")

        self._section_label(inner, "TRIM END (SECONDS)")
        self.trim_end_scale = tk.Scale(
            inner, from_=0.0, to=10.0, resolution=0.1, variable=self.trim_end,
            orient="horizontal", bg=tab["bg"], fg="white",
            highlightthickness=0, troughcolor="#414b5d"
        )
        self.trim_end_scale.pack(fill="x")

        self._section_label(inner, "POST ZOOM")
        tk.Scale(
            inner, from_=1.0, to=3.0, resolution=0.1, variable=self.post_zoom_level,
            orient="horizontal", bg=tab["bg"], fg="white",
            highlightthickness=0, troughcolor="#414b5d",
            command=lambda *_: self._update_orientation_ui()
        ).pack(fill="x")

        self._section_label(inner, "POST FILTER")
        ttk.Combobox(inner, textvariable=self.post_filter_name,
                     values=FILTER_OPTIONS, state="readonly").pack(fill="x")

        self._section_label(inner, "POST BRIGHTNESS")
        tk.Scale(
            inner, from_=0.3, to=2.0, resolution=0.1, variable=self.post_brightness,
            orient="horizontal", bg=tab["bg"], fg="white",
            highlightthickness=0, troughcolor="#414b5d"
        ).pack(fill="x")

        self._section_label(inner, "POST CONTRAST")
        tk.Scale(
            inner, from_=0.3, to=2.5, resolution=0.1, variable=self.post_contrast,
            orient="horizontal", bg=tab["bg"], fg="white",
            highlightthickness=0, troughcolor="#414b5d"
        ).pack(fill="x")

        self._section_label(inner, "POST CAPTIONS")
        tk.Checkbutton(
            inner, text="Show captions in post-edit & export",
            variable=self.post_caption_enabled, bg=tab["bg"], fg="white",
            selectcolor="#343c4b", activebackground=tab["bg"],
            activeforeground="white"
        ).pack(anchor="w")

        tk.Entry(inner, textvariable=self.post_caption_var, bg="#2a303c",
                 fg="white", insertbackground="white", relief="flat").pack(fill="x", pady=(2, 4))

        ttk.Combobox(inner, textvariable=self.post_caption_position,
                     values=POSITION_OPTIONS, state="readonly").pack(fill="x", pady=(0, 4))
        ttk.Combobox(inner, textvariable=self.post_caption_style,
                     values=STYLE_OPTIONS, state="readonly").pack(fill="x", pady=(0, 6))

        pb_row = tk.Frame(inner, bg=tab["bg"])
        pb_row.pack(fill="x", pady=6)
        tk.Button(pb_row, text="▶ Preview Clip", command=self.start_clip_preview,
                  bg="#397b66", fg="white", relief="flat", pady=7).pack(
            side="left", fill="x", expand=True, padx=(0, 4)
        )
        tk.Button(pb_row, text="■ Stop Preview", command=self.stop_clip_preview,
                  bg="#713e49", fg="white", relief="flat", pady=7).pack(
            side="left", fill="x", expand=True, padx=(4, 0)
        )

    def sync_post_from_live(self):
        self.post_filter_name.set(self.filter_name.get())
        self.post_brightness.set(self.brightness.get())
        self.post_contrast.set(self.contrast.get())
        self.post_zoom_level.set(self.zoom_level.get())
        self.post_caption_var.set(self.caption_text)
        self.post_caption_enabled.set(self.caption_enabled.get())
        self.post_caption_position.set(self.caption_position.get())
        self.post_caption_style.set(self.caption_style.get())
        self._update_orientation_ui()

    def _build_export_tab(self, tab):
        self._section_label(tab, "VIDEO ORIENTATION")
        ttk.Combobox(tab, textvariable=self.export_orientation,
                     values=["Landscape 16:9", "Portrait 9:16"],
                     state="readonly").pack(fill="x")
        self._section_label(tab, "EXPORT QUALITY")
        ttk.Combobox(tab, textvariable=self.export_quality,
                     values=["High (1080p)", "Standard (720p)"],
                     state="readonly").pack(fill="x")
        tk.Label(tab, text="Exports MP4 combining microphone voice, added audio tracks,\n"
                           "trim range, orientation, and manual post-edit settings.",
                 bg=tab["bg"], fg="#8793a7", justify="left").pack(anchor="w", pady=12)
        tk.Button(tab, text="EXPORT VIDEO", command=self.export_video,
                  bg="#397b66", fg="white", relief="flat",
                  font=("Arial", 10, "bold"), pady=12).pack(fill="x", pady=8)
        self.export_status = tk.Label(tab, text="", bg=tab["bg"], fg="#aeb8c9",
                                      wraplength=330, justify="left")
        self.export_status.pack(anchor="w", pady=8)

    def choose_caption_color(self):
        chosen = colorchooser.askcolor(title="Caption colour", color=self.caption_color)[1]
        if chosen:
            self.caption_color = chosen

    def _start_camera(self):
        self.cap = cv2.VideoCapture(0)
        if not self.cap.isOpened():
            self.status_label.config(text="● CAMERA NOT FOUND", fg="#ff7b85")
            self.preview.config(text="Camera unavailable. Check camera permissions.")
            return
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        self.camera_running = True

    def _audio_callback(self, indata, frames, time_info, status):
        if self.recording and not self.paused:
            with self.audio_lock:
                self.audio_chunks.append(indata.copy())

    def _start_audio_monitor(self):
        self.monitor_stop_event.clear()
        if not self.monitor_enabled.get() or not self.audio_tracks:
            return
        if not shutil.which("ffmpeg"):
            return

        def monitor_worker():
            mixed_wav = os.path.join(self.temp_dir, "monitor_mix.wav")
            cmd = ["ffmpeg", "-y"]
            inputs = 0
            labels = []
            filters = []
            for track in self.audio_tracks:
                cmd += ["-i", track["path"]]
                delay_ms = int(track["offset"].get() * 1000)
                vol = track["volume"].get()
                lbl = f"m{inputs}"
                filters.append(
                    f"[{inputs}:a]aresample=44100,volume={vol},adelay={delay_ms}|{delay_ms}[{lbl}]"
                )
                labels.append(f"[{lbl}]")
                inputs += 1
            if inputs == 0:
                return
            filters.append(
                "".join(labels) + f"amix=inputs={inputs}:duration=longest[mout]"
            )
            cmd += ["-filter_complex", ";".join(filters), "-map", "[mout]",
                    "-ac", "1", "-ar", str(AUDIO_RATE), mixed_wav]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0 or not os.path.exists(mixed_wav):
                return
            try:
                with wave.open(mixed_wav, "rb") as wf:
                    sr_rate = wf.getframerate()
                    raw = wf.readframes(wf.getnframes())
                samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32767.0
                chunk_size = int(sr_rate * 0.1)
                idx = 0
                with sd.OutputStream(samplerate=sr_rate, channels=1, dtype="float32") as out:
                    while not self.monitor_stop_event.is_set() and idx < len(samples):
                        if self.recording and not self.paused and self.monitor_enabled.get():
                            piece = samples[idx:idx + chunk_size].reshape(-1, 1)
                            out.write(piece)
                            idx += chunk_size
                        else:
                            time.sleep(0.05)
            except Exception:
                pass

        self.monitor_thread = threading.Thread(target=monitor_worker, daemon=True)
        self.monitor_thread.start()

    def _stop_audio_monitor(self):
        self.monitor_stop_event.set()
        if self.monitor_thread and self.monitor_thread.is_alive():
            self.monitor_thread.join(timeout=0.5)
        self.monitor_thread = None

    def start_recording(self):
        self.stop_clip_preview()
        if not self.cap or not self.cap.isOpened():
            messagebox.showerror("Camera unavailable", "A working camera is required.")
            return
        if self.recording:
            return
        if not shutil.which("ffmpeg"):
            messagebox.showerror("FFmpeg required",
                "FFmpeg was not found. Install FFmpeg and make sure the 'ffmpeg' command "
                "is available in Terminal before recording/exporting.")
            return

        self.caption_text = ""
        self.post_caption_var.set("")
        self.caption_status.config(text="Listening...")
        while not self.caption_queue.empty():
            try:
                self.caption_queue.get_nowait()
            except queue.Empty:
                break

        ok, frame = self.cap.read()
        if not ok:
            messagebox.showerror("Camera error", "Could not read from the camera.")
            return
        h, w = frame.shape[:2]
        self.video_writer = cv2.VideoWriter(
            self.video_path, cv2.VideoWriter_fourcc(*"mp4v"), FPS, (w, h)
        )
        if not self.video_writer.isOpened():
            messagebox.showerror("Recording error", "Could not create the video file.")
            return

        dev_idx = self._get_selected_input_device_index()
        self.audio_chunks = []
        try:
            self.audio_stream = sd.InputStream(
                device=dev_idx,
                samplerate=AUDIO_RATE,
                channels=AUDIO_CHANNELS,
                dtype="float32",
                callback=self._audio_callback
            )
            self.audio_stream.start()
            self.mic_level_label.config(
                text=f"Mic active ({self.selected_input_device.get()})", fg="#70d6a0"
            )
        except Exception as exc:
            self.video_writer.release()
            self.video_writer = None
            self.mic_level_label.config(text=f"Mic error: {exc}", fg="#ff7b85")
            messagebox.showerror("Microphone error", str(exc))
            return

        self.recording = True
        self.paused = False
        self.record_start = time.perf_counter()
        self.record_frame_index = 0
        self.paused_total = 0
        self.pause_started = None
        self.record_button.config(state="disabled")
        self.pause_button.config(state="normal", text="Ⅱ  PAUSE")
        self.stop_button.config(state="normal")
        self.status_label.config(text="● RECORDING", fg="#ff6977")

        self._start_audio_monitor()
        threading.Thread(target=self._caption_worker, daemon=True).start()

    def toggle_pause(self):
        if not self.recording:
            return
        if not self.paused:
            self.paused = True
            self.pause_started = time.perf_counter()
            self.pause_button.config(text="▶  RESUME")
            self.status_label.config(text="● PAUSED", fg="#f4c46b")
        else:
            self.paused_total += time.perf_counter() - self.pause_started
            self.pause_started = None
            self.paused = False
            self.pause_button.config(text="Ⅱ  PAUSE")
            self.status_label.config(text="● RECORDING", fg="#ff6977")

    def stop_recording(self):
        if not self.recording:
            return
        self.recording = False
        self.paused = False
        self._stop_audio_monitor()
        if self.audio_stream:
            try:
                self.audio_stream.stop()
                self.audio_stream.close()
            except Exception:
                pass
            self.audio_stream = None
        if self.video_writer:
            self.video_writer.release()
            self.video_writer = None
        self._save_microphone_audio()

        self.recorded_duration = round(self.record_frame_index / FPS, 2)
        self.trim_start.set(0.0)
        self.trim_start_scale.config(to=max(0.1, self.recorded_duration))
        self.trim_end.set(self.recorded_duration)
        self.trim_end_scale.config(to=max(0.1, self.recorded_duration))
        self.sync_post_from_live()
        self.post_info_label.config(
            text=f"Clip length: {self.recorded_duration:.1f}s. Manually adjust trim, zoom, filters & captions."
        )

        self.record_button.config(state="normal")
        self.pause_button.config(state="disabled", text="Ⅱ  PAUSE")
        self.stop_button.config(state="disabled")
        self.status_label.config(text="● RECORDING SAVED", fg="#70d6a0")
        self.caption_status.config(
            text=self.caption_text if self.caption_text else "Recording stopped. Ready to edit or export."
        )
        messagebox.showinfo(
            "Recording saved",
            "Your recording is ready in POST-EDIT and EXPORT."
        )

    def _save_microphone_audio(self):
        with self.audio_lock:
            chunks = list(self.audio_chunks)
        if not chunks:
            audio = np.zeros((1, AUDIO_CHANNELS), dtype=np.float32)
            self.mic_level_label.config(
                text="Warning: No mic samples captured. Check input device.", fg="#f4c46b"
            )
        else:
            audio = np.concatenate(chunks, axis=0)
            peak = float(np.max(np.abs(audio)))
            self.mic_level_label.config(
                text=f"Mic captured ({len(audio)/AUDIO_RATE:.1f}s, peak {peak:.2f})",
                fg="#70d6a0" if peak > 0.005 else "#f4c46b"
            )
        audio = np.clip(audio, -1, 1)
        pcm = (audio * 32767).astype(np.int16)
        with wave.open(self.audio_path, "wb") as wf:
            wf.setnchannels(AUDIO_CHANNELS)
            wf.setsampwidth(2)
            wf.setframerate(AUDIO_RATE)
            wf.writeframes(pcm.tobytes())

    def _recognize_chunks(self, recognizer, chunks):
        if not chunks:
            return
        audio = np.concatenate(chunks, axis=0).flatten()
        if len(audio) < int(AUDIO_RATE * 0.35):
            return
        pcm = np.clip(audio, -1, 1)
        pcm = (pcm * 32767).astype(np.int16)
        try:
            audio_data = sr.AudioData(pcm.tobytes(), AUDIO_RATE, 2)
            phrase = recognizer.recognize_google(
                audio_data, language=self.caption_language.get()
            )
            if phrase.strip():
                self.caption_queue.put(phrase.strip())
        except sr.UnknownValueError:
            pass
        except Exception as exc:
            self.caption_queue.put(("ERROR", str(exc)))

    def _caption_worker(self):
        recognizer = sr.Recognizer()
        cursor = 0
        while self.recording:
            time.sleep(1.1)
            if not self.recording or self.paused:
                continue
            with self.audio_lock:
                chunks = list(self.audio_chunks)
            if len(chunks) <= cursor:
                continue
            new_chunks = chunks[cursor:]
            cursor = len(chunks)
            threading.Thread(
                target=self._recognize_chunks, args=(recognizer, new_chunks), daemon=True
            ).start()

        with self.audio_lock:
            final_chunks = self.audio_chunks[cursor:]
        if final_chunks:
            self._recognize_chunks(recognizer, final_chunks)

    def _poll_caption_queue(self):
        try:
            while True:
                item = self.caption_queue.get_nowait()
                if isinstance(item, tuple) and item[0] == "ERROR":
                    self.caption_status.config(text="Recognition issue: " + item[1][:100])
                else:
                    self.caption_text = item
                    self.post_caption_var.set(item)
                    self.caption_status.config(text=item)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_caption_queue)

    def _apply_zoom(self, frame, zoom_val):
        zoom = max(1.0, float(zoom_val))
        if zoom <= 1.0:
            return frame
        h, w = frame.shape[:2]
        new_w = max(2, int(w / zoom))
        new_h = max(2, int(h / zoom))
        x1 = (w - new_w) // 2
        y1 = (h - new_h) // 2
        cropped = frame[y1:y1 + new_h, x1:x1 + new_w]
        return cv2.resize(cropped, (w, h), interpolation=cv2.INTER_LINEAR)

    def _apply_filter_params(self, frame, name, brightness_val, contrast_val, zoom_val):
        img = self._apply_zoom(frame, zoom_val).copy()
        if name == "Grayscale":
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            img = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
        elif name == "Sepia":
            matrix = np.array([[0.272, 0.534, 0.131],
                               [0.349, 0.686, 0.168],
                               [0.393, 0.769, 0.189]])
            img = cv2.transform(img, matrix)
            img = np.clip(img, 0, 255).astype(np.uint8)
        elif name == "Vintage":
            img = cv2.convertScaleAbs(img, alpha=0.85, beta=18)
            img[:, :, 0] = np.clip(img[:, :, 0] * 0.82, 0, 255)
            img[:, :, 2] = np.clip(img[:, :, 2] * 1.12, 0, 255)
        elif name == "Cool":
            img[:, :, 0] = np.clip(img[:, :, 0] * 1.18, 0, 255)
            img[:, :, 2] = np.clip(img[:, :, 2] * 0.88, 0, 255)
        elif name == "Warm":
            img[:, :, 2] = np.clip(img[:, :, 2] * 1.18, 0, 255)
            img[:, :, 0] = np.clip(img[:, :, 0] * 0.88, 0, 255)
        elif name == "Invert":
            img = cv2.bitwise_not(img)
        elif name == "Blur":
            img = cv2.GaussianBlur(img, (17, 17), 0)
        img = cv2.convertScaleAbs(img, alpha=contrast_val,
                                  beta=(brightness_val - 1.0) * 100)
        return img

    def _draw_caption_params(self, frame, enabled, text, position, style):
        if not enabled or not text:
            return frame
        h, w = frame.shape[:2]
        size = self.caption_size.get()
        font = cv2.FONT_HERSHEY_SIMPLEX
        max_width = int(w * 0.82)
        words = text.split()
        lines, current = [], ""
        for word in words:
            test = (current + " " + word).strip()
            if cv2.getTextSize(test, font, size / 42, 2)[0][0] <= max_width:
                current = test
            else:
                if current:
                    lines.append(current)
                current = word
        if current:
            lines.append(current)
        lines = lines[-2:]
        scale = size / 42
        line_height = int(size * 1.35)
        block_h = len(lines) * line_height + 18
        widths = [cv2.getTextSize(line, font, scale, 2)[0][0] for line in lines]
        block_w = max(widths, default=0) + 28
        if position == "Above head":
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            faces = self.face_cascade.detectMultiScale(gray, 1.2, 5, minSize=(60, 60))
            if len(faces):
                x, y, fw, fh = max(faces, key=lambda r: r[2] * r[3])
                x0 = max(0, min(w - block_w, x + fw // 2 - block_w // 2))
                y0 = max(0, y - block_h - 12)
            else:
                x0, y0 = (w - block_w) // 2, 20
        elif position == "Top":
            x0, y0 = (w - block_w) // 2, 20
        elif position == "Left side":
            x0, y0 = 12, (h - block_h) // 2
        elif position == "Right side":
            x0, y0 = w - block_w - 12, (h - block_h) // 2
        elif position == "Centre":
            x0, y0 = (w - block_w) // 2, (h - block_h) // 2
        else:
            x0, y0 = (w - block_w) // 2, h - block_h - 24
        x0 = max(0, min(w - block_w, x0))
        y0 = max(0, min(h - block_h, y0))
        color_rgb = tuple(int(self.caption_color[i:i+2], 16) for i in (5, 3, 1))
        if style == "White box":
            cv2.rectangle(frame, (x0, y0), (x0 + block_w, y0 + block_h),
                          (245, 245, 245), -1)
            text_color = (25, 25, 25)
        elif style == "Minimal":
            text_color = color_rgb
        elif style == "Neon":
            text_color = color_rgb
            for i, line in enumerate(lines):
                y = y0 + 12 + (i + 1) * line_height - 5
                cv2.putText(frame, line, (x0 + 14, y), font, scale,
                            color_rgb, 8, cv2.LINE_AA)
        elif style == "Social media":
            cv2.rectangle(frame, (x0, y0), (x0 + block_w, y0 + block_h),
                          (30, 30, 30), -1)
            text_color = color_rgb
        else:
            text_color = color_rgb
        for i, line in enumerate(lines):
            y = y0 + 12 + (i + 1) * line_height - 5
            if style in ("Bold outline", "Social media", "Neon"):
                cv2.putText(frame, line, (x0 + 14, y), font, scale,
                            (0, 0, 0), 5, cv2.LINE_AA)
            cv2.putText(frame, line, (x0 + 14, y), font, scale,
                        text_color, 2, cv2.LINE_AA)
        return frame

    def start_clip_preview(self):
        if self.recording:
            return
        if not os.path.exists(self.video_path):
            messagebox.showwarning("No clip", "Record a video first.")
            return
        self.stop_clip_preview()
        self.playback_cap = cv2.VideoCapture(self.video_path)
        if not self.playback_cap.isOpened():
            messagebox.showerror("Playback error", "Could not open recorded clip.")
            return
        start_sec = min(self.trim_start.get(), self.recorded_duration)
        self.playback_cap.set(cv2.CAP_PROP_POS_FRAMES, int(start_sec * FPS))
        self.playback_running = True
        self._update_orientation_ui()
        self.status_label.config(text="● PREVIEWING CLIP", fg="#8ec5fc")

    def stop_clip_preview(self):
        self.playback_running = False
        if self.playback_cap:
            self.playback_cap.release()
            self.playback_cap = None
        self._update_orientation_ui()
        if not self.recording and self.camera_running:
            self.status_label.config(text="● CAMERA READY", fg="#70d6a0")

    def _update_preview(self):
        if self.playback_running and self.playback_cap and self.playback_cap.isOpened():
            end_sec = max(self.trim_start.get() + 0.1, self.trim_end.get())
            cur_pos_sec = self.playback_cap.get(cv2.CAP_PROP_POS_FRAMES) / FPS
            ok, frame = self.playback_cap.read()
            if not ok or cur_pos_sec >= end_sec:
                self.stop_clip_preview()
            else:
                processed = self._apply_filter_params(
                    frame,
                    self.post_filter_name.get(),
                    self.post_brightness.get(),
                    self.post_contrast.get(),
                    self.post_zoom_level.get()
                )
                processed = self._draw_caption_params(
                    processed,
                    self.post_caption_enabled.get(),
                    self.post_caption_var.get().strip(),
                    self.post_caption_position.get(),
                    self.post_caption_style.get()
                )
                display = cv2.cvtColor(processed, cv2.COLOR_BGR2RGB)
                image = Image.fromarray(display)
                image.thumbnail((780, 640))
                photo = ImageTk.PhotoImage(image=image)
                self.preview.configure(image=photo, text="")
                self.preview.image = photo
        elif self.camera_running and self.cap and self.cap.isOpened():
            ok, frame = self.cap.read()
            if ok:
                frame = cv2.flip(frame, 1)
                processed = self._apply_filter_params(
                    frame,
                    self.filter_name.get(),
                    self.brightness.get(),
                    self.contrast.get(),
                    self.zoom_level.get()
                )
                processed = self._draw_caption_params(
                    processed,
                    self.caption_enabled.get(),
                    self.caption_text,
                    self.caption_position.get(),
                    self.caption_style.get()
                )
                self.current_frame = processed.copy()
                if self.recording and not self.paused and self.video_writer:
                    elapsed = time.perf_counter() - self.record_start - self.paused_total
                    target_frames = int(elapsed * FPS)
                    while self.record_frame_index < target_frames:
                        self.video_writer.write(processed)
                        self.record_frame_index += 1
                display = cv2.cvtColor(processed, cv2.COLOR_BGR2RGB)
                image = Image.fromarray(display)
                image.thumbnail((780, 640))
                photo = ImageTk.PhotoImage(image=image)
                self.preview.configure(image=photo, text="")
                self.preview.image = photo

        if self.recording:
            elapsed = max(0, time.perf_counter() - self.record_start - self.paused_total)
            if self.paused and self.pause_started:
                elapsed -= time.perf_counter() - self.pause_started
            self.timer_label.config(text=time.strftime("%M:%S", time.gmtime(elapsed)))

        self.root.after(int(1000 / FPS), self._update_preview)

    def add_audio_track(self):
        path = filedialog.askopenfilename(
            title="Choose audio file",
            filetypes=[("Audio files", "*.mp3 *.wav *.m4a *.aac *.ogg *.flac"),
                       ("All files", "*.*")]
        )
        if not path:
            return
        item = {"path": path, "volume": tk.DoubleVar(value=0.7),
                "offset": tk.DoubleVar(value=0.0)}
        self.audio_tracks.append(item)
        row = tk.Frame(self.audio_list, bg="#2a303c", padx=7, pady=7)
        row.pack(fill="x", pady=4)
        tk.Label(row, text=os.path.basename(path), bg="#2a303c", fg="white",
                 wraplength=250, justify="left").pack(anchor="w")
        tk.Label(row, text="Volume", bg="#2a303c", fg="#aeb8c9").pack(anchor="w")
        tk.Scale(row, from_=0, to=2, resolution=0.05, variable=item["volume"],
                 orient="horizontal", bg="#2a303c", fg="white",
                 highlightthickness=0, troughcolor="#414b5d").pack(fill="x")
        tk.Label(row, text="Start delay (seconds)", bg="#2a303c",
                 fg="#aeb8c9").pack(anchor="w")
        tk.Scale(row, from_=0, to=120, resolution=0.5, variable=item["offset"],
                 orient="horizontal", bg="#2a303c", fg="white",
                 highlightthickness=0, troughcolor="#414b5d").pack(fill="x")
        tk.Button(row, text="Remove track", command=lambda: self._remove_track(item, row),
                  bg="#713e49", fg="white", relief="flat").pack(anchor="e", pady=(4, 0))
        self.audio_note.config(text=f"{len(self.audio_tracks)} additional audio track(s).")

    def _remove_track(self, item, row):
        if item in self.audio_tracks:
            self.audio_tracks.remove(item)
        row.destroy()
        self.audio_note.config(text=f"{len(self.audio_tracks)} additional audio track(s)."
                                    if self.audio_tracks else "No extra audio tracks added.")

    def _render_post_edited_video(self):
        """Render a temporary video with manual post-edit filter/zoom/caption overrides."""
        if not self.post_edit_enabled.get():
            return self.video_path
        edited_path = os.path.join(self.temp_dir, "post_edited.mp4")
        cap = cv2.VideoCapture(self.video_path)
        if not cap.isOpened():
            return self.video_path
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 1280
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 720
        writer = cv2.VideoWriter(edited_path, cv2.VideoWriter_fourcc(*"mp4v"), FPS, (w, h))
        if not writer.isOpened():
            cap.release()
            return self.video_path

        while True:
            ok, frame = cap.read()
            if not ok:
                break
            processed = self._apply_filter_params(
                frame,
                self.post_filter_name.get(),
                self.post_brightness.get(),
                self.post_contrast.get(),
                self.post_zoom_level.get()
            )
            processed = self._draw_caption_params(
                processed,
                self.post_caption_enabled.get(),
                self.post_caption_var.get().strip(),
                self.post_caption_position.get(),
                self.post_caption_style.get()
            )
            writer.write(processed)

        cap.release()
        writer.release()
        return edited_path if os.path.exists(edited_path) and os.path.getsize(edited_path) > 0 else self.video_path

    def export_video(self):
        if self.recording:
            messagebox.showwarning("Recording in progress", "Stop recording before exporting.")
            return
        self.stop_clip_preview()
        if not os.path.exists(self.video_path) or os.path.getsize(self.video_path) < 1000:
            messagebox.showwarning("No recording", "Record a video first.")
            return
        output = filedialog.asksaveasfilename(
            title="Export video", defaultextension=".mp4",
            filetypes=[("MP4 video", "*.mp4")], initialfile="my_video.mp4"
        )
        if not output:
            return
        self.export_status.config(text="Exporting... please wait.")
        threading.Thread(target=self._export_worker, args=(output,), daemon=True).start()

    def _export_worker(self, output):
        try:
            if not shutil.which("ffmpeg"):
                raise RuntimeError("FFmpeg is not installed or is not on PATH.")
            source_video = self._render_post_edited_video()
            portrait = self.export_orientation.get().startswith("Portrait")
            high = self.export_quality.get().startswith("High")
            width, height = ((1080, 1920) if portrait else (1920, 1080)) if high else (
                (720, 1280) if portrait else (1280, 720)
            )

            trim_args = []
            if self.post_edit_enabled.get() and self.recorded_duration > 0:
                s = max(0.0, float(self.trim_start.get()))
                e = min(self.recorded_duration, float(self.trim_end.get()))
                if e > s:
                    trim_args = ["-ss", f"{s:.2f}", "-to", f"{e:.2f}"]

            video_filter = (
                f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},setsar=1"
            )
            cmd = ["ffmpeg", "-y"] + trim_args + ["-i", source_video] + trim_args + ["-i", self.audio_path]
            inputs = 2
            mix_labels = []
            filters = [
                f"[0:v]{video_filter}[vout]",
                "[1:a]aresample=44100,volume=1.0[a1]"
            ]
            mix_labels.append("[a1]")
            for track in self.audio_tracks:
                cmd += ["-i", track["path"]]
                input_index = inputs
                inputs += 1
                delay = int(track["offset"].get() * 1000)
                volume = track["volume"].get()
                label = f"a{input_index}"
                filters.append(
                    f"[{input_index}:a]aresample=44100,volume={volume},"
                    f"adelay={delay}|{delay}[{label}]"
                )
                mix_labels.append(f"[{label}]")
            filters.append(
                "".join(mix_labels) +
                f"amix=inputs={len(mix_labels)}:duration=longest:dropout_transition=2,"
                "alimiter=limit=0.95[aout]"
            )
            cmd += ["-filter_complex", ";".join(filters),
                    "-map", "[vout]", "-map", "[aout]",
                    "-c:v", "libx264", "-preset", "medium",
                    "-crf", "20" if high else "23",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart", output]
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                raise RuntimeError(result.stderr[-1800:])
            self.root.after(0, lambda: self._export_done(output))
        except Exception as exc:
            error = str(exc)
            self.root.after(0, lambda e=error: self._export_failed(e))

    def _export_done(self, output):
        self.export_status.config(text="Export complete: " + output)
        messagebox.showinfo("Export complete", "Your video has been exported successfully:\n" + output)

    def _export_failed(self, error):
        self.export_status.config(text="Export failed. See error message.")
        messagebox.showerror("Export failed", error)

    def _on_close(self):
        self.stop_clip_preview()
        self._stop_audio_monitor()
        if self.recording:
            if not messagebox.askyesno("Exit", "A recording is in progress. Stop and exit?"):
                return
            self.stop_recording()
        self.camera_running = False
        if self.cap:
            self.cap.release()
        shutil.rmtree(self.temp_dir, ignore_errors=True)
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = VideoStudio(root)
    root.mainloop()