import asyncio
import collections
import ctypes
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import wave
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, scrolledtext, ttk

import av
import edge_tts
import numpy as np
import pyautogui
import pyttsx3
import sounddevice as sd
from faster_whisper import WhisperModel
from google import genai
from google.genai import types

try:
    import winsound
except ImportError:
    winsound = None

# 1. PATHS, CONFIG & LOGGING
APP_DIR = Path(__file__).resolve().parent
CONFIG_FILE = APP_DIR / "config.json"
LOG_FILE = APP_DIR / "companion.log"

logging.basicConfig(
    filename=str(LOG_FILE),
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

DEFAULT_CONFIG = {
    "gemini_api_key": "",
    "gemini_model": "gemini-3.5-flash-lite",
    "voice": "en-US-AriaNeural",
    "voice_rate": "+14%",
    "wake_word_enabled": True,
    "wake_words": ["laptop", "hey laptop", "stupid laptop", "nova", "hey nova"],
    "whisper_model": "tiny.en",
    "silence_rms_threshold": 0.0045,
    "confirm_before_typing": False,
}

VOICE_OPTIONS = [
    "en-US-AriaNeural",
    "en-US-GuyNeural",
    "en-IN-NeerjaNeural",
    "en-IN-PrabhatNeural",
    "en-GB-SoniaNeural",
]

GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-helium",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
]


def save_config(cfg):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception as exc:
        logging.warning("Failed to write config.json: %s", exc)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    migrated = False
    if CONFIG_FILE.is_file():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            if isinstance(user_cfg, dict):
                cfg.update(user_cfg)
        except Exception as exc:
            logging.warning("Failed to read config.json: %s", exc)
    if str(cfg.get("gemini_model", "")).startswith(("gemini-2.5", "gemini-2.0")):
        cfg["gemini_model"] = "gemini-3.5-flash-lite"
        migrated = True
    existing_ww = [w.lower().strip() for w in cfg.get("wake_words", []) if w.strip()]
    for needed in ("laptop", "hey laptop", "stupid laptop"):
        if needed not in existing_ww:
            existing_ww.append(needed)
            migrated = True
    cfg["wake_words"] = existing_ww
    if float(cfg.get("silence_rms_threshold", 0.01)) >= 0.009:
        cfg["silence_rms_threshold"] = 0.0045
        migrated = True
    if cfg.get("voice_rate") == "+8%":
        cfg["voice_rate"] = "+14%"
        migrated = True
    if not cfg.get("gemini_api_key"):
        env_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if env_key:
            cfg["gemini_api_key"] = env_key
    if migrated:
        save_config(cfg)
    return cfg


CONFIG = load_config()
pyautogui.FAILSAFE = True  # Move mouse to top-left corner anytime to abort automation

STARTUP_SHORTCUT_NAME = "AI Companion.lnk"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
SAMPLE_RATE = 16000

stt_model = None
gemini_client = None
is_busy = False
is_speaking = False
wake_stop_event = threading.Event()
conversation_history = collections.deque(maxlen=14)
_mutex_handle = None
chat_win = None
chat_box = None
chat_entry = None
settings_win = None

# Pet animation state: "loading" | "idle" | "listening" | "thinking" | "speaking" | "clicking" | "typing" | "working" | "error"
pet_state = "loading"
pet_action_label = ""
pet_hovered = False


def ensure_single_instance():
    global _mutex_handle
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        _mutex_handle = kernel32.CreateMutexW(None, False, "Local\\AICompanionFloatingUI_Mutex")
        if kernel32.GetLastError() == 183:
            return False
    except Exception as exc:
        logging.warning("Single-instance check skipped: %s", exc)
    return True


def play_chime(kind="wake"):
    if not winsound:
        return
    try:
        if kind == "wake":
            winsound.Beep(880, 65)
            winsound.Beep(1175, 85)
        elif kind == "done":
            winsound.Beep(740, 50)
    except Exception:
        pass


# 2. GEMINI CLIENT
def init_gemini_client():
    global gemini_client
    api_key = CONFIG.get("gemini_api_key", "").strip()
    if not api_key:
        gemini_client = None
        return False, "Add your Gemini API key in Settings to start."
    try:
        gemini_client = genai.Client(api_key=api_key)
        return True, f"Nova ready ({CONFIG.get('gemini_model', 'gemini-3.5-flash-lite')})."
    except Exception as exc:
        logging.exception("Failed to initialize Gemini client: %s", exc)
        gemini_client = None
        return False, f"Gemini init error: {exc}"


# 3. WINDOWS AUTO-START
def get_startup_shortcut_path():
    appdata = os.environ.get("APPDATA", "")
    if not appdata:
        return None
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / STARTUP_SHORTCUT_NAME


def is_autostart_enabled():
    shortcut = get_startup_shortcut_path()
    return bool(shortcut and shortcut.exists())


def set_autostart(enable):
    shortcut = get_startup_shortcut_path()
    if not shortcut:
        return False, "Could not locate Windows Startup folder."
    if not enable:
        try:
            if shortcut.exists():
                shortcut.unlink()
            return True, "Auto-start disabled."
        except Exception as exc:
            return False, f"Could not remove startup shortcut: {exc}"

    pythonw = APP_DIR / ".venv" / "Scripts" / "pythonw.exe"
    target = str(pythonw if pythonw.is_file() else Path(sys.executable))
    script_path = str(APP_DIR / "companion_ui.py")

    def _ps_escape(val):
        return val.replace("'", "''")

    ps_cmd = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{_ps_escape(str(shortcut))}'); "
        f"$sc.TargetPath = '{_ps_escape(target)}'; "
        f"$q = [char]34; $sc.Arguments = $q + '{_ps_escape(script_path)}' + $q; "
        f"$sc.WorkingDirectory = '{_ps_escape(str(APP_DIR))}'; "
        "$sc.Description = 'Nova AI Companion'; "
        "$sc.Save()"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=15,
        )
        if res.returncode == 0 and shortcut.exists():
            return True, "Auto-start enabled! Nova will launch when Windows boots."
        return False, "Could not create Windows Startup shortcut."
    except Exception as exc:
        return False, f"Auto-start setup error: {exc}"


# 4. NATURAL NEURAL VOICE (EDGE-TTS + PYAV + SOUNDDEVICE)
async def _synthesize_edge_tts_mp3(text, voice, rate):
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    buf = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            buf.extend(chunk["data"])
    return bytes(buf)


def _decode_mp3_to_pcm(mp3_bytes):
    container = av.open(io.BytesIO(mp3_bytes), format="mp3")
    resampler = av.audio.resampler.AudioResampler(format="flt", layout="mono", rate=24000)
    chunks = []
    for frame in container.decode(audio=0):
        for resampled in resampler.resample(frame):
            chunks.append(resampled.to_ndarray().reshape(-1))
    container.close()
    if not chunks:
        return None, 24000
    return np.concatenate(chunks).astype(np.float32), 24000


def speak(text, on_start=None):
    """Synthesize neural voice and trigger on_start right as audio starts so text & voice stay in sync."""
    global is_speaking
    text = (text or "").strip()
    if not text:
        if on_start:
            on_start()
        return
    is_speaking = True
    try:
        voice = CONFIG.get("voice", "en-US-AriaNeural")
        rate = CONFIG.get("voice_rate", "+14%")
        mp3_bytes = asyncio.run(_synthesize_edge_tts_mp3(text, voice, rate))
        if mp3_bytes:
            samples, sr = _decode_mp3_to_pcm(mp3_bytes)
            if samples is not None and len(samples) > 0:
                set_pet_state("speaking")
                if on_start:
                    on_start()
                sd.play(samples, samplerate=sr, blocking=True)
                time.sleep(0.18)
                is_speaking = False
                return
    except Exception as exc:
        logging.warning("Neural voice failed, falling back to pyttsx3: %s", exc)

    try:
        set_pet_state("speaking")
        if on_start:
            on_start()
        engine = pyttsx3.init()
        engine.say(text)
        engine.runAndWait()
        engine.stop()
    except Exception as exc:
        logging.warning("Fallback TTS error: %s", exc)
    finally:
        time.sleep(0.18)
        is_speaking = False


# 5. FULL LAPTOP AUTOMATION ENGINE
KNOWN_APPS = {
    "notepad": ["notepad.exe"],
    "calculator": ["calc.exe"],
    "calc": ["calc.exe"],
    "explorer": ["explorer.exe"],
    "file explorer": ["explorer.exe"],
    "paint": ["mspaint.exe"],
    "cmd": ["cmd.exe"],
    "command prompt": ["cmd.exe"],
    "powershell": ["powershell.exe"],
    "terminal": ["wt.exe"],
    "task manager": ["taskmgr.exe"],
    "settings": ["cmd", "/c", "start", "ms-settings:"],
    "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe"],
    "google chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe"],
    "edge": ["cmd", "/c", "start", "msedge"],
    "microsoft edge": ["cmd", "/c", "start", "msedge"],
    "vscode": ["cmd", "/c", "code"],
    "vs code": ["cmd", "/c", "code"],
    "visual studio code": ["cmd", "/c", "code"],
    "word": ["cmd", "/c", "start", "winword"],
    "microsoft word": ["cmd", "/c", "start", "winword"],
    "excel": ["cmd", "/c", "start", "excel"],
    "microsoft excel": ["cmd", "/c", "start", "excel"],
    "powerpoint": ["cmd", "/c", "start", "powerpnt"],
    "spotify": ["cmd", "/c", "start", "spotify:"],
    "whatsapp": ["cmd", "/c", "start", "whatsapp:"],
    "discord": ["cmd", "/c", "start", "discord:"],
    "snipping tool": ["snippingtool.exe"],
}


def find_start_menu_shortcut(app_name):
    """Search Windows Start Menu shortcuts for any installed app."""
    query = app_name.lower().strip()
    roots = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    ]
    best = None
    best_score = 0
    for base in roots:
        if not base.is_dir():
            continue
        for lnk in base.rglob("*.lnk"):
            stem = lnk.stem.lower()
            if stem == query:
                return lnk
            if query in stem:
                score = len(query) / max(len(stem), 1)
                if score > best_score:
                    best_score = score
                    best = lnk
    return best


def launch_any_app(app_name):
    key = (app_name or "").lower().strip()
    if not key:
        return False, "No app name given."

    if key in KNOWN_APPS:
        cmd = KNOWN_APPS[key]
        if len(cmd) == 1 and os.path.sep in cmd[0] and not os.path.exists(cmd[0]):
            pass  # Fall through to Start Menu search if Chrome path differs
        else:
            subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW if cmd[0] == "cmd" else 0)
            return True, f"Opened {app_name}."

    exe = shutil.which(key)
    if exe:
        subprocess.Popen([exe])
        return True, f"Opened {app_name}."

    shortcut = find_start_menu_shortcut(key)
    if shortcut:
        os.startfile(str(shortcut))
        return True, f"Opened {shortcut.stem}."

    # Final fallback: let Windows shell resolve the app name
    try:
        subprocess.Popen(["cmd", "/c", "start", "", app_name], creationflags=CREATE_NO_WINDOW)
        return True, f"Launched {app_name}."
    except Exception as exc:
        return False, f"Couldn't find app '{app_name}': {exc}"


def find_and_open_file(query, folder_hint=""):
    """Search user's Desktop, Documents, Downloads, Pictures, Videos, Music for a matching file or folder."""
    raw_query = (query or "").strip()
    if not raw_query:
        return False, "Tell me which file or folder to open."

    # Direct path if user gave one
    direct = Path(os.path.expandvars(os.path.expanduser(raw_query)))
    if direct.exists():
        os.startfile(str(direct))
        return True, f"Opened {direct.name}."

    home = Path.home()
    folder_map = {
        "desktop": home / "Desktop",
        "documents": home / "Documents",
        "downloads": home / "Downloads",
        "pictures": home / "Pictures",
        "videos": home / "Videos",
        "music": home / "Music",
    }

    search_roots = []
    hint = (folder_hint or "").lower().strip()
    if hint in folder_map and folder_map[hint].is_dir():
        search_roots.append(folder_map[hint])
    for name, path in folder_map.items():
        if path.is_dir() and path not in search_roots:
            search_roots.append(path)

    # Check if user asked to open a top-level folder itself
    q_low = raw_query.lower()
    if q_low in folder_map and folder_map[q_low].is_dir():
        os.startfile(str(folder_map[q_low]))
        return True, f"Opened your {q_low} folder."

    tokens = [t for t in re.split(r"[\s_\-\.]+", q_low) if t and t not in {"my", "the", "file", "folder", "open"}]
    if not tokens:
        tokens = [q_low]

    skip_dirs = {".venv", "venv", "node_modules", ".git", "__pycache__", "AppData"}
    best_path = None
    best_score = 0.0

    for root_dir in search_roots:
        for dirpath, dirnames, filenames in os.walk(root_dir):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith(".")]
            depth = len(Path(dirpath).relative_to(root_dir).parts)
            if depth > 4:
                dirnames[:] = []
                continue

            for entry in filenames + dirnames:
                e_low = entry.lower()
                matched = sum(1 for t in tokens if t in e_low)
                if matched == 0:
                    continue
                score = (matched / len(tokens)) * 10.0
                if q_low in e_low:
                    score += 5.0
                if entry in filenames:
                    score += 1.0  # slight preference for files over folders
                score -= depth * 0.2
                if score > best_score:
                    best_score = score
                    best_path = Path(dirpath) / entry

    if best_path and best_path.exists():
        os.startfile(str(best_path))
        return True, f"Opened {best_path.name}."
    return False, f"I couldn't find any file matching '{raw_query}'."


def create_and_open_file(filename, content="", location="desktop", open_after=True):
    home = Path.home()
    loc_map = {
        "desktop": home / "Desktop",
        "documents": home / "Documents",
        "downloads": home / "Downloads",
    }
    base = loc_map.get((location or "desktop").lower().strip(), home / "Desktop")
    base.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r'[<>:"/\\|?*]', "_", (filename or "nova_note.txt").strip())
    if not safe_name:
        safe_name = "nova_note.txt"
    target = base / safe_name
    target.write_text(content or "", encoding="utf-8")
    if open_after:
        os.startfile(str(target))
    return True, f"Created {target.name} in {base.name}."


def paste_or_type_text(text):
    """Fast, Unicode-safe text entry with pop-up virtual keyboard animation."""
    text = text or ""
    if not text:
        return False, "Nothing to type."
    if CONFIG.get("confirm_before_typing", False):
        if not confirm_typing(text):
            return False, "Typing cancelled."
        time.sleep(1.5)

    set_pet_state("typing", "Typing")
    # Use clipboard paste for multi-line or long text while showing lively paw typing on the virtual keyboard
    if len(text) > 45 or "\n" in text or any(ord(c) > 126 for c in text):
        done = threading.Event()
        def _set_clip():
            try:
                root.clipboard_clear()
                root.clipboard_append(text)
                root.update()
            finally:
                done.set()
        root.after(0, _set_clip)
        done.wait(timeout=3)
        time.sleep(0.65)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.35)
    else:
        pyautogui.write(text, interval=0.03)
        time.sleep(0.25)
    return True, "Typed text."


def run_hotkey(keys_str):
    raw = (keys_str or "").lower().strip()
    if not raw:
        return False, "No keys specified."
    set_pet_state("typing", raw.upper()[:10])
    parts = [p.strip() for p in re.split(r"[+\s]+", raw) if p.strip()]
    key_map = {"control": "ctrl", "windows": "win", "return": "enter", "escape": "esc", "del": "delete"}
    mapped = [key_map.get(p, p) for p in parts]
    time.sleep(0.25)
    if len(mapped) == 1:
        pyautogui.press(mapped[0])
    else:
        pyautogui.hotkey(*mapped)
    time.sleep(0.25)
    return True, f"Pressed {'+'.join(mapped)}."


def open_web_target(action, query_or_domain):
    val = (query_or_domain or "").strip()
    if action == "web_search":
        url = urllib.parse.urlunparse(("https", "www.google.com", "/search", "", urllib.parse.urlencode({"q": val}), ""))
        webbrowser.open(url)
        return True, f"Searching Google for {val}."
    if action == "youtube_search":
        url = urllib.parse.urlunparse(("https", "www.youtube.com", "/results", "", urllib.parse.urlencode({"search_query": val}), ""))
        webbrowser.open(url)
        return True, f"Searching YouTube for {val}."
    # open_website
    site = val.lower().replace("https://", "").replace("http://", "").strip("/")
    if "." not in site:
        site = f"www.{site}.com"
    url = urllib.parse.urlunparse(("https", site, "/", "", "", ""))
    webbrowser.open(url)
    return True, f"Opened {site}."


def run_system_control(command):
    cmd = (command or "").lower().strip()
    if cmd in {"volume_up", "louder"}:
        for _ in range(5):
            pyautogui.press("volumeup")
        return True, "Turned volume up."
    if cmd in {"volume_down", "quieter"}:
        for _ in range(5):
            pyautogui.press("volumedown")
        return True, "Turned volume down."
    if cmd in {"mute", "unmute", "volume_mute"}:
        pyautogui.press("volumemute")
        return True, "Toggled mute."
    if cmd in {"play", "pause", "play_pause"}:
        pyautogui.press("playpause")
        return True, "Toggled play/pause."
    if cmd in {"next", "next_track"}:
        pyautogui.press("nexttrack")
        return True, "Skipped to next track."
    if cmd in {"previous", "prev_track"}:
        pyautogui.press("prevtrack")
        return True, "Went to previous track."
    if cmd == "screenshot":
        out_dir = Path.home() / "Pictures" / "Screenshots"
        if not out_dir.is_dir():
            out_dir = Path.home() / "Desktop"
        out_dir.mkdir(parents=True, exist_ok=True)
        fname = out_dir / f"Nova_Screenshot_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        pyautogui.screenshot(str(fname))
        return True, f"Saved screenshot to {fname.name}."
    if cmd == "lock":
        ctypes.windll.user32.LockWorkStation()
        return True, "Locked your PC."
    if cmd == "minimize_all":
        pyautogui.hotkey("win", "d")
        return True, "Showing desktop."
    return False, f"Unknown system command: {cmd}"


def capture_screen_jpeg_bytes():
    """Capture a compact JPEG of the current screen for Gemini Vision."""
    img = pyautogui.screenshot()
    img.thumbnail((1280, 720))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=75)
    return buf.getvalue()


# 6. AUDIO RECORDING & WAV ENCODING
def record_until_silence(max_seconds=8.0, silence_duration=0.65, min_speech_seconds=0.3, wait_for_speech=3.5):
    chunk_sec = 0.08
    chunk_samples = int(SAMPLE_RATE * chunk_sec)
    threshold = float(CONFIG.get("silence_rms_threshold", 0.0045))

    frames = []
    speech_started = False
    speech_time = 0.0
    silence_time = 0.0
    elapsed = 0.0

    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=chunk_samples) as stream:
        while elapsed < max_seconds:
            data, _ = stream.read(chunk_samples)
            chunk = np.squeeze(data)
            frames.append(chunk)
            elapsed += chunk_sec

            rms = float(np.sqrt(np.mean(chunk ** 2)))
            if rms >= threshold:
                speech_started = True
                speech_time += chunk_sec
                silence_time = 0.0
            else:
                if speech_started:
                    silence_time += chunk_sec
                    if speech_time >= min_speech_seconds and silence_time >= silence_duration:
                        break
                elif elapsed >= wait_for_speech:
                    break

    if not speech_started:
        return None
    return np.concatenate(frames)


def audio_to_wav_bytes(audio_f32):
    clipped = np.clip(audio_f32, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def transcribe_wake_audio(audio):
    if stt_model is None or audio is None or len(audio) == 0:
        return ""
    ww_hint = ", ".join(CONFIG.get("wake_words", ["laptop", "hey laptop", "stupid laptop", "nova"]))
    segments, _ = stt_model.transcribe(
        audio,
        language="en",
        beam_size=1,
        best_of=1,
        vad_filter=False,
        without_timestamps=True,
        initial_prompt=ww_hint,
    )
    return " ".join(seg.text for seg in segments).strip()


# 7. AGENTIC MULTI-STEP GEMINI PLANNER
SYSTEM_PROMPT = """You are Nova, a warm, clever, fully autonomous Windows desktop AI companion (represented as a cute little fox pet on screen).
Return ONLY a valid JSON object matching this exact schema:
{
  "transcript": "what the user said or typed",
  "reply": "short, friendly spoken confirmation or conversational answer (1-2 sentences, no markdown)",
  "steps": [ ...list of automation step objects, or [] if just chatting... ]
}

AVAILABLE STEP OBJECTS you can chain in "steps":
1. {"action": "open_app", "app": "any Windows app name e.g. notepad, chrome, vscode, word, spotify, calculator, explorer, whatsapp"}
2. {"action": "open_file", "query": "file or folder name/keywords", "folder": "optional desktop|documents|downloads|pictures"}
3. {"action": "create_file", "filename": "name.txt", "content": "full text content", "location": "desktop|documents", "open": true}
4. {"action": "type_text", "text": "exact text to type into the active window"}
5. {"action": "press_keys", "keys": "e.g. enter, ctrl+s, ctrl+a, alt+f4, tab, ctrl+t"}
6. {"action": "wait", "seconds": 1.2}
7. {"action": "web_search", "query": "google search query"}
8. {"action": "youtube_search", "query": "youtube search query"}
9. {"action": "open_website", "site": "domain like github.com, gmail.com, youtube.com"}
10. {"action": "system", "command": "volume_up|volume_down|mute|play_pause|next|previous|screenshot|lock|minimize_all"}
11. {"action": "inspect_screen", "question": "what to look for on the user's screen"}
12. {"action": "exit"}

RULES:
- For multi-step tasks (like "open Notepad and write a sick leave email" or "open Chrome and search for Python tutorials"), chain the steps cleanly! Example: [{"action":"open_app","app":"notepad"}, {"action":"wait","seconds":1.4}, {"action":"type_text","text":"Subject: ..."}]
- For normal conversation or questions (like "hey", "how are you", "explain recursion"), return "steps": [] and put your answer in "reply". NEVER open apps when the user is just chatting.
- If the user asks about what is currently on their screen ("what's on my screen", "read this error", "help me with this page"), return [{"action":"inspect_screen","question":"..."}].
- If the audio is just background noise/static, return {"transcript":"","reply":"","steps":[]}.
"""


def _parse_gemini_json(raw_text, fallback_transcript=""):
    raw_text = (raw_text or "").strip()
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.DOTALL).strip()
    try:
        data = json.loads(raw_text)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw_text, flags=re.DOTALL)
        if match:
            try:
                data = json.loads(match.group(0))
                if isinstance(data, dict):
                    return data
            except json.JSONDecodeError:
                pass
    return {"transcript": fallback_transcript, "reply": raw_text or "Sorry, I didn't catch that.", "steps": []}


def call_gemini_with_fallback(contents, system_instruction=SYSTEM_PROMPT, json_mode=True):
    if gemini_client is None:
        ok, msg = init_gemini_client()
        if not ok:
            return None, msg

    preferred = CONFIG.get("gemini_model", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    candidates = [preferred] + [m for m in GEMINI_MODELS if m != preferred]
    last_err = ""

    for model_name in candidates:
        try:
            cfg_kwargs = {
                "system_instruction": system_instruction,
                "temperature": 0.3,
                "max_output_tokens": 900,
            }
            if json_mode:
                cfg_kwargs["response_mime_type"] = "application/json"

            response = gemini_client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            if model_name != CONFIG.get("gemini_model"):
                CONFIG["gemini_model"] = model_name
                save_config(CONFIG)
            return response.text, None
        except Exception as exc:
            last_err = str(exc)
            logging.warning("Gemini model %s failed: %s", model_name, last_err)
            if "404" in last_err or "NOT_FOUND" in last_err.upper():
                continue
            if "API_KEY" in last_err.upper() or "401" in last_err or "403" in last_err:
                return None, "Your Gemini API key looks invalid. Right-click Nova and open Settings."
            return None, f"Gemini error: {last_err[:110]}"
    return None, f"No active Gemini model worked: {last_err[:110]}"


def ask_gemini(user_text=None, wav_bytes=None):
    contents = []
    for item in conversation_history:
        role = "user" if item["role"] == "user" else "model"
        contents.append(types.Content(role=role, parts=[types.Part.from_text(text=item["content"])]))

    user_parts = []
    if wav_bytes is not None:
        user_parts.append(types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"))
        user_parts.append(types.Part.from_text(text="Listen to the user's voice clip and return the JSON plan."))
    else:
        user_parts.append(types.Part.from_text(text=user_text or ""))
    contents.append(types.Content(role="user", parts=user_parts))

    raw, err = call_gemini_with_fallback(contents, system_instruction=SYSTEM_PROMPT, json_mode=True)
    if err:
        return {"transcript": user_text or "", "reply": err, "steps": []}
    return _parse_gemini_json(raw, fallback_transcript=user_text or "")


def inspect_screen_with_gemini(question):
    show_toast("Looking at your screen...", duration_ms=8000)
    jpeg_bytes = capture_screen_jpeg_bytes()
    contents = [
        types.Content(
            role="user",
            parts=[
                types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"),
                types.Part.from_text(
                    text=f"Look at this screenshot of the user's laptop and answer concisely (2-3 spoken sentences, no markdown): {question}"
                ),
            ],
        )
    ]
    text, err = call_gemini_with_fallback(
        contents,
        system_instruction="You are Nova, a helpful desktop companion. Give clear, concise spoken answers about the user's screen.",
        json_mode=False,
    )
    return text.strip() if text else (err or "I couldn't read the screen right now.")


if not ensure_single_instance():
    sys.exit(0)

# 8. ANIMATED DESKTOP PET UI (SHIBA / FOX "NOVA")
root = tk.Tk()
root.title("Nova AI Companion")
root.overrideredirect(True)
root.attributes("-topmost", True)
TRANSPARENT_BG = "#010101"
root.config(bg=TRANSPARENT_BG)
root.attributes("-transparentcolor", TRANSPARENT_BG)

CANVAS_W = 140
CANVAS_H = 128
CANVAS_SIZE = CANVAS_W
screen_w = root.winfo_screenwidth()
screen_h = root.winfo_screenheight()
root.geometry(f"{CANVAS_W}x{CANVAS_H}+{screen_w - CANVAS_W - 18}+{screen_h - CANVAS_H - 58}")

canvas = tk.Canvas(
    root, width=CANVAS_W, height=CANVAS_H,
    bg=TRANSPARENT_BG, highlightthickness=0, cursor="hand2"
)
canvas.pack()

toast = tk.Toplevel(root)
toast.overrideredirect(True)
toast.attributes("-topmost", True)
toast.withdraw()
toast_label = tk.Label(
    toast, text="", bg="#111827", fg="#F9FAFB",
    font=("Segoe UI", 9), padx=10, pady=6, wraplength=290, justify="left"
)
toast_label.pack()

hide_job = None
anim_tick = 0


def set_pet_state(state, label=""):
    global pet_state, pet_action_label
    pet_state = state
    if label:
        pet_action_label = label
    elif state in ("idle", "listening", "thinking", "speaking"):
        pet_action_label = ""


def _draw_paw(x, y, tilt=0):
    """Draw a cute little fox paw with cream tip."""
    canvas.create_oval(x - 8, y - 6 + tilt, x + 8, y + 7 + tilt, fill="#F97316", outline="#9A3412", width=1.4, tags="pet")
    canvas.create_oval(x - 5, y + 1 + tilt, x + 5, y + 6 + tilt, fill="#FFF7ED", outline="", tags="pet")


def _draw_virtual_keyboard(cx, ky, t):
    """Draw a pop-up mechanical virtual keyboard in front of Nova with live glowing keys!"""
    kw = 54
    # Keyboard deck
    canvas.create_rectangle(cx - kw, ky, cx + kw, ky + 34, fill="#0F172A", outline="#38BDF8", width=1.8, tags="pet")
    # 3 rows of keys
    rows = [(8, 4), (8, 13), (6, 22)]
    active_idx = (t * 3) % 22
    key_num = 0
    for count, dy in rows:
        start_x = cx - (count * 12) // 2 + 1
        for col in range(count):
            kx = start_x + col * 12
            is_lit = (key_num == active_idx) or (key_num == (active_idx + 7) % 22)
            fill = "#38BDF8" if key_num == active_idx else ("#FBBF24" if is_lit else "#334155")
            canvas.create_rectangle(kx, ky + dy, kx + 9, ky + dy + 6, fill=fill, outline="#1E293B", width=0.8, tags="pet")
            key_num += 1
    # Spacebar
    sp_lit = (t % 5 == 0)
    canvas.create_rectangle(cx - 18, ky + 28, cx + 18, ky + 32, fill="#38BDF8" if sp_lit else "#475569", outline="", tags="pet")


def _draw_click_target(cx, cy, t):
    """Draw a clickable mini app/file tile + ripple right in front of Nova's tapping paw!"""
    ty = cy + 34
    tap_down = (t % 6) in (2, 3)
    btn_fill = "#0284C7" if tap_down else "#1E293B"
    canvas.create_rectangle(cx - 34, ty, cx + 34, ty + 24, fill=btn_fill, outline="#38BDF8", width=1.6, tags="pet")
    lbl = (pet_action_label or "Open")[:10]
    canvas.create_text(cx - 4, ty + 12, text=lbl, fill="#F8FAFC", font=("Segoe UI", 8, "bold"), tags="pet")
    # Glowing click ripple on tap
    if tap_down:
        r = 6 + (t % 3) * 4
        canvas.create_oval(cx + 18 - r, ty + 12 - r, cx + 18 + r, ty + 12 + r, outline="#FBBF24", width=1.8, tags="pet")


def draw_pet():
    """Render the animated fox pet with expressive paws, clicking tile, and pop-up virtual keyboard (55ms)."""
    global anim_tick
    anim_tick += 1
    canvas.delete("pet")

    t = anim_tick
    state = pet_state

    if state in ("speaking", "working", "clicking", "typing"):
        bob = math.sin(t * 0.45) * 2.5
    elif state == "listening":
        bob = math.sin(t * 0.3) * 1.5
    else:
        bob = math.sin(t * 0.14) * 2.0

    cx, cy = 68, 50 + bob

    # Aura ring
    if state == "listening":
        r = 35 + (t % 12) * 0.8
        canvas.create_oval(cx - r, cy - r, cx + r, cy + r, outline="#EF4444", width=2, tags="pet")
    elif state == "thinking":
        r = 35 + math.sin(t * 0.35) * 3
        canvas.create_oval(cx - r, cy - r, cx + r, cy + r, outline="#F59E0B", width=2, tags="pet")
    elif state in ("working", "clicking", "typing"):
        r = 36 + math.sin(t * 0.4) * 2.5
        canvas.create_oval(cx - r, cy - r, cx + r, cy + r, outline="#38BDF8", width=2, tags="pet")
    elif state == "error":
        canvas.create_oval(cx - 35, cy - 35, cx + 35, cy + 35, outline="#DC2626", width=2.5, tags="pet")

    # Wagging fluffy tail behind body
    tail_wag = math.sin(t * (0.6 if state in ("speaking", "working", "clicking", "typing") or pet_hovered else 0.18)) * 6
    canvas.create_oval(
        cx + 15, cy + 5 + tail_wag * 0.4,
        cx + 40, cy + 25 + tail_wag,
        fill="#EA580C", outline="#9A3412", width=1.5, tags="pet"
    )
    canvas.create_oval(
        cx + 27, cy + 9 + tail_wag * 0.7,
        cx + 39, cy + 20 + tail_wag,
        fill="#FFF7ED", outline="", tags="pet"
    )

    # Little body & collar
    canvas.create_oval(cx - 19, cy + 8, cx + 19, cy + 31, fill="#F97316", outline="#9A3412", width=1.5, tags="pet")
    canvas.create_oval(cx - 10, cy + 14, cx + 10, cy + 29, fill="#FFF7ED", outline="", tags="pet")
    collar_color = "#DC2626" if state == "listening" else ("#2563EB" if state != "error" else "#991B1B")
    canvas.create_arc(cx - 16, cy + 6, cx + 16, cy + 22, start=200, extent=140, style="arc", outline=collar_color, width=4, tags="pet")
    gem_color = "#10B981" if (CONFIG.get("wake_word_enabled") and stt_model is not None) else "#94A3B8"
    canvas.create_oval(cx - 4, cy + 17, cx + 4, cy + 25, fill=gem_color, outline="#FFFFFF", width=1, tags="pet")

    # Pointy fox ears
    ear_lift = -4 if state == "listening" else (math.sin(t * 0.12) * 1.2 if t % 50 < 10 else 0)
    canvas.create_polygon(cx - 21, cy - 8, cx - 25, cy - 30 + ear_lift, cx - 6, cy - 18, fill="#EA580C", outline="#9A3412", width=1.5, tags="pet")
    canvas.create_polygon(cx - 19, cy - 11, cx - 22, cy - 25 + ear_lift, cx - 10, cy - 17, fill="#FED7AA", outline="", tags="pet")
    canvas.create_polygon(cx + 21, cy - 8, cx + 25, cy - 30 + ear_lift, cx + 6, cy - 18, fill="#EA580C", outline="#9A3412", width=1.5, tags="pet")
    canvas.create_polygon(cx + 19, cy - 11, cx + 22, cy - 25 + ear_lift, cx + 10, cy - 17, fill="#FED7AA", outline="", tags="pet")

    # Head & cream muzzle
    canvas.create_oval(cx - 24, cy - 20, cx + 24, cy + 16, fill="#F97316", outline="#9A3412", width=1.5, tags="pet")
    canvas.create_oval(cx - 21, cy - 2, cx + 21, cy + 15, fill="#FFF7ED", outline="", tags="pet")

    # Eyes (focused look down when typing/clicking, happy ^ ^ on hover, blink on idle)
    blinking = (t % 70) in (0, 1) and state == "idle" and not pet_hovered
    if pet_hovered and state == "idle":
        canvas.create_arc(cx - 14, cy - 9, cx - 4, cy + 1, start=20, extent=140, style="arc", outline="#1F2937", width=2.2, tags="pet")
        canvas.create_arc(cx + 4, cy - 9, cx + 14, cy + 1, start=20, extent=140, style="arc", outline="#1F2937", width=2.2, tags="pet")
        canvas.create_oval(cx - 19, cy, cx - 12, cy + 5, fill="#FDA4AF", outline="", tags="pet")
        canvas.create_oval(cx + 12, cy, cx + 19, cy + 5, fill="#FDA4AF", outline="", tags="pet")
    elif blinking:
        canvas.create_line(cx - 14, cy - 4, cx - 5, cy - 4, fill="#1F2937", width=2, tags="pet")
        canvas.create_line(cx + 5, cy - 4, cx + 14, cy - 4, fill="#1F2937", width=2, tags="pet")
    else:
        eye_r = 4.5 if state == "listening" else 3.8
        look_y = 2.0 if state in ("typing", "clicking") else 0.0
        canvas.create_oval(cx - 10 - eye_r, cy - 5 - eye_r + look_y, cx - 10 + eye_r, cy - 5 + eye_r + look_y, fill="#111827", outline="", tags="pet")
        canvas.create_oval(cx + 10 - eye_r, cy - 5 - eye_r + look_y, cx + 10 + eye_r, cy - 5 + eye_r + look_y, fill="#111827", outline="", tags="pet")
        canvas.create_oval(cx - 11.5, cy - 7 + look_y, cx - 8.5, cy - 4 + look_y, fill="#FFFFFF", outline="", tags="pet")
        canvas.create_oval(cx + 8.5, cy - 7 + look_y, cx + 11.5, cy - 4 + look_y, fill="#FFFFFF", outline="", tags="pet")

    # Nose & mouth
    canvas.create_oval(cx - 3.5, cy + 1, cx + 3.5, cy + 6, fill="#1F2937", outline="", tags="pet")
    if state == "speaking" and (t % 4 < 2):
        canvas.create_oval(cx - 4, cy + 6, cx + 4, cy + 12, fill="#FB7185", outline="#1F2937", width=1.2, tags="pet")
    else:
        canvas.create_arc(cx - 6, cy + 4, cx, cy + 10, start=200, extent=140, style="arc", outline="#1F2937", width=1.5, tags="pet")
        canvas.create_arc(cx, cy + 4, cx + 6, cy + 10, start=200, extent=140, style="arc", outline="#1F2937", width=1.5, tags="pet")

    # INTERACTIVE PROPS & PAWS!
    if state == "typing":
        # Pop-up virtual keyboard + fast Bongo-Cat alternating paw slaps!
        ky = cy + 32
        _draw_virtual_keyboard(cx, ky, t)
        left_down = (t % 2 == 0)
        _draw_paw(cx - 20, ky + (6 if left_down else -4))
        _draw_paw(cx + 20, ky + (-4 if left_down else 6))
    elif state == "clicking":
        # Mini clickable app/file button + right paw reaching out to tap/click it!
        _draw_click_target(cx, cy, t)
        tap_down = (t % 6) in (2, 3)
        _draw_paw(cx - 18, cy + 28)
        _draw_paw(cx + 18, cy + (44 if tap_down else 31))
    elif state == "listening":
        # Both paws perched eagerly
        _draw_paw(cx - 18, cy + 24 + math.sin(t * 0.4) * 2)
        _draw_paw(cx + 18, cy + 24 - math.sin(t * 0.4) * 2)
    elif state == "thinking":
        # One paw near chin + bouncing thought dots
        _draw_paw(cx - 16, cy + 28)
        _draw_paw(cx + 12, cy + 14 + math.sin(t * 0.35) * 1.5)
        for i in range(3):
            dy = math.sin(t * 0.45 + i * 1.1) * 3
            canvas.create_oval(cx - 10 + i * 10 - 2.5, 8 + dy - 2.5, cx - 10 + i * 10 + 2.5, 8 + dy + 2.5, fill="#FBBF24", outline="#111827", width=1, tags="pet")
    elif pet_hovered and state == "idle":
        # Friendly waving paw when hovered!
        wave_y = math.sin(t * 0.55) * 5
        _draw_paw(cx - 17, cy + 29)
        _draw_paw(cx + 24, cy + 16 + wave_y)
    else:
        # Resting paws
        _draw_paw(cx - 16, cy + 29)
        _draw_paw(cx + 16, cy + 29)

    canvas.tag_raise("close_btn")
    root.after(55, draw_pet)


# Top-right close (×) badge
close_circle = canvas.create_oval(
    CANVAS_W - 24, 4, CANVAS_W - 4, 24, fill="#374151", outline="#FFFFFF", width=1.5, tags="close_btn"
)
close_text = canvas.create_text(
    CANVAS_W - 14, 14, text="×", fill="white", font=("Segoe UI", 10, "bold"), tags="close_btn"
)


def quit_app(_event=None):
    wake_stop_event.set()
    try:
        if chat_win and chat_win.winfo_exists():
            chat_win.destroy()
        toast.destroy()
        root.destroy()
    except Exception:
        pass
    os._exit(0)


def show_toast(msg, duration_ms=4500):
    global hide_job

    def _update():
        global hide_job
        toast_label.config(text=msg)
        toast.update_idletasks()
        x = root.winfo_x() - toast.winfo_reqwidth() + CANVAS_SIZE
        y = root.winfo_y() - toast.winfo_reqheight() - 6
        toast.geometry(f"+{max(10, x)}+{max(10, y)}")
        toast.deiconify()
        if hide_job:
            root.after_cancel(hide_job)
        if duration_ms:
            hide_job = root.after(duration_ms, toast.withdraw)

    root.after(0, _update)


def append_chat(sender, msg):
    def _append():
        if chat_box and chat_box.winfo_exists():
            chat_box.config(state="normal")
            chat_box.insert(tk.END, f"{sender}: {msg}\n\n")
            chat_box.see(tk.END)
            chat_box.config(state="disabled")
    root.after(0, _append)


def confirm_typing(text):
    result = {"ok": False}
    done = threading.Event()

    def _ask():
        result["ok"] = messagebox.askyesno(
            "Nova Safety Check",
            f"Type this into your active window?\n\n{text[:300]}",
            parent=root
        )
        done.set()

    root.after(0, _ask)
    done.wait()
    return result["ok"]


# 9. MULTI-STEP PLAN EXECUTOR
def execute_plan(plan, speak_reply=True):
    transcript = (plan.get("transcript") or "").strip()
    reply = (plan.get("reply") or "").strip()
    steps = plan.get("steps") or []

    if not transcript and not reply and not steps:
        show_toast("Didn't catch a command.")
        return

    if transcript:
        append_chat("You", transcript)

    action_notes = []
    if steps:
        set_pet_state("working")
        for step in steps:
            if not isinstance(step, dict):
                continue
            act = (step.get("action") or "").lower().strip()
            try:
                if act == "open_app":
                    app_lbl = (step.get("app") or "App").title()[:10]
                    set_pet_state("clicking", app_lbl)
                    time.sleep(0.35)
                    ok, note = launch_any_app(step.get("app", ""))
                    show_toast(note, duration_ms=3500)
                    time.sleep(0.25)
                    action_notes.append(note)
                elif act == "open_file":
                    set_pet_state("clicking", "File")
                    time.sleep(0.35)
                    ok, note = find_and_open_file(step.get("query", ""), step.get("folder", ""))
                    show_toast(note, duration_ms=4000)
                    time.sleep(0.25)
                    action_notes.append(note)
                elif act == "create_file":
                    set_pet_state("typing", "Writing")
                    time.sleep(0.55)
                    ok, note = create_and_open_file(
                        step.get("filename", "nova_note.txt"),
                        step.get("content", ""),
                        step.get("location", "desktop"),
                        bool(step.get("open", True)),
                    )
                    show_toast(note, duration_ms=4000)
                    time.sleep(0.25)
                    action_notes.append(note)
                elif act == "type_text":
                    ok, note = paste_or_type_text(step.get("text", ""))
                    action_notes.append(note)
                elif act == "press_keys":
                    ok, note = run_hotkey(step.get("keys", ""))
                    action_notes.append(note)
                elif act == "wait":
                    secs = min(8.0, max(0.2, float(step.get("seconds", 1.0))))
                    time.sleep(secs)
                elif act in ("web_search", "youtube_search", "open_website"):
                    target = step.get("query") or step.get("site") or ""
                    set_pet_state("clicking", "YouTube" if act == "youtube_search" else "Web")
                    time.sleep(0.35)
                    ok, note = open_web_target(act, target)
                    show_toast(note, duration_ms=3500)
                    time.sleep(0.25)
                    action_notes.append(note)
                elif act == "system":
                    set_pet_state("clicking", "System")
                    time.sleep(0.3)
                    ok, note = run_system_control(step.get("command", ""))
                    show_toast(note, duration_ms=3500)
                    time.sleep(0.2)
                    action_notes.append(note)
                elif act == "inspect_screen":
                    vision_answer = inspect_screen_with_gemini(step.get("question") or transcript or "Describe what is on screen.")
                    reply = vision_answer
                elif act == "exit":
                    append_chat("Nova", "Shutting down. Bye!")
                    if speak_reply:
                        speak("Shutting down. See you soon!")
                    root.after(0, quit_app)
                    return
            except pyautogui.FailSafeException:
                reply = "Automation stopped because your mouse hit the top-left corner."
                break
            except Exception as exc:
                logging.exception("Step %s failed: %s", act, exc)
                action_notes.append(f"Step failed: {exc}")

    final_reply = reply or (action_notes[-1] if action_notes else "Done!")
    if transcript:
        conversation_history.append({"role": "user", "content": transcript})
        conversation_history.append({"role": "assistant", "content": final_reply})

    def _show_reply():
        append_chat("Nova", final_reply)
        show_toast(final_reply, duration_ms=6500)

    if speak_reply:
        speak(final_reply, on_start=_show_reply)
    else:
        _show_reply()
    return bool(transcript or reply)


def listen_and_act(prefilled_text=None, greeting_text=None, allow_followup=True):
    global is_busy
    if is_busy:
        return
    if gemini_client is None:
        ok, msg = init_gemini_client()
        if not ok:
            set_pet_state("error")
            show_toast(msg, duration_ms=6000)
            root.after(0, open_settings_window)
            return

    is_busy = True
    try:
        if prefilled_text:
            set_pet_state("thinking")
            show_toast(f"You: {prefilled_text}", duration_ms=8000)
            plan = ask_gemini(user_text=prefilled_text)
            execute_plan(plan, speak_reply=True)
            return

        if greeting_text:
            speak(greeting_text, on_start=lambda: show_toast(greeting_text, duration_ms=3500))

        # Interactive loop: stays listening briefly for a follow-up after replying!
        max_turns = 3 if allow_followup else 1
        for turn in range(max_turns):
            set_pet_state("listening")
            prompt_msg = "Listening... speak now" if turn == 0 else "Listening for follow-up..."
            show_toast(prompt_msg, duration_ms=7000)
            wait_secs = 4.0 if turn == 0 else 3.2
            audio = record_until_silence(max_seconds=8.0, silence_duration=0.65, wait_for_speech=wait_secs)
            if audio is None:
                if turn == 0:
                    show_toast("No speech detected.")
                break

            set_pet_state("thinking")
            show_toast("Thinking...", duration_ms=10000)
            wav_bytes = audio_to_wav_bytes(audio)
            plan = ask_gemini(wav_bytes=wav_bytes)
            had_content = execute_plan(plan, speak_reply=True)
            if not had_content:
                break
    except Exception as exc:
        logging.exception("Error in listen_and_act: %s", exc)
        show_toast(f"Error: {exc}", duration_ms=5500)
    finally:
        is_busy = False
        set_pet_state("idle" if gemini_client else "error")


# 10. ALWAYS-ON WAKE WORD LISTENER (SENSITIVE & PLAYFUL)
def extract_wake_command(transcript):
    low = transcript.lower().strip()
    cleaned = re.sub(r"[^\w\s]", " ", low)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # Normalize common Whisper spacing variants
    normalized = cleaned.replace("lap top", "laptop").replace("laptops", "laptop")
    wake_words = [w.lower().strip() for w in CONFIG.get("wake_words", ["laptop", "hey laptop", "stupid laptop", "nova"]) if w.strip()]
    wake_words.sort(key=len, reverse=True)
    for ww in wake_words:
        m = re.search(r"\b" + re.escape(ww) + r"\b", normalized)
        if m:
            return True, ww, normalized[m.end():].strip()
    return False, "", ""


def wake_word_loop():
    chunk_sec = 0.08
    chunk_samples = int(SAMPLE_RATE * chunk_sec)
    pre_buffer = collections.deque(maxlen=5)

    while not wake_stop_event.is_set():
        if not CONFIG.get("wake_word_enabled") or stt_model is None or is_busy or is_speaking:
            time.sleep(0.2)
            continue

        try:
            with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=chunk_samples) as stream:
                collecting = False
                speech_frames = []
                silence_chunks = 0
                speech_chunks = 0

                while not wake_stop_event.is_set():
                    if not CONFIG.get("wake_word_enabled") or is_busy or is_speaking:
                        break

                    data, _ = stream.read(chunk_samples)
                    chunk = np.squeeze(data)
                    rms = float(np.sqrt(np.mean(chunk ** 2)))
                    threshold = float(CONFIG.get("silence_rms_threshold", 0.0045))

                    if not collecting:
                        pre_buffer.append(chunk)
                        if rms >= threshold:
                            collecting = True
                            speech_frames = list(pre_buffer)
                            speech_chunks = 1
                            silence_chunks = 0
                    else:
                        speech_frames.append(chunk)
                        if rms >= threshold:
                            speech_chunks += 1
                            silence_chunks = 0
                        else:
                            silence_chunks += 1

                        if (silence_chunks >= 6 and speech_chunks >= 2) or len(speech_frames) >= 48:
                            audio = np.concatenate(speech_frames)
                            collecting = False
                            speech_frames = []
                            pre_buffer.clear()

                            text = transcribe_wake_audio(audio)
                            if not text:
                                continue
                            logging.info("Wake listener heard: %r", text)

                            triggered, matched_ww, remainder = extract_wake_command(text)
                            if triggered:
                                logging.info("Wake word %r triggered! Remainder=%r", matched_ww, remainder)
                                play_chime("wake")
                                if remainder and len(remainder) >= 3:
                                    wav_bytes = audio_to_wav_bytes(audio)
                                    def _handle_one_shot(wb=wav_bytes):
                                        global is_busy
                                        if is_busy:
                                            return
                                        is_busy = True
                                        try:
                                            set_pet_state("thinking")
                                            show_toast("Thinking...", duration_ms=10000)
                                            plan = ask_gemini(wav_bytes=wb)
                                            execute_plan(plan, speak_reply=True)
                                        finally:
                                            is_busy = False
                                            set_pet_state("idle" if gemini_client else "error")
                                    threading.Thread(target=_handle_one_shot, daemon=True).start()
                                else:
                                    greeting = "Hey, be nice! I'm listening—what do you need?" if "stupid" in matched_ww else None
                                    threading.Thread(target=listen_and_act, kwargs={"greeting_text": greeting}, daemon=True).start()
                                break
        except Exception as exc:
            logging.warning("Wake-word stream paused: %s", exc)
            time.sleep(1.5)


# 11. INTERACTIVE CHAT WINDOW & SETTINGS
def open_chat_window():
    global chat_win, chat_box, chat_entry
    if chat_win and chat_win.winfo_exists():
        chat_win.deiconify()
        chat_win.lift()
        chat_entry.focus_set()
        return

    chat_win = tk.Toplevel(root)
    chat_win.title("Nova - Interactive Desktop Assistant")
    chat_win.attributes("-topmost", True)
    chat_win.configure(bg="#0F172A")
    w, h = 380, 440
    x = max(20, root.winfo_x() - w + CANVAS_SIZE)
    y = max(20, root.winfo_y() - h - 10)
    chat_win.geometry(f"{w}x{h}+{x}+{y}")

    header = tk.Frame(chat_win, bg="#1E293B", pady=6, padx=10)
    header.pack(side="top", fill="x")
    tk.Label(
        header, text="Nova (Desktop Automation)", bg="#1E293B", fg="#F8FAFC",
        font=("Segoe UI", 10, "bold")
    ).pack(side="left")
    tk.Button(
        header, text="Clear", bg="#334155", fg="#F8FAFC", relief="flat",
        font=("Segoe UI", 8), padx=8,
        command=lambda: (
            conversation_history.clear(),
            chat_box.config(state="normal"),
            chat_box.delete("1.0", tk.END),
            chat_box.config(state="disabled"),
        )
    ).pack(side="right")

    # Pack bottom bar BEFORE expanding chat box so buttons are never clipped
    bottom = tk.Frame(chat_win, bg="#1E293B", pady=8, padx=8)
    bottom.pack(side="bottom", fill="x")
    chat_entry = tk.Entry(
        bottom, bg="#0F172A", fg="#F8FAFC", insertbackground="#F8FAFC",
        font=("Segoe UI", 9), relief="flat"
    )
    chat_entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 6))

    def _send(_event=None):
        msg = chat_entry.get().strip()
        if not msg:
            return
        chat_entry.delete(0, tk.END)
        threading.Thread(target=listen_and_act, args=(msg,), daemon=True).start()

    chat_entry.bind("<Return>", _send)
    tk.Button(
        bottom, text="Send", bg="#2563EB", fg="white", relief="flat",
        font=("Segoe UI", 9, "bold"), padx=10, pady=4, command=_send
    ).pack(side="left", padx=(0, 4))
    tk.Button(
        bottom, text="Mic", bg="#DC2626", fg="white", relief="flat",
        font=("Segoe UI", 9, "bold"), padx=8, pady=4,
        command=lambda: threading.Thread(target=listen_and_act, daemon=True).start()
    ).pack(side="left")

    chat_box = scrolledtext.ScrolledText(
        chat_win, wrap=tk.WORD, bg="#0F172A", fg="#E2E8F0",
        font=("Segoe UI", 9), relief="flat", padx=10, pady=8, state="disabled"
    )
    chat_box.pack(side="top", fill="both", expand=True)

    chat_box.config(state="normal")
    for item in conversation_history:
        who = "You" if item["role"] == "user" else "Nova"
        chat_box.insert(tk.END, f"{who}: {item['content']}\n\n")
    chat_box.see(tk.END)
    chat_box.config(state="disabled")
    chat_entry.focus_set()


def open_settings_window():
    global settings_win
    if settings_win and settings_win.winfo_exists():
        settings_win.deiconify()
        settings_win.lift()
        return

    settings_win = tk.Toplevel(root)
    settings_win.title("Nova Settings")
    settings_win.attributes("-topmost", True)
    settings_win.configure(bg="#0F172A")
    settings_win.geometry("410x350")
    settings_win.resizable(False, False)

    pad = {"padx": 14, "pady": 5}

    tk.Label(settings_win, text="Gemini API Key:", bg="#0F172A", fg="#E2E8F0", font=("Segoe UI", 9, "bold")).pack(anchor="w", **pad)
    key_var = tk.StringVar(value=CONFIG.get("gemini_api_key", ""))
    tk.Entry(settings_win, textvariable=key_var, show="*", bg="#1E293B", fg="#F8FAFC", insertbackground="#F8FAFC").pack(fill="x", padx=14, ipady=4)

    tk.Label(settings_win, text="Gemini Model:", bg="#0F172A", fg="#E2E8F0", font=("Segoe UI", 9, "bold")).pack(anchor="w", **pad)
    model_var = tk.StringVar(value=CONFIG.get("gemini_model", "gemini-3.5-flash-lite"))
    ttk.Combobox(settings_win, textvariable=model_var, state="readonly", values=GEMINI_MODELS).pack(fill="x", padx=14)

    tk.Label(settings_win, text="Natural Voice:", bg="#0F172A", fg="#E2E8F0", font=("Segoe UI", 9, "bold")).pack(anchor="w", **pad)
    voice_var = tk.StringVar(value=CONFIG.get("voice", "en-US-AriaNeural"))
    ttk.Combobox(settings_win, textvariable=voice_var, state="readonly", values=VOICE_OPTIONS).pack(fill="x", padx=14)

    tk.Label(settings_win, text="Wake Words (comma-separated):", bg="#0F172A", fg="#E2E8F0", font=("Segoe UI", 9, "bold")).pack(anchor="w", **pad)
    ww_var = tk.StringVar(value=", ".join(CONFIG.get("wake_words", ["nova", "hey nova"])))
    tk.Entry(settings_win, textvariable=ww_var, bg="#1E293B", fg="#F8FAFC", insertbackground="#F8FAFC").pack(fill="x", padx=14, ipady=4)

    def _save():
        CONFIG["gemini_api_key"] = key_var.get().strip()
        CONFIG["gemini_model"] = model_var.get().strip() or "gemini-3.5-flash-lite"
        CONFIG["voice"] = voice_var.get().strip() or "en-US-AriaNeural"
        CONFIG["wake_words"] = [w.strip().lower() for w in ww_var.get().split(",") if w.strip()] or ["nova"]
        save_config(CONFIG)
        ok, msg = init_gemini_client()
        set_pet_state("idle" if ok else "error")
        show_toast(msg, duration_ms=5000)
        settings_win.destroy()
        if ok:
            threading.Thread(target=speak, args=("Nova is ready to automate your laptop!",), daemon=True).start()

    tk.Button(
        settings_win, text="Save & Test Voice", bg="#2563EB", fg="white", relief="flat",
        font=("Segoe UI", 9, "bold"), pady=7, command=_save
    ).pack(fill="x", padx=14, pady=16)


# 12. INTERACTION, DRAGGING, PETTING & RIGHT-CLICK MENU
drag_data = {"x": 0, "y": 0, "moved": False, "closing": False}


def on_press(event):
    if "close_btn" in canvas.gettags("current"):
        drag_data["closing"] = True
        quit_app()
        return
    drag_data["closing"] = False
    drag_data["x"] = event.x
    drag_data["y"] = event.y
    drag_data["moved"] = False


def on_drag(event):
    if drag_data["closing"]:
        return
    dx = event.x - drag_data["x"]
    dy = event.y - drag_data["y"]
    if abs(dx) > 4 or abs(dy) > 4:
        drag_data["moved"] = True
    root.geometry(f"+{root.winfo_x() + dx}+{root.winfo_y() + dy}")


def on_release(event):
    if drag_data["closing"]:
        return
    if not drag_data["moved"]:
        threading.Thread(target=listen_and_act, daemon=True).start()


def on_enter(_event):
    global pet_hovered
    pet_hovered = True


def on_leave(_event):
    global pet_hovered
    pet_hovered = False


canvas.tag_bind("close_btn", "<Enter>", lambda e: canvas.itemconfig(close_circle, fill="#EF4444"))
canvas.tag_bind("close_btn", "<Leave>", lambda e: canvas.itemconfig(close_circle, fill="#374151"))

autostart_var = tk.BooleanVar(value=is_autostart_enabled())
wake_var = tk.BooleanVar(value=bool(CONFIG.get("wake_word_enabled", True)))
confirm_var = tk.BooleanVar(value=bool(CONFIG.get("confirm_before_typing", False)))


def toggle_autostart():
    desired = autostart_var.get()
    ok, msg = set_autostart(desired)
    if not ok:
        autostart_var.set(not desired)
    show_toast(msg, duration_ms=5000)


def toggle_wake_word():
    CONFIG["wake_word_enabled"] = bool(wake_var.get())
    save_config(CONFIG)
    ww_preview = ", ".join(CONFIG.get("wake_words", ["nova"]))
    show_toast(f"Hands-free ON! Say: {ww_preview}" if CONFIG["wake_word_enabled"] else "Hands-free paused. Click Nova to speak.")


def toggle_confirm_typing():
    CONFIG["confirm_before_typing"] = bool(confirm_var.get())
    save_config(CONFIG)
    show_toast("Typing confirmation ON." if CONFIG["confirm_before_typing"] else "Full auto-typing ON (no popups).")


menu = tk.Menu(root, tearoff=0)
menu.add_command(label="Listen Now", command=lambda: threading.Thread(target=listen_and_act, daemon=True).start())
menu.add_command(label="Open Interactive Chat", command=open_chat_window)
menu.add_command(label="What's on My Screen?", command=lambda: threading.Thread(target=listen_and_act, args=("What is on my screen right now?",), daemon=True).start())
menu.add_command(label="Settings (API Key / Voice / Wake Word)...", command=open_settings_window)
menu.add_separator()
menu.add_checkbutton(label="Hands-Free Wake Word ('Nova')", variable=wake_var, command=toggle_wake_word)
menu.add_checkbutton(label="Confirm Before Typing", variable=confirm_var, command=toggle_confirm_typing)
menu.add_checkbutton(label="Start with Windows", variable=autostart_var, command=toggle_autostart)
menu.add_separator()
menu.add_command(label="Quit Nova", command=quit_app)


def on_right_click(event):
    autostart_var.set(is_autostart_enabled())
    wake_var.set(bool(CONFIG.get("wake_word_enabled", True)))
    confirm_var.set(bool(CONFIG.get("confirm_before_typing", False)))
    menu.tk_popup(event.x_root, event.y_root)


canvas.bind("<Enter>", on_enter)
canvas.bind("<Leave>", on_leave)
canvas.bind("<ButtonPress-1>", on_press)
canvas.bind("<B1-Motion>", on_drag)
canvas.bind("<ButtonRelease-1>", on_release)
canvas.bind("<Double-Button-1>", lambda e: open_chat_window())
canvas.bind("<Button-2>", quit_app)
canvas.bind("<Button-3>", on_right_click)
root.protocol("WM_DELETE_WINDOW", quit_app)


# 13. STARTUP
def initialize_services():
    global stt_model
    ok, gemini_msg = init_gemini_client()

    try:
        whisper_name = CONFIG.get("whisper_model", "tiny.en")
        show_toast("Waking up Nova...", duration_ms=6000)
        stt_model = WhisperModel(whisper_name, device="cpu", compute_type="int8")
    except Exception as exc:
        logging.exception("Wake-word model load error: %s", exc)

    threading.Thread(target=wake_word_loop, daemon=True).start()

    if ok:
        set_pet_state("idle")
        ww_preview = CONFIG.get("wake_words", ["nova"])[0].title()
        show_toast(f"Nova is awake! Say '{ww_preview}', click me to talk, or double-click to chat.", duration_ms=6000)
    else:
        set_pet_state("error")
        show_toast(gemini_msg, duration_ms=8000)
        root.after(400, open_settings_window)


draw_pet()
threading.Thread(target=initialize_services, daemon=True).start()
root.mainloop()
