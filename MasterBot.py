import os
import json
import threading
import mimetypes
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional

import requests
from bs4 import BeautifulSoup
import customtkinter as ctk
from tkinter import filedialog

try:
    from pypdf import PdfReader
    HAS_PYPDF = True
except ImportError:
    HAS_PYPDF = False

from google import genai
from google.genai import types as genai_types

# ==================== THEME & CONFIGURATION ====================
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("dark-blue")

COLORS = {
    "bg_main": "#0D0D0F",
    "bg_panel": "#16161A",
    "bg_input": "#1E1E24",
    "bg_hover": "#2C2D38",
    "accent": "#6366F1",
    "accent_hover": "#818CF8",
    "danger": "#EF4444",
    "danger_hover": "#F87171",
    "text_primary": "#F8FAFC",
    "text_secondary": "#CBD5E1",
    "text_muted": "#94A3B8",
    "border": "#27272A",
    "success": "#10B981",
    "warning": "#F59E0B",
    "prompt_card": "#232534",
    "answer_card": "#15171E",
}

HISTORY_FILE = Path("masterbot_history.json")

PROMPT_MODES = {
    "Creative": ("🎨", "Imaginative, expressive phrasing.", "Adopt an imaginative, vivid, and original tone."),
    "Descriptive": ("📝", "Detailed sensory coverage.", "Provide thorough, nuanced descriptions with examples."),
    "Direct": ("⚡", "Concise, zero-fluff answers.", "Be concise and direct. Skip filler and preamble."),
    "Deep": ("🧠", "First-principles & edge cases.", "Reason from first principles and examine edge cases."),
    "Analytical": ("📊", "Structured logic & trade-offs.", "Use structured comparisons, trade-offs, and logic."),
    "Socratic": ("🤔", "Challenges assumptions.", "Challenge assumptions and highlight blind spots."),
    "ELI5": ("🧩", "Simple analogies.", "Explain in plain language with accurate analogies."),
    "Code-First": ("💻", "Code & architecture first.", "Prioritize clean code and architecture over prose."),
}

PERSONALITIES: Dict[str, tuple[str, str]] = {
    "Neutral": ("⚖️", "Neutral & Objective"),
    "Witty": ("😏", "Witty & Sharp"),
    "Professor": ("🎓", "Academic Professor"),
    "Principal Eng": ("🛠️", "Senior Principal Engineer"),
    "Stoic": ("🏛️", "Stoic Philosopher"),
    "Mentor": ("🧭", "Supportive Mentor"),
    "Critic": ("🔎", "Brutally Honest Critic"),
    "Strategist": ("♟️", "Executive Strategist"),
}


# ==================== LOADING WHEEL ====================
class LoadingWheel(ctk.CTkCanvas):
    def __init__(self, master, size: int = 24, color: str = COLORS["accent"], **kwargs):
        super().__init__(
            master, width=size, height=size,
            bg=COLORS["bg_panel"], highlightthickness=0, **kwargs,
        )
        self.size = size
        self.color = color
        self.angle = 0.0
        self.running = False
        self._job: Optional[str] = None

    def start(self):
        if self.running:
            return
        self.running = True
        self._tick()

    def stop(self):
        self.running = False
        if self._job:
            self.after_cancel(self._job)
            self._job = None
        self.delete("all")

    def _tick(self):
        if not self.running:
            return
        self.delete("all")
        pad = 3
        r = self.size - pad
        self.create_oval(pad, pad, r, r, outline=COLORS["border"], width=3)
        self.create_arc(pad, pad, r, r, start=self.angle, extent=105, style="arc", outline=self.color, width=3)
        self.angle = (self.angle - 16) % 360
        self._job = self.after(30, self._tick)


# ==================== GEMINI CLIENT (STREAMING + CACHED) ====================
class GeminiEngine:
    def __init__(self) -> None:
        self.api_key = os.getenv("GEMINI_API_KEY", "") or os.getenv("GOOGLE_API_KEY", "")
        self.draft_model = "gemini-3.5-flash-lite"
        self.factcheck_model = "gemini-3.5-flash-lite"
        self.final_model = "gemini-3.5-flash-lite"
        self._client: Optional[genai.Client] = None
        self._client_key: Optional[str] = None
        self._active_stream: Any = None
        self._stream_lock = threading.Lock()

    def _get_client(self) -> Optional[genai.Client]:
        key = self.api_key.strip()
        if not key:
            return None
        if self._client is None or self._client_key != key:
            self._client = genai.Client(api_key=key)
            self._client_key = key
        return self._client

    def abort_active_stream(self) -> None:
        with self._stream_lock:
            stream = self._active_stream
            self._active_stream = None
        close_fn = getattr(stream, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    @staticmethod
    def fetch_url_text(url: str, max_chars: int = 3000) -> str:
        try:
            resp = requests.get(url, timeout=5, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            for tag in soup(["script", "style", "noscript"]):
                tag.decompose()
            text = " ".join(soup.get_text(separator=" ").split())
            return text[:max_chars] + ("..." if len(text) > max_chars else "")
        except Exception as e:
            return f"[Link fetch failed ({url}): {e}]"

    @staticmethod
    def read_file_content(filepath: str, max_chars: int = 6000) -> str:
        ext = Path(filepath).suffix.lower()
        try:
            if ext == ".pdf" and HAS_PYPDF:
                reader = PdfReader(filepath)
                return "\n".join(p.extract_text() or "" for p in reader.pages[:15])[:max_chars]
            if ext in {".txt", ".md", ".py", ".js", ".ts", ".json", ".csv", ".html", ".css", ".yaml", ".yml"}:
                with open(filepath, "r", encoding="utf-8", errors="replace") as f:
                    return f.read(max_chars)
            return f"[Attached {Path(filepath).name} ({ext})]"
        except Exception as e:
            return f"[Read error {filepath}: {e}]"

    @staticmethod
    def load_image_parts(image_paths: List[str]) -> List[genai_types.Part]:
        parts = []
        for p in image_paths:
            mime, _ = mimetypes.guess_type(p)
            with open(p, "rb") as f:
                parts.append(genai_types.Part.from_bytes(data=f.read(), mime_type=mime or "image/png"))
        return parts

    def compile_prompt(
        self,
        raw_prompt: str,
        active_modes: List[str],
        personality_key: str,
        temperature: float,
        attachments: List[Dict[str, str]],
        links: List[str],
        redirect_context: str = "",
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        _, personality_desc = PERSONALITIES.get(personality_key, ("⚖️", personality_key))
        mode_lines = "\n".join(
            f"- {PROMPT_MODES[m][0]} {m}: {PROMPT_MODES[m][2]}" for m in active_modes
        ) or "- Balanced response."

        file_blocks, image_paths = [], []
        for att in attachments:
            if cancel_event and cancel_event.is_set():
                break
            kind, path = att["type"], att["path"]
            name = Path(path).name
            if kind == "photo":
                image_paths.append(path)
                file_blocks.append(f"[Image: {name}]")
            elif kind == "video":
                file_blocks.append(f"[Video attached: {name}]")
            else:
                file_blocks.append(f"--- FILE: {name} ---\n{self.read_file_content(path)}\n--- END FILE ---")

        link_blocks = []
        for url in links:
            if cancel_event and cancel_event.is_set():
                break
            link_blocks.append(f"--- LINK: {url} ---\n{self.fetch_url_text(url)}\n--- END LINK ---")

        system_directive = f"You are MasterBot. Personality: {personality_desc}.\nModes:\n{mode_lines}"
        prompt_text = f"### USER PROMPT\n{raw_prompt}\n"
        if redirect_context:
            prompt_text += f"\n### PRIOR PARTIAL DRAFT (USER REDIRECTED)\n{redirect_context}\n"
        if file_blocks:
            prompt_text += "\n### ATTACHMENTS\n" + "\n\n".join(file_blocks) + "\n"
        if link_blocks:
            prompt_text += "\n### LINKS\n" + "\n\n".join(link_blocks) + "\n"

        return {
            "system": system_directive,
            "prompt": prompt_text,
            "image_parts": self.load_image_parts(image_paths),
            "temperature": temperature,
        }

    def stream_stage(
        self,
        model: str,
        system: str,
        text: str,
        image_parts: List[genai_types.Part],
        temperature: float,
        cancel_event: threading.Event,
        on_delta,
    ) -> str:
        client = self._get_client()
        if client is None:
            msg = "[Missing GEMINI_API_KEY — set it in ⚙ Key or environment]"
            on_delta(msg)
            return msg

        contents: List[Any] = [text] + image_parts
        config = genai_types.GenerateContentConfig(
            system_instruction=system,
            temperature=temperature,
        )

        stream = client.models.generate_content_stream(
            model=model,
            contents=contents,
            config=config,
        )
        with self._stream_lock:
            self._active_stream = stream

        chunks: List[str] = []
        try:
            for chunk in stream:
                if cancel_event.is_set():
                    break
                delta = getattr(chunk, "text", None) or ""
                if delta:
                    chunks.append(delta)
                    on_delta(delta)
        finally:
            with self._stream_lock:
                if self._active_stream is stream:
                    self._active_stream = None
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

        return "".join(chunks)


# ==================== MASTERBOT APP ====================
class MasterBotApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("MasterBot  •  Gemini Studio")
        self.geometry("1340x840")
        self.minsize(1020, 660)
        self.configure(fg_color=COLORS["bg_main"])

        self.engine = GeminiEngine()
        self.active_modes: Dict[str, ctk.BooleanVar] = {}
        self.selected_personality = "Neutral"
        self.personality_buttons: Dict[str, ctk.CTkButton] = {}
        self.three_stage_var = ctk.BooleanVar(value=True)

        self.attachments: List[Dict[str, str]] = []
        self.links: List[str] = []
        self.history: List[Dict[str, Any]] = self._load_history()
        self.current_chat: List[Dict[str, Any]] = []
        self.current_chat_id = datetime.now().strftime("%Y%m%d_%H%M%S")

        # Cancellation & stale-thread protection
        self.cancel_event = threading.Event()
        self.run_id = 0
        self.is_running = False
        self.live_stages: Dict[str, str] = {}
        self.live_boxes: Dict[str, ctk.CTkTextbox] = {}
        self.last_partial_draft = ""

        # Drawer / Studio animations
        self.history_visible = False
        self.history_x = -300.0
        self.history_target_x = -300.0
        self.history_width = 276
        self._hist_job: Optional[str] = None

        self.editor_visible = True
        self.editor_w = 310.0
        self.editor_target_w = 310.0
        self._edit_job: Optional[str] = None

        self._build_ui()
        self._build_history_drawer()
        self.bind_all("<Motion>", self._on_mouse_move, add="+")

    # ---------------- History ----------------
    def _load_history(self) -> List[Dict[str, Any]]:
        if HISTORY_FILE.exists():
            try:
                return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            except Exception:
                return []
        return []

    def _save_history(self):
        try:
            HISTORY_FILE.write_text(json.dumps(self.history, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _persist_chat(self, prompt_text: str):
        title = (prompt_text[:36] + "…") if len(prompt_text) > 36 else prompt_text
        existing = next((c for c in self.history if c["id"] == self.current_chat_id), None)
        if existing:
            existing["messages"] = self.current_chat
        else:
            self.history.insert(0, {
                "id": self.current_chat_id,
                "title": title,
                "timestamp": datetime.now().strftime("%b %d, %H:%M"),
                "messages": self.current_chat,
            })
        self._save_history()
        self._refresh_history()

    # ---------------- Layout ----------------
    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_columnconfigure(1, weight=0)
        self.grid_rowconfigure(0, weight=1)

        center = ctk.CTkFrame(self, fg_color=COLORS["bg_main"], corner_radius=0)
        center.grid(row=0, column=0, sticky="nsew", padx=(14, 6), pady=12)
        center.grid_rowconfigure(1, weight=1)
        center.grid_columnconfigure(0, weight=1)

        # Header
        header = ctk.CTkFrame(center, fg_color=COLORS["bg_panel"], corner_radius=14, height=56)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        header.grid_columnconfigure(2, weight=1)

        ctk.CTkLabel(header, text="  ✦ MasterBot", font=ctk.CTkFont(size=18, weight="bold"), text_color=COLORS["text_primary"]).grid(
            row=0, column=0, padx=(14, 8), pady=12, sticky="w"
        )
        self.wheel = LoadingWheel(header, size=24, color=COLORS["accent"])
        self.wheel.grid(row=0, column=1, padx=(0, 6))

        self.status_lbl = ctk.CTkLabel(header, text="Ready • Hover left edge for chats", font=ctk.CTkFont(size=12), text_color=COLORS["text_muted"])
        self.status_lbl.grid(row=0, column=2, padx=8, sticky="w")

        self.studio_btn = ctk.CTkButton(
            header, text="Prompt Studio ⇄", width=124, height=32, corner_radius=10,
            fg_color=COLORS["bg_input"], hover_color=COLORS["bg_hover"], text_color=COLORS["text_primary"],
            command=self.toggle_studio,
        )
        self.studio_btn.grid(row=0, column=3, padx=(0, 8), pady=10)

        ctk.CTkButton(
            header, text="⚙ Key", width=72, height=32, corner_radius=10,
            fg_color=COLORS["bg_input"], hover_color=COLORS["bg_hover"], text_color=COLORS["text_secondary"],
            command=self._open_key_dialog,
        ).grid(row=0, column=4, padx=(0, 12), pady=10)

        # Chat scroll (Answers LEFT, Prompts RIGHT)
        self.chat_scroll = ctk.CTkScrollableFrame(
            center, fg_color=COLORS["bg_main"], corner_radius=14,
            scrollbar_button_color=COLORS["bg_hover"], scrollbar_button_hover_color=COLORS["accent"],
        )
        self.chat_scroll.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
        self.chat_scroll.grid_columnconfigure(0, weight=1)
        self._add_welcome()

        # Attachment strip
        self.att_strip = ctk.CTkFrame(center, fg_color="transparent")
        self.att_strip.grid(row=2, column=0, sticky="ew", pady=(0, 4))

        # Composer
        composer = ctk.CTkFrame(center, fg_color=COLORS["bg_panel"], corner_radius=18, border_width=1, border_color=COLORS["border"])
        composer.grid(row=3, column=0, sticky="ew")
        composer.grid_columnconfigure(0, weight=1)

        self.prompt_box = ctk.CTkTextbox(
            composer, height=78, fg_color="transparent", text_color=COLORS["text_primary"],
            font=ctk.CTkFont(size=14), wrap="word",
        )
        self.prompt_box.grid(row=0, column=0, columnspan=2, sticky="ew", padx=14, pady=(10, 4))
        self.prompt_box.bind("<Control-Return>", lambda _e: self._on_send())

        toolbar = ctk.CTkFrame(composer, fg_color="transparent")
        toolbar.grid(row=1, column=0, sticky="w", padx=10, pady=(0, 10))
        for label, cmd in [
            ("🖼 Photo", lambda: self._attach("photo")),
            ("🎬 Video", lambda: self._attach("video")),
            ("📎 File", lambda: self._attach("file")),
            ("🔗 Link", self._add_link),
        ]:
            ctk.CTkButton(
                toolbar, text=label, width=74, height=30, corner_radius=10,
                fg_color=COLORS["bg_input"], hover_color=COLORS["bg_hover"], text_color=COLORS["text_secondary"],
                command=cmd,
            ).pack(side="left", padx=3)

        actions = ctk.CTkFrame(composer, fg_color="transparent")
        actions.grid(row=1, column=1, padx=12, pady=(0, 10), sticky="e")

        self.stop_btn = ctk.CTkButton(
            actions, text="⏹ Stop & Redirect", width=136, height=34, corner_radius=12,
            fg_color=COLORS["danger"], hover_color=COLORS["danger_hover"], text_color="#FFFFFF",
            state="disabled", command=self._stop_and_redirect,
        )
        self.stop_btn.pack(side="left", padx=(0, 8))

        self.send_btn = ctk.CTkButton(
            actions, text="Run Gemini  ➤", width=132, height=34, corner_radius=12,
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"], text_color="#FFFFFF",
            command=self._on_send,
        )
        self.send_btn.pack(side="left")

        # Prompt Studio Panel (right)
        self.studio_panel = ctk.CTkFrame(
            self, width=310, fg_color=COLORS["bg_panel"],
            corner_radius=16, border_width=1, border_color=COLORS["border"],
        )
        self.studio_panel.grid(row=0, column=1, sticky="nsew", padx=(6, 12), pady=12)
        self.studio_panel.grid_propagate(False)

        studio_scroll = ctk.CTkScrollableFrame(self.studio_panel, fg_color="transparent", scrollbar_button_color=COLORS["bg_hover"])
        studio_scroll.pack(fill="both", expand=True, padx=4, pady=4)

        ctk.CTkSwitch(
            studio_scroll, text="3-Stage (Draft → Audit → Final)", variable=self.three_stage_var,
            font=ctk.CTkFont(size=12, weight="bold"), text_color=COLORS["text_secondary"],
            progress_color=COLORS["accent"],
        ).pack(anchor="w", padx=10, pady=(10, 8))

        ctk.CTkLabel(studio_scroll, text="Prompt Modes", font=ctk.CTkFont(size=15, weight="bold"), text_color=COLORS["text_primary"]).pack(
            anchor="w", padx=10, pady=(4, 4)
        )

        for name, (icon, desc, _instr) in PROMPT_MODES.items():
            var = ctk.BooleanVar(value=(name == "Direct"))
            self.active_modes[name] = var
            card = ctk.CTkFrame(studio_scroll, fg_color=COLORS["bg_input"], corner_radius=12)
            card.pack(fill="x", padx=8, pady=3)
            ctk.CTkSwitch(
                card, text=f"{icon}  {name}", variable=var,
                font=ctk.CTkFont(size=13, weight="bold"), text_color=COLORS["text_primary"],
                progress_color=COLORS["accent"],
            ).pack(anchor="w", padx=10, pady=(6, 1))
            ctk.CTkLabel(card, text=desc, font=ctk.CTkFont(size=11), text_color=COLORS["text_muted"], justify="left").pack(
                anchor="w", padx=12, pady=(0, 6)
            )

        ctk.CTkFrame(studio_scroll, height=1, fg_color=COLORS["border"]).pack(fill="x", padx=10, pady=10)

        # Temperature
        t_hdr = ctk.CTkFrame(studio_scroll, fg_color="transparent")
        t_hdr.pack(fill="x", padx=10)
        ctk.CTkLabel(t_hdr, text="Temperature", font=ctk.CTkFont(size=14, weight="bold"), text_color=COLORS["text_primary"]).pack(side="left")
        self.temp_lbl = ctk.CTkLabel(t_hdr, text="0.70", font=ctk.CTkFont(size=13, weight="bold"), text_color=COLORS["accent"])
        self.temp_lbl.pack(side="right")

        self.temp_slider = ctk.CTkSlider(
            studio_scroll, from_=0.0, to=1.5, number_of_steps=30,
            progress_color=COLORS["accent"], button_color="#FFFFFF",
            command=lambda v: self.temp_lbl.configure(text=f"{float(v):.2f}"),
        )
        self.temp_slider.set(0.7)
        self.temp_slider.pack(fill="x", padx=10, pady=(6, 12))

        # Personality
        ctk.CTkLabel(studio_scroll, text="Personality", font=ctk.CTkFont(size=14, weight="bold"), text_color=COLORS["text_primary"]).pack(
            anchor="w", padx=10, pady=(0, 6)
        )
        p_grid = ctk.CTkFrame(studio_scroll, fg_color="transparent")
        p_grid.pack(fill="x", padx=8, pady=(0, 12))
        p_grid.grid_columnconfigure((0, 1), weight=1)

        for idx, (key, (icon, _full)) in enumerate(PERSONALITIES.items()):
            r, c = divmod(idx, 2)
            active = key == self.selected_personality
            btn = ctk.CTkButton(
                p_grid, text=f"{icon} {key}", height=32, corner_radius=10, anchor="w",
                font=ctk.CTkFont(size=12, weight="bold" if active else "normal"),
                fg_color=COLORS["accent"] if active else COLORS["bg_input"],
                hover_color=COLORS["accent_hover"] if active else COLORS["bg_hover"],
                text_color=COLORS["text_primary"],
                command=lambda k=key: self._select_personality(k),
            )
            btn.grid(row=r, column=c, sticky="ew", padx=3, pady=3)
            self.personality_buttons[key] = btn

    def _select_personality(self, key: str):
        self.selected_personality = key
        for k, btn in self.personality_buttons.items():
            active = k == key
            btn.configure(
                fg_color=COLORS["accent"] if active else COLORS["bg_input"],
                hover_color=COLORS["accent_hover"] if active else COLORS["bg_hover"],
                font=ctk.CTkFont(size=12, weight="bold" if active else "normal"),
            )

    # ---------------- Animations ----------------
    def toggle_studio(self):
        self.editor_visible = not self.editor_visible
        self.editor_target_w = 310.0 if self.editor_visible else 0.0
        if self.editor_visible:
            self.studio_panel.grid()
        self._step_studio()

    def _step_studio(self):
        if self._edit_job:
            self.after_cancel(self._edit_job)
            self._edit_job = None
        diff = self.editor_target_w - self.editor_w
        self.editor_w = self.editor_target_w if abs(diff) < 8 else self.editor_w + diff * 0.35
        if self.editor_w <= 6:
            self.studio_panel.grid_remove()
            return
        self.studio_panel.configure(width=int(self.editor_w))
        if self.editor_w != self.editor_target_w:
            self._edit_job = self.after(16, self._step_studio)

    def _build_history_drawer(self):
        self.history_panel = ctk.CTkFrame(
            self, width=self.history_width, fg_color=COLORS["bg_panel"],
            corner_radius=16, border_width=1, border_color=COLORS["accent"],
        )
        self.history_panel.place(x=self.history_x, y=12, relheight=0.97)
        top = ctk.CTkFrame(self.history_panel, fg_color="transparent")
        top.pack(fill="x", padx=12, pady=(12, 6))
        ctk.CTkLabel(top, text="Chats", font=ctk.CTkFont(size=15, weight="bold"), text_color=COLORS["text_primary"]).pack(side="left")
        ctk.CTkButton(
            top, text="+ New", width=62, height=28, corner_radius=8,
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"], command=self._new_chat,
        ).pack(side="right")
        self.history_list = ctk.CTkScrollableFrame(self.history_panel, fg_color="transparent")
        self.history_list.pack(fill="both", expand=True, padx=6, pady=(0, 10))
        self._refresh_history()

    def _on_mouse_move(self, event):
        rx = event.x_root - self.winfo_rootx()
        if not self.history_visible and 0 <= rx <= 18:
            self._set_history(True)
        elif self.history_visible and rx > self.history_width + 40:
            self._set_history(False)

    def _set_history(self, show: bool):
        self.history_visible = show
        self.history_target_x = 8.0 if show else -(self.history_width + 24)
        if show:
            self.history_panel.lift()
        self._step_history()

    def _step_history(self):
        if self._hist_job:
            self.after_cancel(self._hist_job)
            self._hist_job = None
        diff = self.history_target_x - self.history_x
        self.history_x = self.history_target_x if abs(diff) < 5 else self.history_x + diff * 0.35
        self.history_panel.place(x=int(self.history_x), y=12, relheight=0.97)
        if self.history_x != self.history_target_x:
            self._hist_job = self.after(16, self._step_history)

    def _refresh_history(self):
        for w in self.history_list.winfo_children():
            w.destroy()
        for item in self.history:
            ctk.CTkButton(
                self.history_list, text=f"{item['title']}\n{item['timestamp']}",
                anchor="w", height=48, corner_radius=10,
                fg_color=COLORS["bg_input"], hover_color=COLORS["bg_hover"], text_color=COLORS["text_secondary"],
                command=lambda cid=item["id"]: self._load_chat(cid),
            ).pack(fill="x", padx=4, pady=3)

    def _new_chat(self):
        self.run_id += 1
        self.cancel_event.set()
        self.engine.abort_active_stream()
        self.current_chat_id = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.current_chat = []
        self.last_partial_draft = ""
        for w in self.chat_scroll.winfo_children():
            w.destroy()
        self._add_welcome()
        self._set_history(False)

    def _load_chat(self, cid: str):
        found = next((c for c in self.history if c["id"] == cid), None)
        if not found:
            return
        self.current_chat_id = cid
        self.current_chat = found["messages"]
        for w in self.chat_scroll.winfo_children():
            w.destroy()
        for msg in self.current_chat:
            if msg["role"] == "user":
                self._add_prompt(msg["content"])
            else:
                self._add_answer(msg["stages"])
        self._set_history(False)

    # ---------------- Attachments ----------------
    def _attach(self, kind: str):
        ft = {
            "photo": [("Images", "*.png *.jpg *.jpeg *.webp *.bmp")],
            "video": [("Videos", "*.mp4 *.mov *.avi *.mkv *.webm")],
            "file": [("All Files", "*.*")],
        }[kind]
        for p in filedialog.askopenfilenames(filetypes=ft):
            self.attachments.append({"type": kind, "path": p})
        self._render_chips()

    def _add_link(self):
        url = ctk.CTkInputDialog(text="Enter URL:", title="Add Link").get_input()
        if url and url.strip():
            self.links.append(url.strip())
            self._render_chips()

    def _render_chips(self):
        for w in self.att_strip.winfo_children():
            w.destroy()
        for i, att in enumerate(self.attachments):
            icon = {"photo": "🖼", "video": "🎬", "file": "📎"}[att["type"]]
            ctk.CTkButton(
                self.att_strip, text=f"{icon} {Path(att['path']).name[:18]} ✕", height=24, corner_radius=12,
                fg_color=COLORS["bg_input"], hover_color="#3F1D1D", text_color=COLORS["text_secondary"],
                command=lambda idx=i: (self.attachments.pop(idx), self._render_chips()),
            ).pack(side="left", padx=3, pady=2)
        for i, url in enumerate(self.links):
            ctk.CTkButton(
                self.att_strip, text=f"🔗 {url[:22]}… ✕", height=24, corner_radius=12,
                fg_color=COLORS["bg_input"], hover_color="#3F1D1D", text_color=COLORS["text_secondary"],
                command=lambda idx=i: (self.links.pop(idx), self._render_chips()),
            ).pack(side="left", padx=3, pady=2)

    # ---------------- Chat Cards ----------------
    def _add_welcome(self):
        card = ctk.CTkFrame(self.chat_scroll, fg_color=COLORS["answer_card"], corner_radius=16, border_width=1, border_color=COLORS["border"])
        card.pack(anchor="w", fill="x", padx=8, pady=8)
        ctk.CTkLabel(
            card, text="MasterBot ready — streaming Gemini responses. Prompts on right, closable answers on left.",
            font=ctk.CTkFont(size=13), text_color=COLORS["text_secondary"],
        ).pack(anchor="w", padx=14, pady=12)

    def _add_prompt(self, text: str):
        row = ctk.CTkFrame(self.chat_scroll, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=5)
        b = ctk.CTkFrame(row, fg_color=COLORS["prompt_card"], corner_radius=16)
        b.pack(anchor="e")
        ctk.CTkLabel(b, text="You", font=ctk.CTkFont(size=11, weight="bold"), text_color=COLORS["accent_hover"]).pack(anchor="e", padx=14, pady=(8, 0))
        ctk.CTkLabel(b, text=text, font=ctk.CTkFont(size=14), text_color=COLORS["text_primary"], wraplength=620, justify="left").pack(anchor="e", padx=14, pady=(0, 10))

    def _add_answer(self, stages: Dict[str, str], live: bool = False):
        row = ctk.CTkFrame(self.chat_scroll, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=5)
        card = ctk.CTkFrame(row, fg_color=COLORS["answer_card"], corner_radius=16, border_width=1, border_color=COLORS["border"])
        card.pack(anchor="w", fill="x", padx=(0, 70))

        bar = ctk.CTkFrame(card, fg_color="transparent")
        bar.pack(fill="x", padx=12, pady=(8, 0))
        ctk.CTkLabel(bar, text="MasterBot (Gemini)", font=ctk.CTkFont(size=12, weight="bold"), text_color=COLORS["success"]).pack(side="left")
        ctk.CTkButton(
            bar, text="✕ Close", width=68, height=24, corner_radius=8,
            fg_color=COLORS["bg_input"], hover_color=COLORS["danger"], text_color=COLORS["text_secondary"],
            command=row.destroy,
        ).pack(side="right")

        tabs = ctk.CTkTabview(
            card, corner_radius=12, fg_color=COLORS["bg_input"],
            segmented_button_fg_color=COLORS["bg_panel"], segmented_button_selected_color=COLORS["accent"],
            text_color=COLORS["text_primary"], height=210,
        )
        tabs.pack(fill="x", padx=10, pady=(4, 10))

        boxes: Dict[str, ctk.CTkTextbox] = {}
        for label, key in [("Final", "final"), ("Fact-Check", "fact_check"), ("Draft", "draft")]:
            tab = tabs.add(label)
            box = ctk.CTkTextbox(tab, fg_color="transparent", text_color=COLORS["text_primary"], font=ctk.CTkFont(size=13), wrap="word")
            box.pack(fill="both", expand=True, padx=4, pady=4)
            txt = stages.get(key, "")
            if txt:
                box.insert("1.0", txt)
            if not live:
                box.configure(state="disabled")
            boxes[key] = box

        if live:
            self.live_boxes = boxes
            self.live_stages = dict(stages)

    def _append_live(self, key: str, delta: str):
        self.live_stages[key] = self.live_stages.get(key, "") + delta
        box = self.live_boxes.get(key)
        if box:
            box.insert("end", delta)
            box.see("end")

    # ---------------- Run & Stop/Redirect ----------------
    def _post_ui(self, run_id: int, fn) -> None:
        def _guarded() -> None:
            if run_id == self.run_id and self.winfo_exists():
                fn()
        self.after(0, _guarded)

    def _on_send(self) -> None:
        raw = self.prompt_box.get("1.0", "end").strip()
        if not raw:
            return

        redirect_ctx = self.last_partial_draft if self.is_running else ""
        self.cancel_event.set()
        self.engine.abort_active_stream()

        self.run_id += 1
        my_run_id = self.run_id
        cancel_ev = threading.Event()
        self.cancel_event = cancel_ev

        modes = [k for k, v in self.active_modes.items() if v.get()]
        personality = self.selected_personality
        temp = float(self.temp_slider.get())
        three_stage = self.three_stage_var.get()
        atts = list(self.attachments)
        links = list(self.links)

        self.prompt_box.delete("1.0", "end")
        self.attachments.clear()
        self.links.clear()
        self._render_chips()

        self._add_prompt(raw)
        self.current_chat.append({"role": "user", "content": raw})
        self._add_answer({}, live=True)

        self.is_running = True
        self.last_partial_draft = ""
        self.stop_btn.configure(state="normal")
        self.wheel.start()
        self.status_lbl.configure(text="Compiling context...", text_color=COLORS["warning"])

        def worker() -> None:
            draft_buf: List[str] = []
            fact_buf: List[str] = []
            final_buf: List[str] = []

            def set_status(msg: str, color: str = COLORS["warning"]) -> None:
                self._post_ui(my_run_id, lambda m=msg, c=color: self.status_lbl.configure(text=m, text_color=c))

            def on_draft(delta: str) -> None:
                draft_buf.append(delta)
                self.last_partial_draft = "".join(draft_buf)
                self._post_ui(my_run_id, lambda d=delta: self._append_live("draft", d))

            def on_fact(delta: str) -> None:
                fact_buf.append(delta)
                self._post_ui(my_run_id, lambda d=delta: self._append_live("fact_check", d))

            def on_final(delta: str) -> None:
                final_buf.append(delta)
                self._post_ui(my_run_id, lambda d=delta: self._append_live("final", d))

            try:
                compiled = self.engine.compile_prompt(
                    raw, modes, personality, temp, atts, links, redirect_ctx, cancel_ev
                )
                if cancel_ev.is_set() or my_run_id != self.run_id:
                    return

                set_status("Gemini (1/3) • Streaming draft...")
                draft = self.engine.stream_stage(
                    self.engine.draft_model,
                    compiled["system"],
                    compiled["prompt"],
                    compiled["image_parts"],
                    temp,
                    cancel_ev,
                    on_draft,
                )

                fact_check = "".join(fact_buf)
                final = "".join(final_buf)

                if three_stage and not cancel_ev.is_set() and my_run_id == self.run_id:
                    set_status("Gemini (2/3) • Fact-checking...")
                    audit_prompt = (
                        f"Audit for accuracy & hallucinations:\n"
                        f"PROMPT:\n{compiled['prompt']}\n\nDRAFT:\n{draft}"
                    )
                    fact_check = self.engine.stream_stage(
                        self.engine.factcheck_model,
                        "Strict auditor.",
                        audit_prompt,
                        compiled["image_parts"],
                        0.2,
                        cancel_ev,
                        on_fact,
                    )

                if three_stage and not cancel_ev.is_set() and my_run_id == self.run_id:
                    set_status("Gemini (3/3) • Finalizing...")
                    final_prompt = (
                        f"Apply audit fixes to draft:\n"
                        f"PROMPT:\n{compiled['prompt']}\n\nDRAFT:\n{draft}\n\nAUDIT:\n{fact_check}"
                    )
                    final = self.engine.stream_stage(
                        self.engine.final_model,
                        compiled["system"],
                        final_prompt,
                        [],
                        temp,
                        cancel_ev,
                        on_final,
                    )
                elif not cancel_ev.is_set() and my_run_id == self.run_id:
                    final = draft
                    self._post_ui(my_run_id, lambda d=draft: self._append_live("final", d))

                stages = {
                    "draft": draft,
                    "fact_check": fact_check,
                    "final": final or draft,
                }
                self._post_ui(my_run_id, lambda s=stages, st=cancel_ev.is_set(): self._finish_run(raw, s, st))

            except Exception as exc:
                err = f"[Error: {exc}]"
                partial_draft = "".join(draft_buf)
                stages = {
                    "draft": (partial_draft + "\n" + err).strip(),
                    "fact_check": "".join(fact_buf),
                    "final": "".join(final_buf) or err,
                }
                self._post_ui(my_run_id, lambda d=err: self._append_live("draft", f"\n{d}"))
                self._post_ui(my_run_id, lambda s=stages: self._finish_run(raw, s, False))

        threading.Thread(target=worker, daemon=True).start()

    def _stop_and_redirect(self) -> None:
        if not self.is_running:
            return
        self.cancel_event.set()
        self.engine.abort_active_stream()
        self.run_id += 1
        self.is_running = False
        self.wheel.stop()
        self.stop_btn.configure(state="disabled")
        self.status_lbl.configure(text="Stopped — type your redirect prompt and press Run Gemini", text_color=COLORS["danger"])
        self.prompt_box.focus_set()

    def _finish_run(self, raw_prompt: str, stages: Dict[str, str], stopped: bool):
        if self.is_running or not stopped:
            self.is_running = False
            self.wheel.stop()
            self.stop_btn.configure(state="disabled")
        for box in self.live_boxes.values():
            box.configure(state="disabled")
        self.live_boxes = {}

        self.current_chat.append({"role": "assistant", "stages": stages})
        self._persist_chat(raw_prompt)
        if stopped:
            self.status_lbl.configure(text="Stopped mid-run — ready for redirect", text_color=COLORS["warning"])
        else:
            self.status_lbl.configure(text="Complete • Gemini", text_color=COLORS["success"])

    # ---------------- API Key Dialog ----------------
    def _open_key_dialog(self):
        win = ctk.CTkToplevel(self)
        win.title("MasterBot — Gemini API Key")
        win.geometry("430x180")
        win.configure(fg_color=COLORS["bg_panel"])
        win.grab_set()
        ctk.CTkLabel(win, text="Gemini API Key", text_color=COLORS["text_secondary"], font=ctk.CTkFont(size=12, weight="bold")).pack(anchor="w", padx=18, pady=(18, 6))
        entry = ctk.CTkEntry(win, width=390, show="*", fg_color=COLORS["bg_input"], text_color=COLORS["text_primary"], corner_radius=10)
        entry.insert(0, self.engine.api_key)
        entry.pack(padx=18)

        def save():
            self.engine.api_key = entry.get().strip()
            win.destroy()

        ctk.CTkButton(win, text="Save", corner_radius=10, fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"], command=save).pack(pady=18)


if __name__ == "__main__":
    MasterBotApp().mainloop()