"""
Daddy's Home  -  clap clap + frase  ->  setup di lavoro automatico.

clap clap + "Daddy's home":
  1. Spotify: Highway to Hell (AC/DC), a schermo intero  <- parte per prima
  2. Il PC risponde "Welcome home, boss" (voce naturale Ava)
  3. Chrome: una finestra in split view nativa, Gemini a sinistra e Claude a destra
  4. Windows Terminal (schermo intero) con Claude Code
  5. Spotify ridotto a icona, la musica continua

clap clap + "Daddy's leaving":
  musica in pausa, il PC dice "See you later, boss" e chiude Chrome e il terminale aperti da "Daddy's home".

Uso:
  pythonw daddys_home.py --tray     # icona vicino all'orologio, ascolta in background
  python daddys_home.py             # ascolta nel terminale (Ctrl+C per uscire)
  python daddys_home.py --debug     # come sopra + livelli audio e parole sentite
  python daddys_home.py --test      # lancia subito "Daddy's home", senza ascoltare
  python daddys_home.py --leave     # lancia subito "Daddy's leaving"
  python daddys_home.py --install-shortcut   # crea l'icona "Daddy's Home" sul desktop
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
STATE_FILE = HERE / "state.json"      # finestre aperte da "Daddy's home"
LOG_FILE = HERE / "daddys_home.log"   # output in modalità --tray
ICON_FILE = HERE / "icon.ico"

SPOTIFY_URI = "spotify:track:2zYzyRzz6pRmhPzyfMEC8s"  # AC/DC - Highway to Hell
SONG_TITLE_HINT = "Highway to Hell"
LEFT_URL = "https://gemini.google.com/app"   # split view: sinistra
RIGHT_URL = "https://claude.ai/new"          # split view: destra
RIGHT_TAB_HINTS = ["Claude", "claude.ai"]    # come riconoscere la scheda di destra
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
TERMINAL_DIR = str(Path.home() / "claude")   # non la home: lì Claude chiede la fiducia ogni volta

NEURAL_VOICE = "en-US-AvaNeural"             # voce naturale (Edge); altre: en-US-AndrewNeural, en-GB-RyanNeural...
VOICES_DIR = HERE / "voices"                 # frasi già generate (MP3)
VOICE = "David"                              # riserva se la voce naturale non si può generare
GREETING = "Welcome home, boss."
GOODBYE = "See you later, boss."

SAMPLE_RATE = 16000
BLOCK = 320                 # 20 ms per blocco
CLAP_THRESHOLD = 0.30       # picco minimo (0..1) per contare come battito
CLAP_OVER_NOISE = 6.0       # il picco deve superare il rumore di fondo di N volte
CLAP_REFRACTORY = 0.12      # s: ignora l'eco subito dopo un battito
DOUBLE_MIN, DOUBLE_MAX = 0.15, 0.9   # s tra il primo e il secondo battito
LISTEN_SECONDS = 5.0        # finestra per dire la frase dopo il clap clap
COOLDOWN = 20.0             # s di pausa dopo un'attivazione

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
WM_CLOSE = 0x0010
CREATE_NO_WINDOW = 0x08000000
TERMINAL_CLASS = "CASCADIA_HOSTING_WINDOW_CLASS"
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


def terminal_windows():
    return {h for h, t, c in visible_windows() if c == TERMINAL_CLASS}


def wait_new_window(list_fn, before, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        new = list_fn() - before
        if new:
            return new.pop()
        time.sleep(0.2)
    return None


def spotify_window():
    """(hwnd, titolo) della finestra principale di Spotify, oppure (None, None).
    In pausa il titolo è 'Spotify Premium/Free', mentre suona è 'Artista - Brano'.
    Cerca anche tra le finestre ridotte a icona o nascoste."""
    found = []

    def cb(hwnd, _):
        if user32.GetWindowTextLengthW(hwnd) and _process_name(hwnd) == "spotify.exe" \
                and _window_class(hwnd) == "Chrome_WidgetWin_1":
            found.append((not user32.IsWindowVisible(hwnd), hwnd, _window_title(hwnd)))
        return True

    user32.EnumWindows(ENUM_PROC(cb), 0)
    if not found:
        return None, None
    found.sort()                     # prima le finestre visibili
    return found[0][1], found[0][2]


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


def voice_file(text):
    """MP3 della frase con la voce neurale. Generato una volta sola (serve internet
    solo in quel momento) e poi riusato; il nome dipende da voce + testo, così se
    li cambi il file si rigenera da solo."""
    import hashlib
    key = hashlib.sha1(f"{NEURAL_VOICE}|{text}".encode()).hexdigest()[:10]
    path = VOICES_DIR / f"{NEURAL_VOICE}-{key}.mp3"
    if not path.exists():
        import asyncio
        import edge_tts
        VOICES_DIR.mkdir(exist_ok=True)
        tmp = path.with_suffix(".tmp")
        asyncio.run(edge_tts.Communicate(text, NEURAL_VOICE).save(str(tmp)))
        tmp.replace(path)
    return path


def play_mp3(path):
    """Riproduce un MP3 con il lettore multimediale di Windows (MCI), aspettando la fine."""
    winmm = ctypes.windll.winmm
    alias = f"dh{threading.get_ident()}"
    winmm.mciSendStringW(f'open "{path}" type mpegvideo alias {alias}', None, 0, None)
    winmm.mciSendStringW(f"play {alias} wait", None, 0, None)
    winmm.mciSendStringW(f"close {alias}", None, 0, None)


def say(text):
    """Dice la frase in background (non blocca il resto): voce neurale se
    possibile, altrimenti la voce di Windows."""
    def run():
        try:
            play_mp3(voice_file(text))
        except Exception as e:
            print(f"   (voce neurale non disponibile: {e!r}; uso {VOICE})")
            say_windows(text)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def say_windows(text):
    """Sintesi vocale di Windows (voci classiche: David, Zira, Mark)."""
    subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive",
                      "-ExecutionPolicy", "Bypass", "-File", str(HERE / "speak.ps1"),
                      "-Voice", VOICE, "-Text", text],
                     creationflags=CREATE_NO_WINDOW)

# ------------------------------------------------------------ SESSION STATE ---
def save_state(**windows):
    STATE_FILE.write_text(json.dumps({k: v for k, v in windows.items() if v}))


def load_state():
    """Finestre aperte da "Daddy's home" e ancora esistenti."""
    try:
        data = json.loads(STATE_FILE.read_text())
    except Exception:
        return {}
    expected = {"chrome": "Chrome_WidgetWin_1", "terminal": TERMINAL_CLASS}
    return {k: h for k, h in data.items()
            if k in expected and user32.IsWindow(h) and _window_class(h) == expected[k]}

# ---------------------------------------------------------------- ACTIONS ---
def start_music():
    print("🎸 Highway to Hell...")
    os.startfile(SPOTIFY_URI)
    # Se Spotify apre il brano senza farlo partire, premi Play una volta.
    start, pressed, maximized = time.time(), False, False
    while time.time() - start < 12:
        h, t = spotify_window()
        if h and not maximized and user32.IsWindowVisible(h):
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
    Restituisce l'handle della finestra.
    """
    print("🌐 Chrome split view: Gemini | Claude")
    import uiautomation as auto

    before = chrome_windows()
    subprocess.Popen([CHROME, "--new-window", LEFT_URL, RIGHT_URL], env=clean_env())
    hwnd = wait_new_window(chrome_windows, before)
    if not hwnd:
        print("   (finestra di Chrome non trovata)")
        return None
    user32.ShowWindow(hwnd, SW_MAXIMIZE)
    win = auto.ControlFromHandle(hwnd)
    try:
        btn = win.ButtonControl(Name="Open tab in split view", searchDepth=12)
        if not btn.Exists(maxSearchSeconds=8):
            print("   (pulsante split view non trovato)")
            return hwnd
        btn.GetInvokePattern().Invoke()
        # Nella lista "Choose a tab" la voce contiene titolo e indirizzo; mentre la
        # pagina carica il titolo può non essere ancora "Claude", l'indirizzo sì.
        hints = [h.lower() for h in RIGHT_TAB_HINTS]
        item = win.ListItemControl(
            searchDepth=14,
            Compare=lambda c, d: any(h in c.Name.lower() for h in hints))
        if not item.Exists(maxSearchSeconds=15):
            names = [c.Name for c, _ in auto.WalkControl(win, maxDepth=14)
                     if c.ControlTypeName == "ListItemControl"]
            print(f"   (scheda di Claude non trovata nella scelta; voci viste: {names})")
            return hwnd
        item.GetInvokePattern().Invoke()
    except Exception as e:
        print(f"   (split view non riuscita: {e})")
    return hwnd


def open_claude_terminal():
    """Come quando lo apri a mano: scheda Windows PowerShell che carica il profilo,
    così `claude` è la funzione del profilo che apre anche il pannello side-stats.
    Restituisce l'handle della finestra."""
    print("💻 Claude Code nel terminale")
    before = terminal_windows()
    subprocess.Popen(["wt.exe", "-w", "new", "--maximized", "-p", "Windows PowerShell",
                      "-d", TERMINAL_DIR,
                      "powershell.exe", "-NoLogo", "-NoExit", "-Command", "claude"],
                     env=clean_env())
    return wait_new_window(terminal_windows, before)


def daddys_home(speak=True):
    print("\n🔥 DADDY'S HOME 🔥")
    music = threading.Thread(target=start_music, daemon=True)
    music.start()           # la musica parte per prima...
    time.sleep(1.5)         # ...e il resto si carica sotto
    voice = say(GREETING) if speak else None
    chrome = open_split_view()
    terminal = open_claude_terminal()
    save_state(chrome=chrome, terminal=terminal)
    music.join(timeout=15)
    time.sleep(2)           # lascia comparire il terminale
    h, _ = spotify_window()
    if h:
        user32.ShowWindow(h, SW_MINIMIZE)   # la musica continua in sottofondo
    if voice:
        voice.join(timeout=10)
    print("✅ Pronto.\n")


def daddys_leaving(speak=True):
    print("\n👋 DADDY'S LEAVING")
    t = spotify_title()
    if t and not t.startswith("Spotify"):      # sta suonando qualcosa
        press_media_play()
        print("⏸  musica in pausa")
    voice = say(GOODBYE) if speak else None
    windows = load_state()
    for name in ("chrome", "terminal"):
        h = windows.get(name)
        if h:
            user32.PostMessageW(h, WM_CLOSE, 0, 0)
            print(f"✖  chiuso {name}")
    if not windows:
        print("   (nessuna finestra di Daddy's home da chiudere)")
    STATE_FILE.unlink(missing_ok=True)
    if voice:
        voice.join(timeout=10)              # non tagliare il saluto
    print("✅ Ciao.\n")

# --------------------------------------------------------------- LISTENER ---
def listen(debug=False, stop=None, on_status=None):
    """Ascolta il microfono finché `stop` (threading.Event) non viene impostato."""
    from vosk import Model, KaldiRecognizer, SetLogLevel
    SetLogLevel(-1)
    model = Model(str(MODEL_DIR))
    grammar = json.dumps(["daddy's home", "daddy is home", "daddy home",
                          "daddy's leaving", "daddy is leaving", "daddy leaving",
                          "daddy", "home", "leaving", "[unk]"])
    stop = stop or threading.Event()
    status = on_status or (lambda msg: None)

    audio_q = queue.Queue()

    def callback(indata, frames, t, st):
        audio_q.put(indata[:, 0].copy())

    noise = 0.01
    last_clap = 0.0
    first_clap = None
    listen_until = 0.0
    cooldown_until = 0.0
    rec = None
    last_debug = 0.0

    print("👂 In ascolto: clap clap + \"Daddy's home\" oppure \"Daddy's leaving\"")
    status("In ascolto")
    with sd.InputStream(samplerate=SAMPLE_RATE, blocksize=BLOCK, channels=1,
                        dtype="int16", callback=callback):
        while not stop.is_set():
            try:
                block = audio_q.get(timeout=0.5)
            except queue.Empty:
                continue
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
                action = None
                if "daddy" in text and "home" in text:
                    action = daddys_home
                elif "daddy" in text and "leaving" in text:
                    action = daddys_leaving
                if action:
                    rec = None
                    status("In esecuzione...")
                    action()
                    cooldown_until = time.time() + COOLDOWN
                    with audio_q.mutex:
                        audio_q.queue.clear()
                    print("👂 Di nuovo in ascolto...")
                    status("In ascolto")
                elif now > listen_until:
                    print("   ...niente frase, torno ad aspettare il clap clap")
                    rec = None
                    status("In ascolto")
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
                    status("Clap clap! Dimmi la frase...")
                    first_clap = None
                    rec = KaldiRecognizer(model, SAMPLE_RATE, grammar)
                    listen_until = now + LISTEN_SECONDS
                else:
                    first_clap = now
                    if debug:
                        print(f"   👏 battito (picco {peak:.2f})")
            elif first_clap and now - first_clap > DOUBLE_MAX:
                first_clap = None

# ------------------------------------------------------------------- TRAY ---
def make_icon_image(size=64):
    """Fulmine arancione su sfondo scuro."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size / 64
    d.rounded_rectangle([2 * s, 2 * s, 62 * s, 62 * s], radius=14 * s, fill=(24, 24, 27, 255))
    bolt = [(36, 6), (14, 36), (29, 36), (24, 58), (50, 26), (34, 26), (40, 6)]
    d.polygon([(x * s, y * s) for x, y in bolt], fill=(255, 140, 26, 255))
    return img


def ensure_icon_file():
    if not ICON_FILE.exists():
        make_icon_image(256).save(ICON_FILE, sizes=[(16, 16), (32, 32), (48, 48), (256, 256)])
    return ICON_FILE


def single_instance():
    """True se nessun altro ascoltatore è attivo (il microfono serve a uno solo)."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = wt.HANDLE
    global _MUTEX                           # resta aperto finché il processo vive
    _MUTEX = k32.CreateMutexW(None, False, "Local\\DaddysHomeListener")
    return ctypes.get_last_error() != 183   # ERROR_ALREADY_EXISTS


def run_tray():
    import pystray

    stop = threading.Event()
    icon = pystray.Icon("daddys_home", make_icon_image(), "Daddy's Home")

    def set_status(msg):
        icon.title = f"Daddy's Home - {msg}"

    def run_bg(fn):
        return lambda *_: threading.Thread(target=fn, daemon=True).start()

    def listener():
        try:
            listen(stop=stop, on_status=set_status)
        except Exception as e:
            print(f"Errore nell'ascolto: {e!r}")
            set_status(f"errore: {e}")

    def quit_app(*_):
        stop.set()
        icon.stop()

    icon.menu = pystray.Menu(
        pystray.MenuItem("Daddy's home (avvia ora)", run_bg(daddys_home), default=True),
        pystray.MenuItem("Daddy's leaving (chiudi tutto)", run_bg(daddys_leaving)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Apri log", lambda *_: os.startfile(LOG_FILE)),
        pystray.MenuItem("Esci", quit_app),
    )
    threading.Thread(target=listener, daemon=True).start()
    icon.run()


def install_shortcut():
    """Crea l'icona "Daddy's Home" sul desktop (avvio in background con icona nella barra)."""
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    icon = ensure_icon_file()
    ps = ("$d = [Environment]::GetFolderPath('Desktop'); "
          "$s = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d \"Daddy's Home.lnk\")); "
          f"$s.TargetPath = '{pythonw}'; "
          f"$s.Arguments = '\"{Path(__file__).resolve()}\" --tray'; "
          f"$s.WorkingDirectory = '{HERE}'; "
          f"$s.IconLocation = '{icon}'; "
          "$s.Description = 'Clap clap + Daddy''s home'; "
          "$s.Save(); $s.FullName")
    out = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps],
                         capture_output=True, text=True)
    print(out.stdout.strip() or out.stderr.strip())


if __name__ == "__main__":
    if "--tray" in sys.argv:
        # pythonw non ha console: tutto l'output va nel file di log
        sys.stdout = sys.stderr = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
        print(f"\n===== avvio {time.strftime('%Y-%m-%d %H:%M:%S')} =====")
    else:
        sys.stdout.reconfigure(encoding="utf-8")

    if "--test" in sys.argv:
        daddys_home()
    elif "--leave" in sys.argv:
        daddys_leaving()
    elif "--install-shortcut" in sys.argv:
        install_shortcut()
    elif not single_instance():
        print("Daddy's Home è già in ascolto (icona vicino all'orologio).")
        if "--tray" in sys.argv:
            user32.MessageBoxW(None, "Daddy's Home è già in ascolto.\n"
                               "Trovi l'icona vicino all'orologio.", "Daddy's Home", 0x40)
    elif "--tray" in sys.argv:
        run_tray()
    else:
        try:
            listen(debug="--debug" in sys.argv)
        except KeyboardInterrupt:
            print("\nCiao 👋")
