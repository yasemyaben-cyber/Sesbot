"""
Web panelli Telegram sesli sohbet botu (Railway uyumlu)

Ortam değişkenleri:
  API_ID, API_HASH   -> https://my.telegram.org
  PANEL_PASSWORD     -> web panel şifresi (kullanıcı adı boş bırakılabilir)
  DATA_DIR           -> kalıcı disk yolu (Railway Volume: /data)
  PORT               -> Railway otomatik verir
"""
import base64
import hmac
import json
import os
import re
import time

from aiohttp import web
from pyrogram import Client
from pyrogram.errors import SessionPasswordNeeded, UserAlreadyParticipant
from pytgcalls import PyTgCalls
from pytgcalls.types import AudioQuality, MediaStream, VideoQuality

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
PASSWORD = os.environ["PANEL_PASSWORD"]
DATA_DIR = os.environ.get("DATA_DIR", "/data")
PORT = int(os.environ.get("PORT", 8080))

MEDIA = os.path.join(DATA_DIR, "media")
DB_FILE = os.path.join(DATA_DIR, "db.json")
os.makedirs(MEDIA, exist_ok=True)

DB = {"sessions": {}, "target": None, "selected": None}
if os.path.exists(DB_FILE):
    with open(DB_FILE) as f:
        DB.update(json.load(f))

ACC = {}      # key -> {"client", "calls"}
LOGIN = {}    # bekleyen giriş
STATE = {"playing": None, "file": None}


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
            "target": DB.get("target"), "playing": STATE["playing"]}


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
    save()
    return {"title": chat.title}


@api
async def play(request):
    key, acc = current()
    if not acc:
        raise Exception("Önce hesap ekle")
    if not DB.get("target"):
        raise Exception("Önce hedef grubu seç")
    reader = await request.multipart()
    mode, path = "video", None
    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name == "mode":
            mode = await part.text()
        elif part.name == "file" and part.filename:
            path = os.path.join(MEDIA, f"{int(time.time())}_{os.path.basename(part.filename)}")
            with open(path, "wb") as f:
                while chunk := await part.read_chunk(1 << 20):
                    f.write(chunk)
    if not path:
        raise Exception("Dosya seçilmedi")
    if mode == "video":
        stream = MediaStream(path, audio_parameters=AudioQuality.HIGH,
                             video_parameters=VideoQuality.HD_720p)
    else:
        stream = MediaStream(path, audio_parameters=AudioQuality.HIGH,
                             video_flags=MediaStream.Flags.IGNORE)
    await acc["calls"].play(DB["target"], stream)
    STATE["playing"] = key
    old, STATE["file"] = STATE["file"], path
    if old and old != path and os.path.exists(old):
        os.remove(old)


@api
async def ctl(request):
    action = (await request.json())["action"]
    key = STATE["playing"]
    if key not in ACC:
        raise Exception("Şu an çalan yok")
    pc, t = ACC[key]["calls"], DB["target"]
    if action == "pause":
        await pc.pause(t)
    elif action == "resume":
        await pc.resume(t)
    else:
        await pc.leave_call(t)
        STATE["playing"] = None


HTML = r"""<!doctype html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Sesli Panel</title>
<style>
:root{--bg:#f4f5f7;--card:#fff;--tx:#1a1a1a;--mu:#666;--ac:#2a7de1;--bd:#ddd}
@media(prefers-color-scheme:dark){:root{--bg:#111;--card:#1c1c1e;--tx:#eee;--mu:#999;--bd:#333}}
body{margin:0;padding:12px;background:var(--bg);color:var(--tx);font:15px system-ui,sans-serif}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:12px;margin-bottom:12px}
h2{margin:0 0 8px;font-size:17px}input,select,button{font:inherit;padding:9px;border-radius:8px;
border:1px solid var(--bd);background:var(--bg);color:var(--tx);width:100%;box-sizing:border-box;margin:3px 0}
button{background:var(--ac);color:#fff;border:0;cursor:pointer}button.g{background:#888}button.r{background:#d33}
.row{display:flex;gap:6px}.row>*{flex:1}small{color:var(--mu)}#msg{position:sticky;top:0;z-index:5}
.ok{background:#2a9d4a;color:#fff;padding:8px;border-radius:8px;margin-bottom:8px}
.er{background:#d33;color:#fff;padding:8px;border-radius:8px;margin-bottom:8px}
</style></head><body>
<div id="msg"></div>
<div class="card"><h2>🎬 Oynat</h2>
<small id="info"></small>
<select id="mode"><option value="video">Video (görüntü + ses)</option><option value="audio">Sadece ses</option></select>
<input type="file" id="file" accept="video/*,audio/*">
<button onclick="play()">▶️ Sesli sohbette oynat</button>
<div class="row"><button class="g" onclick="ctl('pause')">⏸ Durdur</button>
<button class="g" onclick="ctl('resume')">▶️ Devam</button><button class="r" onclick="ctl('stop')">⏹ Bitir</button></div></div>

<div class="card"><h2>🎯 Hedef grup</h2>
<input id="chat" placeholder="Grup ID, @kullanıcıadı veya davet linki">
<button onclick="setTarget()">Kaydet</button></div>

<div class="card"><h2>➕ Hesap ekle</h2>
<input id="phone" placeholder="+905551234567"><button onclick="lp()">Kod gönder</button>
<input id="code" placeholder="Telegram kodu"><button onclick="lc()">Kodu onayla</button>
<input id="pw" type="password" placeholder="2 adımlı şifre (varsa)"><button onclick="lw()">Şifreyi onayla</button></div>

<div id="accs"></div>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function say(t,ok=true){$('msg').innerHTML=`<div class="${ok?'ok':'er'}">${esc(t)}</div>`;setTimeout(()=>$('msg').innerHTML='',5000)}
async function call(url,body,form){
 try{const r=await fetch(url,{method:body||form?'POST':'GET',
  headers:form?{}:{'Content-Type':'application/json'},body:form||(body?JSON.stringify(body):undefined)});
  const d=await r.json();if(d.error){say(d.error,false);return null}return d}
 catch(e){say(e.message,false);return null}}
async function load(){
 const d=await call('/api/state');if(!d)return;
 $('info').textContent='Hedef: '+(d.target||'seçilmedi')+' • Çalan hesap: '+(d.playing||'-');
 $('accs').innerHTML=d.accounts.map(a=>`<div class="card"><h2>${a.key===d.selected?'✅ ':'👤 '}${esc(a.first+' '+a.last)}</h2>
 <small>@${esc(a.username||'-')} • ${esc(a.key)}</small>
 <input id="f${a.key}" value="${esc(a.first)}" placeholder="Ad">
 <input id="l${a.key}" value="${esc(a.last)}" placeholder="Soyad">
 <input id="b${a.key}" value="${esc(a.bio)}" placeholder="Biyografi">
 <button onclick="sv('${a.key}')">💾 Kaydet</button>
 <input type="file" id="p${a.key}" accept="image/*"><button onclick="ph('${a.key}')">🖼 Fotoğrafı değiştir</button>
 <input id="j${a.key}" placeholder="Katılacağı grup linki"><button onclick="jn('${a.key}')">➕ Gruba katıl</button>
 <div class="row"><button class="g" onclick="se('${a.key}')">✅ Aktif yap</button><button class="r" onclick="dl('${a.key}')">🗑 Sil</button></div></div>`).join('')}
async function sv(k){if(await call('/api/account/'+k+'/profile',{first:$('f'+k).value,last:$('l'+k).value,bio:$('b'+k).value})){say('Kaydedildi');load()}}
async function ph(k){const f=$('p'+k).files[0];if(!f)return say('Fotoğraf seç',false);const fd=new FormData();fd.append('file',f);
 if(await call('/api/account/'+k+'/photo',null,fd))say('Fotoğraf güncellendi')}
async function jn(k){if(await call('/api/account/'+k+'/join',{link:$('j'+k).value}))say('Katıldı')}
async function se(k){if(await call('/api/select',{key:k})){say('Aktif hesap değişti');load()}}
async function dl(k){if(confirm('Hesap panelden silinsin mi?')&&await call('/api/account/'+k+'/delete',{})){load()}}
async function setTarget(){const d=await call('/api/target',{chat:$('chat').value});if(d){say('Hedef: '+d.title);load()}}
async function lp(){if(await call('/api/login/phone',{phone:$('phone').value}))say('Kod gönderildi')}
async function lc(){const d=await call('/api/login/code',{code:$('code').value});
 if(d){if(d.need_password)say('Şifre gerekli, aşağıya yaz');else{say('Hesap eklendi');load()}}}
async function lw(){if(await call('/api/login/password',{password:$('pw').value})){say('Hesap eklendi');load()}}
async function play(){const f=$('file').files[0];if(!f)return say('Dosya seç',false);
 const fd=new FormData();fd.append('mode',$('mode').value);fd.append('file',f);say('Yükleniyor...');
 if(await call('/api/play',null,fd)){say('▶️ Oynatılıyor');load()}}
async function ctl(a){if(await call('/api/ctl',{action:a}))say('Tamam')}
load();
</script></body></html>"""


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
    web.post("/api/ctl", ctl),
])

if __name__ == "__main__":
    web.run_app(app, port=PORT)
