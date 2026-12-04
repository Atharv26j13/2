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
        self.root.geometry("1050x760")
        self.root.minsize(850, 620)

        self.tracks = []
        self.lock = threading.RLock()
        self.stream = None
        self.playing = False
        self.recording = False
        self.recording_thread = None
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

        style.configure("Title.TLabel", font=("Helvetica", 21, "bold"))
        style.configure("Section.TLabel", font=("Helvetica", 12, "bold"))
        style.configure("Track.TFrame", padding=8)
        style.configure("Action.TButton", padding=7)

        main = ttk.Frame(self.root, padding=16)
        main.pack(fill="both", expand=True)

        header = ttk.Frame(main)
        header.pack(fill="x", pady=(0, 12))
        ttk.Label(header, text="MINI DJ STUDIO", style="Title.TLabel").pack(side="left")
        self.status_label = ttk.Label(header, text="Ready", foreground="#16834a")
        self.status_label.pack(side="right", anchor="s")

        # Transport
        transport = ttk.LabelFrame(main, text="Playback", padding=10)
        transport.pack(fill="x", pady=(0, 10))

        transport_buttons = ttk.Frame(transport)
        transport_buttons.pack(side="left")
        ttk.Button(transport_buttons, text="▶ Play", style="Action.TButton",
                   command=self.play).pack(side="left", padx=(0, 5))
        ttk.Button(transport_buttons, text="Ⅱ Pause",
                   command=self.pause).pack(side="left", padx=5)
        ttk.Button(transport_buttons, text="■ Stop",
                   command=self.stop).pack(side="left", padx=5)
        ttk.Button(transport_buttons, text="↺ Reset positions",
                   command=self.reset_positions).pack(side="left", padx=5)

        tempo_frame = ttk.Frame(transport)
        tempo_frame.pack(side="right", fill="x", expand=True, padx=(20, 0))
        self.bpm_label = ttk.Label(tempo_frame, text="Tempo: 120 BPM")
        self.bpm_label.pack(anchor="e")
        self.bpm_var = tk.DoubleVar(value=BASE_BPM)
        self.bpm_scale = ttk.Scale(
            tempo_frame, from_=60, to=180, variable=self.bpm_var,
            command=self.change_tempo
        )
        self.bpm_scale.pack(fill="x", pady=(5, 0))
        ttk.Label(tempo_frame, text="60 BPM                                  180 BPM").pack(fill="x")

        # Recording
        recording = ttk.LabelFrame(main, text="Voice recorder", padding=10)
        recording.pack(fill="x", pady=(0, 10))

        record_top = ttk.Frame(recording)
        record_top.pack(fill="x")
        ttk.Label(record_top, text="Recording length (seconds):").pack(side="left")
        self.record_length_var = tk.StringVar(value="8")
        ttk.Entry(record_top, textvariable=self.record_length_var, width=8).pack(
            side="left", padx=(7, 15)
        )
        ttk.Label(record_top, text="Target voice length (seconds):").pack(side="left")
        self.target_length_var = tk.StringVar(value="8")
        ttk.Entry(record_top, textvariable=self.target_length_var, width=8).pack(
            side="left", padx=7
        )
        ttk.Button(record_top, text="● Record voice", style="Action.TButton",
                   command=self.start_recording).pack(side="right")

        record_bottom = ttk.Frame(recording)
        record_bottom.pack(fill="x", pady=(7, 0))
        ttk.Label(
            record_bottom,
            text="The recording is automatically stretched or shortened to the target length.",
            foreground="#666666"
        ).pack(side="left")
        self.record_label = ttk.Label(record_bottom, text="")
        self.record_label.pack(side="right")

        # Track controls
        track_header = ttk.Frame(main)
        track_header.pack(fill="x", pady=(2, 6))
        ttk.Label(track_header, text="Audio tracks", style="Section.TLabel").pack(side="left")
        ttk.Button(track_header, text="+ Import audio tracks",
                   command=self.import_tracks).pack(side="right")
        ttk.Button(track_header, text="Fit selected voice to target",
                   command=self.fit_selected_voice).pack(side="right", padx=7)
        ttk.Button(track_header, text="Remove selected",
                   command=self.remove_selected).pack(side="right", padx=7)

        list_container = ttk.Frame(main)
        list_container.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(list_container, highlightthickness=0)
        scrollbar = ttk.Scrollbar(list_container, orient="vertical",
                                  command=self.canvas.yview)
        self.track_area = ttk.Frame(self.canvas)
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
        self.canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        # Export
        footer = ttk.Frame(main)
        footer.pack(fill="x", pady=(10, 0))
        ttk.Label(
            footer,
            text="Tracks loop continuously by default. Untick Loop if you want a track to play once.",
            foreground="#666666"
        ).pack(side="left")
        ttk.Button(footer, text="Export mix as WAV",
                   style="Action.TButton", command=self.export_mix).pack(side="right")

    def _refresh_status(self):
        if self.recording:
            status = "Recording..."
        elif self.playing:
            status = "Playing"
        else:
            status = "Ready"
        self.status_label.config(text=status)
        self.root.after(300, self._refresh_status)

    def _add_track(self, track):
        with self.lock:
            self.tracks.append(track)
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
        if self.recording:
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

        self.recording = True
        self.record_label.config(text="Recording — please speak...")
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
        name = f"Voice recording {len(self.tracks) + 1}"
        self._add_track(AudioTrack(name, audio, is_voice=True))
        self.record_label.config(
            text=f"Added voice track ({len(audio) / SAMPLE_RATE:.2f} seconds)."
        )

    def _recording_failed(self, error):
        self.recording = False
        self.record_label.config(text="Recording failed.")
        messagebox.showerror("Recording error", error)

    def _render_tracks(self):
        for child in self.track_area.winfo_children():
            child.destroy()

        if not self.tracks:
            ttk.Label(
                self.track_area,
                text="No tracks yet. Import audio or record your voice to get started.",
                foreground="#777777",
                padding=20
            ).pack(anchor="center")
            return

        for index, track in enumerate(self.tracks):
            row = ttk.Frame(self.track_area, style="Track.TFrame", relief="groove")
            row.pack(fill="x", pady=4, padx=2)

            enabled_var = tk.BooleanVar(value=track.enabled)
            volume_var = tk.DoubleVar(value=track.volume)
            loop_var = tk.BooleanVar(value=track.loop)

            check = ttk.Checkbutton(
                row, variable=enabled_var,
                command=lambda i=index, v=enabled_var: self.set_enabled(i, v.get())
            )
            check.pack(side="left", padx=(3, 8))

            title_frame = ttk.Frame(row)
            title_frame.pack(side="left", fill="x", expand=True)
            name = track.name + ("  • VOICE" if track.is_voice else "")
            ttk.Label(title_frame, text=name).pack(anchor="w")
            duration = len(track.audio) / SAMPLE_RATE
            ttk.Label(
                title_frame,
                text=f"{duration:.2f} sec",
                foreground="#777777"
            ).pack(anchor="w")

            ttk.Checkbutton(
                row, text="Loop", variable=loop_var,
                command=lambda i=index, v=loop_var: self.set_loop(i, v.get())
            ).pack(side="left", padx=8)

            ttk.Label(row, text="Volume").pack(side="left", padx=(8, 3))
            volume = ttk.Scale(
                row, from_=0, to=1.5, variable=volume_var,
                command=lambda value, i=index: self.set_volume(i, float(value))
            )
            volume.pack(side="left", fill="x", expand=True, padx=(0, 8))

            ttk.Button(
                row, text="Select",
                command=lambda i=index: self.select_track(i)
            ).pack(side="right", padx=5)

    def set_enabled(self, index, value):
        with self.lock:
            if index < len(self.tracks):
                self.tracks[index].enabled = value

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

    def remove_selected(self):
        if self.selected_index is None or self.selected_index >= len(self.tracks):
            messagebox.showinfo("Select a track", "Select a track first.")
            return
        with self.lock:
            del self.tracks[self.selected_index]
        self.selected_index = None
        self._render_tracks()

    def fit_selected_voice(self):
        if self.selected_index is None or self.selected_index >= len(self.tracks):
            messagebox.showinfo("Select a voice track", "Select a voice track first.")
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
        self.bpm_label.config(text=f"Tempo: {self.bpm:.0f} BPM")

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
        if self.recording:
            messagebox.showinfo("Recording", "Wait for the voice recording to finish.")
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
                # Determine the total render length. Non-looping tracks finish naturally;
                # looping tracks repeat until the longest non-looping track finishes.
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
