"""
Web panelli Telegram sesli sohbet botu (Railway uyumlu)

Ortam değişkenleri:
  API_ID, API_HASH   -> https://my.telegram.org
  PANEL_PASSWORD     -> web panel şifresi (kullanıcı adı boş bırakılabilir)
  DATA_DIR           -> kalıcı disk yolu (Railway Volume: /data)
  PORT               -> Railway otomatik verir
"""
import array
import asyncio
import audioop
import base64
import difflib
import fcntl
import hmac
import io
import json
import os
import random
import re
import secrets
import struct
import termios
import time
import wave
from importlib.metadata import version as _pkgver

from aiohttp import ClientSession, FormData, WSMsgType, web
from pyrogram import Client
from pyrogram.errors import SessionPasswordNeeded, UserAlreadyParticipant
from pytgcalls import PyTgCalls
from pytgcalls.types import AudioQuality, MediaStream, VideoQuality

try:  # ses kaydı için (py-tgcalls sürümüne bağlı)
    from pytgcalls import filters as fl
    from pytgcalls.types import Device, Direction, RecordStream, StreamFrames
    CHAT_OK = True
except Exception as _e:
    print("Sohbet modu devre dışı:", _e)
    CHAT_OK = False

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
PASSWORD = os.environ["PANEL_PASSWORD"]
DATA_DIR = os.environ.get("DATA_DIR", "/data")
PORT = int(os.environ.get("PORT", 8080))
ELEVEN_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
ELEVEN_VOICE = os.environ.get("ELEVENLABS_VOICE_ID", "21m00Tcm4TlvDq8ikWAM")
GROQ_KEY = os.environ.get("GROQ_API_KEY", "")
REC_RATE = int(os.environ.get("REC_RATE", 48000))       # gelen ses örnekleme hızı
REC_CH = int(os.environ.get("REC_CHANNELS", 1))         # gelen ses kanal sayısı
VAD_THRESHOLD = int(os.environ.get("VAD_THRESHOLD", 250))
VAD_SIL = float(os.environ.get("VAD_SIL", 0.6))             # bu kadar sessizlikte cevap başlar
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "whisper-large-v3")
BARGE_THRESHOLD = int(os.environ.get("BARGE_THRESHOLD", 1200))  # araya girme: bu seviyeden yüksek ses
BARGE_MIN = float(os.environ.get("BARGE_MIN", 0.5))            # ... bu kadar süre sürerse bot susar
FILL_TEXTS = ("Hımm...", "Bir saniye ya.", "Şey... bakayım.", "Ha, evet.", "Dur bi' düşüneyim.")
FILL_CACHE = {}  # (ses, model) -> [(dosya, süre)]
MODELS = ("eleven_v3", "eleven_multilingual_v2", "eleven_flash_v2_5")  # konuşma algılama eşiği
DEFAULT_PERSONA = (
    "Sen Telegram sesli sohbetinde konuşan neşeli, samimi bir arkadaşsın. "
    "Türkçe konuş, en fazla 1 kısa cümle kur (en çok 15 kelime). Cevabında uygun yerlerde "
    "[laughs], [excited], [sighs], [whispers] gibi İngilizce duygu etiketleri kullan."
)

import shutil
MEDIA = "/tmp/media"  # geçici disk: volume'u doldurmaz
DB_FILE = os.path.join(DATA_DIR, "db.json")
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(MEDIA, exist_ok=True)
# eski volume'daki medya dosyalarını temizle (db.json'a dokunmaz)
shutil.rmtree(os.path.join(DATA_DIR, "media"), ignore_errors=True)

DB = {"sessions": {}, "target": None, "selected": None}
if os.path.exists(DB_FILE):
    with open(DB_FILE) as f:
        DB.update(json.load(f))

ACC = {}      # key -> {"client", "calls"}
LOGIN = {}    # bekleyen giriş
STATE = {"playing": None, "file": None, "all": []}  # all: sesli sohbete giren hesap anahtarları
MIC = {"token": None, "active": False}
TTS_LOCK = asyncio.Lock()
CHAT = {"on": False, "voice": None, "model": "eleven_v3", "persona": DEFAULT_PERSONA,
        "log": [], "hist": [], "bufs": {}, "busy": False, "until": 0.0,
        "stat": {"n": 0, "rms": 0, "len": 0}, "upd": {},
        "ch": REC_CH, "chk": False, "hint": "",
        "last_reply": "", "last_text": "", "last_t": 0.0,
        "spk": None, "nostream": False, "fills_on": True, "fill": [], "fill_last": None,
        "barge": True}
FIFO = os.path.join(DATA_DIR, "mic.fifo")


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
    if CHAT_OK:
        try:
            @pc.on_update()
            async def _upd(_, update):
                name = type(update).__name__
                CHAT["upd"][name] = CHAT["upd"].get(name, 0) + 1
                if isinstance(update, StreamFrames):
                    if getattr(update, "direction", Direction.INCOMING) == Direction.INCOMING:
                        await on_frames(update)
        except Exception as e:
            print("Ses dinleyici kurulamadı:", e)
    await pc.start()
    me = await c.get_me()
    key = str(me.id)
    ACC[key] = {"client": c, "calls": pc}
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
    if (not ok and request.path == "/ws/mic" and MIC.get("token")
            and hmac.compare_digest(request.query.get("t", ""), MIC["token"])):
        ok = True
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
            "target": DB.get("target"), "playing": STATE["playing"], "joined": len(STATE["all"]),
            "chat": {"on": CHAT["on"], "log": CHAT["log"][-8:], "stat": CHAT["stat"], "upd": CHAT["upd"]}}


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
    if key in STATE["all"]:
        STATE["all"].remove(key)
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
    DB["target_user"] = getattr(chat, "username", None)  # herkese açık grup kullanıcı adı
    save()
    return {"title": chat.title}


def pick_keys(raw, key):
    """Panelde seçilen hesaplar; hiçbiri seçili değilse sadece aktif hesap. Aktif hesap başta."""
    ks = [k for k in (raw or []) if k in ACC]
    if not ks:
        ks = [key]
    ks.sort(key=lambda k: k != key)
    return ks


def mark_playing(key, oks):
    for k in oks:
        if k not in STATE["all"]:
            STATE["all"].append(k)
    STATE["playing"] = key if key in oks else oks[0]


async def stream_to(path, video, keys):
    """Aynı dosyayı seçilen hesaplarda oynatır. Hesaplar tek tek (sırayla) başlatılır,
    her birinin zaman aşımı vardır: biri takılırsa diğerleri donmaz.
    Birden fazla hesapta CPU yükü artacağı için kalite otomatik düşürülür."""
    n = len(keys)
    aq = AudioQuality.HIGH if n == 1 else getattr(AudioQuality, "MEDIUM", AudioQuality.HIGH)
    vq = VideoQuality.HD_720p if n == 1 else getattr(VideoQuality, "SD_480p", VideoQuality.HD_720p)
    uname = DB.get("target_user")
    oks, errs = [], []
    for k in keys:
        a = ACC.get(k)
        if not a:
            continue
        try:
            if uname and k not in STATE["all"]:  # gruba katılmadan grubu tanıt
                try:
                    await asyncio.wait_for(a["client"].get_chat(uname), 10)
                except Exception:
                    pass
            if video:
                stream = MediaStream(path, audio_parameters=aq, video_parameters=vq)
            else:
                stream = MediaStream(path, audio_parameters=aq,
                                     video_flags=MediaStream.Flags.IGNORE)
            await asyncio.wait_for(a["calls"].play(DB["target"], stream), 40)
            oks.append(k)
        except asyncio.TimeoutError:
            errs.append(f"{k}: zaman aşımı")
        except Exception as e:
            errs.append(f"{k}: {type(e).__name__}: {str(e)[:80]}")
        if n > 1:
            await asyncio.sleep(0.5)  # ani CPU yükü olmasın
    return oks, errs


@api
async def play(request):
    key, acc = current()
    if not acc:
        raise Exception("Önce hesap ekle")
    if not DB.get("target"):
        raise Exception("Önce hedef grubu seç")
    reader = await request.multipart()
    mode, path, selkeys = "video", None, []
    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name == "mode":
            mode = await part.text()
        elif part.name == "keys":
            selkeys = [x for x in (await part.text()).split(",") if x]
        elif part.name == "file" and part.filename:
            path = os.path.join(MEDIA, f"{int(time.time())}_{os.path.basename(part.filename)}")
            with open(path, "wb") as f:
                while chunk := await part.read_chunk(1 << 20):
                    f.write(chunk)
    if not path:
        raise Exception("Dosya seçilmedi")
    keys = pick_keys(selkeys, key)
    oks, errs = await stream_to(path, mode == "video", keys)
    if not oks:
        if os.path.exists(path):
            os.remove(path)
        raise Exception(errs[0] if errs else "Oynatılamadı")
    mark_playing(key, oks)
    old, STATE["file"] = STATE["file"], path
    if old and old != path and os.path.exists(old):
        os.remove(old)
    return {"ok": len(oks), "total": len(keys), "errors": errs}


@api
async def joinvc(request):
    key, acc = current()
    if not acc:
        raise Exception("Önce hesap ekle")
    if not DB.get("target"):
        raise Exception("Önce hedef grubu seç")
    await acc["calls"].play(DB["target"])  # medya vermeden sadece katıl
    STATE["playing"] = key


@api
async def joinall(request):
    if not ACC:
        raise Exception("Önce hesap ekle")
    if not DB.get("target"):
        raise Exception("Önce hedef grubu seç")
    d = await request.json()
    want = [k for k in (d.get("keys") or []) if k in ACC] or list(ACC)  # seçim yoksa hepsi
    uname = DB.get("target_user")
    ok, errs = 0, []
    for key in want:
        a = ACC[key]
        if key in STATE["all"]:
            ok += 1
            continue
        if key == STATE["playing"]:  # zaten sesli sohbette
            STATE["all"].append(key)
            ok += 1
            continue
        try:
            if uname:  # gruba KATILMADAN grubu tanıt (hesap grubu görebilsin)
                try:
                    await a["client"].get_chat(uname)
                except Exception:
                    pass
            await a["calls"].play(DB["target"])
            STATE["all"].append(key)
            ok += 1
        except Exception as e:
            errs.append(f"{key}: {type(e).__name__}: {str(e)[:80]}")
        await asyncio.sleep(1)  # flood koruması
    if STATE["all"]:
        ck, _ = current()
        STATE["playing"] = ck if ck in STATE["all"] else STATE["all"][0]
    return {"joined": ok, "total": len(want), "errors": errs}


@api
async def voices(request):
    if not ELEVEN_KEY:
        raise Exception("ELEVENLABS_API_KEY ayarlı değil")
    async with ClientSession() as cs:
        async with cs.get("https://api.elevenlabs.io/v1/voices",
                          headers={"xi-api-key": ELEVEN_KEY}) as r:
            d = await r.json()
            if r.status != 200:  # izin yoksa liste boş döner, varsayılan sesle devam
                return {"voices": [], "default": ELEVEN_VOICE}
    return {"voices": [{"id": v["voice_id"], "name": v["name"]}
                       for v in d.get("voices", [])],
            "default": ELEVEN_VOICE}


@api
async def tts(request):
    key, acc = current()
    if not acc:
        raise Exception("Önce hesap ekle")
    if not DB.get("target"):
        raise Exception("Önce hedef grubu seç")
    if not ELEVEN_KEY:
        raise Exception("ELEVENLABS_API_KEY ayarlı değil")
    d = await request.json()
    text = (d.get("text") or "").strip()
    voice = d.get("voice") or ELEVEN_VOICE
    model = d.get("model") if d.get("model") in MODELS else "eleven_multilingual_v2"
    if not text:
        raise Exception("Metin boş")
    if len(text) > 1500:
        raise Exception("Metin en fazla 1500 karakter olabilir")
    if TTS_LOCK.locked():
        raise Exception("Önceki ses hâlâ hazırlanıyor, bekle")
    async with TTS_LOCK:  # aynı anda tek okuma: üst üste tıklama tekrar çalma yapmasın
        t0 = time.time()
        path, secs, via = await speak(text, voice, model)
        sn = round(time.time() - t0, 1)
        keys = pick_keys(d.get("keys"), key)
        oks, errs = await stream_to(path, False, keys)
        if not oks:
            raise Exception(errs[0] if errs else "Oynatılamadı")
        mark_playing(key, oks)
        old, STATE["file"] = STATE["file"], path
        if old and old != path and os.path.exists(old):
            os.remove(old)
    return {"via": via, "sn": sn, "ok": len(oks), "total": len(keys)}


def looks_stereo(data):
    """Gelen parça aslında aynı iki kanalın üst üste binmiş hali mi?"""
    a = array.array("h", data[: len(data) // 4 * 4])
    L, R = a[0::2], a[1::2]
    if not L:
        return False
    mean = sum(abs(x) for x in L) / len(L)
    if mean < 100:
        return False
    diff = sum(abs(x - y) for x, y in zip(L, R)) / len(L)
    return diff < mean * 0.002


def make_wav(pcm):
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(CHAT["ch"])
        w.setsampwidth(2)
        w.setframerate(REC_RATE)
        w.writeframes(pcm)
    return bio.getvalue()


async def groq_stt(wav):
    fd = FormData()
    fd.add_field("file", wav, filename="a.wav", content_type="audio/wav")
    fd.add_field("model", WHISPER_MODEL)
    fd.add_field("language", "tr")
    fd.add_field("response_format", "json")
    fd.add_field("temperature", "0")
    fd.add_field("prompt", ("Türkçe günlük sohbet. " + CHAT["hint"])[:400])
    async with ClientSession() as cs:
        async with cs.post("https://api.groq.com/openai/v1/audio/transcriptions",
                           headers={"Authorization": f"Bearer {GROQ_KEY}"}, data=fd) as r:
            d = await r.json()
            if r.status != 200:
                raise Exception(f"Groq STT {r.status}: {str(d)[:150]}")
    return (d.get("text") or "").strip()


HALLU = ("altyazı", "abone ol", "izlediğiniz", "sonraki videoda", "subtitles", "amara.org")


async def groq_model():
    if CHAT.get("llm"):
        return CHAT["llm"]
    pick = os.environ.get("GROQ_MODEL")
    if not pick:
        async with ClientSession() as cs:
            async with cs.get("https://api.groq.com/openai/v1/models",
                              headers={"Authorization": f"Bearer {GROQ_KEY}"}) as r:
                d = await r.json()
                if r.status != 200:
                    raise Exception(f"Groq modeller {r.status}: {str(d)[:150]}")
        ids = [m["id"] for m in d.get("data", [])]
        for p in ("llama-3.3-70b-versatile", "llama-3.1-8b-instant",
                  "openai/gpt-oss-20b", "openai/gpt-oss-120b"):
            if p in ids:
                pick = p
                break
        else:
            skip = ("whisper", "guard", "tts", "playai", "orpheus", "distil")
            ok = [i for i in ids if not any(k in i.lower() for k in skip)]
            if not ok:
                raise Exception("Groq hesabında uygun model bulunamadı")
            pick = ok[0]
    CHAT["llm"] = pick
    CHAT["log"].append(["Model", pick])
    return pick


async def groq_chat(text):
    msgs = [{"role": "system", "content": CHAT["persona"]}] + CHAT["hist"][-6:]
    msgs.append({"role": "user", "content": text})
    model = await groq_model()
    extra = {"reasoning_effort": "low"} if "gpt-oss" in model else {}
    async with ClientSession() as cs:
        async with cs.post("https://api.groq.com/openai/v1/chat/completions",
                           headers={"Authorization": f"Bearer {GROQ_KEY}"},
                           json={"model": model, "messages": msgs,
                                 "max_tokens": 700, "temperature": 0.8, **extra}) as r:
            d = await r.json()
            if r.status != 200:
                raise Exception(f"Groq {r.status}: {str(d)[:150]}")
    reply = (d["choices"][0]["message"].get("content") or "").strip()
    reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.S).strip()
    if not reply:
        raise Exception(f"{model} boş cevap döndürdü")
    CHAT["hist"] += [{"role": "user", "content": text}, {"role": "assistant", "content": reply}]
    CHAT["hist"] = CHAT["hist"][-12:]
    return reply


async def eleven_speak(text, voice, model):
    async with ClientSession() as cs:
        async with cs.post(
                f"https://api.elevenlabs.io/v1/text-to-speech/{voice or ELEVEN_VOICE}?output_format=mp3_44100_128",
                headers={"xi-api-key": ELEVEN_KEY},
                json={"text": text, "model_id": model}) as r:
            if r.status != 200:
                raise Exception(f"ElevenLabs {r.status}: {(await r.text())[:150]}")
            audio = await r.read()
    path = os.path.join(MEDIA, f"chat_{int(time.time() * 1000)}.mp3")
    with open(path, "wb") as f:
        f.write(audio)
    return path, len(audio) / 16000  # mp3 128kbps ~ 16000 bayt/sn


async def speak(text, voice, model):
    """(dosya, süre, kaynak) döndürür."""
    p, secs = await eleven_speak(text, voice, model)
    return p, secs, "elevenlabs"


STOP_RE = re.compile(r"\b(sus|kes|dur|sessiz|yeter|kapat)\b")


def _norm(t):
    return re.sub(r"[^\w ]", "", t.replace("İ", "i").replace("I", "ı").lower()).strip()


async def stop_playback():
    sp = CHAT.get("spk")
    if sp and not sp.done():
        sp.cancel()  # akan sesi kes
    key, acc = current()
    try:
        await acc["calls"].pause(DB["target"])
    except Exception:
        pass
    CHAT["until"] = 0.0


def _unread(fd):
    return struct.unpack("i", fcntl.ioctl(fd, termios.FIONREAD, b"\0\0\0\0"))[0]


async def _pump(text, voice, model, started):
    """ElevenLabs sesini parça parça FIFO'ya yazar; ilk parça gelince konuşma başlar."""
    key, acc = current()
    path = os.path.join(MEDIA, f"spk_{int(time.time() * 1000)}.fifo")
    fd = play_t = None
    sent, t_first = 0, None
    try:
        os.mkfifo(path)
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        try:
            fcntl.fcntl(fd, 1031, 1 << 20)  # F_SETPIPE_SZ: büyük tampon
        except Exception:
            pass
        url = (f"https://api.elevenlabs.io/v1/text-to-speech/{voice or ELEVEN_VOICE}"
               f"/stream?output_format=mp3_44100_128")
        async with ClientSession() as cs:
            async with cs.post(url, headers={"xi-api-key": ELEVEN_KEY},
                               json={"text": text, "model_id": model}) as r:
                if r.status != 200:
                    raise Exception(f"ElevenLabs {r.status}: {(await r.text())[:150]}")
                stream = MediaStream(path, audio_parameters=AudioQuality.HIGH,
                                     video_flags=MediaStream.Flags.IGNORE)
                try:
                    await acc["calls"].resume(DB["target"])
                except Exception:
                    pass
                play_t = asyncio.ensure_future(acc["calls"].play(DB["target"], stream))
                CHAT["until"] = time.time() + 120  # konuşurken: araya girme/durdurma dinlenir
                deadline = time.time() + 90
                async for chunk in r.content.iter_chunked(4096):
                    if play_t.done() and not play_t.cancelled() and play_t.exception():
                        raise play_t.exception()
                    off = 0
                    while off < len(chunk):
                        if time.time() > deadline:
                            raise Exception("ses akışı zaman aşımı")
                        try:
                            off += os.write(fd, chunk[off:])
                        except BlockingIOError:
                            await asyncio.sleep(0.02)  # tampon dolu: bekle, parça atlama
                    sent += len(chunk)
                    if t_first is None:
                        t_first = time.time()
                        if not started.done():
                            started.set_result(True)
        if not sent:
            raise Exception("ElevenLabs boş ses döndürdü")
        CHAT["until"] = t_first + sent / 16000 + 1.0  # mp3 128kbps ~ 16000 bayt/sn
        end = time.time() + sent / 16000 + 5
        while time.time() < end and _unread(fd) > 0:  # ffmpeg okuyup bitirene kadar bekle
            await asyncio.sleep(0.1)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        if not started.done():
            started.set_exception(e)
        else:
            CHAT["log"].append(["Hata", f"ses akışı: {type(e).__name__}: {e}"[:200]])
            CHAT["until"] = 0.0
    finally:
        if fd is not None:
            try:
                os.close(fd)  # yazıcı kapanır -> ffmpeg dosya sonunu görür
            except Exception:
                pass
        if play_t and not play_t.done():
            await asyncio.sleep(0.5)
            if not play_t.done():
                play_t.cancel()
        try:
            os.remove(path)
        except Exception:
            pass


async def speak_stream(text, voice, model):
    """Akışlı konuşma: ilk ses parçası gelince döner, kalanı arka planda akar."""
    old = CHAT.get("spk")
    if old and not old.done():
        old.cancel()
    started = asyncio.get_running_loop().create_future()
    task = asyncio.ensure_future(_pump(text, voice, model, started))
    CHAT["spk"] = task

    def _done(t):
        if not started.done():
            started.set_exception(Exception("ses akışı başlamadı"))
    task.add_done_callback(_done)
    await asyncio.wait_for(started, 20)


async def play_file_reply(reply, t0, t1, t2):
    """Yedek yol: sesi tamamen üretip dosya olarak çalar (akış çalışmazsa)."""
    path, secs, via = await speak(reply, CHAT["voice"], CHAT["model"])
    t3 = time.time()
    key, acc = current()
    stream = MediaStream(path, audio_parameters=AudioQuality.HIGH,
                         video_flags=MediaStream.Flags.IGNORE)
    try:
        await acc["calls"].resume(DB["target"])  # durdurulduysa devam ettir
    except Exception:
        pass
    await acc["calls"].play(DB["target"], stream)
    t4 = time.time()
    CHAT["log"].append(["Süre", f"yazıya çevirme {t1-t0:.1f}s • cevap {t2-t1:.1f}s • "
                                f"ses üretme {t3-t2:.1f}s • oynatma {t4-t3:.1f}s • {via} (dosya)"])
    CHAT["until"] = time.time() + secs + 1.0  # konuşurken dinleme
    old, STATE["file"] = STATE["file"], path
    if old and old != path and os.path.exists(old):
        os.remove(old)


async def gen_fillers(voice, model):
    """Dolgu seslerini (hımm, bir saniye...) önceden üretir; aynı ses/model için tekrar kullanılır."""
    ck = (voice or ELEVEN_VOICE, model)
    lst = FILL_CACHE.setdefault(ck, [])
    CHAT["fill"] = lst
    if lst:
        return
    warned = False
    for t in FILL_TEXTS:
        try:
            p, secs = await eleven_speak(t, voice, model)
            lst.append((p, secs))
        except Exception as e:
            if not warned:
                CHAT["log"].append(["Uyarı", f"dolgu sesi üretilemedi: {str(e)[:100]}"])
                warned = True


async def delayed_filler(fs):
    await asyncio.sleep(0.7)  # cevap bu sürede hazırsa dolgu hiç çalmaz
    cands = [f for f in CHAT["fill"] if f[0] != CHAT.get("fill_last")] or list(CHAT["fill"])
    if not cands:
        return
    path, secs = random.choice(cands)
    fs["started"] = True
    CHAT["fill_last"] = path
    key, acc = current()
    try:
        await acc["calls"].resume(DB["target"])
    except Exception:
        pass
    stream = MediaStream(path, audio_parameters=AudioQuality.HIGH,
                         video_flags=MediaStream.Flags.IGNORE)
    await acc["calls"].play(DB["target"], stream)
    fs["end"] = time.time() + secs
    CHAT["until"] = fs["end"] + 0.3


async def finish_filler(task, fs):
    if not fs["started"]:
        task.cancel()  # cevap erken geldi, dolguya gerek yok
        return
    try:
        await asyncio.wait_for(asyncio.shield(task), 5)
    except Exception:
        pass
    wait = fs["end"] - time.time()
    if wait > 0:
        await asyncio.sleep(wait)  # dolgu bitsin, cevap üstüne binmesin


async def respond(pcm, playing=False):
    try:
        pcm = pcm[: len(pcm) // 2 * 2]
        rms = audioop.rms(pcm, 2)
        if 0 < rms < 3000:  # sessiz sesleri yükselt
            pcm = audioop.mul(pcm, 2, min(8.0, 3000 / rms))
        t0 = time.time()
        text = await groq_stt(make_wav(pcm))
        t1 = time.time()
        low = text.lower()
        if len(text) < 3 or (len(text) < 80 and any(k in low for k in HALLU)):
            if text:
                CHAT["log"].append(["Yok sayıldı", text])
            return
        n = _norm(text)
        if STOP_RE.search(n) and len(n.split()) <= 4:  # "sus", "sesini kes", "dur"...
            await stop_playback()
            CHAT["log"].append(["Komut", f"durduruldu ({text})"])
            return
        if playing:
            return  # bot konuşurken sadece durdurma komutu dinlenir
        if CHAT["last_reply"] and difflib.SequenceMatcher(None, n, CHAT["last_reply"]).ratio() > 0.55:
            CHAT["log"].append(["Yankı", f"yok sayıldı ({text})"])
            return
        if n == CHAT["last_text"] and time.time() - CHAT["last_t"] < 15:
            return
        CHAT["last_text"], CHAT["last_t"] = n, time.time()
        CHAT["log"].append(["Duyulan", text])
        fs = {"started": False, "end": 0.0}
        filler_t = None
        if CHAT.get("fills_on") and CHAT.get("fill"):
            filler_t = asyncio.ensure_future(delayed_filler(fs))
        try:
            reply = await groq_chat(text)
        except BaseException:
            if filler_t:
                filler_t.cancel()
            raise
        if filler_t:
            await finish_filler(filler_t, fs)
        t2 = time.time()
        CHAT["last_reply"] = _norm(re.sub(r"\[[a-zA-Z ]+\]", "", reply))
        CHAT["log"].append(["Cevap", reply])
        try:
            if CHAT.get("nostream"):
                raise Exception("akış kapalı")
            await speak_stream(reply, CHAT["voice"], CHAT["model"])
            t3 = time.time()
            CHAT["log"].append(["Süre", f"yazıya çevirme {t1-t0:.1f}s • cevap {t2-t1:.1f}s • "
                                        f"ilk ses {t3-t2:.1f}s • akış"])
        except Exception as e:
            if str(e).startswith("ElevenLabs 4"):
                CHAT["nostream"] = True  # bu model/ses akışı desteklemiyor: dosyaya geç
            if str(e) != "akış kapalı":
                CHAT["log"].append(["Uyarı", f"akış olmadı, dosya yöntemi: {str(e)[:100]}"])
            await play_file_reply(reply, t0, t1, t2)
    except Exception as e:
        CHAT["log"].append(["Hata", f"{type(e).__name__}: {e}"[:200]])
    finally:
        CHAT["log"] = CHAT["log"][-20:]
        CHAT["busy"] = False


async def on_frames(update):
    try:
        await _on_frames(update)
    except Exception as e:
        CHAT["log"].append(["Hata", f"dinleyici: {type(e).__name__}: {e}"[:200]])
        CHAT["log"] = CHAT["log"][-20:]


async def _on_frames(update):
    if CHAT["on"]:  # tanı bilgisi: ses geliyor mu, seviyesi ne?
        for fr in getattr(update, "frames", []):
            d = fr.frame[: len(fr.frame) // 2 * 2]
            CHAT["stat"]["n"] += 1
            CHAT["stat"]["len"] = len(fr.frame)
            if d:
                CHAT["stat"]["rms"] = max(audioop.rms(d, 2), CHAT["stat"]["rms"] // 2)
    if not CHAT["on"] or CHAT["busy"]:
        return
    for fr in getattr(update, "frames", []):
        data = fr.frame[: len(fr.frame) // 2 * 2]
        if not data:
            continue
        b = CHAT["bufs"].setdefault(fr.ssrc, {"pcm": bytearray(), "speech": 0.0,
                                              "sil": 0.0, "pre": bytearray()})
        if not CHAT["chk"] and audioop.rms(data, 2) > VAD_THRESHOLD:
            CHAT["chk"] = True
            if CHAT["ch"] == 1 and looks_stereo(data):
                CHAT["ch"] = 2
            CHAT["log"].append(["Ses biçimi", f'{CHAT["ch"]} kanal, {REC_RATE} Hz'])
        dur = len(data) / (2 * CHAT["ch"] * REC_RATE)
        if CHAT.get("barge") and time.time() < CHAT["until"]:
            if audioop.rms(data, 2) > BARGE_THRESHOLD:
                b["loud"] = b.get("loud", 0.0) + dur
                if b["loud"] >= BARGE_MIN:  # bot konuşurken kullanıcı net konuşuyor: sus
                    b["loud"] = 0.0
                    CHAT["log"].append(["Komut", "araya girildi, bot sustu"])
                    asyncio.ensure_future(stop_playback())
            else:
                b["loud"] = max(0.0, b.get("loud", 0.0) - dur * 0.5)
        else:
            b["loud"] = 0.0
        if audioop.rms(data, 2) > VAD_THRESHOLD:
            if not b["pcm"]:
                b["pcm"] += b["pre"]  # konuşmanın ilk hecesi kesilmesin
                b["pre"] = bytearray()
            b["pcm"] += data
            b["speech"] += dur
            b["sil"] = 0.0
        elif b["pcm"]:
            b["pcm"] += data
            b["sil"] += dur
        else:
            b["pre"] += data
            b["pre"] = b["pre"][-(2 * CHAT["ch"] * REC_RATE * 3 // 10):]
        if b["pcm"] and (b["sil"] >= VAD_SIL or b["speech"] >= 20):
            seg, sp = bytes(b["pcm"]), b["speech"]
            b["pcm"], b["speech"], b["sil"] = bytearray(), 0.0, 0.0
            if sp >= 0.6 and not CHAT["busy"]:
                CHAT["busy"] = True
                asyncio.ensure_future(respond(seg, time.time() < CHAT["until"]))


@api
async def chat_start(request):
    if not CHAT_OK:
        raise Exception("Bu py-tgcalls sürümü ses kaydını desteklemiyor")
    if not GROQ_KEY:
        raise Exception("GROQ_API_KEY ayarlı değil")
    if not ELEVEN_KEY:
        raise Exception("ELEVENLABS_API_KEY ayarlı değil")
    key, acc = current()
    if not acc:
        raise Exception("Önce hesap ekle")
    if not DB.get("target"):
        raise Exception("Önce hedef grubu seç")
    d = await request.json()
    CHAT.update(voice=d.get("voice") or None,
                model=d.get("model") if d.get("model") in MODELS else "eleven_v3",
                persona=(d.get("persona") or DEFAULT_PERSONA)[:800],
                log=[], hist=[], bufs={}, busy=False, until=0.0,
                stat={"n": 0, "rms": 0, "len": 0}, ch=REC_CH, chk=False,
                hint=(d.get("hint") or "")[:200],
                last_reply="", last_text="", last_t=0.0,
                spk=None, nostream=False, fill=[], fill_last=None,
                fills_on=bool(d.get("fills", True)), barge=bool(d.get("barge", True)))
    CHAT["upd"] = {}
    vers = []
    for p in ("py-tgcalls", "ntgcalls", "kurigram"):
        try:
            vers.append(f"{p} {_pkgver(p)}")
        except Exception:
            pass
    CHAT["log"].append(["Sürüm", ", ".join(vers)])
    await acc["calls"].play(DB["target"])  # sesli sohbete katıl
    await acc["calls"].record(DB["target"], RecordStream(True, AudioQuality.HIGH))
    CHAT["on"] = True
    STATE["playing"] = key
    if CHAT["fills_on"]:
        asyncio.ensure_future(gen_fillers(CHAT["voice"], CHAT["model"]))


@api
async def chat_stop(request):
    CHAT["on"] = False
    sp = CHAT.get("spk")
    if sp and not sp.done():
        sp.cancel()
    key = STATE["playing"]
    if key in ACC:
        try:
            await ACC[key]["calls"].leave_call(DB["target"])
        except Exception:
            pass
        if key in STATE["all"]:
            STATE["all"].remove(key)
    STATE["playing"] = None


@api
async def mic_start(request):
    key, acc = current()
    if not acc:
        raise Exception("Önce hesap ekle")
    if not DB.get("target"):
        raise Exception("Önce hedef grubu seç")
    if MIC["active"]:
        raise Exception("Mikrofon zaten açık")
    MIC["token"] = secrets.token_urlsafe(16)
    return {"token": MIC["token"]}


async def mic_ws(request):
    if MIC["active"] or not MIC["token"]:
        return web.Response(status=409)
    key, acc = current()
    ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024)
    await ws.prepare(request)
    MIC["active"], MIC["token"] = True, None
    loop = asyncio.get_running_loop()
    fd, play_t, open_f = None, None, None
    try:
        if os.path.exists(FIFO):
            os.remove(FIFO)
        os.mkfifo(FIFO)
        stream = MediaStream(FIFO, audio_parameters=AudioQuality.HIGH,
                             audio_flags=MediaStream.Flags.REQUIRED,
                             video_flags=MediaStream.Flags.IGNORE)
        # O_RDWR: okuyucu geçici kapansa bile BrokenPipe olmaz
        fd = os.open(FIFO, os.O_RDWR | os.O_NONBLOCK)
        play_t = asyncio.ensure_future(acc["calls"].play(DB["target"], stream))
        STATE["playing"] = key
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                if play_t.done() and not play_t.cancelled() and play_t.exception():
                    raise play_t.exception()
                try:
                    os.write(fd, msg.data)
                except BlockingIOError:
                    pass  # tampon dolu: bu parçayı atla
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                break
    except Exception as e:
        try:
            await ws.send_json({"error": f"{type(e).__name__}: {e}"})
        except Exception:
            pass
    finally:
        if fd is None and open_f is not None and not open_f.done():
            try:  # bekleyen yazıcıyı serbest bırak
                os.close(os.open(FIFO, os.O_RDONLY | os.O_NONBLOCK))
            except Exception:
                pass
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        if play_t and not play_t.done():
            play_t.cancel()
        try:
            await acc["calls"].leave_call(DB["target"])
        except Exception:
            pass
        if key in STATE["all"]:
            STATE["all"].remove(key)
        STATE["playing"] = None
        MIC["active"] = False
        try:
            os.remove(FIFO)
        except Exception:
            pass
    return ws


@api
async def ctl(request):
    action = (await request.json())["action"]
    keys = [k for k in STATE["all"] if k in ACC]
    if STATE["playing"] in ACC and STATE["playing"] not in keys:
        keys.append(STATE["playing"])
    if not keys:
        raise Exception("Şu an çalan yok")
    t = DB["target"]
    first_err = None
    for k in keys:
        pc = ACC[k]["calls"]
        try:
            if action == "pause":
                await pc.pause(t)
            elif action == "resume":
                await pc.resume(t)
            else:
                await pc.leave_call(t)
        except Exception as e:
            first_err = first_err or e
    if action not in ("pause", "resume"):
        STATE["playing"] = None
        STATE["all"] = []
    elif first_err and len(keys) == 1:
        raise first_err


HTML = r"""<!doctype html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0f1115"><title>Sesli Panel</title>
<style>
:root{--bg:#f3f4f8;--card:#fff;--tx:#14161a;--mu:#6b7280;--ac:#4f7cff;--ac2:#7b5cff;--bd:#e4e6ec;--in:#f3f4f8;--ok:#1f9d55;--er:#d93a3a}
@media(prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#181b21;--tx:#eceef2;--mu:#8b93a1;--bd:#262a33;--in:#0f1115}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.4 system-ui,-apple-system,sans-serif;padding-bottom:90px}
header{padding:14px 14px 6px;padding-top:max(14px,env(safe-area-inset-top))}
h1{margin:0 0 8px;font-size:20px}
.chips{display:flex;gap:6px;flex-wrap:wrap}.chip{background:var(--card);border:1px solid var(--bd);border-radius:20px;padding:4px 10px;font-size:12px;color:var(--mu)}
.chip b{color:var(--tx);font-weight:600}.on{color:var(--ok)!important}
main{padding:8px 14px}.tab{display:none}.tab.act{display:block}
.card{background:var(--card);border:1px solid var(--bd);border-radius:16px;padding:14px;margin-bottom:12px}
.card h2{margin:0 0 10px;font-size:16px}.hint{color:var(--mu);font-size:13px;margin:6px 0}
input,select,textarea{width:100%;padding:12px;border-radius:12px;border:1px solid var(--bd);background:var(--in);color:var(--tx);font:inherit;margin:4px 0}
label.f{display:block;color:var(--mu);font-size:12px;margin-top:8px}
button{font:inherit;border:0;border-radius:12px;padding:12px 14px;cursor:pointer;background:linear-gradient(135deg,var(--ac),var(--ac2));color:#fff;width:100%;margin:4px 0;font-weight:600}
button.g{background:var(--in);color:var(--tx);border:1px solid var(--bd)}button.r{background:var(--er)}
.row{display:flex;gap:8px}.row>*{flex:1}
.seg{display:flex;background:var(--in);border:1px solid var(--bd);border-radius:12px;padding:3px;margin:6px 0}
.seg button{background:none;color:var(--mu);margin:0;padding:9px}.seg button.sel{background:var(--card);color:var(--tx);box-shadow:0 1px 3px #0002}
.drop{display:block;border:2px dashed var(--bd);border-radius:14px;padding:22px;text-align:center;color:var(--mu);cursor:pointer;margin:6px 0}
.drop input{display:none}.drop b{display:block;color:var(--tx);margin-top:4px;word-break:break-all}
.bar{height:6px;background:var(--in);border-radius:6px;overflow:hidden;margin-top:8px;display:none}.bar i{display:block;height:100%;width:0;background:var(--ac)}
.acc{display:flex;align-items:center;gap:12px;padding:12px;cursor:pointer}
.av{width:44px;height:44px;border-radius:50%;background:linear-gradient(135deg,var(--ac),var(--ac2));color:#fff;display:flex;align-items:center;justify-content:center;font-weight:700;font-size:18px;flex:none}
.acc .n{font-weight:600}.acc .s{font-size:13px;color:var(--mu)}.badge{margin-left:auto;font-size:11px;background:var(--ok);color:#fff;padding:3px 8px;border-radius:10px}
.empty{text-align:center;color:var(--mu);padding:30px 10px}
.steps{display:flex;gap:6px;margin-bottom:10px}.steps i{flex:1;height:4px;border-radius:4px;background:var(--bd)}.steps i.d{background:var(--ac)}
nav{position:fixed;bottom:0;left:0;right:0;display:flex;background:var(--card);border-top:1px solid var(--bd);padding-bottom:env(safe-area-inset-bottom)}
nav a{flex:1;text-align:center;padding:9px 0 8px;color:var(--mu);font-size:11px;cursor:pointer}nav a span{display:block;font-size:20px}nav a.act{color:var(--ac);font-weight:700}
#toast{position:fixed;left:14px;right:14px;top:14px;padding:12px;border-radius:12px;color:#fff;z-index:20;display:none;text-align:center}
#toast.show{display:block}#toast.ok{background:var(--ok)}#toast.er{background:var(--er)}
#top{position:fixed;top:0;left:0;height:3px;width:0;background:var(--ac);z-index:30;transition:width .3s}body.busy #top{width:70%}
</style></head><body>
<div id="top"></div><div id="toast"></div>
<header><h1>🎧 Sesli Panel</h1><div class="chips" id="chips"></div></header>
<main>

<section class="tab act" id="t-play">
 <div class="card"><h2>👥 Hesap seçimi</h2>
  <div class="hint" id="selcnt"></div>
  <div id="selbox"></div>
  <div class="row"><button class="g" onclick="selAll()">Hepsi</button><button class="g" onclick="selNone()">Temizle</button></div>
  <div class="row"><input id="selNum" type="number" min="1" value="1" inputmode="numeric"><button class="g" onclick="selFirst()">İlk N hesabı seç</button></div>
  <div class="hint">Oynat, Metni oku ve "Tüm hesapları sesli sohbete sok" bu seçimi kullanır. Seçim yoksa oynat/oku sadece aktif hesapta, "sok" ise hepsinde çalışır.</div>
 </div>
 <div class="card"><h2>🎬 Oynat</h2>
  <div class="seg"><button id="m-video" class="sel" onclick="setMode('video')">🎞 Video</button><button id="m-audio" onclick="setMode('audio')">🎵 Sadece ses</button></div>
  <label class="drop"><input type="file" id="file" accept="video/*,audio/*" onchange="fileSel()">📁 Dosya seç<b id="fname"></b></label>
  <div class="bar" id="bar"><i id="pbar"></i></div><div class="hint" id="pt"></div>
  <div class="hint">Birden fazla hesapta donmasın diye video 480p, ses orta kalitede gider. Hesap sayısı arttıkça sunucu yorulur.</div>
  <button onclick="play()">▶️ Sesli sohbette oynat</button>
 </div>
 <div class="card"><h2>🗣 Metni oku</h2>
  <textarea id="ttsText" rows="4" maxlength="1500" placeholder="Sesli sohbette okunacak metni yaz..."></textarea>
  <label class="f">Model</label><select id="model"><option value="eleven_v3">Duygu etiketli (v3): [sad], [whispers]...</option><option value="eleven_multilingual_v2">Standart (etiket yok)</option><option value="eleven_flash_v2_5">Hızlı (en az gecikme, etiket yok)</option></select>
  <label class="f">ElevenLabs sesi</label><select id="voice"><option value="">Varsayılan ses</option></select>
  <button onclick="speak()">🗣 Oku</button>
  <div class="hint">v3 modelinde İngilizce etiketler çalışır: [sad], [whispers], [laughs], [excited], [sighs]. Örn: [sad] Bugün çok yorgunum.</div>
 </div>
 <div class="card"><h2>🤖 Sohbet modu</h2>
  <div class="hint">Sesli sohbette sana cevap verir: dinler, anlar, ElevenLabs sesiyle konuşur. Model ve ses yukarıdaki "Metni oku" kartından seçilir.</div>
  <label class="f">Karakter / talimat</label>
  <textarea id="persona" rows="4" maxlength="800">Sen Telegram sesli sohbetinde konuşan neşeli, samimi bir arkadaşsın. Türkçe konuş, en fazla 1 kısa cümle kur (en çok 15 kelime). Cevabında uygun yerlerde [laughs], [excited], [sighs], [whispers] gibi İngilizce duygu etiketleri kullan.</textarea>
  <label class="f">Sık geçen isim / kelimeler (daha doğru anlaması için)</label>
  <input id="hint" placeholder="Örn: Aylin, Zeynep, Telegram">
  <label class="f" style="display:flex;gap:10px;align-items:center;color:var(--tx)"><input type="checkbox" id="fills" checked style="width:auto;margin:0">Dolgu sesleri (hımm, bir saniye ya...)</label>
  <label class="f" style="display:flex;gap:10px;align-items:center;color:var(--tx)"><input type="checkbox" id="barge" checked style="width:auto;margin:0">Araya girme (ben konuşunca bot sussun)</label>
  <div class="hint">Araya girme için kulaklık kullan. Hoparlörde botun kendi sesi mikrofona karışıp onu susturabilir; öyle olursa kapat.</div>
  <button id="chatbtn" onclick="chatToggle()">🤖 Sohbeti başlat</button>
  <div id="chatlog" class="hint"></div>
 </div>
 <div class="card"><h2>🎤 Mikrofon</h2>
  <div class="hint" id="micst">Telefonun mikrofonu sesli sohbete aktarılır. Kulaklık kullan, ekran açık kalsın.</div>
  <button id="micbtn" onclick="micToggle()">🎤 Mikrofonu aç</button>
 </div>
 <div class="card"><h2>🎛 Kontrol</h2>
  <button class="g" onclick="joinvc()">🎙 Sadece sesli sohbete katıl</button>
  <button onclick="joinall()">👥 Tüm hesapları sesli sohbete sok</button>
  <div class="row"><button class="g" onclick="ctl('pause')">⏸ Durdur</button><button class="g" onclick="ctl('resume')">▶️ Devam</button></div>
  <button class="r" onclick="ctl('stop')">⏹ Bitir ve çık</button>
 </div>
</section>

<section class="tab" id="t-acc"><div id="accs"></div></section>

<section class="tab" id="t-grp">
 <div class="card"><h2>🎯 Hedef grup</h2>
  <div class="hint">Şu anki: <b id="curT">seçilmedi</b></div>
  <input id="chat" placeholder="Grup ID, @kullanıcıadı veya davet linki">
  <button onclick="setTarget()">Kaydet</button>
  <div class="hint">Aktif hesap grupta olmalı. Davet linki verirsen hesap kendisi katılır. Sesli sohbet açık olmalı.</div>
 </div>
</section>

<section class="tab" id="t-add">
 <div class="card"><h2>➕ Hesap ekle</h2>
  <div class="steps"><i id="s1"></i><i id="s2"></i><i id="s3"></i></div>
  <div id="p1"><label class="f">Telefon numarası</label><input id="phone" type="tel" placeholder="+905551234567"><button onclick="lp()">Kod gönder</button></div>
  <div id="p2" style="display:none"><label class="f">Telegram'a gelen kod</label><input id="code" inputmode="numeric" placeholder="12345"><button onclick="lc()">Onayla</button></div>
  <div id="p3" style="display:none"><label class="f">İki adımlı doğrulama şifresi</label><input id="pw" type="password"><button onclick="lw()">Onayla</button></div>
 </div>
</section>
</main>

<nav>
 <a class="act" id="n-play" onclick="tab('play')"><span>🎬</span>Oynat</a>
 <a id="n-acc" onclick="tab('acc')"><span>👥</span>Hesaplar</a>
 <a id="n-grp" onclick="tab('grp')"><span>🎯</span>Grup</a>
 <a id="n-add" onclick="tab('add')"><span>➕</span>Ekle</a>
</nav>

<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let S={accounts:[],selected:null,target:null,playing:null},openKey=null,mode='video',step=1;

function toast(t,ok=true){const e=$('toast');e.textContent=t;e.className='show '+(ok?'ok':'er');clearTimeout(toast.t);toast.t=setTimeout(()=>e.className='',4000)}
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
 if(n==='acc'){openKey=null;renderAccs()}window.scrollTo(0,0)}

const nm=a=>((a.first+' '+a.last).trim()||a.username||a.key);
function render(){
 const act=S.accounts.find(a=>a.key===S.selected);
 $('chips').innerHTML=`<span class="chip">🎯 <b>${esc(S.target||'seçilmedi')}</b></span>
 <span class="chip">👤 <b>${esc(act?nm(act):'hesap yok')}</b></span>
 <span class="chip ${S.playing?'on':''}">${S.playing?'🟢 Sesli sohbette'+(S.joined>1?' ('+S.joined+')':''):'⚪ Boşta'}</span>`;
 $('curT').textContent=S.target||'seçilmedi';
 renderAccs();renderChat();renderSel()}

function renderAccs(){
 const el=$('accs');
 if(!S.accounts.length){el.innerHTML=`<div class="card empty">Henüz hesap yok.<button style="margin-top:12px" onclick="tab('add')">➕ Hesap ekle</button></div>`;return}
 if(openKey){
  const a=S.accounts.find(x=>x.key===openKey);if(!a){openKey=null;return renderAccs()}
  el.innerHTML=`<button class="g" onclick="openKey=null;renderAccs()">⬅️ Hesaplar</button>
  <div class="card"><div class="acc" style="padding:0 0 10px;cursor:default"><div class="av">${esc(nm(a)[0]||'?').toUpperCase()}</div>
   <div><div class="n">${esc(nm(a))}</div><div class="s">@${esc(a.username||'-')} • ${esc(a.key)}</div></div>
   ${a.key===S.selected?'<span class="badge">Aktif</span>':''}</div>
   ${a.key!==S.selected?`<button onclick="se('${a.key}')">✅ Aktif hesap yap</button>`:''}</div>
  <div class="card"><h2>✏️ Profil</h2>
   <label class="f">Ad</label><input id="ef" value="${esc(a.first)}">
   <label class="f">Soyad</label><input id="el" value="${esc(a.last)}">
   <label class="f">Biyografi</label><input id="eb" value="${esc(a.bio)}">
   <button onclick="sv('${a.key}')">💾 Kaydet</button></div>
  <div class="card"><h2>🖼 Profil fotoğrafı</h2><input type="file" id="ep" accept="image/*"><button onclick="ph('${a.key}')">Fotoğrafı değiştir</button></div>
  <div class="card"><h2>➕ Gruba katıl</h2><input id="ej" placeholder="Grup linki veya @kullanıcıadı"><button onclick="jn('${a.key}')">Katıl</button></div>
  <button class="r" onclick="dl('${a.key}')">🗑 Hesabı sil</button>`;return}
 el.innerHTML=S.accounts.map(a=>`<div class="card acc" onclick="openKey='${a.key}';renderAccs()">
  <div class="av">${esc(nm(a)[0]||'?').toUpperCase()}</div>
  <div><div class="n">${esc(nm(a))}</div><div class="s">@${esc(a.username||'-')}</div></div>
  ${a.key===S.selected?'<span class="badge">Aktif</span>':'<span class="s" style="margin-left:auto">›</span>'}</div>`).join('')
  +`<button class="g" onclick="tab('add')">➕ Yeni hesap ekle</button>`}

let SEL=new Set();try{SEL=new Set(JSON.parse(localStorage.getItem('sel')||'[]'))}catch(e){}
function saveSel(){try{localStorage.setItem('sel',JSON.stringify([...SEL]))}catch(e){}}
function selKeys(){return S.accounts.map(a=>a.key).filter(k=>SEL.has(k))}
function toggleSel(k){SEL.has(k)?SEL.delete(k):SEL.add(k);saveSel();renderSel()}
function selAll(){S.accounts.forEach(a=>SEL.add(a.key));saveSel();renderSel()}
function selNone(){SEL.clear();saveSel();renderSel()}
function selFirst(){const n=Math.max(1,parseInt($('selNum').value)||1);SEL.clear();
 S.accounts.map(a=>a.key).sort((a,b)=>(b===S.selected)-(a===S.selected)).slice(0,n).forEach(k=>SEL.add(k));saveSel();renderSel()}
function renderSel(){
 const n=selKeys().length;
 $('selcnt').textContent=S.accounts.length?(n?n+'/'+S.accounts.length+' hesap seçili':'Seçim yok: oynat/oku sadece aktif hesapta çalışır'):'Henüz hesap yok';
 $('selbox').innerHTML=S.accounts.map(a=>`<label class="f" style="display:flex;gap:10px;align-items:center;color:var(--tx);font-size:14px;margin:6px 0"><input type="checkbox" style="width:auto;margin:0" ${SEL.has(a.key)?'checked':''} onchange="toggleSel('${a.key}')">${esc(nm(a))}${a.key===S.selected?' <span class="badge">Aktif</span>':''}</label>`).join('')}
async function load(){const d=await call('/api/state');if(d){S=d;render()}}

async function sv(k){if(await call('/api/account/'+k+'/profile',{first:$('ef').value,last:$('el').value,bio:$('eb').value})){toast('Kaydedildi');load()}}
async function ph(k){const f=$('ep').files[0];if(!f)return toast('Önce fotoğraf seç',false);const fd=new FormData();fd.append('file',f);if(await call('/api/account/'+k+'/photo',null,fd))toast('Fotoğraf güncellendi')}
async function jn(k){if(await call('/api/account/'+k+'/join',{link:$('ej').value}))toast('Gruba katıldı')}
async function se(k){if(await call('/api/select',{key:k})){toast('Aktif hesap değişti');load()}}
async function dl(k){if(confirm('Hesap panelden silinsin mi?')&&await call('/api/account/'+k+'/delete',{})){openKey=null;load()}}
async function setTarget(){const d=await call('/api/target',{chat:$('chat').value});if(d){toast('Hedef: '+d.title);load()}}

function setStep(n){step=n;[1,2,3].forEach(i=>{$('p'+i).style.display=i===n?'block':'none';$('s'+i).className=i<=n?'d':''})}
async function lp(){if(await call('/api/login/phone',{phone:$('phone').value})){toast('Kod gönderildi');setStep(2)}}
async function lc(){const d=await call('/api/login/code',{code:$('code').value});if(!d)return;if(d.need_password){toast('Şifre gerekli');setStep(3)}else done()}
async function lw(){if(await call('/api/login/password',{password:$('pw').value}))done()}
function done(){toast('Hesap eklendi ✅');['phone','code','pw'].forEach(i=>$(i).value='');setStep(1);load();tab('acc')}

function setMode(m){mode=m;$('m-video').className=m==='video'?'sel':'';$('m-audio').className=m==='audio'?'sel':''}
function fileSel(){const f=$('file').files[0];$('fname').textContent=f?f.name+' ('+(f.size/1048576).toFixed(1)+' MB)':''}
function play(){
 const f=$('file').files[0];if(!f)return toast('Önce dosya seç',false);
 const fd=new FormData();fd.append('mode',mode);fd.append('keys',selKeys().join(','));fd.append('file',f);
 const x=new XMLHttpRequest();x.open('POST','/api/play');$('bar').style.display='block';
 x.upload.onprogress=e=>{if(e.lengthComputable){const p=Math.round(e.loaded/e.total*100);$('pbar').style.width=p+'%';$('pt').textContent=p<100?'Yükleniyor %'+p:'Sesli sohbete bağlanılıyor...'}};
 x.onload=()=>{$('bar').style.display='none';$('pt').textContent='';let d={};try{d=JSON.parse(x.responseText)}catch(e){}
  if(x.status>=400||d.error)toast(d.error||'Hata oluştu',false);else{const bad=d.errors&&d.errors.length;toast('▶️ Oynatılıyor'+(d.total>1?' ('+d.ok+'/'+d.total+' hesap)':'')+(bad?' • '+d.errors[0]:''),!bad);load()}};
 x.onerror=()=>{$('bar').style.display='none';toast('Bağlantı hatası',false)};
 x.send(fd)}
async function joinall(){const d=await call('/api/joinall',{keys:selKeys()});if(d){if(d.errors.length)toast('Giren: '+d.joined+'/'+d.total+' • '+d.errors[0],false);else toast('👥 '+d.joined+' hesap sesli sohbette');load()}}
async function joinvc(){if(await call('/api/join',{})){toast('🎙 Sesli sohbete katıldı');load()}}
async function ctl(a){if(await call('/api/ctl',{action:a})){toast('Tamam ✅');load()}}
function renderChat(){const on=S.chat&&S.chat.on;$('chatbtn').textContent=on?'⏹ Sohbeti durdur':'🤖 Sohbeti başlat';$('chatbtn').className=on?'r':'';
 const st=S.chat&&S.chat.stat,up=S.chat&&S.chat.upd;$('chatlog').innerHTML=(on&&up?`<div>🔔 Gelen olaylar: ${esc(JSON.stringify(up))}</div>`:'')+(on&&st?`<div>📊 Gelen ses: ${st.n} parça, parça boyu ${st.len} bayt, seviye ${st.rms}</div>`:'')+(S.chat&&S.chat.log||[]).map(l=>`<div><b>${esc(l[0])}:</b> ${esc(l[1])}</div>`).join('')}
async function chatToggle(){
 if(S.chat&&S.chat.on){if(await call('/api/chat/stop',{})){toast('Sohbet durdu');load()}return}
 const d=await call('/api/chat/start',{persona:$('persona').value,hint:$('hint').value,voice:$('voice').value,model:$('model').value,fills:$('fills').checked,barge:$('barge').checked});
 if(d){toast('🤖 Dinliyor, konuşabilirsin');load()}}
setInterval(async()=>{if(!(S.chat&&S.chat.on))return;try{const r=await fetch('/api/state');const d=await r.json();if(!d.error){S.chat=d.chat;renderChat()}}catch(e){}},3000);
async function loadVoices(){
 try{const r=await fetch('/api/voices');const d=await r.json();if(d.error){$('voice').innerHTML='<option value="">'+esc(d.error)+'</option>';return}
  if(!d.voices.length){$('voice').innerHTML='<option value="">Varsayılan ses</option>';return}
  $('voice').innerHTML=d.voices.map(v=>`<option value="${esc(v.id)}"${v.id===d.default?' selected':''}>${esc(v.name)}</option>`).join('')}catch(e){}}
let speaking=false;
async function speak(){const t=$('ttsText').value.trim();if(!t)return toast('Önce metin yaz',false);
 if(speaking)return toast('Ses hazırlanıyor, tekrar basma, bekle',false);
 speaking=true;toast('Ses hazırlanıyor, tekrar basma...');
 try{const d=await call('/api/tts',{text:t,voice:$('voice').value,model:$('model').value,keys:selKeys()});
  if(d){toast('🗣 Okunuyor ('+d.via+', '+d.sn+' sn\'de hazırlandı'+(d.total>1?', '+d.ok+'/'+d.total+' hesap':'')+')');load()}}
 finally{speaking=false}}
let mic=null;
function micUI(on){$('micbtn').textContent=on?'⏹ Mikrofonu kapat':'🎤 Mikrofonu aç';$('micbtn').className=on?'r':'';$('micst').textContent=on?'🔴 Canlı: konuştuğun ses sesli sohbette (1-3 sn gecikme olabilir)':'Telefonun mikrofonu sesli sohbete aktarılır. Kulaklık kullan, ekran açık kalsın.'}
async function micToggle(){
 if(mic){mic.stop();return}
 if(!navigator.mediaDevices||!window.MediaRecorder)return toast('Bu tarayıcı mikrofon yayınını desteklemiyor',false);
 const d=await call('/api/mic/start',{});if(!d)return;
 let st;try{st=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true,noiseSuppression:true,autoGainControl:true}})}
 catch(e){return toast('Mikrofon izni verilmedi',false)}
 const ws=new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/ws/mic?t='+d.token);
 let rec=null,closed=false;
 const stop=()=>{if(closed)return;closed=true;try{rec&&rec.state!=='inactive'&&rec.stop()}catch(e){}st.getTracks().forEach(t=>t.stop());try{ws.close()}catch(e){}mic=null;micUI(false);load()};
 mic={stop};
 ws.onopen=()=>{const o={audioBitsPerSecond:64000};if(MediaRecorder.isTypeSupported('audio/webm;codecs=opus'))o.mimeType='audio/webm;codecs=opus';
  rec=new MediaRecorder(st,o);rec.ondataavailable=e=>{if(e.data.size&&ws.readyState===1)ws.send(e.data)};rec.start(100);micUI(true);load()};
 ws.onmessage=e=>{try{const m=JSON.parse(e.data);if(m.error){toast(m.error,false);stop()}}catch(x){}};
 ws.onclose=stop;ws.onerror=stop}
setStep(1);load();loadVoices();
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
    web.post("/api/chat/start", chat_start),
    web.post("/api/chat/stop", chat_stop),
    web.get("/api/voices", voices),
    web.post("/api/tts", tts),
    web.post("/api/mic/start", mic_start),
    web.get("/ws/mic", mic_ws),
    web.post("/api/ctl", ctl),
])

if __name__ == "__main__":
    web.run_app(app, port=PORT)
