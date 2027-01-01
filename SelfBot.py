import json
import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk

from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field


MEMORY_FILE = Path("ai_memory.json")
MODEL = "gemini-3.5-flash-lite"


class QuestionBatch(BaseModel):
    questions: List[str] = Field(description="Focused questions to test the student AI.")


class AnswerBatch(BaseModel):
    answers: List[str] = Field(description="One answer for each question, in the same order.")


class EvaluationResult(BaseModel):
    feedback: str
    new_rules: List[str]
    score_out_of_10: int = Field(ge=0, le=10)


@dataclass
class AIMemory:
    topic: str = "logic"
    rules: List[str] = field(default_factory=list)
    training_log: List[dict] = field(default_factory=list)
    user_interactions: List[dict] = field(default_factory=list)

    @classmethod
    def load(cls, path=MEMORY_FILE):
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(
                topic=data.get("topic", "logic"),
                rules=data.get("rules", []),
                training_log=data.get("training_log", []),
                user_interactions=data.get("user_interactions", []),
            )
        except (OSError, json.JSONDecodeError):
            return cls()

    def save(self, path=MEMORY_FILE):
        path.write_text(json.dumps({
            "topic": self.topic,
            "rules": self.rules,
            "training_log": self.training_log,
            "user_interactions": self.user_interactions,
        }, indent=2, ensure_ascii=False), encoding="utf-8")

    def add_rules(self, new_rules):
        seen = {r.strip().lower() for r in self.rules}
        for rule in new_rules:
            cleaned = rule.strip()
            if cleaned and cleaned.lower() not in seen:
                self.rules.append(cleaned)
                seen.add(cleaned.lower())


def call_gemini(client, contents, config, on_status=None):
    """One fast request, with only one short retry for temporary server/rate errors."""
    for attempt in range(2):
        try:
            response = client.models.generate_content(
                model=MODEL,
                contents=contents,
                config=config,
            )
            result = (response.text or "").strip()
            if not result:
                raise RuntimeError("Gemini returned an empty response.")
            return result
        except errors.APIError as exc:
            code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
            if attempt == 0 and code in (429, 500, 502, 503, 504):
                if on_status:
                    on_status("Temporary API issue; retrying once...")
                time.sleep(1)
                continue
            raise RuntimeError(f"Gemini request failed ({code}): {exc}") from exc


class SelfBotApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Gemini Mentored AI")
        self.root.geometry("900x680")

        self.memory = AIMemory.load()
        self.client = None
        self.events = queue.Queue()
        self.stop_event = threading.Event()
        self.busy = False
        self.last_interaction = None
        self.memory_lock = threading.Lock()

        self._build_ui()
        self._poll_events()

    def _build_ui(self):
        top = ttk.Frame(self.root, padding=10)
        top.pack(fill="x")

        ttk.Label(top, text="Topic:").grid(row=0, column=0, sticky="w")
        self.topic_var = tk.StringVar(value=self.memory.topic)
        ttk.Entry(top, textvariable=self.topic_var, width=22).grid(row=0, column=1, padx=5)

        ttk.Label(top, text="Iterations:").grid(row=0, column=2, sticky="w")
        self.iter_var = tk.IntVar(value=2)
        ttk.Spinbox(top, from_=0, to=50, textvariable=self.iter_var, width=5).grid(row=0, column=3, padx=5)

        ttk.Label(top, text="Q/Iter:").grid(row=0, column=4, sticky="w")
        self.q_var = tk.IntVar(value=2)
        ttk.Spinbox(top, from_=1, to=8, textvariable=self.q_var, width=5).grid(row=0, column=5, padx=5)

        self.train_btn = ttk.Button(top, text="Train AI", command=self.start_training)
        self.train_btn.grid(row=0, column=6, padx=4)
        self.stop_btn = ttk.Button(top, text="Stop", command=self.stop_training, state="disabled")
        self.stop_btn.grid(row=0, column=7, padx=4)
        self.rules_btn = ttk.Button(top, text="View Rules", command=self.show_rules)
        self.rules_btn.grid(row=0, column=8, padx=4)

        prog = ttk.Frame(self.root, padding=(10, 0, 10, 6))
        prog.pack(fill="x")
        self.progress = ttk.Progressbar(prog, mode="determinate")
        self.progress.pack(side="left", fill="x", expand=True)
        self.status_var = tk.StringVar(value="Ready")
        ttk.Label(prog, textvariable=self.status_var, width=34, anchor="e").pack(side="right", padx=(8, 0))

        self.log = scrolledtext.ScrolledText(self.root, wrap="word", state="disabled", height=24)
        self.log.pack(fill="both", expand=True, padx=10, pady=(0, 8))

        chat = ttk.Frame(self.root, padding=(10, 0, 10, 6))
        chat.pack(fill="x")
        self.prompt_var = tk.StringVar()
        entry = ttk.Entry(chat, textvariable=self.prompt_var)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        entry.bind("<Return>", lambda _event: self.send_question())
        self.ask_btn = ttk.Button(chat, text="Ask AI", command=self.send_question)
        self.ask_btn.pack(side="right")

        feedback = ttk.Frame(self.root, padding=(10, 0, 10, 10))
        feedback.pack(fill="x")
        self.fb_var = tk.StringVar()
        fb_entry = ttk.Entry(feedback, textvariable=self.fb_var)
        fb_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        fb_entry.bind("<Return>", lambda _event: self.save_feedback())
        self.fb_btn = ttk.Button(feedback, text="Save Feedback", command=self.save_feedback)
        self.fb_btn.pack(side="right")

    def _ensure_client(self):
        if self.client is not None:
            return True
        key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not key:
            messagebox.showerror("Missing API Key", "Set GEMINI_API_KEY before running.")
            return False
        self.client = genai.Client(api_key=key)
        return True

    def _set_busy(self, busy):
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.train_btn.config(state=state)
        self.ask_btn.config(state=state)
        self.fb_btn.config(state=state)
        self.stop_btn.config(state="normal" if busy else "disabled")

    def _append_log(self, message):
        self.log.config(state="normal")
        self.log.insert("end", message + "\n")
        self.log.see("end")
        self.log.config(state="disabled")

    def _student_instruction(self):
        with self.memory_lock:
            rules = "\n".join(f"- {r}" for r in self.memory.rules[-25:]) or "- None yet."
            feedback = "\n".join(
                f"- Q: {x['question']} | Feedback: {x['feedback']}"
                for x in self.memory.user_interactions[-5:] if x.get("feedback")
            ) or "- None yet."
            topic = self.memory.topic
        return (
            f"You are a focused AI specializing in {topic}.\n"
            f"Apply these learned rules:\n{rules}\n\n"
            f"Recent human feedback:\n{feedback}"
        )

    def _student_answer(self, question):
        return call_gemini(
            self.client,
            contents=question,
            config=types.GenerateContentConfig(
                system_instruction=self._student_instruction(),
                temperature=0.4,
                max_output_tokens=700,
            ),
            on_status=lambda msg: self.events.put(("status", msg)),
        )

    def start_training(self):
        if self.busy or not self._ensure_client():
            return
        try:
            iterations = max(0, int(self.iter_var.get()))
            questions = max(1, min(8, int(self.q_var.get())))
        except (ValueError, tk.TclError):
            messagebox.showerror("Invalid settings", "Enter valid iteration and question counts.")
            return

        with self.memory_lock:
            self.memory.topic = self.topic_var.get().strip() or "logic"
        self.stop_event.clear()
        self.progress.config(maximum=max(1, iterations), value=0)
        self._set_busy(True)
        threading.Thread(target=self._train_worker, args=(iterations, questions), daemon=True).start()

    def stop_training(self):
        self.stop_event.set()
        self.status_var.set("Stopping after current API call...")

    def _train_worker(self, iterations, questions_per_iteration):
        try:
            for iteration in range(1, iterations + 1):
                if self.stop_event.is_set():
                    break

                self.events.put(("status", f"Iteration {iteration}/{iterations}: creating questions"))
                self.events.put(("log", f"\n=== Iteration {iteration}/{iterations} ==="))

                with self.memory_lock:
                    topic = self.memory.topic
                    previous = "\n".join(f"- {r}" for r in self.memory.rules[-15:]) or "None"

                # Call 1: generate the test questions.
                raw = call_gemini(
                    self.client,
                    contents=(
                        f"Create exactly {questions_per_iteration} concise, distinct questions "
                        f"to test an AI learning about {topic}. Avoid repeating these rules:\n{previous}"
                    ),
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=QuestionBatch,
                        temperature=0.5,
                        max_output_tokens=500,
                    ),
                    on_status=lambda msg: self.events.put(("status", msg)),
                )
                batch = QuestionBatch.model_validate_json(raw)
                questions = batch.questions[:questions_per_iteration]
                if not questions:
                    raise RuntimeError("Gemini did not generate any training questions.")

                if self.stop_event.is_set():
                    break

                # Call 2: answer every question in ONE request, rather than one request per question.
                self.events.put(("status", f"Iteration {iteration}/{iterations}: answering {len(questions)} questions"))
                numbered = "\n".join(f"{i + 1}. {q}" for i, q in enumerate(questions))
                answer_raw = call_gemini(
                    self.client,
                    contents=(
                        "Answer each question independently and accurately. Return exactly one answer "
                        "per question, in the same order.\n\n" + numbered
                    ),
                    config=types.GenerateContentConfig(
                        system_instruction=self._student_instruction(),
                        response_mime_type="application/json",
                        response_schema=AnswerBatch,
                        temperature=0.4,
                        max_output_tokens=1800,
                    ),
                    on_status=lambda msg: self.events.put(("status", msg)),
                )
                answer_batch = AnswerBatch.model_validate_json(answer_raw)
                answers = answer_batch.answers
                if len(answers) != len(questions):
                    raise RuntimeError(
                        f"Expected {len(questions)} answers, but Gemini returned {len(answers)}."
                    )
                qa_pairs = [{"question": q, "answer": a} for q, a in zip(questions, answers)]
                for index, pair in enumerate(qa_pairs, 1):
                    self.events.put(("log", f"Q{index}: {pair['question']}\nA{index}: {pair['answer']}"))

                if self.stop_event.is_set():
                    break

                # Call 3: evaluate the complete batch.
                self.events.put(("status", f"Iteration {iteration}/{iterations}: evaluating"))
                evaluation_raw = call_gemini(
                    self.client,
                    contents=(
                        f"Evaluate this AI's answers about {topic}. Score from 0 to 10, give concise "
                        "feedback, and provide 2-3 short reusable rules.\n\n"
                        + "\n\n".join(
                            f"Question: {p['question']}\nAnswer: {p['answer']}" for p in qa_pairs
                        )
                    ),
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=EvaluationResult,
                        temperature=0.2,
                        max_output_tokens=700,
                    ),
                    on_status=lambda msg: self.events.put(("status", msg)),
                )
                evaluation = EvaluationResult.model_validate_json(evaluation_raw)

                with self.memory_lock:
                    self.memory.add_rules(evaluation.new_rules)
                    self.memory.training_log.append({
                        "iteration": len(self.memory.training_log) + 1,
                        "score": evaluation.score_out_of_10,
                        "feedback": evaluation.feedback,
                        "new_rules": evaluation.new_rules,
                    })
                    self.memory.save()

                self.events.put((
                    "log",
                    f"Score: {evaluation.score_out_of_10}/10 | "
                    f"Rules added: {len(evaluation.new_rules)}\nFeedback: {evaluation.feedback}"
                ))
                self.events.put(("progress", iteration))

        except Exception as exc:
            self.events.put(("error", str(exc)))
        finally:
            self.events.put(("done", None))

    def send_question(self):
        if self.busy or not self._ensure_client():
            return
        question = self.prompt_var.get().strip()
        if not question:
            return

        self.prompt_var.set("")
        with self.memory_lock:
            self.memory.topic = self.topic_var.get().strip() or self.memory.topic
        self._append_log(f"\nYou: {question}")
        self._set_busy(True)
        self.status_var.set("Thinking...")

        def worker():
            try:
                answer = self._student_answer(question)
                record = {"question": question, "answer": answer, "feedback": ""}
                with self.memory_lock:
                    self.memory.user_interactions.append(record)
                    self.memory.save()
                self.events.put(("chat_reply", record))
            except Exception as exc:
                self.events.put(("error", str(exc)))
            finally:
                self.events.put(("done", None))

        threading.Thread(target=worker, daemon=True).start()

    def save_feedback(self):
        feedback = self.fb_var.get().strip()
        if not feedback:
            return
        if not self.last_interaction:
            messagebox.showinfo("No Answer Yet", "Ask the AI a question first.")
            return

        with self.memory_lock:
            self.last_interaction["feedback"] = feedback
            self.memory.add_rules([
                f"User feedback on '{self.last_interaction['question']}': {feedback}"
            ])
            self.memory.save()
        self.fb_var.set("")
        self._append_log(f"[Feedback saved]: {feedback}")

    def show_rules(self):
        with self.memory_lock:
            rules = list(self.memory.rules)
        window = tk.Toplevel(self.root)
        window.title("Learned Rules")
        window.geometry("520x360")
        text = scrolledtext.ScrolledText(window, wrap="word")
        text.pack(fill="both", expand=True, padx=10, pady=10)
        text.insert("end", "\n".join(f"- {r}" for r in rules) or "No rules learned yet.")
        text.config(state="disabled")

    def _poll_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "status":
                    self.status_var.set(payload)
                elif kind == "progress":
                    self.progress.config(value=payload)
                elif kind == "chat_reply":
                    self.last_interaction = payload
                    self._append_log(f"AI: {payload['answer']}")
                elif kind == "error":
                    self._append_log(f"[Error]: {payload}")
                    self.status_var.set("Error")
                elif kind == "done":
                    self._set_busy(False)
                    if self.status_var.get() != "Error":
                        self.status_var.set("Stopped" if self.stop_event.is_set() else "Done")
        except queue.Empty:
            pass
        self.root.after(100, self._poll_events)


if __name__ == "__main__":
    root = tk.Tk()
    SelfBotApp(root)
    root.mainloop()
