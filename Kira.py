import json
import math
import os
import queue
import re
import ssl
import subprocess
import sys
import threading
import tkinter as tk
import urllib.parse
import urllib.request
import webbrowser

import certifi
from google import genai
from google.genai import types
import speech_recognition as sr

MODEL_NAME = "gemini-3.5-flash-lite"


class KiraAssistant:

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("KIRA // Voice Assistant")
        self.root.geometry("460x620")
        self.root.minsize(400, 540)
        self.root.configure(bg="#0B0C10")

        self.bg_dark = "#0B0C10"
        self.bg_card = "#14161F"
        self.bg_input = "#1C1F2B"
        self.crimson = "#E11D48"
        self.crimson_soft = "#4C0519"
        self.text_main = "#F3F4F6"
        self.text_muted = "#9CA3AF"
        self.border_subtle = "#262A38"

        self.ui_queue = queue.Queue()
        self.is_listening = False
        self.is_busy = False
        self.pulse_angle = 0.0
        self.chat_history = []
        self.request_id = 0
        self.tts_proc = None
        self.voice_name = self._detect_best_macos_voice()
        env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
        if os.path.exists(env_path):
            with open(env_path) as f:
                for line in f:
                    if line.strip().startswith("GEMINI_API_KEY="):
                        os.environ["GEMINI_API_KEY"] = line.strip().split("=", 1)[1].strip("\"'")
        api_key = os.environ.get("GEMINI_API_KEY")
        self.client = (
            genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(timeout=15000),
            )
            if api_key
            else None
        )

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<KeyPress>", self._on_key_press)
        self._animate_ring()
        self._poll_ui_queue()

        if not self.client:
            self._append_message(
                "System",
                "GEMINI_API_KEY is not set. Set it in your environment to enable AI replies.",
            )

    def _detect_best_macos_voice(self) -> str:
        if sys.platform != "darwin":
            return ""
        try:
            out = subprocess.check_output(["say", "-v", "?"], text=True, timeout=2)
            preferred = [
                "Zoe (Enhanced)",
                "Ava (Enhanced)",
                "Allison (Enhanced)",
                "Samantha (Enhanced)",
                "Daniel (Enhanced)",
                "Zoe",
                "Ava",
                "Allison",
                "Daniel",
                "Samantha",
            ]
            for name in preferred:
                for line in out.splitlines():
                    if line.startswith(name):
                        return name
        except Exception:
            pass
        return "Samantha"

    def _build_ui(self):
        top_bar = tk.Frame(self.root, bg=self.bg_dark, padx=20, pady=14)
        top_bar.pack(fill=tk.X)

        title_frame = tk.Frame(top_bar, bg=self.bg_dark)
        title_frame.pack(side=tk.LEFT)

        tk.Label(
            title_frame,
            text="KIRA",
            font=("Helvetica", 20, "bold"),
            fg=self.text_main,
            bg=self.bg_dark,
        ).pack(anchor="w")

        self.status_var = tk.StringVar(value="Ready · Press K anytime to speak")
        tk.Label(
            title_frame,
            textvariable=self.status_var,
            font=("Helvetica", 11),
            fg=self.crimson,
            bg=self.bg_dark,
        ).pack(anchor="w")

        btn_group = tk.Frame(top_bar, bg=self.bg_dark)
        btn_group.pack(side=tk.RIGHT)

        self.mic_btn = tk.Button(
            btn_group,
            text="🎙 Listen (K)",
            font=("Helvetica", 11, "bold"),
            fg=self.text_main,
            bg=self.crimson,
            activebackground="#BE123C",
            activeforeground=self.text_main,
            relief=tk.FLAT,
            bd=0,
            padx=12,
            pady=6,
            cursor="hand2",
            command=self.trigger_voice_session,
        )
        self.mic_btn.pack(side=tk.LEFT, padx=(0, 8))

        iphone_btn = tk.Button(
            btn_group,
            text="iPhone",
            font=("Helvetica", 11),
            fg=self.text_main,
            bg=self.bg_card,
            activebackground=self.border_subtle,
            activeforeground=self.text_main,
            relief=tk.FLAT,
            bd=0,
            padx=10,
            pady=6,
            cursor="hand2",
            command=self.open_iphone_modal,
        )
        iphone_btn.pack(side=tk.LEFT)

        self.canvas = tk.Canvas(
            self.root,
            width=140,
            height=140,
            bg=self.bg_dark,
            highlightthickness=0,
        )
        self.canvas.pack(pady=(4, 10))
        self.canvas.bind("<Button-1>", lambda _e: self.trigger_voice_session())

        log_container = tk.Frame(
            self.root,
            bg=self.bg_card,
            highlightbackground=self.border_subtle,
            highlightthickness=1,
        )
        log_container.pack(fill=tk.BOTH, expand=True, padx=20, pady=(0, 12))

        self.log_text = tk.Text(
            log_container,
            bg=self.bg_card,
            fg=self.text_main,
            font=("Helvetica", 12),
            relief=tk.FLAT,
            wrap=tk.WORD,
            padx=14,
            pady=12,
            state=tk.DISABLED,
            cursor="arrow",
        )
        scrollbar = tk.Scrollbar(
            log_container, command=self.log_text.yview, bg=self.bg_card
        )
        self.log_text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.log_text.tag_configure(
            "You", foreground="#93C5FD", font=("Helvetica", 12, "bold")
        )
        self.log_text.tag_configure(
            "Kira", foreground=self.crimson, font=("Helvetica", 12, "bold")
        )
        self.log_text.tag_configure(
            "System", foreground=self.text_muted, font=("Helvetica", 11, "italic")
        )

        input_bar = tk.Frame(self.root, bg=self.bg_dark, padx=20, pady=8)
        input_bar.pack(fill=tk.X, pady=(0, 14))

        self.entry = tk.Entry(
            input_bar,
            bg=self.bg_input,
            fg=self.text_main,
            insertbackground=self.crimson,
            font=("Helvetica", 12),
            relief=tk.FLAT,
        )
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=9, padx=(0, 8))
        self.entry.bind("<Return>", self._on_text_submit)
        self.entry.insert(0, "Ask Kira or press K to speak...")
        self.entry.bind("<FocusIn>", self._clear_placeholder)

        send_btn = tk.Button(
            input_bar,
            text="Send",
            font=("Helvetica", 11, "bold"),
            fg=self.text_main,
            bg=self.bg_card,
            activebackground=self.border_subtle,
            activeforeground=self.text_main,
            relief=tk.FLAT,
            padx=14,
            pady=8,
            cursor="hand2",
            command=self._on_text_submit,
        )
        send_btn.pack(side=tk.RIGHT)

    def _clear_placeholder(self, _event):
        if self.entry.get().startswith("Ask Kira or press"):
            self.entry.delete(0, tk.END)

    def _on_key_press(self, event):
        if event.widget == self.entry:
            return
        if event.char and event.char.lower() == "k":
            self.trigger_voice_session()

    def _animate_ring(self):
        self.canvas.delete("all")
        cx, cy = 70, 70
        base_r = 42 if not self.is_listening else 48
        pulse = math.sin(self.pulse_angle) * (7 if self.is_listening else 2.5)
        ring_color = self.crimson if (self.is_listening or self.is_busy) else "#374151"

        self.canvas.create_oval(
            cx - base_r - pulse,
            cy - base_r - pulse,
            cx + base_r + pulse,
            cy + base_r + pulse,
            outline=self.crimson_soft if self.is_listening else "#1F2937",
            width=2,
        )
        self.canvas.create_oval(
            cx - base_r,
            cy - base_r,
            cx + base_r,
            cy + base_r,
            outline=ring_color,
            width=3,
        )
        self.canvas.create_text(
            cx,
            cy,
            text="K",
            fill=self.text_main,
            font=("Helvetica", 24, "bold"),
        )
        self.pulse_angle += 0.14 if self.is_listening else 0.05
        self.root.after(30, self._animate_ring)

    def _poll_ui_queue(self):
        while not self.ui_queue.empty():
            action, payload = self.ui_queue.get_nowait()
            if action == "message":
                sender, text = payload
                self._append_message(sender, text)
            elif action == "status":
                self.status_var.set(payload)
            elif action == "listening":
                self.is_listening = bool(payload)
            elif action == "busy":
                self.is_busy = bool(payload)
        self.root.after(50, self._poll_ui_queue)

    def _append_message(self, sender: str, text: str):
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, f"{sender}: ", sender)
        self.log_text.insert(tk.END, f"{text}\n\n")
        self.log_text.configure(state=tk.DISABLED)
        self.log_text.see(tk.END)

    def _stop_speaking(self):
        if self.tts_proc and self.tts_proc.poll() is None:
            try:
                self.tts_proc.terminate()
            except Exception:
                pass
        self.tts_proc = None

    def _speak(self, text: str, req_id: int):
        self._stop_speaking()
        clean = re.sub(r"[*_`#>-]", "", text)
        clean = re.sub(r"\s+", " ", clean).strip()[:450]
        if not clean:
            return

        def run_tts():
            if req_id != self.request_id:
                return
            try:
                if sys.platform == "darwin":
                    cmd = ["say", "-r", "178"]
                    if self.voice_name:
                        cmd.extend(["-v", self.voice_name])
                    cmd.append(clean)
                    self.tts_proc = subprocess.Popen(cmd)
                    self.tts_proc.wait()
                else:
                    import pyttsx3

                    engine = pyttsx3.init()
                    engine.setProperty("rate", 178)
                    engine.say(clean)
                    engine.runAndWait()
            except Exception:
                pass

        threading.Thread(target=run_tts, daemon=True).start()

    def open_app(self, app_name: str) -> str:
        app_clean = app_name.strip()
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", "-a", app_clean])
            elif sys.platform == "win32":
                subprocess.Popen(["start", app_clean], shell=True)
            else:
                subprocess.Popen([app_clean.lower()])
            return f"Opened {app_clean}."
        except Exception as exc:
            return f"Could not open {app_clean}: {exc}"

    def search_google(self, query: str) -> str:
        q_clean = query.strip()
        url = f"https://www.google.com/search?q={urllib.parse.quote_plus(q_clean)}"
        webbrowser.open(url)
        return f"Searched Google for '{q_clean}'."

    def _fetch_json(self, url: str) -> dict:
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        with urllib.request.urlopen(url, timeout=6, context=ssl_ctx) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def get_weather(self, city: str = "Bengaluru") -> str:
        city_clean = (city or "Bengaluru").strip()
        try:
            geo_url = (
                "https://geocoding-api.open-meteo.com/v1/search?name="
                + urllib.parse.quote_plus(city_clean)
                + "&count=1"
            )
            geo_data = self._fetch_json(geo_url)
            results = geo_data.get("results") or []
            if not results:
                return f"Could not find location '{city_clean}'."

            lat = results[0]["latitude"]
            lon = results[0]["longitude"]
            resolved_name = results[0].get("name", city_clean)

            wx_url = (
                f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
                "&current=temperature_2m,relative_humidity_2m,wind_speed_10m,weather_code"
            )
            wx_data = self._fetch_json(wx_url)

            current = wx_data.get("current", {})
            temp = current.get("temperature_2m")
            humidity = current.get("relative_humidity_2m")
            wind = current.get("wind_speed_10m")
            return (
                f"Weather in {resolved_name}: {temp}°C, "
                f"humidity {humidity}%, wind {wind} km/h."
            )
        except Exception as exc:
            return f"Weather lookup failed for {city_clean}: {exc}"

    def _trim_history(self):
        while len(self.chat_history) > 12:
            if (
                len(self.chat_history) > 2
                and self.chat_history[1].role == "user"
                and any(p.text for p in (self.chat_history[1].parts or []))
            ):
                self.chat_history.pop(0)
            else:
                break

    def _run_gemini(self, prompt: str) -> str:
        if not self.client:
            return "No Gemini API key configured."

        tools = [
            {
                "function_declarations": [
                    {
                        "name": "open_app",
                        "description": "Opens a desktop application on the user's computer, such as Safari, Spotify, VS Code, or Terminal.",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "app_name": {
                                    "type": "STRING",
                                    "description": "Name of the application to launch.",
                                }
                            },
                            "required": ["app_name"],
                        },
                    },
                    {
                        "name": "search_google",
                        "description": "Opens a Google search for a query in the browser.",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "query": {
                                    "type": "STRING",
                                    "description": "Search terms to look up on Google.",
                                }
                            },
                            "required": ["query"],
                        },
                    },
                    {
                        "name": "get_weather",
                        "description": "Gets current weather for a city.",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "city": {
                                    "type": "STRING",
                                    "description": "City name, e.g. Bengaluru or New York.",
                                }
                            },
                            "required": ["city"],
                        },
                    },
                ]
            }
        ]

        system_instruction = (
            "You are Kira, a natural, warm, conversational voice assistant. "
            "Speak like a real person using natural phrasing and contractions, "
            "avoid markdown formatting or bullet points, and keep answers concise "
            "(1 to 3 sentences). Use get_weather for weather questions, open_app "
            "to open apps, and search_google to open a Google search in the browser."
        )

        fast_config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=tools,
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.MINIMAL
            ),
        )

        turn_history = list(self.chat_history)
        turn_history.append(
            types.Content(role="user", parts=[types.Part.from_text(text=prompt)])
        )

        response = self.client.models.generate_content(
            model=MODEL_NAME,
            contents=turn_history,
            config=fast_config,
        )

        tool_calls = []
        if response.candidates and response.candidates[0].content:
            model_content = response.candidates[0].content
            turn_history.append(model_content)
            for part in model_content.parts or []:
                if part.function_call:
                    tool_calls.append(part.function_call)

        if tool_calls:
            tool_response_parts = []
            for fc in tool_calls:
                args = dict(fc.args) if fc.args else {}
                if fc.name == "open_app":
                    result = self.open_app(args.get("app_name", ""))
                elif fc.name == "search_google":
                    result = self.search_google(args.get("query", ""))
                elif fc.name == "get_weather":
                    result = self.get_weather(args.get("city", "Bengaluru"))
                else:
                    result = f"Unknown tool: {fc.name}"
                tool_response_parts.append(
                    types.Part.from_function_response(
                        name=fc.name, response={"result": result}
                    )
                )

            turn_history.append(
                types.Content(role="user", parts=tool_response_parts)
            )
            followup = self.client.models.generate_content(
                model=MODEL_NAME,
                contents=turn_history,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    thinking_config=types.ThinkingConfig(
                        thinking_level=types.ThinkingLevel.MINIMAL
                    ),
                ),
            )
            if followup.candidates and followup.candidates[0].content:
                turn_history.append(followup.candidates[0].content)
            self.chat_history = turn_history
            self._trim_history()
            return followup.text or "Done."

        self.chat_history = turn_history
        self._trim_history()
        return response.text or "I didn't catch that."

    def trigger_voice_session(self):
        self.request_id += 1
        current_req = self.request_id
        self._stop_speaking()
        self.is_busy = False
        threading.Thread(
            target=self._listen_and_respond, args=(current_req,), daemon=True
        ).start()

    def _listen_and_respond(self, req_id: int):
        if req_id != self.request_id:
            return
        self.ui_queue.put(("listening", True))
        self.ui_queue.put(("status", "Listening... speak now"))
        recognizer = sr.Recognizer()

        try:
            with sr.Microphone() as source:
                recognizer.adjust_for_ambient_noise(source, duration=0.3)
                if req_id != self.request_id:
                    return
                audio = recognizer.listen(source, timeout=5, phrase_time_limit=10)
        except sr.WaitTimeoutError:
            if req_id == self.request_id:
                self.ui_queue.put(("listening", False))
                self.ui_queue.put(("status", "Timed out · Press K anytime"))
            return
        except Exception as exc:
            if req_id == self.request_id:
                self.ui_queue.put(("listening", False))
                self.ui_queue.put(("status", "Microphone unavailable"))
                self.ui_queue.put(
                    ("message", ("System", f"Microphone error: {exc}"))
                )
            return

        if req_id != self.request_id:
            return

        self.ui_queue.put(("listening", False))
        self.ui_queue.put(("status", "Transcribing..."))

        try:
            transcript = recognizer.recognize_google(audio)
        except sr.UnknownValueError:
            if req_id == self.request_id:
                self.ui_queue.put(("status", "Didn't catch that · Press K"))
            return
        except Exception as exc:
            if req_id == self.request_id:
                self.ui_queue.put(("status", "Speech recognition error"))
                self.ui_queue.put(("message", ("System", f"STT error: {exc}")))
            return

        if req_id != self.request_id:
            return

        self._process_query(transcript, req_id)

    def _on_text_submit(self, _event=None):
        text = self.entry.get().strip()
        if not text or text.startswith("Ask Kira or press"):
            return
        self.entry.delete(0, tk.END)

        self.request_id += 1
        current_req = self.request_id
        self._stop_speaking()
        threading.Thread(
            target=self._process_query, args=(text, current_req), daemon=True
        ).start()

    def _process_query(self, query: str, req_id: int):
        if req_id != self.request_id:
            return

        self.ui_queue.put(("busy", True))
        self.ui_queue.put(("status", "Kira is thinking... (press K to cancel)"))
        self.ui_queue.put(("message", ("You", query)))

        try:
            reply = self._run_gemini(query)
            if req_id != self.request_id:
                return
            self.ui_queue.put(("message", ("Kira", reply)))
            self._speak(reply, req_id)
        except Exception as exc:
            if req_id != self.request_id:
                return
            if "400" in str(exc) or "INVALID_ARGUMENT" in str(exc):
                self.chat_history = []
            self.ui_queue.put(("message", ("System", f"Error: {exc}")))
        finally:
            if req_id == self.request_id:
                self.ui_queue.put(("status", "Ready · Press K anytime to speak"))
                self.ui_queue.put(("busy", False))

    def _on_close(self):
        self._stop_speaking()
        self.root.destroy()

    def open_iphone_modal(self):
        modal = tk.Toplevel(self.root)
        modal.title("Kira — iPhone Option")
        modal.geometry("380x360")
        modal.configure(bg=self.bg_card)

        tk.Label(
            modal,
            text="iPhone Companion Setup",
            font=("Helvetica", 15, "bold"),
            fg=self.text_main,
            bg=self.bg_card,
        ).pack(pady=(18, 6))

        guide = (
            "tkinter runs on desktop OSes, not natively on iOS.\n"
            "To use Kira on your iPhone:\n\n"
            "1. FastAPI + Tailscale / Local HTTPS:\n"
            "   Expose a /ask endpoint from your Mac/PC\n"
            "   over your private Tailscale network.\n\n"
            "2. Apple Shortcuts + Siri:\n"
            "   Create a Shortcut that asks for Dictation,\n"
            "   POSTs to your /ask endpoint, and speaks\n"
            "   the JSON reply via 'Speak Text'.\n\n"
            "3. Native iOS App:\n"
            "   Build a SwiftUI client calling the same\n"
            "   API or Gemini directly."
        )
        tk.Label(
            modal,
            text=guide,
            font=("Helvetica", 11),
            fg=self.text_muted,
            bg=self.bg_card,
            justify=tk.LEFT,
        ).pack(padx=20, pady=8, anchor="w")


if __name__ == "__main__":
    root = tk.Tk()
    app = KiraAssistant(root)
    root.mainloop()