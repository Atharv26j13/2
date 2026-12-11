
from pathlib import Path
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

import numpy as np
import sounddevice as sd
import soundfile as sf
from TTS.api import TTS


# ============================================================
# SETTINGS
# ============================================================

BASE_DIR = Path(__file__).resolve().parent

SAMPLE_RATE = 22050
VOICE_SAMPLE_PATH = BASE_DIR / "user_voice_sample.wav"
OUTPUT_PATH = BASE_DIR / "generated_audiobook.wav"

MODEL_NAME = "tts_models/multilingual/multi-dataset/xtts_v2"

ENROLLMENT_LINES = [
    "The quick brown fox jumps over the lazy dog near the river.",
    "Today is a clear day, and I am testing how my voice sounds when spoken back.",
    "Please speak naturally at a steady pace with a quiet background.",
]

tts = None
last_audio = None
busy = False


# ============================================================
# APPLICATION
# ============================================================

root = tk.Tk()
root.title("Audiobook Studio")
root.geometry("950x720")
root.minsize(750, 600)
root.configure(bg="#151515")

BG = "#151515"
PANEL = "#202020"
FIELD = "#292929"
ACCENT = "#8b5cf6"
WHITE = "#f5f5f5"
MUTED = "#aaaaaa"
GREEN = "#4ade80"


# ============================================================
# STYLING
# ============================================================

style = ttk.Style()
style.theme_use("clam")

style.configure(
    "TProgressbar",
    troughcolor="#333333",
    background=ACCENT,
    bordercolor="#333333",
    lightcolor=ACCENT,
    darkcolor=ACCENT
)


def make_button(parent, text, command, color=ACCENT):
    return tk.Button(
        parent,
        text=text,
        command=command,
        bg=color,
        fg="white",
        activebackground="#7040cc",
        activeforeground="white",
        font=("Arial", 11, "bold"),
        relief="flat",
        bd=0,
        padx=18,
        pady=11,
        cursor="hand2"
    )


def set_status(text, color=MUTED):
    root.after(
        0,
        lambda: status_label.config(text=text, fg=color)
    )


def set_busy(value):
    global busy
    busy = value

    def update():
        state = "disabled" if value else "normal"

        generate_button.config(state=state)
        record_button.config(state=state)
        play_button.config(
            state="normal" if not value and last_audio and Path(last_audio).exists()
            else "disabled"
        )
        save_button.config(
            state="normal" if not value and last_audio and Path(last_audio).exists()
            else "disabled"
        )

    root.after(0, update)


# ============================================================
# MODEL LOADING
# ============================================================

def load_model():
    global tts

    try:
        set_status("Loading XTTS voice cloning model...", ACCENT)

        model = TTS(MODEL_NAME)

        # Use CPU on this Mac setup for compatibility.
        # XTTS CUDA acceleration is used only when available.
        try:
            import torch

            if torch.cuda.is_available():
                model.to("cuda")
                set_status("Model loaded using CUDA.", GREEN)
            else:
                set_status("Model loaded using CPU.", GREEN)

        except Exception:
            set_status("Model loaded using CPU.", GREEN)

        tts = model

        root.after(
            0,
            lambda: model_status.config(
                text="● Voice model ready",
                fg=GREEN
            )
        )

        set_busy(False)

    except Exception as e:
        set_status("Could not load the voice model.", "#ff6666")

        root.after(
            0,
            lambda: messagebox.showerror(
                "Model Error",
                str(e)
            )
        )


# ============================================================
# VOICE RECORDING
# ============================================================

def record_sample():
    global last_audio

    if busy:
        return

    if not messagebox.askyesno(
        "Record your voice",
        "This will replace your existing voice sample.\n\n"
        "Would you like to continue?"
    ):
        return

    def recording_worker():
        global last_audio

        set_busy(True)

        try:
            clips = []
            silence = np.zeros(
                int(0.5 * SAMPLE_RATE),
                dtype=np.float32
            )

            for i, line in enumerate(ENROLLMENT_LINES):

                event = threading.Event()
                result = {"confirmed": False}

                def ask_recording_prompt(line=line, i=i):
                    result["confirmed"] = messagebox.askokcancel(
                        f"Recording {i + 1} of 3",
                        f"Read this sentence aloud:\n\n"
                        f'"{line}"\n\n'
                        f"Press OK when you are ready to record."
                    )
                    event.set()

                root.after(0, ask_recording_prompt)
                event.wait()

                if not result["confirmed"]:
                    set_status("Recording cancelled.")
                    set_busy(False)
                    return

                set_status(
                    f"Recording sentence {i + 1} of 3... Speak now!",
                    ACCENT
                )

                audio = sd.rec(
                    int(6 * SAMPLE_RATE),
                    samplerate=SAMPLE_RATE,
                    channels=1,
                    dtype="float32"
                )

                sd.wait()

                clips.append(np.squeeze(audio))
                clips.append(silence)

            combined = np.concatenate(clips)

            peak = np.max(np.abs(combined))

            if peak > 0:
                combined = combined / peak * 0.9

            sf.write(
                VOICE_SAMPLE_PATH,
                combined,
                SAMPLE_RATE
            )

            set_status("New voice sample saved!", GREEN)

            root.after(
                0,
                lambda: messagebox.showinfo(
                    "Success",
                    "Your new voice sample has been saved."
                )
            )

        except Exception as e:
            set_status("Recording failed.", "#ff6666")

            root.after(
                0,
                lambda: messagebox.showerror(
                    "Recording Error",
                    str(e)
                )
            )

        finally:
            set_busy(False)

    threading.Thread(
        target=recording_worker,
        daemon=True
    ).start()


# ============================================================
# SPEECH GENERATION
# ============================================================

def generate_audio():
    global last_audio

    if busy:
        return

    if tts is None:
        messagebox.showwarning(
            "Please wait",
            "The voice model is still loading."
        )
        return

    if not VOICE_SAMPLE_PATH.exists():
        messagebox.showerror(
            "Missing voice sample",
            "Please record your voice first."
        )
        return

    text = text_editor.get("1.0", "end").strip()

    if not text:
        messagebox.showwarning(
            "Empty text",
            "Please enter something to read."
        )
        return

    output = filedialog.asksaveasfilename(
        title="Save audiobook audio",
        initialdir=str(BASE_DIR),
        initialfile="generated_audiobook.wav",
        defaultextension=".wav",
        filetypes=[
            ("WAV audio", "*.wav")
        ]
    )

    if not output:
        return

    def generation_worker():
        global last_audio

        set_busy(True)

        try:
            set_status(
                "Generating speech in your cloned voice...",
                ACCENT
            )

            progress_start()

            tts.tts_to_file(
                text=text,
                speaker_wav=str(VOICE_SAMPLE_PATH),
                language="en",
                file_path=output
            )

            last_audio = output

            set_status(
                "Speech generated successfully!",
                GREEN
            )

            root.after(
                0,
                lambda: messagebox.showinfo(
                    "Generation complete",
                    f"Your audio has been saved to:\n\n{output}"
                )
            )

            # Automatically play the generated speech
            set_status("Playing your audiobook...", GREEN)

            data, sr = sf.read(
                output,
                dtype="float32"
            )

            sd.play(data, sr)
            sd.wait()

            set_status("Ready to generate more speech.", GREEN)

        except Exception as e:
            set_status("Speech generation failed.", "#ff6666")

            root.after(
                0,
                lambda: messagebox.showerror(
                    "Generation Error",
                    str(e)
                )
            )

        finally:
            progress_stop()
            set_busy(False)

    threading.Thread(
        target=generation_worker,
        daemon=True
    ).start()


# ============================================================
# AUDIO PLAYBACK
# ============================================================

def play_audio():
    if not last_audio or not Path(last_audio).exists():
        return

    def playback_worker():
        try:
            set_status("Playing audio...", GREEN)

            data, sr = sf.read(
                last_audio,
                dtype="float32"
            )

            sd.play(data, sr)
            sd.wait()

            set_status("Playback finished.", GREEN)

        except Exception as e:
            set_status("Playback failed.", "#ff6666")

            root.after(
                0,
                lambda: messagebox.showerror(
                    "Playback Error",
                    str(e)
                )
            )

    threading.Thread(
        target=playback_worker,
        daemon=True
    ).start()


def save_audio():
    if not last_audio or not Path(last_audio).exists():
        return

    destination = filedialog.asksaveasfilename(
        title="Save a copy",
        defaultextension=".wav",
        filetypes=[("WAV audio", "*.wav")]
    )

    if destination:
        import shutil

        shutil.copy2(last_audio, destination)

        messagebox.showinfo(
            "Saved",
            f"Audio copied to:\n{destination}"
        )


# ============================================================
# PROGRESS INDICATOR
# ============================================================

progress_running = False


def progress_start():
    global progress_running
    progress_running = True

    def animate():
        if progress_running:
            progress_bar.step(2)
            root.after(50, animate)

    root.after(50, animate)


def progress_stop():
    global progress_running
    progress_running = False

    root.after(
        0,
        lambda: progress_bar.stop()
    )


# ============================================================
# INTERFACE
# ============================================================

header = tk.Frame(root, bg=BG)
header.pack(fill="x", padx=30, pady=(25, 12))

tk.Label(
    header,
    text="AUDIOBOOK STUDIO",
    font=("Arial", 25, "bold"),
    bg=BG,
    fg=WHITE
).pack(anchor="w")

tk.Label(
    header,
    text="Turn your words into speech using your own voice.",
    font=("Arial", 11),
    bg=BG,
    fg=MUTED
).pack(anchor="w", pady=(5, 0))


# Voice panel

voice_panel = tk.Frame(
    root,
    bg=PANEL,
    padx=20,
    pady=16
)

voice_panel.pack(
    fill="x",
    padx=30,
    pady=12
)

tk.Label(
    voice_panel,
    text="YOUR VOICE",
    font=("Arial", 12, "bold"),
    bg=PANEL,
    fg=WHITE
).pack(anchor="w")

model_status = tk.Label(
    voice_panel,
    text="● Loading voice model...",
    font=("Arial", 10),
    bg=PANEL,
    fg=ACCENT
)

model_status.pack(anchor="w", pady=8)

voice_controls = tk.Frame(
    voice_panel,
    bg=PANEL
)

voice_controls.pack(fill="x")

record_button = make_button(
    voice_controls,
    "Record new voice",
    record_sample,
    "#444444"
)

record_button.pack(side="left")

tk.Label(
    voice_controls,
    text="Existing voice samples are preserved unless you choose to replace them.",
    bg=PANEL,
    fg=MUTED,
    font=("Arial", 9)
).pack(side="left", padx=15)


# Text editor panel

editor_panel = tk.Frame(
    root,
    bg=PANEL,
    padx=20,
    pady=18
)

editor_panel.pack(
    fill="both",
    expand=True,
    padx=30,
    pady=12
)

tk.Label(
    editor_panel,
    text="YOUR SCRIPT",
    font=("Arial", 12, "bold"),
    bg=PANEL,
    fg=WHITE
).pack(anchor="w")

tk.Label(
    editor_panel,
    text="Enter the text you want your cloned voice to read.",
    font=("Arial", 10),
    bg=PANEL,
    fg=MUTED
).pack(anchor="w", pady=(5, 12))

text_frame = tk.Frame(
    editor_panel,
    bg=FIELD
)

text_frame.pack(
    fill="both",
    expand=True
)

scrollbar = tk.Scrollbar(text_frame)
scrollbar.pack(side="right", fill="y")

text_editor = tk.Text(
    text_frame,
    bg=FIELD,
    fg=WHITE,
    insertbackground=WHITE,
    selectbackground=ACCENT,
    font=("Arial", 13),
    wrap="word",
    relief="flat",
    padx=15,
    pady=15,
    undo=True,
    yscrollcommand=scrollbar.set
)

text_editor.pack(
    side="left",
    fill="both",
    expand=True
)

scrollbar.config(
    command=text_editor.yview
)

text_editor.insert(
    "1.0",
    "Hello my friends! How are you?\n\n"
    "Welcome to my audiobook. Today, "
    "I am going to read something interesting."
)


# Language and accent information

info_panel = tk.Frame(
    root,
    bg=BG
)

info_panel.pack(
    fill="x",
    padx=30,
    pady=(3, 8)
)

tk.Label(
    info_panel,
    text="Language: English",
    bg=BG,
    fg=WHITE,
    font=("Arial", 10, "bold")
).pack(side="left")

tk.Label(
    info_panel,
    text="Accent: Guided by your recorded voice",
    bg=BG,
    fg=MUTED,
    font=("Arial", 10)
).pack(side="right")


# Generate controls

controls = tk.Frame(
    root,
    bg=BG
)

controls.pack(
    fill="x",
    padx=30,
    pady=12
)

generate_button = make_button(
    controls,
    "Generate audiobook",
    generate_audio
)

generate_button.pack(side="left")

play_button = make_button(
    controls,
    "▶ Play",
    play_audio,
    "#333333"
)

play_button.pack(side="left", padx=10)
play_button.config(state="disabled")

save_button = make_button(
    controls,
    "Save a copy",
    save_audio,
    "#333333"
)

save_button.pack(side="left")
save_button.config(state="disabled")


# Progress bar

progress_bar = ttk.Progressbar(
    root,
    mode="indeterminate",
    style="TProgressbar"
)

progress_bar.pack(
    fill="x",
    padx=30,
    pady=(8, 5)
)


# Status bar

status_label = tk.Label(
    root,
    text="Starting audiobook studio...",
    bg=BG,
    fg=MUTED,
    font=("Arial", 10)
)

status_label.pack(
    anchor="w",
    padx=30,
    pady=(5, 18)
)


# ============================================================
# START APPLICATION
# ============================================================

def on_close():
    if busy:
        if not messagebox.askyesno(
            "Exit",
            "A task is currently running. Exit anyway?"
        ):
            return

    try:
        sd.stop()
    except Exception:
        pass

    root.destroy()


root.protocol("WM_DELETE_WINDOW", on_close)

# Load model without freezing the interface
generate_button.config(state="disabled")
record_button.config(state="disabled")

threading.Thread(
    target=load_model,
    daemon=True
).start()

root.mainloop()
