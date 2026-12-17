"""
Daddy's Home  -  battiti di mani  ->  setup di lavoro automatico.

2 battiti (clap clap) = "Daddy's home":
  1. Spotify: Highway to Hell (AC/DC), a schermo intero  <- parte per prima
  2. Il PC risponde "Welcome home, boss" (voce naturale Ava)
  3. Chrome: una finestra in split view nativa, Gemini a sinistra e Claude a destra
  4. Windows Terminal (schermo intero) con Claude Code
  5. Spotify ridotto a icona, la musica continua

3 battiti (clap clap clap) = "Daddy's leaving":
  musica in pausa, il PC dice "See you later, boss" e chiude Chrome e il terminale aperti da "Daddy's home".

Uso:
  pythonw daddys_home.py --tray     # icona vicino all'orologio, ascolta in background
  pythonw daddys_home.py --tray --go  # come sopra, ma lancia SUBITO "Daddy's home" (shortcut)
  python daddys_home.py             # ascolta nel terminale (Ctrl+C per uscire)
  python daddys_home.py --debug     # come sopra + livelli audio e battiti sentiti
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
CLAP_MIN_PEAK = 0.10        # picco minimo (0..1) di un battito
CLAP_OVER_NOISE = 12.0      # il picco del battito deve superare il rumore di fondo (rms) di N volte
CLAP_RISE = 3.0             # ...e partire di colpo: N volte il blocco precedente
DECAY_BLOCKS = 4            # blocchi (20 ms l'uno) dopo il colpo per vedere se si spegne
CLAP_DECAY = 0.35           # dopo 60-80 ms deve essere sceso sotto il 35%: voce e musica no
CLAP_REFRACTORY = 0.15      # s: ignora l'eco subito dopo un battito
DIAG_PEAK = 0.05            # diagnosi: colpi sopra questo picco finiscono nel log
RECORDINGS_DIR = HERE / "registrazioni"   # audio intorno ai colpi forti (diagnosi)
CLAP_GAP_MAX = 0.9          # s: pausa massima tra un battito e il successivo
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
class ClapCounter:
    """Riconosce i battiti di mani e li conta.

    Un battito è un suono forte, che parte di colpo e si spegne in pochi
    centesimi di secondo: la voce e la musica durano di più e vengono scartate.
    Per questo la decisione su un colpo arriva DECAY_BLOCKS blocchi dopo.
    Una serie di battiti finisce quando non ne arrivano altri per CLAP_GAP_MAX s.
    """

    def __init__(self, debug=False):
        self.debug = debug
        self.noise = 0.005          # rumore di fondo (rms), si adatta da solo
        self.recent = []            # rms degli ultimi ~2 s, per stimare il rumore
        self.prev_rms = 0.005
        self.pending = None         # (tempo, picco, rms, blocchi successivi)
        self.claps = []             # tempi dei battiti della serie in corso
        self.last_debug = 0.0
        self.last_reject = 0.0

    def feed(self, block, now):
        """Elabora un blocco; restituisce il numero di battiti quando una serie
        è finita, altrimenti None."""
        x = block.astype(np.float32) / 32768.0
        peak = float(np.abs(x).max())
        rms = float(np.sqrt(np.mean(x * x)))

        # 1) un colpo in attesa: si spegne in fretta? allora è un battito
        if self.pending is not None:
            t, p, r, after = self.pending
            after.append(rms)
            if len(after) >= DECAY_BLOCKS:
                # il battito può cadere a cavallo di due blocchi: conta il più forte
                r = max(r, after[0])
                p = max(p, self.pending_peak2)
                tail = float(np.mean(after[-2:]))
                if tail < r * CLAP_DECAY:
                    self._clap(t, p)
                else:
                    print(f"   (colpo scartato, non è un battito: picco {p:.2f}, "
                          f"coda {tail / r:.0%})")
                self.pending = None
        # 2) nuovo colpo: forte, improvviso, sopra il rumore di fondo
        elif (peak > CLAP_MIN_PEAK and peak > self.noise * CLAP_OVER_NOISE
              and rms > self.prev_rms * CLAP_RISE
              and (not self.claps or now - self.claps[-1] > CLAP_REFRACTORY)):
            self.pending = (now, peak, rms, [])
            self.pending_peak2 = 0.0
        elif peak > DIAG_PEAK and now - self.last_reject > 0.3:
            # diagnosi: un colpo forte che non è stato preso, e perché
            why = []
            if peak <= CLAP_MIN_PEAK:
                why.append(f"troppo debole (picco {peak:.2f} ≤ {CLAP_MIN_PEAK})")
            if peak <= self.noise * CLAP_OVER_NOISE:
                why.append(f"poco sopra il rumore ({peak / self.noise:.0f}x < {CLAP_OVER_NOISE:.0f}x)")
            if rms <= self.prev_rms * CLAP_RISE:
                why.append(f"non improvviso (salita {rms / max(self.prev_rms, 1e-6):.1f}x < {CLAP_RISE}x)")
            if self.claps and now - self.claps[-1] <= CLAP_REFRACTORY:
                why.append("eco del battito precedente")
            print(f"   (colpo ignorato, picco {peak:.2f}: {'; '.join(why)})")
            self.last_reject = now
        if self.pending is not None and len(self.pending[3]) == 1:
            self.pending_peak2 = peak
        # rumore di fondo = i blocchi più silenziosi degli ultimi 2 s
        # (così dopo una frase o un brano torna giù subito)
        self.recent.append(max(rms, 0.002))
        if len(self.recent) > 100:
            self.recent.pop(0)
        self.noise = float(np.percentile(self.recent, 20))
        self.prev_rms = rms

        if self.debug and now - self.last_debug > 0.5:
            print(f"   picco={peak:.2f} rumore={self.noise:.3f}")
            self.last_debug = now

        # 3) la serie è finita?
        if self.claps and self.pending is None and now - self.claps[-1] > CLAP_GAP_MAX:
            n, self.claps = len(self.claps), []
            return n
        return None

    def _clap(self, t, peak):
        if self.claps and t - self.claps[-1] > CLAP_GAP_MAX:
            self.claps = []
        self.claps.append(t)
        print(f"   👏 battito {len(self.claps)} (picco {peak:.2f})")

    def reset(self):
        self.pending, self.claps = None, []


def save_recording(blocks):
    """Salva gli ultimi secondi di audio nella cartella registrazioni (tiene gli ultimi 15)."""
    import wave
    try:
        RECORDINGS_DIR.mkdir(exist_ok=True)
        path = RECORDINGS_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}.wav"
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            w.writeframes(np.concatenate(blocks).tobytes())
        for old in sorted(RECORDINGS_DIR.glob("*.wav"))[:-15]:
            old.unlink()
    except Exception as e:
        print(f"   (non riesco a salvare l'audio: {e!r})")


def listen(debug=False, stop=None, on_status=None):
    """Ascolta il microfono finché `stop` (threading.Event) non viene impostato.
    2 battiti -> Daddy's home, 3 battiti -> Daddy's leaving."""
    stop = stop or threading.Event()
    status = on_status or (lambda msg: None)
    audio_q = queue.Queue()

    def callback(indata, frames, t, st):
        audio_q.put(indata[:, 0].copy())

    counter = ClapCounter(debug)
    cooldown_until = 0.0
    ring = []                    # ultimi 4 s di audio, per salvare i colpi forti
    dump_at, last_dump = 0.0, 0.0
    level_max, level_t = 0.0, time.time()
    print("👂 In ascolto: 👏👏 = Daddy's home, 👏👏👏 = Daddy's leaving")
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
            # diagnosi: livello massimo ogni 30 s (il microfono funziona?) e
            # audio salvato intorno a ogni colpo forte
            peak = float(np.abs(block.astype(np.float32)).max()) / 32768.0
            level_max = max(level_max, peak)
            if now - level_t > 30:
                print(f"   (microfono: picco massimo ultimi 30 s = {level_max:.2f})")
                level_max, level_t = 0.0, now
            ring.append(block)
            if len(ring) > 200:
                ring.pop(0)
            if peak > DIAG_PEAK and not dump_at and now - last_dump > 4:
                dump_at = now + 2.0
            if dump_at and now >= dump_at:
                save_recording(ring)
                dump_at, last_dump = 0.0, now
            n = counter.feed(block, now)
            if n is None:
                continue
            action = {2: daddys_home, 3: daddys_leaving}.get(n)
            if not action:
                print(f"   ({n} battiti: niente da fare, servono 2 o 3)")
                continue
            status("In esecuzione...")
            action()
            cooldown_until = time.time() + COOLDOWN
            counter.reset()
            with audio_q.mutex:
                audio_q.queue.clear()
            print("👂 Di nuovo in ascolto...")
            status("In ascolto")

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


def run_tray(go=False):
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
    if go:                                  # clic sullo shortcut: parte subito
        run_bg(daddys_home)()
    icon.run()


def install_shortcut():
    """Crea l'icona "Daddy's Home" sul desktop (avvio in background con icona nella barra)."""
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    icon = ensure_icon_file()
    ps = ("$d = [Environment]::GetFolderPath('Desktop'); "
          "$s = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d \"Daddy's Home.lnk\")); "
          f"$s.TargetPath = '{pythonw}'; "
          f"$s.Arguments = '\"{Path(__file__).resolve()}\" --tray --go'; "
          f"$s.WorkingDirectory = '{HERE}'; "
          f"$s.IconLocation = '{icon}'; "
          "$s.Description = 'Clap clap = Daddy''s home'; "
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
        if "--go" in sys.argv:              # già in ascolto: lancia comunque il setup
            daddys_home()
        elif "--tray" in sys.argv:
            user32.MessageBoxW(None, "Daddy's Home è già in ascolto.\n"
                               "Trovi l'icona vicino all'orologio.", "Daddy's Home", 0x40)
    elif "--tray" in sys.argv:
        run_tray(go="--go" in sys.argv)
    else:
        try:
            listen(debug="--debug" in sys.argv)
        except KeyboardInterrupt:
            print("\nCiao 👋")
