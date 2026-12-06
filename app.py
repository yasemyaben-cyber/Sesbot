"""
Web panelli Telegram sesli sohbet botu + Gemini AI / ElevenLabs ses (Railway uyumlu)

Ortam değişkenleri:
  API_ID, API_HASH   -> https://my.telegram.org
  PANEL_PASSWORD     -> web panel şifresi (kullanıcı adı boş bırakılabilir)
  DATA_DIR           -> kalıcı disk yolu (Railway Volume: /data)
  PORT               -> Railway otomatik verir
"""
import asyncio
import base64
import hmac
import json
import os
import random
import re
import time
from collections import deque

from aiohttp import web
from pyrogram import Client
from pyrogram.errors import FloodWait, SessionPasswordNeeded, UserAlreadyParticipant
from pytgcalls import PyTgCalls
from pytgcalls.types import AudioQuality, MediaStream, VideoQuality

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
PASSWORD = os.environ["PANEL_PASSWORD"]
DATA_DIR = os.environ.get("DATA_DIR", "/data")
PORT = int(os.environ.get("PORT", 8080))
STAGGER = float(os.environ.get("STAGGER_SEC", 2))  # hesaplar arası başlatma aralığı (sn)

MEDIA = os.path.join(DATA_DIR, "media")
DB_FILE = os.path.join(DATA_DIR, "db.json")
os.makedirs(MEDIA, exist_ok=True)

DB = {"sessions": {}, "target": None, "selected": None}
if os.path.exists(DB_FILE):
    with open(DB_FILE) as f:
        DB.update(json.load(f))

ACC = {}      # key -> {"client", "calls"}
LOGIN = {}    # bekleyen giriş
STATE = {"playing": None, "file": None, "joined": set()}


# ---------- Katılım kayıtları ----------
LOG = deque(maxlen=300)
LOG_FILE = os.path.join(DATA_DIR, "join.log")
if os.path.exists(LOG_FILE):
    with open(LOG_FILE, encoding="utf-8") as _f:
        for _line in _f.readlines()[-300:]:
            try:
                LOG.append(json.loads(_line))
            except Exception:
                pass


def log_event(key, ok, msg):
    name = ACC.get(key, {}).get("name", key)
    e = {"t": time.strftime("%d.%m %H:%M:%S"), "acc": name, "ok": ok, "msg": msg}
    LOG.append(e)
    print(("OK  " if ok else "HATA") + f" [{name}] {msg}", flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    except Exception:
        pass


def save():
    with open(DB_FILE, "w") as f:
        json.dump(DB, f)
    try:
        os.chmod(DB_FILE, 0o600)
    except Exception:
        pass


async def start_account(session):
    c = Client(f"acc{len(ACC)}", api_id=API_ID, api_hash=API_HASH,
               session_string=session, in_memory=True)
    await c.start()
    pc = PyTgCalls(c)
    await pc.start()
    me = await c.get_me()
    key = str(me.id)
    ACC[key] = {"client": c, "calls": pc,
                "name": me.first_name or me.username or key}
    if AI_OK:
        try:
            async def _h(_, u, _k=key):
                await ai_on_frames(_k, u)
            pc.on_update(fl.stream_frame(Direction.INCOMING, Device.MICROPHONE))(_h)
        except Exception as e:
            print("Ses dinleyici bağlanamadı:", e, flush=True)
    DB["sessions"][key] = session
    if DB.get("selected") not in ACC:
        DB["selected"] = key
    save()
    return key


def current():
    k = DB.get("selected")
    if k in ACC:
        return k, ACC[k]
    if ACC:
        k = next(iter(ACC))
        return k, ACC[k]
    return None, None


QUALITY = {"720": VideoQuality.HD_720p, "480": VideoQuality.SD_480p,
           "360": VideoQuality.SD_360p}
try:  # çok hafif: 240p, 15 fps (kütüphane sürümü desteklemezse 360p'ye düşer)
    from pytgcalls.types import VideoParameters
    QUALITY["240"] = VideoParameters(width=426, height=240, frame_rate=15)
except Exception:
    QUALITY["240"] = VideoQuality.SD_360p


def pick_quality(quality, n_accounts):
    """'auto' ise hesap sayısına göre kaliteyi düşürür (her hesap ayrı ffmpeg açar)."""
    if quality in QUALITY:
        return QUALITY[quality]
    if n_accounts <= 1:
        return QUALITY["720"]
    return QUALITY["480"] if n_accounts <= 3 else QUALITY["360"]


def make_stream(path, mode, quality="auto", n_accounts=1, with_video=True):
    if mode == "video" and with_video:
        kw = dict(audio_parameters=AudioQuality.HIGH,
                  video_parameters=pick_quality(quality, n_accounts))
    else:
        kw = dict(audio_parameters=AudioQuality.HIGH,
                  video_flags=MediaStream.Flags.IGNORE)
    if n_accounts > 1:
        try:  # çok hesapta her ffmpeg tek iş parçacığı kullansın (CPU çakışmasını azaltır)
            return MediaStream(path, ffmpeg_parameters="-threads 1", **kw)
        except TypeError:
            pass  # kütüphane sürümü bu parametreyi desteklemiyor
    return MediaStream(path, **kw)


async def ensure_member(key, acc):
    """Hesap grupta değilse kayıtlı link/kullanıcı adıyla otomatik katılır."""
    c = acc["client"]
    try:
        m = await c.get_chat_member(DB["target"], "me")
        if m.status.name not in ("LEFT", "BANNED"):
            return
    except Exception:
        pass  # üye değil ya da grup bu hesap için henüz bilinmiyor
    link = DB.get("target_link")
    if not link:
        raise Exception("Grupta değil ve katılma linki yok (hedefi davet linki "
                        "veya @kullanıcıadı ile kaydet)")
    for attempt in (1, 2):
        try:
            await c.join_chat(link)
            log_event(key, True, "Gruba otomatik katıldı")
            return
        except UserAlreadyParticipant:
            return
        except FloodWait as e:
            if attempt == 1 and e.value <= 20:
                await asyncio.sleep(e.value + 1)
            else:
                raise Exception(f"Telegram sınırı: {e.value} sn beklemek gerekiyor")


async def bring(targets, path=None, mode="video", quality="auto", video_limit=0):
    """Hesapları sesli sohbete sokar (path verilirse medya da oynatır).
    Dönen: (başarılı anahtarlar, {anahtar: hata})"""
    ok, errors = [], {}

    n_video = len(targets) if not video_limit else min(video_limit, len(targets))

    async def one(key, acc, idx):
        try:
            await ensure_member(key, acc)
            if path:
                with_video = (not video_limit) or idx < video_limit
                coro = acc["calls"].play(
                    DB["target"], make_stream(path, mode, quality, n_video, with_video))
            else:
                coro = acc["calls"].play(DB["target"])
            await asyncio.wait_for(coro, 90)
            STATE["joined"].add(key)
            ok.append(key)
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"[:200]
            errors[key] = msg
            log_event(key, False, "Katılamadı — " + msg)

    tasks = []
    for i, (k, a) in enumerate(targets):
        if i:
            await asyncio.sleep(STAGGER)  # her hesap bir öncekinden STAGGER sn sonra başlar
        tasks.append(asyncio.create_task(one(k, a, i)))
    await asyncio.gather(*tasks)
    return ok, errors


# ---------- Güvenlik: Basic Auth ----------
@web.middleware
async def auth(request, handler):
    h = request.headers.get("Authorization", "")
    ok = False
    if h.startswith("Basic "):
        try:
            _, _, p = base64.b64decode(h[6:]).decode().partition(":")
            ok = hmac.compare_digest(p, PASSWORD)
        except Exception:
            pass
    if not ok:
        return web.Response(status=401,
                            headers={"WWW-Authenticate": 'Basic realm="Panel"'})
    return await handler(request)


def api(fn):
    async def w(request):
        try:
            return web.json_response(await fn(request) or {"ok": True})
        except Exception as e:
            return web.json_response({"error": f"{type(e).__name__}: {e}"}, status=400)
    return w


# ---------- API ----------
@api
async def state(request):
    accs = []
    for key, a in ACC.items():
        c = a["client"]
        me = await c.get_me()
        try:
            bio = (await c.get_chat("me")).bio or ""
        except Exception:
            bio = ""
        accs.append({"key": key, "first": me.first_name or "", "last": me.last_name or "",
                     "username": me.username or "", "bio": bio})
    return {"accounts": accs, "selected": DB.get("selected"),
            "target": DB.get("target"), "playing": STATE["playing"],
            "joined": sorted(STATE["joined"]), "ai": ai_info()}


async def finish_login():
    c = LOGIN["client"]
    session = await c.export_session_string()
    await c.disconnect()
    LOGIN.clear()
    await start_account(session)


@api
async def login_phone(request):
    phone = (await request.json())["phone"].strip()
    if LOGIN.get("client"):
        await LOGIN["client"].disconnect()
    c = Client("tmp_login", api_id=API_ID, api_hash=API_HASH, in_memory=True)
    await c.connect()
    sent = await c.send_code(phone)
    LOGIN.update(client=c, phone=phone, hash=sent.phone_code_hash)
    return {"ok": True}


@api
async def login_code(request):
    code = re.sub(r"\D", "", (await request.json())["code"])
    try:
        await LOGIN["client"].sign_in(LOGIN["phone"], LOGIN["hash"], code)
    except SessionPasswordNeeded:
        return {"need_password": True}
    await finish_login()


@api
async def login_password(request):
    await LOGIN["client"].check_password((await request.json())["password"])
    await finish_login()


@api
async def profile(request):
    key = request.match_info["key"]
    d = await request.json()
    kw = {}
    if d.get("first"):
        kw["first_name"] = d["first"]
    if "last" in d:
        kw["last_name"] = d["last"]
    if "bio" in d:
        kw["bio"] = d["bio"]
    await ACC[key]["client"].update_profile(**kw)


@api
async def photo(request):
    key = request.match_info["key"]
    reader = await request.multipart()
    part = await reader.next()
    path = os.path.join(MEDIA, f"photo_{key}.jpg")
    with open(path, "wb") as f:
        while chunk := await part.read_chunk(1 << 20):
            f.write(chunk)
    await ACC[key]["client"].set_profile_photo(photo=path)
    os.remove(path)


@api
async def join(request):
    key = request.match_info["key"]
    link = (await request.json())["link"].strip()
    try:
        await ACC[key]["client"].join_chat(link)
    except UserAlreadyParticipant:
        pass


@api
async def delete(request):
    key = request.match_info["key"]
    a = ACC.pop(key, None)
    if a:
        await a["client"].stop()
    DB["sessions"].pop(key, None)
    if DB.get("selected") == key:
        DB["selected"] = next(iter(ACC), None)
    save()


@api
async def select(request):
    DB["selected"] = (await request.json())["key"]
    save()


@api
async def target(request):
    t = (await request.json())["chat"].strip()
    _, acc = current()
    if not acc:
        raise Exception("Önce hesap ekle")
    c = acc["client"]
    if "t.me/+" in t or "joinchat" in t:
        try:
            chat = await c.join_chat(t)
        except UserAlreadyParticipant:
            chat = await c.get_chat(t)
    else:
        chat = await c.get_chat(int(t) if t.lstrip("-").isdigit() else t)
    DB["target"] = chat.id
    # Diğer hesapların otomatik katılabilmesi için bir katılma yolu sakla
    link = None
    if "t.me/+" in t or "joinchat" in t:
        link = t
    elif not t.lstrip("-").isdigit():
        link = t if t.startswith(("@", "http")) else "@" + t
    elif chat.username:
        link = "@" + chat.username
    else:
        try:  # yönetici isek davet linki üretilebilir
            link = await c.export_chat_invite_link(chat.id)
        except Exception:
            link = None
    DB["target_link"] = link
    save()
    return {"title": chat.title, "autojoin": bool(link)}


@api
async def play(request):
    key, acc = current()
    if not acc:
        raise Exception("Önce hesap ekle")
    if not DB.get("target"):
        raise Exception("Önce hedef grubu seç")
    reader = await request.multipart()
    mode, path, use_all, quality, video_limit = "video", None, False, "auto", 0
    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name == "mode":
            mode = await part.text()
        elif part.name == "quality":
            quality = await part.text()
        elif part.name == "vlimit":
            v = re.sub(r"\D", "", await part.text())
            video_limit = int(v) if v else 0
        elif part.name == "all":
            use_all = (await part.text()) == "1"
        elif part.name == "file" and part.filename:
            path = os.path.join(MEDIA, f"{int(time.time())}_{os.path.basename(part.filename)}")
            with open(path, "wb") as f:
                while chunk := await part.read_chunk(1 << 20):
                    f.write(chunk)
    if not path:
        raise Exception("Dosya seçilmedi")
    targets = list(ACC.items()) if use_all else [(key, acc)]
    ok, errors = await bring(targets, path, mode, quality, video_limit)
    if not ok:
        first = next(iter(errors.values()), "bilinmeyen hata")
        raise Exception(f"Hiçbir hesap başlayamadı. {first}")
    STATE["playing"] = key if key in ok else ok[0]
    old, STATE["file"] = STATE["file"], path
    if old and old != path and os.path.exists(old):
        os.remove(old)
    return {"ok": True, "started": len(ok), "failed": len(errors)}


@api
async def joinvc(request):
    key, acc = current()
    if not acc:
        raise Exception("Önce hesap ekle")
    if not DB.get("target"):
        raise Exception("Önce hedef grubu seç")
    await acc["calls"].play(DB["target"])  # medya vermeden sadece katıl
    STATE["playing"] = key
    STATE["joined"].add(key)


@api
async def joinall(request):
    if not ACC:
        raise Exception("Önce hesap ekle")
    if not DB.get("target"):
        raise Exception("Önce hedef grubu seç")
    ok, errors = await bring(list(ACC.items()))
    if not ok:
        raise Exception("Hiçbir hesap katılamadı. " + "; ".join(errors.values())[:300])
    if STATE["playing"] not in ACC:
        STATE["playing"] = ok[0]
    return {"ok": True, "joined": len(ok), "failed": len(errors)}


@api
async def leaveall(request):
    t = DB.get("target")
    for key in list(STATE["joined"]):
        if key in ACC and t:
            try:
                await ACC[key]["calls"].leave_call(t)
            except Exception:
                pass
    ai_reset()
    STATE["joined"].clear()
    STATE["playing"] = None


@api
async def ctl(request):
    action = (await request.json())["action"]
    keys = [k for k in STATE["joined"] if k in ACC]
    if not keys:
        raise Exception("Şu an çalan yok")
    t = DB["target"]
    for k in keys:  # tüm seste olan hesaplara uygula
        pc = ACC[k]["calls"]
        try:
            if action == "pause":
                await pc.pause(t)
            elif action == "resume":
                await pc.resume(t)
            else:
                await pc.leave_call(t)
        except Exception as e:
            log_event(k, False, f"{action} başarısız — {type(e).__name__}: {e}"[:200])
    if action not in ("pause", "resume"):
        ai_reset()
        STATE["joined"].clear()
        STATE["playing"] = None


@api
async def sendall(request):
    text = ((await request.json()).get("text") or "").strip()
    if not text:
        raise Exception("Mesaj boş")
    if len(text) > 4096:
        raise Exception("Mesaj en fazla 4096 karakter olabilir")
    if not ACC:
        raise Exception("Önce hesap ekle")
    if not DB.get("target"):
        raise Exception("Önce hedef grubu seç")
    sent, failed = 0, 0
    items = list(ACC.items())
    for i, (key, a) in enumerate(items):
        try:
            await ensure_member(key, a)
            try:
                await a["client"].send_message(DB["target"], text)
            except FloodWait as e:
                if e.value > 20:
                    raise Exception(f"Telegram sınırı: {e.value} sn beklemek gerekiyor")
                await asyncio.sleep(e.value + 1)
                await a["client"].send_message(DB["target"], text)
            sent += 1
            log_event(key, True, "Mesaj gönderildi")
        except Exception as e:
            failed += 1
            log_event(key, False, f"Mesaj gönderilemedi — {type(e).__name__}: {e}"[:200])
        if i < len(items) - 1:
            await asyncio.sleep(random.uniform(2, 5))  # hesaplar arası bekleme
    if not sent:
        raise Exception("Hiçbir hesap mesaj gönderemedi (Grup sekmesindeki kayıtlara bak)")
    return {"ok": True, "sent": sent, "failed": failed}


def _read(p):
    try:
        with open(p) as f:
            return f.read().strip()
    except Exception:
        return ""


async def stats(request):  # @api kullanmaz: sık sorgulanır
    cpus = os.cpu_count() or 1
    cm = _read("/sys/fs/cgroup/cpu.max").split()
    if len(cm) == 2 and cm[0] != "max":
        try:
            cpus = round(int(cm[0]) / int(cm[1]), 2)  # konteynerin gerçek CPU limiti
        except Exception:
            pass
    throttled = 0
    for line in _read("/sys/fs/cgroup/cpu.stat").splitlines():
        if line.startswith("nr_throttled"):
            throttled = int(line.split()[1])
    ff = 0
    try:
        for pid in os.listdir("/proc"):
            if pid.isdigit() and _read(f"/proc/{pid}/comm") == "ffmpeg":
                ff += 1
    except Exception:
        pass
    try:
        load = round(os.getloadavg()[0], 2)
    except Exception:
        load = None
    return web.json_response({"cpus": cpus, "load": load, "ffmpeg": ff, "throttled": throttled})


@api
async def logs(request):
    return {"logs": list(LOG)}


# ---------- AI sesli sohbet: Gemini (duyma + cevap) + ElevenLabs (ses) ----------
# Ortam değişkenleri:
#   GEMINI_API_KEY   -> https://aistudio.google.com/apikey
#   ELEVEN_API_KEY   -> ElevenLabs API anahtarı
#   ELEVEN_VOICE_ID  -> kullanılacak ses ID'si
#   GEMINI_MODEL     -> (ops.) varsayılan gemini-2.5-flash
#   ELEVEN_MODEL     -> (ops.) varsayılan eleven_flash_v2_5 (Türkçe destekli, düşük gecikme)
#   VAD_RMS          -> (ops.) konuşma algılama eşiği, varsayılan 500 (gürültülü ortamda artır)
#   SILENCE_SEC      -> (ops.) konuşma bitti sayılması için sessizlik, varsayılan 1.0
#   FRAME_MS         -> (ops.) ses gönderme parça süresi, varsayılan 10
import array
import io
import wave

import aiohttp

try:
    from pytgcalls import filters as fl
    from pytgcalls.types import Device, Direction, ExternalMedia, RecordStream
    from pytgcalls.types.raw import AudioParameters
    AI_OK = True
except Exception as _e:  # eski pytgcalls sürümü
    AI_OK = False
    print("AI modu kapalı (pytgcalls güncel değil):", _e, flush=True)

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
ELEVEN_KEY = os.environ.get("ELEVEN_API_KEY", "")
ELEVEN_VOICE = os.environ.get("ELEVEN_VOICE_ID", "")
ELEVEN_MODEL = os.environ.get("ELEVEN_MODEL", "eleven_flash_v2_5")
RATE = 48000
FRAME_MS = int(os.environ.get("FRAME_MS", 10))
VAD_RMS = int(os.environ.get("VAD_RMS", 500))
SILENCE_SEC = float(os.environ.get("SILENCE_SEC", 1.0))
MIN_SPEECH = float(os.environ.get("MIN_SPEECH_SEC", 0.6))
MAX_SPEECH = float(os.environ.get("MAX_SPEECH_SEC", 20))

DEFAULT_PROMPT = (
    "Sen bir Telegram sesli sohbetinde insanlarla konuşan samimi, esprili bir "
    "asistansın. Türkçe konuş. Cevapların en fazla 1-2 kısa cümle olsun; çünkü "
    "sesli okunacak. Emoji, markdown ve madde işareti kullanma."
)
JSON_RULE = (
    "\n\nSana bir ses kaydı verilecek. SADECE şu JSON'u döndür: "
    '{"heard": "kayıttaki konuşmanın yazıya dökümü", "reply": "söyleyeceğin cevap"}. '
    "Kayıtta net bir konuşma yoksa (gürültü, öksürük, müzik, anlaşılmayan ses) "
    "reply alanını boş bırak."
)

AI = {"on": False, "key": None, "bufs": {}, "hist": [], "busy": False,
      "speaking": False, "task": None}
_gclient = None


def gemini():
    global _gclient
    if _gclient is None:
        from google import genai
        _gclient = genai.Client(api_key=GEMINI_KEY)
    return _gclient


def ai_info():
    ready = AI_OK and bool(GEMINI_KEY and ELEVEN_KEY and ELEVEN_VOICE)
    return {"on": AI["on"], "ready": ready,
            "prompt": DB.get("ai_prompt") or DEFAULT_PROMPT}


def rms(pcm):
    n = len(pcm) // 2
    if not n:
        return 0
    a = array.array("h")
    a.frombytes(pcm[:n * 2])
    s = a[::8] or a
    return int((sum(x * x for x in s) / len(s)) ** 0.5)


async def ai_on_frames(key, update):
    """Gruptan gelen ses parçalarını konuşana (ssrc) göre biriktirir."""
    if not AI["on"] or AI["speaking"] or key != AI["key"]:
        return
    if update.chat_id != DB.get("target"):
        return
    now = time.monotonic()
    for f in update.frames:
        pcm = getattr(f, "frame", None) or getattr(f, "data", None)
        if not pcm:
            continue
        ssrc = getattr(f, "ssrc", 0)
        loud = rms(pcm) > VAD_RMS
        b = AI["bufs"].get(ssrc)
        if b is None:
            if not loud:
                continue
            b = AI["bufs"][ssrc] = {"d": bytearray(), "last": now, "start": now}
        b["d"] += pcm
        if loud:
            b["last"] = now


async def eleven_pcm(text):
    """ElevenLabs'ten ses alır, 48 kHz mono PCM'e çevirir."""
    url = (f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVEN_VOICE}"
           "?output_format=mp3_44100_128")
    async with aiohttp.ClientSession() as s:
        async with s.post(url, headers={"xi-api-key": ELEVEN_KEY},
                          json={"text": text, "model_id": ELEVEN_MODEL},
                          timeout=aiohttp.ClientTimeout(total=40)) as r:
            if r.status != 200:
                raise Exception(f"ElevenLabs {r.status}: {(await r.text())[:150]}")
            mp3 = await r.read()
    p = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "s16le",
        "-ar", str(RATE), "-ac", "1", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL)
    out, _ = await p.communicate(mp3)
    if not out:
        raise Exception("ffmpeg ses dönüştüremedi")
    return out


async def ai_say(text):
    """Metni ElevenLabs sesiyle sesli sohbete söyler."""
    acc = ACC[AI["key"]]
    pc, t = acc["calls"], DB["target"]
    pcm = await eleven_pcm(text)
    AI["speaking"] = True
    try:
        step = RATE * 2 * FRAME_MS // 1000
        t0 = time.monotonic()
        for i in range(0, len(pcm), step):
            chunk = pcm[i:i + step]
            if len(chunk) < step:
                chunk += b"\0" * (step - len(chunk))
            await pc.send_frame(t, Device.MICROPHONE, chunk)
            wait = t0 + (i // step) * FRAME_MS / 1000 - 0.3 - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
        await asyncio.sleep(0.5)
    finally:
        AI["bufs"].clear()
        AI["speaking"] = False


async def ai_reply(pcm):
    """Konuşmayı Gemini'ye verir, cevabı ElevenLabs ile söyletir."""
    from google.genai import types
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    hist = "\n".join(AI["hist"][-12:]) or "(henüz konuşma yok)"
    resp = await gemini().aio.models.generate_content(
        model=GEMINI_MODEL,
        contents=[f"Önceki konuşma:\n{hist}\n\nAşağıdaki ses kaydı yeni mesaj.",
                  types.Part.from_bytes(data=buf.getvalue(), mime_type="audio/wav")],
        config=types.GenerateContentConfig(
            system_instruction=(DB.get("ai_prompt") or DEFAULT_PROMPT) + JSON_RULE,
            response_mime_type="application/json", temperature=0.8))
    data = json.loads(resp.text)
    heard = (data.get("heard") or "").strip()
    reply = (data.get("reply") or "").strip()
    log_event(AI["key"], True, f"Duydu: {heard[:80]} | Cevap: {reply[:80]}")
    if heard:
        AI["hist"].append("Kullanıcı: " + heard)
    if not reply:
        return
    AI["hist"].append("Sen: " + reply)
    await ai_say(reply)


async def ai_loop():
    """Sessizlik algılanan konuşmaları sırayla işler."""
    while AI["on"]:
        await asyncio.sleep(0.25)
        if AI["speaking"] or AI["busy"]:
            continue
        now = time.monotonic()
        for ssrc, b in list(AI["bufs"].items()):
            dur = len(b["d"]) / (RATE * 2)
            if now - b["last"] < SILENCE_SEC and dur < MAX_SPEECH:
                continue
            AI["bufs"].pop(ssrc, None)
            if b["last"] - b["start"] < MIN_SPEECH:
                continue
            AI["busy"] = True
            try:
                await ai_reply(bytes(b["d"]))
            except Exception as e:
                log_event(AI["key"], False, f"AI hatası — {type(e).__name__}: {e}"[:200])
            finally:
                AI["bufs"].clear()
                AI["busy"] = False
            break


def ai_reset():
    AI["on"] = False
    AI["bufs"].clear()
    t = AI.get("task")
    if t:
        t.cancel()
    AI["task"] = None


@api
async def ai_start(request):
    if not AI_OK:
        raise Exception("pytgcalls sürümü canlı sesi desteklemiyor: pip install -U py-tgcalls")
    miss = [n for n, v in (("GEMINI_API_KEY", GEMINI_KEY), ("ELEVEN_API_KEY", ELEVEN_KEY),
                           ("ELEVEN_VOICE_ID", ELEVEN_VOICE)) if not v]
    if miss:
        raise Exception("Eksik ortam değişkeni: " + ", ".join(miss))
    key, acc = current()
    if not acc:
        raise Exception("Önce hesap ekle")
    if not DB.get("target"):
        raise Exception("Önce hedef grubu seç")
    if AI["on"]:
        raise Exception("AI zaten açık")
    await ensure_member(key, acc)
    pc, t = acc["calls"], DB["target"]
    params = AudioParameters(bitrate=RATE, channels=1)
    await asyncio.wait_for(pc.play(t, MediaStream(ExternalMedia.AUDIO, params)), 90)
    await pc.record(t, RecordStream(True, params))
    AI.update(on=True, key=key, bufs={}, hist=[], busy=False, speaking=False)
    AI["task"] = asyncio.create_task(ai_loop())
    STATE["joined"].add(key)
    STATE["playing"] = key


@api
async def ai_stop(request):
    key = AI["key"]
    ai_reset()
    if key in ACC and DB.get("target"):
        try:
            await ACC[key]["calls"].leave_call(DB["target"])
        except Exception:
            pass
    STATE["joined"].discard(key)
    if STATE["playing"] == key:
        STATE["playing"] = None


@api
async def ai_say_api(request):
    if not AI["on"]:
        raise Exception("Önce AI'yı başlat")
    text = ((await request.json()).get("text") or "").strip()
    if not text:
        raise Exception("Metin boş")
    await ai_say(text[:500])


@api
async def ai_prompt(request):
    DB["ai_prompt"] = ((await request.json()).get("prompt") or "").strip()[:2000]
    save()


HTML = r"""<!doctype html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0c0f14"><title>Sesli Panel</title>
<style>
:root{--bg:#0c0f14;--s1:#151a22;--s2:#1d2430;--ln:#2a3240;--tx:#e9edf3;--mu:#8a95a6;--ac:#3d9bff;--on:#04121f;--live:#ff5238;--ok:#35c58a;--er:#ff5b5b;color-scheme:dark}
@media(prefers-color-scheme:light){:root{--bg:#eef1f5;--s1:#fff;--s2:#f2f4f8;--ln:#dde2ea;--tx:#121722;--mu:#637085;--ac:#1a73e8;--on:#fff;--live:#e5391f;--ok:#1b9a64;--er:#d93a3a;color-scheme:light}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;padding-bottom:calc(84px + env(safe-area-inset-bottom))}
.i{width:22px;height:22px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;flex:none}
header{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:max(16px,env(safe-area-inset-top)) 18px 8px;max-width:680px;margin:0 auto}
h1{margin:0;font-size:19px;font-weight:700;letter-spacing:-.02em}
.pill{display:inline-flex;align-items:center;gap:7px;border:1px solid var(--ln);background:var(--s1);border-radius:99px;padding:5px 12px;font-size:13px;color:var(--mu)}
.pill.on{color:var(--live);border-color:color-mix(in srgb,var(--live) 50%,var(--ln))}
.dot{width:9px;height:9px;border-radius:50%;background:var(--mu);flex:none}
.on .dot{background:var(--live);animation:pulse 1.6s ease-out infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 color-mix(in srgb,var(--live) 60%,transparent)}100%{box-shadow:0 0 0 10px transparent}}
main{max-width:680px;margin:0 auto;padding:8px 18px}
.tab{display:none}.tab.act{display:block}
h2{margin:0 0 4px;font-size:17px;letter-spacing:-.01em}
.card{background:var(--s1);border:1px solid var(--ln);border-radius:20px;padding:18px;margin-bottom:14px}
.hint{color:var(--mu);font-size:13.5px;margin:4px 0 10px}
.live{padding:22px 20px;border-radius:26px}
.live.on{border-color:color-mix(in srgb,var(--live) 55%,var(--ln));background:linear-gradient(180deg,color-mix(in srgb,var(--live) 12%,var(--s1)),var(--s1) 70%)}
.live .st{display:flex;align-items:center;gap:8px;font-weight:600;color:var(--mu);margin-bottom:10px}
.live.on .st{color:var(--live)}
.live h2{font-size:24px;word-break:break-all;margin-bottom:2px}
.live .sub{color:var(--mu);font-size:14px;margin-bottom:16px}
input{width:100%;padding:13px 14px;border-radius:12px;border:1px solid var(--ln);background:var(--s2);color:var(--tx);font:inherit;margin:4px 0}
input:focus,button:focus-visible,.drop:focus-within{outline:2px solid var(--ac);outline-offset:2px}
label.f{display:block;color:var(--mu);font-size:13px;margin-top:10px}
button{font:inherit;display:flex;align-items:center;justify-content:center;gap:8px;border:0;border-radius:12px;padding:13px 16px;cursor:pointer;background:var(--ac);color:var(--on);width:100%;margin:6px 0 0;font-weight:600;transition:transform .1s,opacity .2s}
button:active{transform:scale(.98)}
button.g{background:var(--s2);color:var(--tx);border:1px solid var(--ln)}
button.r{background:color-mix(in srgb,var(--er) 14%,var(--s2));color:var(--er);border:1px solid color-mix(in srgb,var(--er) 40%,var(--ln))}
button.big{padding:16px;font-size:16px;border-radius:14px}
body.busy button{opacity:.6;pointer-events:none}
.row{display:flex;gap:8px}.row>*{flex:1}
.seg{display:flex;background:var(--s2);border:1px solid var(--ln);border-radius:14px;padding:3px;margin:10px 0}
.seg button{background:none;color:var(--mu);margin:0;padding:10px;border-radius:11px}
.seg button.sel{background:var(--s1);color:var(--tx);box-shadow:0 1px 4px #0003}
.drop{display:flex;flex-direction:column;align-items:center;gap:6px;border:1.5px dashed var(--ln);border-radius:16px;padding:26px 14px;text-align:center;color:var(--mu);cursor:pointer;margin:6px 0;transition:border-color .2s,background .2s}
.drop.over,.drop.has{border-color:var(--ac);background:color-mix(in srgb,var(--ac) 8%,transparent)}
.drop input{display:none}.drop b{color:var(--tx);word-break:break-all;font-weight:600}
.bar{height:6px;background:var(--s2);border-radius:6px;overflow:hidden;margin:10px 0 0;display:none}.bar i{display:block;height:100%;width:0;background:var(--ac);transition:width .2s}
.item{display:flex;align-items:center;gap:13px;padding:14px;cursor:pointer}
.av{width:46px;height:46px;border-radius:15px;color:#fff;display:flex;align-items:center;justify-content:center;font-weight:700;font-size:19px;flex:none}
.item .n{font-weight:600}.item .s{font-size:13px;color:var(--mu)}
.badge{margin-left:auto;font-size:12px;font-weight:600;color:var(--ok);border:1px solid color-mix(in srgb,var(--ok) 50%,var(--ln));padding:3px 10px;border-radius:99px}
.empty{text-align:center;padding:30px 18px}.empty p{color:var(--mu);margin:6px 0 10px}
.notice{display:flex;align-items:center;gap:12px;padding:14px 16px;cursor:pointer;border-color:color-mix(in srgb,var(--ac) 45%,var(--ln))}
.notice span{flex:1;font-size:14px}
.steps{display:flex;gap:6px;margin:8px 0 6px}.steps i{flex:1;height:4px;border-radius:4px;background:var(--ln);transition:background .3s}.steps i.d{background:var(--ac)}
nav{position:fixed;bottom:0;left:0;right:0;display:flex;background:color-mix(in srgb,var(--s1) 92%,transparent);backdrop-filter:blur(14px);border-top:1px solid var(--ln);padding:6px 6px calc(6px + env(safe-area-inset-bottom));z-index:10}
nav a{flex:1;display:flex;flex-direction:column;align-items:center;gap:3px;padding:7px 0;color:var(--mu);font-size:12px;cursor:pointer;border-radius:12px}
nav a.act{color:var(--ac);font-weight:600;background:color-mix(in srgb,var(--ac) 10%,transparent)}
#toast{position:fixed;left:50%;bottom:calc(92px + env(safe-area-inset-bottom));transform:translate(-50%,20px);max-width:min(92vw,420px);padding:12px 18px;border-radius:14px;background:var(--tx);color:var(--bg);font-weight:500;z-index:20;opacity:0;pointer-events:none;transition:all .25s;text-align:center}
#toast.show{opacity:1;transform:translate(-50%,0)}#toast.er{background:var(--er);color:#fff}
#top{position:fixed;top:0;left:0;height:3px;width:0;background:var(--ac);z-index:30;transition:width .3s}body.busy #top{width:70%}
@media(min-width:860px){
 body{padding:0 0 0 200px}
 nav{top:0;right:auto;width:200px;flex-direction:column;justify-content:flex-start;gap:4px;padding:24px 12px;border-top:0;border-right:1px solid var(--ln)}
 nav a{flex:none;flex-direction:row;gap:12px;padding:12px 14px;font-size:15px}
 #toast{bottom:28px}
}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style></head><body>
<div id="top"></div><div id="toast" role="status"></div>
<header><h1>Sesli Panel</h1><span class="pill" id="pill"><span class="dot"></span><span id="pillT">Boşta</span></span></header>
<main>

<section class="tab act" id="t-play">
 <div id="setup"></div>
 <div class="card live" id="live"></div>
 <div class="card" id="ai"></div>
 <div class="card"><h2>Dosya oynat</h2>
  <div class="hint">Videoyu ya da sadece sesini gruptaki sesli sohbete aktar.</div>
  <div class="seg"><button id="m-video" class="sel" onclick="setMode('video')"><svg class="i" data-i="film"></svg>Video</button><button id="m-audio" onclick="setMode('audio')"><svg class="i" data-i="music"></svg>Sadece ses</button></div>
  <label class="drop" id="drop"><input type="file" id="file" accept="video/*,audio/*" onchange="fileSel()"><svg class="i" data-i="up"></svg><span id="dtxt">Dosya seç veya buraya sürükle</span><b id="fname"></b></label>
  <label class="f">Video kalitesi (donma olursa düşür)</label>
  <select id="qual" style="width:100%;padding:13px 14px;border-radius:12px;border:1px solid var(--ln);background:var(--s2);color:var(--tx);font:inherit;margin:4px 0">
   <option value="auto">Otomatik (hesap sayısına göre)</option><option value="720">720p</option><option value="480">480p</option><option value="360">360p</option><option value="240">240p 15fps (en hafif)</option></select>
  <label class="f">Videoyu açacak hesap sayısı (0 = hepsi, kalanlar sadece ses)</label>
  <input id="vlim" type="number" min="0" value="0" inputmode="numeric">
  <div class="hint" id="stats"></div>
  <div class="bar" id="bar"><i id="pbar"></i></div><div class="hint" id="pt"></div>
  <button class="big" onclick="play(true)"><svg class="i" data-i="users"></svg>Tüm hesaplarla oynat</button>
  <button class="big g" onclick="play(false)"><svg class="i" data-i="play"></svg>Sadece aktif hesapla oynat</button>
  <div class="hint">Gruba üye olmayan hesaplar otomatik katılır; katılamayanlar Grup sekmesindeki kayıtlara yazılır.</div>
 </div>
</section>

<section class="tab" id="t-acc"><div id="accs"></div></section>

<section class="tab" id="t-grp">
 <div class="card"><h2>Hedef grup</h2>
  <div class="hint">Şu anki hedef: <b id="curT">seçilmedi</b></div>
  <input id="chat" placeholder="Grup ID, @kullanıcıadı veya davet linki">
  <button onclick="setTarget()">Hedefi kaydet</button>
  <div class="hint" style="margin-top:12px">Aktif hesap grupta olmalı. Diğer hesapların otomatik katılabilmesi için davet linki veya @kullanıcıadı gir. Grupta sesli sohbet açık olmalı.</div>
 </div>
 <div class="card"><h2>Tüm hesaplardan mesaj</h2>
  <div class="hint">Mesaj hedef gruba hesaplar sırayla, aralarında 2-5 sn bekleyerek gönderilir.</div>
  <input id="msg" placeholder="Mesaj metni">
  <button onclick="sendAll()"><svg class="i" data-i="users"></svg>Tüm hesaplardan gönder</button>
 </div>
 <div class="card"><h2>Katılım kayıtları</h2>
  <div class="hint">Otomatik katılan ve katılamayan hesaplar (en yeni üstte).</div>
  <div id="logs"></div>
  <button class="g" onclick="loadLogs()">Yenile</button>
 </div>
</section>

<section class="tab" id="t-add">
 <div class="card"><h2>Hesap ekle</h2>
  <div class="steps"><i id="s1"></i><i id="s2"></i><i id="s3"></i></div>
  <div id="p1"><label class="f">Telefon numarası</label><input id="phone" type="tel" placeholder="+905551234567"><button onclick="lp()">Kod gönder</button></div>
  <div id="p2" style="display:none"><label class="f">Telegram'a gelen kod</label><input id="code" inputmode="numeric" autocomplete="one-time-code" placeholder="12345"><button onclick="lc()">Kodu onayla</button></div>
  <div id="p3" style="display:none"><label class="f">İki adımlı doğrulama şifresi</label><input id="pw" type="password"><button onclick="lw()">Şifreyi onayla</button></div>
 </div>
</section>
</main>

<nav>
 <a class="act" id="n-play" onclick="tab('play')"><svg class="i" data-i="play"></svg>Oynat</a>
 <a id="n-acc" onclick="tab('acc')"><svg class="i" data-i="users"></svg>Hesaplar</a>
 <a id="n-grp" onclick="tab('grp')"><svg class="i" data-i="target"></svg>Grup</a>
 <a id="n-add" onclick="tab('add')"><svg class="i" data-i="plus"></svg>Ekle</a>
</nav>

<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const IC={play:'<path d="M7 5l12 7-12 7z"/>',pause:'<path d="M8 5v14M16 5v14"/>',stop:'<rect x="6" y="6" width="12" height="12" rx="2"/>',mic:'<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0014 0M12 18v3"/>',users:'<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c0-3.5 3-6 6.5-6s6.5 2.5 6.5 6M16 4.5a3.5 3.5 0 010 7M18 14c2.2.6 3.5 2.6 3.5 6"/>',target:'<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="3"/>',plus:'<path d="M12 5v14M5 12h14"/>',up:'<path d="M12 16V4M7 9l5-5 5 5M4 20h16"/>',back:'<path d="M15 5l-7 7 7 7"/>',trash:'<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/>',check:'<path d="M5 12l5 5 9-10"/>',chev:'<path d="M9 5l7 7-7 7"/>',film:'<rect x="3" y="5" width="18" height="14" rx="3"/><path d="M10 9.5v5l4-2.5z"/>',music:'<path d="M9 18V6l10-2v12"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="16" r="2.5"/>'};
const svg=n=>`<svg class="i" viewBox="0 0 24 24">${IC[n]}</svg>`;
document.querySelectorAll('svg[data-i]').forEach(e=>{e.setAttribute('viewBox','0 0 24 24');e.innerHTML=IC[e.dataset.i]});
let S={accounts:[],selected:null,target:null,playing:null,joined:[]},openKey=null,mode='video',step=1;

function toast(t,ok=true){const e=$('toast');e.textContent=t;e.className='show '+(ok?'':'er');clearTimeout(toast.t);toast.t=setTimeout(()=>e.className='',3800)}
async function call(url,body,form){
 document.body.classList.add('busy');
 try{const r=await fetch(url,{method:body||form?'POST':'GET',headers:form?{}:{'Content-Type':'application/json'},body:form||(body?JSON.stringify(body):undefined)});
  const d=await r.json();if(d.error){toast(d.error,false);return null}return d}
 catch(e){toast(e.message,false);return null}
 finally{document.body.classList.remove('busy')}}

function tab(n){
 document.querySelectorAll('.tab').forEach(e=>e.classList.remove('act'));
 document.querySelectorAll('nav a').forEach(e=>e.classList.remove('act'));
 $('t-'+n).classList.add('act');$('n-'+n).classList.add('act');
 if(n==='acc'){openKey=null;renderAccs()}if(n==='grp')loadLogs();window.scrollTo(0,0)}

const nm=a=>((a.first+' '+a.last).trim()||a.username||a.key);
const hue=k=>[...String(k)].reduce((h,c)=>(h*31+c.charCodeAt(0))%360,7);
const avatar=a=>`<div class="av" style="background:hsl(${hue(a.key)} 52% 42%)">${esc(nm(a)[0]||'?').toUpperCase()}</div>`;

function render(){
 const act=S.accounts.find(a=>a.key===S.selected),pl=S.accounts.find(a=>a.key===S.playing);
 const on=!!S.playing;
 $('pill').className='pill'+(on?' on':'');$('pillT').textContent=on?'Canlı':'Boşta';
 $('curT').textContent=S.target||'seçilmedi';
 $('setup').innerHTML=!S.accounts.length?`<div class="card notice" onclick="tab('add')">${svg('plus')}<span>Başlamak için bir Telegram hesabı ekle</span>${svg('chev')}</div>`
  :!S.target?`<div class="card notice" onclick="tab('grp')">${svg('target')}<span>Oynatmak için hedef grubu seç</span>${svg('chev')}</div>`:'';
 const L=$('live');L.className='card live'+(on?' on':'');
 L.innerHTML=`<div class="st"><span class="dot"></span>${on?'Sesli sohbette canlı':'Yayın kapalı'}</div>
  <h2>${esc(S.target||'Hedef grup yok')}</h2>
  <div class="sub">${esc(on?(pl?nm(pl):'Hesap'):(act?nm(act):'Hesap yok'))} ${on?'yayında':'ile bağlanacak'}${(S.joined||[]).length>1?' · '+S.joined.length+' hesap seste':''}</div>
  ${on?`<div class="row"><button class="g" onclick="ctl('pause')">${svg('pause')}Duraklat</button><button class="g" onclick="ctl('resume')">${svg('play')}Devam et</button></div>
   <button class="r" onclick="ctl('stop')">${svg('stop')}Bitir ve çık</button>`
  :`<button class="g" onclick="joinvc()">${svg('mic')}Sadece sesli sohbete katıl</button>`}
  ${S.accounts.length>1?`<button onclick="joinall()">${svg('users')}Tüm hesapları sesli sohbete sok</button>`:''}
  ${(S.joined||[]).length>1?`<button class="r" onclick="leaveall()">${svg('stop')}Tüm hesapları çıkar</button>`:''}`;
 renderAI();renderAccs()}

function renderAccs(){
 const el=$('accs');
 if(!S.accounts.length){el.innerHTML=`<div class="card empty"><h2>Henüz hesap yok</h2><p>Sesli sohbete katılacak ilk hesabını ekle.</p><button onclick="tab('add')">${svg('plus')}Hesap ekle</button></div>`;return}
 if(openKey){
  const a=S.accounts.find(x=>x.key===openKey);if(!a){openKey=null;return renderAccs()}
  el.innerHTML=`<button class="g" style="margin:0 0 12px;width:auto" onclick="openKey=null;renderAccs()">${svg('back')}Hesaplar</button>
  <div class="card"><div class="item" style="padding:0;cursor:default">${avatar(a)}
   <div><div class="n">${esc(nm(a))}</div><div class="s">@${esc(a.username||'-')} · ${esc(a.key)}</div></div>
   ${a.key===S.selected?'<span class="badge">Aktif</span>':''}</div>
   ${a.key!==S.selected?`<button style="margin-top:14px" onclick="se('${esc(a.key)}')">${svg('check')}Aktif hesap yap</button>`:''}</div>
  <div class="card"><h2>Profil</h2>
   <label class="f">Ad</label><input id="ef" value="${esc(a.first)}">
   <label class="f">Soyad</label><input id="el" value="${esc(a.last)}">
   <label class="f">Biyografi</label><input id="eb" value="${esc(a.bio)}">
   <button onclick="sv('${esc(a.key)}')">Değişiklikleri kaydet</button></div>
  <div class="card"><h2>Profil fotoğrafı</h2><input type="file" id="ep" accept="image/*"><button onclick="ph('${esc(a.key)}')">Fotoğrafı değiştir</button></div>
  <div class="card"><h2>Gruba katıl</h2><input id="ej" placeholder="Grup linki veya @kullanıcıadı"><button onclick="jn('${esc(a.key)}')">Gruba katıl</button></div>
  <button class="r" onclick="dl('${esc(a.key)}')">${svg('trash')}Hesabı sil</button>`;return}
 el.innerHTML=S.accounts.map(a=>`<div class="card item" onclick="openKey='${esc(a.key)}';renderAccs()">
  ${avatar(a)}<div><div class="n">${esc(nm(a))}</div><div class="s">@${esc(a.username||'-')}</div></div>
  ${a.key===S.selected?'<span class="badge">Aktif</span>':`<span class="s" style="margin-left:auto;color:var(--mu)">${svg('chev')}</span>`}</div>`).join('')
  +`<button class="g" onclick="tab('add')">${svg('plus')}Yeni hesap ekle</button>`}

function renderAI(){
 const a=S.ai||{},el=$('ai');if(!el||document.activeElement===$('aip'))return;
 el.innerHTML=`<h2>AI sohbet (Gemini + ElevenLabs)</h2>
 <div class="hint">${a.ready?'Aktif hesap sesli sohbette herkesi dinler, Gemini ile anlar, ElevenLabs sesiyle cevap verir.':'GEMINI_API_KEY, ELEVEN_API_KEY ve ELEVEN_VOICE_ID ortam değişkenleri ayarlanmalı.'}</div>
 ${a.on?`<button class="r" onclick="aiStop()">${svg('stop')}AI'yı durdur</button>
  <input id="aisay" placeholder="Botun söyleyeceği metin (ses testi)"><button class="g" onclick="aiSay()">Söyle</button>`
 :`<button class="big" onclick="aiStart()">${svg('mic')}AI'yı sesli sohbete başlat</button>`}
 <label class="f">Karakter / talimat</label>
 <textarea id="aip" rows="5" style="width:100%;padding:13px 14px;border-radius:12px;border:1px solid var(--ln);background:var(--s2);color:var(--tx);font:inherit;margin:4px 0">${esc(a.prompt)}</textarea>
 <button class="g" onclick="aiPrompt()">Talimatı kaydet</button>`}
async function aiStart(){if(await call('/api/ai/start',{})){toast('AI sesli sohbete katıldı, konuşabilirsin');load()}}
async function aiStop(){if(await call('/api/ai/stop',{})){toast('AI durdu');load()}}
async function aiSay(){const t=$('aisay').value.trim();if(!t)return toast('Metin yaz',false);if(await call('/api/ai/say',{text:t}))toast('Söylendi')}
async function aiPrompt(){if(await call('/api/ai/prompt',{prompt:$('aip').value}))toast('Talimat kaydedildi')}
async function load(){const d=await call('/api/state');if(d){S=d;render()}}

async function sv(k){if(await call('/api/account/'+k+'/profile',{first:$('ef').value,last:$('el').value,bio:$('eb').value})){toast('Profil kaydedildi');load()}}
async function ph(k){const f=$('ep').files[0];if(!f)return toast('Önce bir fotoğraf seç',false);const fd=new FormData();fd.append('file',f);if(await call('/api/account/'+k+'/photo',null,fd))toast('Fotoğraf güncellendi')}
async function jn(k){if(await call('/api/account/'+k+'/join',{link:$('ej').value}))toast('Gruba katıldı')}
async function se(k){if(await call('/api/select',{key:k})){toast('Aktif hesap değişti');load()}}
async function dl(k){if(confirm('Hesap panelden silinsin mi?')&&await call('/api/account/'+k+'/delete',{})){openKey=null;toast('Hesap silindi');load()}}
async function setTarget(){const d=await call('/api/target',{chat:$('chat').value});if(d){toast('Hedef kaydedildi: '+d.title);load()}}

function setStep(n){step=n;[1,2,3].forEach(i=>{$('p'+i).style.display=i===n?'block':'none';$('s'+i).className=i<=n?'d':''})}
async function lp(){if(await call('/api/login/phone',{phone:$('phone').value})){toast('Kod gönderildi');setStep(2)}}
async function lc(){const d=await call('/api/login/code',{code:$('code').value});if(!d)return;if(d.need_password){toast('İki adımlı doğrulama şifresi gerekli');setStep(3)}else done()}
async function lw(){if(await call('/api/login/password',{password:$('pw').value}))done()}
function done(){toast('Hesap eklendi');['phone','code','pw'].forEach(i=>$(i).value='');setStep(1);load();tab('acc')}

function setMode(m){mode=m;$('m-video').className=m==='video'?'sel':'';$('m-audio').className=m==='audio'?'sel':''}
function fileSel(){const f=$('file').files[0];$('fname').textContent=f?f.name+' ('+(f.size/1048576).toFixed(1)+' MB)':'';$('dtxt').textContent=f?'Seçilen dosya':'Dosya seç veya buraya sürükle';$('drop').classList.toggle('has',!!f)}
const dz=$('drop');
['dragover','dragenter'].forEach(e=>dz.addEventListener(e,ev=>{ev.preventDefault();dz.classList.add('over')}));
['dragleave','drop'].forEach(e=>dz.addEventListener(e,()=>dz.classList.remove('over')));
dz.addEventListener('drop',ev=>{ev.preventDefault();if(ev.dataTransfer.files.length){$('file').files=ev.dataTransfer.files;fileSel()}});
function play(all){
 const f=$('file').files[0];if(!f)return toast('Önce bir dosya seç',false);
 const fd=new FormData();fd.append('mode',mode);fd.append('all',all?'1':'0');fd.append('quality',$('qual').value);fd.append('vlimit',$('vlim').value||'0');fd.append('file',f);
 const x=new XMLHttpRequest();x.open('POST','/api/play');$('bar').style.display='block';
 x.upload.onprogress=e=>{if(e.lengthComputable){const p=Math.round(e.loaded/e.total*100);$('pbar').style.width=p+'%';$('pt').textContent=p<100?'Yükleniyor %'+p:'Hesaplar sesli sohbete bağlanıyor...'}};
 x.onload=()=>{$('bar').style.display='none';$('pt').textContent='';let d={};try{d=JSON.parse(x.responseText)}catch(e){}
  if(x.status>=400||d.error)toast(d.error||'Bir hata oluştu',false);
  else if(d.failed)toast(d.started+' hesap başladı, '+d.failed+' hesap katılamadı (Grup sekmesinde kayıt var)',false);
  else toast(d.started>1?d.started+' hesapla oynatılıyor':'Oynatılıyor');
  load();if(d.failed)loadLogs()};
 x.onerror=()=>{$('bar').style.display='none';toast('Bağlantı hatası',false)};
 x.send(fd)}
async function sendAll(){const t=$('msg').value.trim();if(!t)return toast('Mesaj yaz',false);
 if(!confirm('Mesaj '+S.accounts.length+' hesaptan gruba gönderilsin mi?'))return;
 toast('Gönderiliyor, hesaplar sırayla çalışıyor...');
 const d=await call('/api/sendall',{text:t});
 if(d){toast(d.sent+' hesap gönderdi'+(d.failed?', '+d.failed+' hesap gönderemedi':''),!d.failed);if(!d.failed)$('msg').value='';loadLogs()}}
async function loadLogs(){const d=await call('/api/logs');if(!d)return;
 $('logs').innerHTML=d.logs.length?d.logs.slice().reverse().map(l=>`<div class="hint" style="color:var(${l.ok?'--ok':'--er'});margin:6px 0">${esc(l.t)} · <b>${esc(l.acc)}</b> — ${esc(l.msg)}</div>`).join(''):'<div class="hint">Henüz kayıt yok</div>'}
async function joinall(){const d=await call('/api/joinall',{});if(d){toast(d.joined+' hesap sesli sohbete girdi'+(d.failed?', '+d.failed+' hesap girilemedi':''),!d.failed);load()}}
async function leaveall(){if(await call('/api/leaveall',{})){toast('Tüm hesaplar çıktı');load()}}
async function joinvc(){if(await call('/api/join',{})){toast('Sesli sohbete katıldı');load()}}
async function ctl(a){if(await call('/api/ctl',{action:a})){toast({pause:'Duraklatıldı',resume:'Devam ediyor',stop:'Yayın bitti'}[a]);load()}}
async function loadStats(){try{const r=await fetch('/api/stats');const d=await r.json();
 $('stats').textContent='Sunucu: '+d.cpus+' çekirdek · yük '+d.load+' · ffmpeg '+d.ffmpeg+' · CPU kısılma sayısı '+d.throttled}catch(e){}}
setStep(1);load();loadStats();setInterval(loadStats,5000);
</script></body></html>
"""


async def index(request):
    return web.Response(text=HTML, content_type="text/html")


async def on_start(app):
    for k, s in list(DB["sessions"].items()):
        try:
            await start_account(s)
        except Exception as e:
            print("Hesap başlatılamadı:", k, e)


app = web.Application(middlewares=[auth], client_max_size=2 * 1024 ** 3)
app.on_startup.append(on_start)
app.add_routes([
    web.get("/", index),
    web.get("/api/state", state),
    web.post("/api/login/phone", login_phone),
    web.post("/api/login/code", login_code),
    web.post("/api/login/password", login_password),
    web.post("/api/account/{key}/profile", profile),
    web.post("/api/account/{key}/photo", photo),
    web.post("/api/account/{key}/join", join),
    web.post("/api/account/{key}/delete", delete),
    web.post("/api/select", select),
    web.post("/api/target", target),
    web.post("/api/play", play),
    web.post("/api/join", joinvc),
    web.post("/api/joinall", joinall),
    web.post("/api/leaveall", leaveall),
    web.post("/api/ctl", ctl),
    web.post("/api/sendall", sendall),
    web.post("/api/ai/start", ai_start),
    web.post("/api/ai/stop", ai_stop),
    web.post("/api/ai/say", ai_say_api),
    web.post("/api/ai/prompt", ai_prompt),
    web.get("/api/logs", logs),
    web.get("/api/stats", stats),
])

if __name__ == "__main__":
    web.run_app(app, port=PORT)
