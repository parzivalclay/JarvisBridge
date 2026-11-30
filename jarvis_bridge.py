#!/usr/bin/env python3
"""JarvisBridge: natural language to PowerShell desktop agent for Windows. Standard library only."""
import json
import os
import queue
import re
import subprocess
import threading
import tkinter as tk
import urllib.error
import urllib.request
from tkinter import messagebox, scrolledtext, simpledialog

APP_NAME = "JarvisBridge"
MODEL = "gemini-2.0-flash"
API_URL = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % MODEL
CONFIG_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
MAX_HISTORY = 20

SYSTEM_PROMPT = """You are JarvisBridge, an assistant that turns the user's natural language request into Windows PowerShell commands.
Reply ONLY with a JSON object: {"explanation": "<one short sentence>", "powershell": "<commands>", "risky": <true or false>}
Rules:
- Target Windows PowerShell 5.1. Commands must be non-interactive and must not prompt the user.
- Set "risky" to true for anything that deletes or overwrites files, edits the registry, changes services, installs or uninstalls software, changes system settings, or affects other users.
- If the request cannot be done with PowerShell, set "powershell" to an empty string and explain why in "explanation".
- Never download and execute unknown code."""


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def ask_gemini(api_key, history):
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": history,
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        raise RuntimeError("Gemini API error %d: %s" % (e.code, detail[:500]))
    except urllib.error.URLError as e:
        raise RuntimeError("Network error: %s" % e.reason)
    text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    result = json.loads(text)
    return {
        "explanation": str(result.get("explanation", "")),
        "powershell": str(result.get("powershell", "") or ""),
        "risky": bool(result.get("risky", True)),
        "raw": text,
    }


class JarvisBridge(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_NAME)
        self.geometry("900x640")
        self.minsize(640, 480)
        self.config_data = load_config()
        self.events = queue.Queue()
        self.history = []
        self.pending = None
        self.proc = None
        self.busy = False
        self._build_ui()
        self.after(100, self._poll)
        if not self._get_key():
            self.after(300, self.set_api_key)

    def _build_ui(self):
        top = tk.Frame(self)
        top.pack(fill="x", padx=8, pady=6)
        tk.Button(top, text="Set API Key", command=self.set_api_key).pack(side="left")
        tk.Button(top, text="Clear Chat", command=self.clear_chat).pack(side="left", padx=6)
        self.stop_btn = tk.Button(top, text="Stop Running Command", state="disabled", command=self.stop_process)
        self.stop_btn.pack(side="left")
        self.status = tk.Label(top, text="Ready", anchor="e")
        self.status.pack(side="right")

        self.log = scrolledtext.ScrolledText(self, wrap="word", state="disabled", font=("Consolas", 10))
        self.log.pack(fill="both", expand=True, padx=8)
        self.log.tag_config("user", foreground="#0a5bb5")
        self.log.tag_config("agent", foreground="#222222")
        self.log.tag_config("cmd", foreground="#6b3fa0", font=("Consolas", 10, "bold"))
        self.log.tag_config("out", foreground="#1b6b1b")
        self.log.tag_config("err", foreground="#b00020")
        self.log.tag_config("sys", foreground="#777777")

        self.confirm_frame = tk.Frame(self, bd=1, relief="solid")
        self.confirm_label = tk.Label(self.confirm_frame, anchor="w", justify="left", wraplength=860)
        self.confirm_label.pack(fill="x", padx=6, pady=(4, 0))
        btns = tk.Frame(self.confirm_frame)
        btns.pack(fill="x", padx=6, pady=4)
        self.run_btn = tk.Button(btns, text="Run Command", bg="#2e7d32", fg="white", command=self.run_pending)
        self.run_btn.pack(side="left")
        tk.Button(btns, text="Cancel", command=self.cancel_pending).pack(side="left", padx=6)

        bottom = tk.Frame(self)
        bottom.pack(fill="x", padx=8, pady=8)
        self.entry = tk.Entry(bottom, font=("Segoe UI", 11))
        self.entry.pack(side="left", fill="x", expand=True, ipady=4)
        self.entry.bind("<Return>", lambda e: self.send())
        self.send_btn = tk.Button(bottom, text="Send", width=10, command=self.send)
        self.send_btn.pack(side="left", padx=(6, 0))
        self.entry.focus_set()
        self._write("JarvisBridge ready. Describe what you want done on this PC, for example: "
                    "\"show my top 5 largest files in Downloads\".\n", "sys")

    # ---------- output helpers (main thread only) ----------
    def _write(self, text, tag="agent"):
        self.log.configure(state="normal")
        self.log.insert("end", text, tag)
        self.log.see("end")
        self.log.configure(state="disabled")

    def _set_status(self, text):
        self.status.config(text=text)

    # ---------- API key ----------
    def _get_key(self):
        return os.environ.get("GEMINI_API_KEY") or self.config_data.get("api_key", "")

    def set_api_key(self):
        key = simpledialog.askstring(APP_NAME, "Paste your Gemini API key (from Google AI Studio):",
                                     parent=self, show="*")
        if key and key.strip():
            self.config_data["api_key"] = key.strip()
            save_config(self.config_data)
            self._write("API key saved.\n", "sys")

    def clear_chat(self):
        self.history = []
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self._write("Chat cleared.\n", "sys")

    # ---------- planning ----------
    def send(self):
        text = self.entry.get().strip()
        if not text or self.busy:
            return
        if self.pending:
            self.cancel_pending()
        key = self._get_key()
        if not key:
            messagebox.showwarning(APP_NAME, "Please set your Gemini API key first.")
            self.set_api_key()
            return
        self.entry.delete(0, "end")
        self._write("You: %s\n" % text, "user")
        self.history.append({"role": "user", "parts": [{"text": text}]})
        self.history = self.history[-MAX_HISTORY:]
        self.busy = True
        self.send_btn.config(state="disabled")
        self._set_status("Thinking...")
        threading.Thread(target=self._plan_worker, args=(key, list(self.history)), daemon=True).start()

    def _plan_worker(self, key, history):
        try:
            self.events.put(("plan", ask_gemini(key, history)))
        except Exception as e:
            self.events.put(("error", str(e)))

    def _show_plan(self, plan):
        self.history.append({"role": "model", "parts": [{"text": plan["raw"]}]})
        self._write("JarvisBridge: %s\n" % (plan["explanation"] or "(no explanation)"), "agent")
        if not plan["powershell"].strip():
            self._write("No command was generated.\n", "sys")
            return
        self.pending = plan
        self._write("Proposed PowerShell:\n%s\n" % plan["powershell"], "cmd")
        warn = "  [CAUTION: this may change or delete data]" if plan["risky"] else ""
        self.confirm_label.config(text="Review the command above. Nothing runs until you click Run.%s" % warn,
                                  fg="#b00020" if plan["risky"] else "black")
        self.confirm_frame.pack(fill="x", padx=8, pady=(6, 0), before=self.log.master.winfo_children()[-1])
        self._set_status("Awaiting approval")

    def cancel_pending(self):
        if self.pending:
            self._write("Command cancelled.\n", "sys")
        self.pending = None
        self.confirm_frame.pack_forget()

    # ---------- execution ----------
    def run_pending(self):
        if not self.pending or self.proc:
            return
        cmd = self.pending["powershell"]
        self.pending = None
        self.confirm_frame.pack_forget()
        self._write("Running...\n", "sys")
        self._set_status("Running command")
        self.stop_btn.config(state="normal")
        self.busy = True
        self.send_btn.config(state="disabled")
        threading.Thread(target=self._exec_worker, args=(cmd,), daemon=True).start()

    def _exec_worker(self, cmd):
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            self.proc = subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", cmd],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", creationflags=flags,
            )
            for line in self.proc.stdout:
                self.events.put(("out", line))
            rc = self.proc.wait()
            self.events.put(("done", rc))
        except FileNotFoundError:
            self.events.put(("error", "powershell.exe was not found on this system."))
            self.events.put(("done", -1))
        except Exception as e:
            self.events.put(("error", str(e)))
            self.events.put(("done", -1))

    def stop_process(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self._write("Process stopped by user.\n", "sys")

    # ---------- event pump ----------
    def _poll(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "plan":
                    self._finish_busy()
                    self._show_plan(payload)
                elif kind == "out":
                    self._write(payload, "out")
                elif kind == "done":
                    self.proc = None
                    self.stop_btn.config(state="disabled")
                    self._finish_busy()
                    self._write("[Exit code %s]\n" % payload, "sys")
                elif kind == "error":
                    self._finish_busy()
                    self._write("Error: %s\n" % payload, "err")
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _finish_busy(self):
        self.busy = False
        self.send_btn.config(state="normal")
        if not self.proc:
            self._set_status("Ready")


if __name__ == "__main__":
    JarvisBridge().mainloop()
