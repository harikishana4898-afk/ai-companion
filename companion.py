import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import numpy as np
import pyautogui
import pyttsx3
import requests
import sounddevice as sd
from faster_whisper import WhisperModel

# 1. SAFETY SETTINGS
pyautogui.FAILSAFE = True  # Move mouse to top-left corner to abort anytime
OLLAMA_BASE_URL = "http://127.0.0.1:11434"
OLLAMA_URL = f"{OLLAMA_BASE_URL}/api/generate"
OLLAMA_TAGS_URL = f"{OLLAMA_BASE_URL}/api/tags"
MODEL_NAME = "llama3.2:3b"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

# Whitelist: ONLY these apps can be opened
ALLOWED_APPS = {
    "notepad": ["notepad.exe"],
    "calculator": ["calc.exe"],
    "explorer": ["explorer.exe"],
    "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe"],
    "vscode": ["cmd", "/c", "code"],
}


def find_ollama_exe():
    found = shutil.which("ollama")
    if found:
        return found
    for candidate in (
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
        Path(r"C:\Program Files\Ollama\ollama.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def ensure_ollama_ready():
    global MODEL_NAME
    try:
        res = requests.get(OLLAMA_TAGS_URL, timeout=2)
        running = res.status_code == 200
    except Exception:
        running = False

    if not running:
        ollama_exe = find_ollama_exe()
        if not ollama_exe:
            print("Ollama is not installed or not found.")
            return False
        print("Starting local Ollama server...")
        subprocess.Popen(
            [ollama_exe, "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
        for _ in range(25):
            try:
                if requests.get(OLLAMA_TAGS_URL, timeout=1.5).status_code == 200:
                    running = True
                    break
            except Exception:
                pass
            time.sleep(0.8)

    if not running:
        print("Could not start Ollama server.")
        return False

    try:
        models = [m.get("name", "") for m in requests.get(OLLAMA_TAGS_URL, timeout=5).json().get("models", [])]
    except Exception:
        models = []

    if MODEL_NAME not in models:
        llama_matches = [m for m in models if m.startswith("llama3.2")]
        if llama_matches:
            MODEL_NAME = llama_matches[0]
        elif models:
            MODEL_NAME = models[0]
        else:
            ollama_exe = find_ollama_exe()
            if ollama_exe:
                print(f"Downloading {MODEL_NAME}...")
                subprocess.run([ollama_exe, "pull", MODEL_NAME], check=False)
    print(f"Using local Ollama model: {MODEL_NAME}")
    return True


# 2. INITIALIZE LOCAL VOICE & EARS
engine = pyttsx3.init()
ensure_ollama_ready()
print("Loading local Whisper model (offline after first download)...")
stt_model = WhisperModel("base.en", device="cpu", compute_type="int8")


def speak(text):
    print(f"Companion: {text}")
    engine.say(text)
    engine.runAndWait()


def listen(duration=5, fs=16000):
    print(f"\nListening for {duration} seconds... Speak now.")
    audio = sd.rec(int(duration * fs), samplerate=fs, channels=1, dtype="float32")
    sd.wait()
    audio = np.squeeze(audio)
    segments, _ = stt_model.transcribe(audio, beam_size=5)
    text = " ".join(seg.text for seg in segments).strip()
    print(f"You said: {text}")
    return text


def parse_intent(user_text):
    prompt = f"""
    You are a strict, local desktop command parser.
    Convert the user's request into ONLY a valid JSON object. No markdown, no extra text.
    Allowed actions:
    1. {{"action": "open_app", "app": "notepad|calculator|explorer|chrome|vscode"}}
    2. {{"action": "type_text", "text": "exact text to type"}}
    3. {{"action": "reply", "text": "brief helpful answer"}}
    4. {{"action": "exit"}}

    User request: "{user_text}"
    """
    try:
        res = requests.post(
            OLLAMA_URL,
            json={"model": MODEL_NAME, "prompt": prompt, "stream": False, "format": "json", "keep_alive": "30m"},
            timeout=120,
        )
        if res.status_code != 200:
            return {"action": "reply", "text": f"Ollama error: {res.text[:120]}"}
        raw = res.json().get("response", "{}")
        return json.loads(raw)
    except requests.exceptions.ConnectionError:
        return {"action": "reply", "text": "Could not reach local Ollama. Make sure Ollama is running."}
    except requests.exceptions.Timeout:
        return {"action": "reply", "text": "Ollama took too long to respond. Please try again."}
    except json.JSONDecodeError:
        return {"action": "reply", "text": "I couldn't parse that command safely."}


def execute(cmd):
    action = cmd.get("action")
    if action == "open_app":
        app = cmd.get("app", "").lower()
        if app in ALLOWED_APPS:
            speak(f"Opening {app}")
            subprocess.Popen(ALLOWED_APPS[app])
        else:
            speak(f"Blocked: {app} is not in your allowed apps list.")
    elif action == "type_text":
        text = cmd.get("text", "")
        confirm = input(f"[SAFETY CHECK] Type '{text}' into active window? (y/n): ")
        if confirm.lower() == "y":
            speak("Typing in 2 seconds. Click your target window.")
            time.sleep(2)
            pyautogui.write(text, interval=0.03)
        else:
            speak("Typing cancelled.")
    elif action == "reply":
        speak(cmd.get("text", "Done."))
    elif action == "exit":
        speak("Shutting down.")
        return False
    return True


if __name__ == "__main__":
    speak("Local companion ready. Press Enter to speak, or Ctrl+C to quit.")
    while True:
        input("\nPress Enter to start listening...")
        spoken = listen(duration=5)
        if not spoken:
            continue
        intent = parse_intent(spoken)
        if not execute(intent):
            break
