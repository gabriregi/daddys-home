"""
Daddy's Home  -  clap clap + "Daddy's home"  ->  setup di lavoro automatico.

Sequenza:
  1. Spotify: Highway to Hell (AC/DC)  <- parte per prima, come sottofondo
  2. Chrome: una finestra in split view nativa, Gemini a sinistra e Claude a destra
  3. Windows Terminal con Claude Code

Uso:
  python daddys_home.py            # resta in ascolto
  python daddys_home.py --debug    # stampa i livelli audio (per tarare la soglia)
  python daddys_home.py --test     # lancia subito la sequenza, senza ascoltare
"""

import ctypes
import ctypes.wintypes as wt
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import sounddevice as sd

# ----------------------------------------------------------------- CONFIG ---
HERE = Path(__file__).resolve().parent
MODEL_DIR = HERE / "model"

SPOTIFY_URI = "spotify:track:2zYzyRzz6pRmhPzyfMEC8s"  # AC/DC - Highway to Hell
SONG_TITLE_HINT = "Highway to Hell"
LEFT_URL = "https://gemini.google.com/app"   # split view: sinistra
RIGHT_URL = "https://claude.ai/new"          # split view: destra
RIGHT_TAB_HINT = "Claude"                    # testo nel titolo della scheda di destra
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
TERMINAL_DIR = str(Path.home() / "claude")   # non la home: lì Claude chiede la fiducia ogni volta

SAMPLE_RATE = 16000
BLOCK = 320                 # 20 ms per blocco
CLAP_THRESHOLD = 0.30       # picco minimo (0..1) per contare come battito
CLAP_OVER_NOISE = 6.0       # il picco deve superare il rumore di fondo di N volte
CLAP_REFRACTORY = 0.12      # s: ignora l'eco subito dopo un battito
DOUBLE_MIN, DOUBLE_MAX = 0.15, 0.9   # s tra il primo e il secondo battito
LISTEN_SECONDS = 5.0        # finestra per dire "Daddy's home" dopo il clap clap
COOLDOWN = 20.0             # s di pausa dopo l'attivazione

# ---------------------------------------------------------- WINDOWS UTILS ---
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # coordinate in pixel reali
except Exception:
    pass

VK_MEDIA_PLAY_PAUSE = 0xB3
KEYEVENTF_KEYUP = 0x2
SW_MAXIMIZE = 3
SW_MINIMIZE = 6
ENUM_PROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


def _window_title(hwnd):
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _window_class(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _process_name(hwnd):
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = kernel32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(260)
        size = wt.DWORD(260)
        kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
        return os.path.basename(buf.value).lower()
    finally:
        kernel32.CloseHandle(h)


def visible_windows():
    out = []

    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd):
            out.append((hwnd, _window_title(hwnd), _window_class(hwnd)))
        return True

    user32.EnumWindows(ENUM_PROC(cb), 0)
    return out


def chrome_windows():
    return {h for h, t, c in visible_windows()
            if c == "Chrome_WidgetWin_1" and _process_name(h) == "chrome.exe"}


def spotify_window():
    """(hwnd, titolo) della finestra principale di Spotify, oppure (None, None).
    In pausa il titolo è 'Spotify Premium/Free', mentre suona è 'Artista - Brano'."""
    for h, t, c in visible_windows():
        if _process_name(h) == "spotify.exe":
            return h, t
    return None, None


def spotify_title():
    return spotify_window()[1]


def press_media_play():
    user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, 0, 0)
    user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, KEYEVENTF_KEYUP, 0)


def clean_env():
    """Ambiente senza le variabili di una sessione Claude Code (NO_COLOR,
    CLAUDE_CODE_CHILD_SESSION, ...), nel caso lo script sia stato avviato da
    dentro Claude: altrimenti il nuovo Claude parte senza colori e senza
    salvare la conversazione."""
    return {k: v for k, v in os.environ.items()
            if not k.upper().startswith(("CLAUDE", "ANTHROPIC")) and k.upper() != "NO_COLOR"}


def open_chrome_window(urls, timeout=10):
    """Apre una nuova finestra con le schede indicate (la prima è attiva)."""
    before = chrome_windows()
    subprocess.Popen([CHROME, "--new-window", *urls], env=clean_env())
    end = time.time() + timeout
    while time.time() < end:
        new = chrome_windows() - before
        if new:
            return new.pop()
        time.sleep(0.2)
    return None

# ---------------------------------------------------------------- ACTIONS ---
def start_music():
    print("🎸 Highway to Hell...")
    os.startfile(SPOTIFY_URI)
    # Se Spotify apre il brano senza farlo partire, premi Play una volta.
    start, pressed, maximized = time.time(), False, False
    while time.time() - start < 12:
        h, t = spotify_window()
        if h and not maximized:
            user32.ShowWindow(h, SW_MAXIMIZE)
            maximized = True
        if t and SONG_TITLE_HINT.lower() in t.lower():
            return True
        if t and t.startswith("Spotify") and not pressed and time.time() - start > 4:
            press_media_play()
            pressed = True
        time.sleep(0.3)
    print("   (non sono riuscito a confermare che il brano stia suonando)")
    return False


def open_split_view():
    """Una sola finestra Chrome con la split view nativa: Gemini | Claude.

    Il pulsante "Open tab in split view" mette la scheda attiva (Gemini) a
    sinistra e a destra mostra "Choose a tab": lì scegliamo la scheda di Claude.
    """
    print("🌐 Chrome split view: Gemini | Claude")
    import uiautomation as auto

    hwnd = open_chrome_window([LEFT_URL, RIGHT_URL])
    if not hwnd:
        print("   (finestra di Chrome non trovata)")
        return
    user32.ShowWindow(hwnd, SW_MAXIMIZE)
    win = auto.ControlFromHandle(hwnd)
    try:
        btn = win.ButtonControl(Name="Open tab in split view", searchDepth=12)
        if not btn.Exists(maxSearchSeconds=8):
            print("   (pulsante split view non trovato)")
            return
        btn.GetInvokePattern().Invoke()
        item = win.ListItemControl(searchDepth=14,
                                   Compare=lambda c, d: RIGHT_TAB_HINT in c.Name)
        if not item.Exists(maxSearchSeconds=8):
            print("   (scheda di Claude non trovata nella scelta)")
            return
        item.GetInvokePattern().Invoke()
    except Exception as e:
        print(f"   (split view non riuscita: {e})")


def open_claude_terminal():
    """Come quando lo apri a mano: scheda Windows PowerShell che carica il profilo,
    così `claude` è la funzione del profilo che apre anche il pannello side-stats."""
    print("💻 Claude Code nel terminale")
    subprocess.Popen(["wt.exe", "-w", "new", "--maximized", "-p", "Windows PowerShell",
                      "-d", TERMINAL_DIR,
                      "powershell.exe", "-NoLogo", "-NoExit", "-Command", "claude"],
                     env=clean_env())


def daddys_home():
    print("\n🔥 DADDY'S HOME 🔥")
    music = threading.Thread(target=start_music, daemon=True)
    music.start()           # la musica parte per prima...
    time.sleep(1.5)         # ...e il resto si carica sotto
    open_split_view()
    open_claude_terminal()
    music.join(timeout=15)
    time.sleep(2)           # lascia comparire il terminale
    h, _ = spotify_window()
    if h:
        user32.ShowWindow(h, SW_MINIMIZE)   # la musica continua in sottofondo
    print("✅ Pronto.\n")

# --------------------------------------------------------------- LISTENER ---
def listen(debug=False):
    from vosk import Model, KaldiRecognizer, SetLogLevel
    SetLogLevel(-1)
    model = Model(str(MODEL_DIR))
    grammar = json.dumps(["daddy's home", "daddy is home", "daddy home",
                          "daddy", "home", "[unk]"])

    audio_q = queue.Queue()

    def callback(indata, frames, t, status):
        audio_q.put(indata[:, 0].copy())

    noise = 0.01
    last_clap = 0.0
    first_clap = None
    listen_until = 0.0
    cooldown_until = 0.0
    rec = None
    last_debug = 0.0

    print("👂 In ascolto: fai clap clap e poi di' \"Daddy's home\"  (Ctrl+C per uscire)")
    with sd.InputStream(samplerate=SAMPLE_RATE, blocksize=BLOCK, channels=1,
                        dtype="int16", callback=callback):
        while True:
            block = audio_q.get()
            now = time.time()
            if now < cooldown_until:
                continue

            # --- fase 2: ascolto della frase -------------------------------
            if rec is not None:
                if rec.AcceptWaveform(block.tobytes()):
                    text = json.loads(rec.Result()).get("text", "")
                else:
                    text = json.loads(rec.PartialResult()).get("partial", "")
                if debug and text:
                    print(f"   sentito: {text!r}")
                if "daddy" in text and "home" in text:
                    rec = None
                    daddys_home()
                    cooldown_until = time.time() + COOLDOWN
                    print("👂 Di nuovo in ascolto...")
                elif now > listen_until:
                    print("   ...niente frase, torno ad aspettare il clap clap")
                    rec = None
                continue

            # --- fase 1: rilevamento del doppio battito --------------------
            x = block.astype(np.float32) / 32768.0
            peak = float(np.abs(x).max())
            rms = float(np.sqrt(np.mean(x * x)))
            is_clap = (peak > CLAP_THRESHOLD and peak > noise * CLAP_OVER_NOISE
                       and now - last_clap > CLAP_REFRACTORY)
            if not is_clap:
                noise = 0.995 * noise + 0.005 * max(rms, 0.002)

            if debug and now - last_debug > 0.5:
                print(f"   picco={peak:.2f} rumore={noise:.3f}")
                last_debug = now

            if is_clap:
                last_clap = now
                if first_clap and DOUBLE_MIN <= now - first_clap <= DOUBLE_MAX:
                    print("👏👏 clap clap! Dimmi la frase...")
                    first_clap = None
                    rec = KaldiRecognizer(model, SAMPLE_RATE, grammar)
                    listen_until = now + LISTEN_SECONDS
                else:
                    first_clap = now
                    if debug:
                        print(f"   👏 battito (picco {peak:.2f})")
            elif first_clap and now - first_clap > DOUBLE_MAX:
                first_clap = None


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if "--test" in sys.argv:
        daddys_home()
    else:
        try:
            listen(debug="--debug" in sys.argv)
        except KeyboardInterrupt:
            print("\nCiao 👋")
