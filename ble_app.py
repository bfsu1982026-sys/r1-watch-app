"""BLE console: scan, match your device ID, check it, send messages.
Run:  pip install bleak aiohttp
      python ble_app.py          the browser opens by itself
"""
import asyncio
import datetime
import threading
import webbrowser
from aiohttp import web
from bleak import BleakClient, BleakScanner

PORT = 8765
# Firmware/vendor services: never written to.
BLOCKED = ("0000d0ff", "00006287", "0000fe59", "00001530")
found, client, replies = {}, None, []
acks, lock = asyncio.Queue(), asyncio.Lock()
u = lambda x: f"0000{x}-0000-1000-8000-00805f9b34fb"
try:
    import winsound
except ImportError:
    winsound = None


def make_frames(text):
    """R1 notification: [type, length, UTF-16BE text] in 18-byte C5 sections."""
    text = "".join(c for c in text if 32 <= ord(c) <= 0xFFFF)[:60]
    body = text.encode("utf-16-be", "ignore")
    data = bytes([4, len(body)]) + body
    return [bytes([0xC5, i // 18]) + data[i:i + 18]
            for i in range(0, len(data), 18)] + [b"\xc5\xfd"]


def clock():
    t = datetime.datetime.now()
    return bytes([0xA3]) + t.year.to_bytes(2, "big") + bytes(
        [t.month, t.day, t.hour, t.minute, t.second])


async def write33(data):
    await client.write_gatt_char(u("33f1"), data, response=True)


def norm(s):
    return "".join(c for c in s.lower() if c.isalnum())


async def classic():
    """Classic Bluetooth (headphones, earphones, speakers), Windows only."""
    from winrt.windows.devices.bluetooth import BluetoothDevice
    from winrt.windows.devices.enumeration import DeviceInformation, DeviceInformationKind
    rows = []
    for paired in (True, False):  # False runs a live search
        selector = BluetoothDevice.get_device_selector_from_pairing_state(paired)
        for d in await DeviceInformation.find_all_async(
                selector, None, DeviceInformationKind.ASSOCIATION_ENDPOINT):
            rows.append({"id": d.id.split("-")[-1].upper(), "name": d.name or "(no name)",
                         "type": "Classic, paired" if paired else "Classic, not paired"})
    return rows


async def scan(_):
    global found
    res, extra = await asyncio.gather(
        BleakScanner.discover(timeout=8, return_adv=True), classic(),
        return_exceptions=True)
    if isinstance(res, Exception):
        raise res
    warning = ""
    if isinstance(extra, Exception):
        warning, extra = f"Classic scan failed: {type(extra).__name__}: {extra}", []
    found = {d.address: d for d, _a in res.values()}
    rows = [{"id": d.address, "name": a.local_name or d.name or "(no name)", "rssi": a.rssi, "type": "Low Energy"}
            for d, a in res.values()]
    rows.sort(key=lambda r: -r["rssi"])
    return web.json_response({"devices": extra + rows, "warning": warning})


def on_notify(char, data):
    note, name = "", char.uuid[4:8]
    if name == "33f2" and data[:1] == b"\xc5":
        acks.put_nowait(bytes(data))
    if name == "33f2" and data[:1] == b"\xa1" and len(data) > 1:
        note = "  firmware " + bytes(data[1:]).decode("ascii", "replace")
    if (name == "33f2" and data[:1] == b"\xa2" and len(data) > 1) or name == "2a19":
        note = f"  battery {data[-1]}%"
    if bytes(data) == b"\xd1\x0a":
        note = "  Find Phone tapped"
        if winsound:
            threading.Thread(target=winsound.Beep, args=(1500, 800), daemon=True).start()
    replies.append(f"{name}: {data.hex(' ')}{note}")
    del replies[:-50]


async def connect(req):
    global client
    want = norm((await req.json())["id"])
    addr = next((a for a in found if norm(a) == want), None)
    if not addr:
        raise ValueError("No Low Energy match (Classic devices are list only). Scan again, and close watch_app.py and "
                         "disconnect the phone (a connected device stops advertising).")
    if client:
        await client.disconnect()
    client = BleakClient(found[addr])
    await client.connect()
    replies.clear()
    writable, notifying = [], []
    for s in client.services:
        for c in s.characteristics:
            if {"notify", "indicate"} & set(c.properties):
                try:
                    await client.start_notify(c, on_notify)
                    notifying.append(c.uuid[4:8])
                except Exception:
                    pass
            if ({"write", "write-without-response"} & set(c.properties)
                    and not s.uuid.startswith(BLOCKED)):
                writable.append(c.uuid)
    watch = "33f2" in notifying and client.services.get_characteristic(u("33f1")) is not None
    if watch:
        await write33(clock())  # set clock, then enable Find Phone
        await asyncio.sleep(0.5)
        await write33(bytes.fromhex("d10a01"))
    return web.json_response({"watch": watch, "id": addr, "notifying": notifying, "writable": writable})


async def send(req):
    body = await req.json()
    if not client or not client.is_connected:
        raise ValueError("Not connected. Press Connect again.")
    char = client.services.get_characteristic(body["char"])
    service = next((s.uuid for s in client.services
                    if char and char.handle in [c.handle for c in s.characteristics]), "")
    if not char or service.startswith(BLOCKED):
        raise ValueError("That characteristic is missing or blocked.")
    mode, text = body["mode"], body["text"]
    if mode == "watch":
        if char.uuid[4:8] != "33f1":
            raise ValueError("Watch text goes to 33f1. Select it.")
        frames = make_frames(text)
        async with lock:
            while not acks.empty():
                acks.get_nowait()
            try:
                for f in frames:
                    await write33(f)
                    await asyncio.wait_for(acks.get(), 3)
            except asyncio.TimeoutError:
                raise ValueError("Watch did not acknowledge the message.")
            await write33(bytes.fromhex("ab00000001010000"))
        return web.json_response({"sent": [f.hex(" ") for f in frames]})
    else:
        data = bytes.fromhex(text) if mode == "hex" else text.encode()
        frames = [data[i:i + 20] for i in range(0, len(data), 20)]
    response = "write-without-response" not in char.properties
    for f in frames:
        await client.write_gatt_char(char, f, response=response)
        await asyncio.sleep(0.15)
    return web.json_response({"sent": [f.hex(" ") for f in frames]})


async def query(req):
    what = (await req.json())["what"]
    if not client or not client.is_connected:
        raise ValueError("Not connected. Press Connect again.")
    async with lock:
        await write33({"battery": b"\xa2", "firmware": b"\xa1", "clock": clock()}[what])
    return web.json_response({})


async def log(_):
    return web.json_response(replies)


@web.middleware
async def guard(req, handler):
    # Local use only: stops other websites from driving your Bluetooth.
    if req.host not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
        return web.Response(status=403)
    if req.method == "POST" and req.content_type != "application/json":
        return web.Response(status=415)
    try:
        return await handler(req)
    except web.HTTPException:
        raise
    except Exception as e:
        return web.json_response({"error": str(e) or type(e).__name__}, status=400)


PAGE = """<!doctype html><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>BLE console</title>
<style>
:root{color-scheme:light dark;--a:#1457d9}
body{font:16px/1.5 "Segoe UI",system-ui,sans-serif;max-width:640px;margin:32px auto;padding:0 16px}
input,select,button{font:inherit;padding:10px;border:1px solid #8886;border-radius:6px;box-sizing:border-box}
button{background:var(--a);color:#fff;border:0;cursor:pointer}button:disabled{opacity:.5}
.row{display:flex;gap:8px;margin:8px 0;flex-wrap:wrap}.row input{flex:1;min-width:0}
#id{font:24px Consolas,monospace;border:2px solid var(--a)}
li{cursor:pointer;padding:6px 0;border-bottom:1px solid #8883;list-style:none}ul{padding:0}
pre{white-space:pre-wrap;word-break:break-all;max-height:240px;overflow:auto}
</style>
<h1>Find your device</h1>
<div class="row"><input id="id" placeholder="78:02:B7:90:73:44" aria-label="Device ID">
<button onclick="run(this,connect)">Connect</button></div>
<p id="status" role="status">Scan, then type or click an ID.</p>
<section id="panel" hidden><h2>Send a message</h2>
<div class="row"><select id="char" aria-label="Characteristic"></select>
<select id="mode" aria-label="Format"><option value="watch">Watch notification</option>
<option value="text">Raw text</option><option value="hex">Raw hex</option></select></div>
<div class="row"><input id="msg" placeholder="Your message" aria-label="Message">
<button onclick="run(this,send)">Send</button></div>
<div class="row" id="watch" hidden><button onclick="run(this,()=>query('battery'))">Read battery</button>
<button onclick="run(this,()=>query('firmware'))">Read firmware</button>
<button onclick="run(this,()=>query('clock'))">Sync clock</button></div>
<div class="row" id="quick"><button>Hello</button><button>Call me</button>
<button>Food is ready</button><button>Time to study</button><button>Take a break</button></div>
<div class="row"><input id="mins" type="number" min="1" value="5" aria-label="Minutes">
<button onclick="remind()">Send message after these minutes</button></div>
<h2>Replies from device</h2><pre id="log"></pre></section>
<h2>Play songs</h2>
<p>Connect your headphones in Windows Bluetooth settings, then choose songs.</p>
<input id="songs" type="file" accept="audio/*" multiple aria-label="Choose songs">
<div class="row"><select id="track" aria-label="Song"></select></div>
<audio id="player" controls style="width:100%"></audio>
<p></p>
<button onclick="run(this,scan)">Scan nearby</button><ul id="list"></ul>

<script>
const $=i=>document.getElementById(i), say=t=>$('status').textContent=t;
async function api(p,b){const r=await fetch(p,b?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)}:{});
 const j=await r.json(); if(!r.ok) throw Error(j.error); return j}
async function run(btn,f){btn.disabled=true;try{await f()}catch(e){say(e.message)}btn.disabled=false}
async function scan(){say('Scanning for 8 seconds…');const r=await api('/scan'),d=r.devices;
 $('list').replaceChildren(...d.map(x=>{const li=document.createElement('li');
 li.textContent=[x.name,x.id,x.type,x.rssi?x.rssi+' dBm':''].filter(Boolean).join('  |  ');li.onclick=()=>$('id').value=x.id;return li}));
 say(r.warning||d.length+' devices found.')}
async function connect(){say('Connecting…');$('panel').hidden=true;const d=await api('/connect',{id:$('id').value});
 $('char').replaceChildren(...d.writable.map(u=>new Option('Write to '+u.slice(4,8),u)));
 const w=d.writable.find(u=>u.slice(4,8)=='33f1');if(w)$('char').value=w;else $('mode').value='text';
 $('panel').hidden=!d.writable.length;$('watch').hidden=!d.watch;
 say(`Matched ${d.id}. Sends notifications back on: ${d.notifying.join(', ')||'none'}. Writable channels: ${d.writable.length}.`)}
async function query(what){await api('/query',{what});say('Sent '+what+' request. See replies below.')}
async function send(){const d=await api('/send',{char:$('char').value,mode:$('mode').value,text:$('msg').value});
 say('Written: '+d.sent.join(' / '))}
$('quick').onclick=e=>{const b=e.target;if(b.tagName!='BUTTON')return;
 $('msg').value=b.textContent;$('mode').value='watch';
 const w=[...$('char').options].find(o=>o.value.slice(4,8)=='33f1');if(w)$('char').value=w.value;run(b,send)};
$('msg').onkeydown=e=>{if(e.key=='Enter')run(e.target,send)};
function remind(){const m=+$('mins').value,text=$('msg').value,w=[...$('char').options].find(o=>o.value.slice(4,8)=='33f1');
 if(!(m>0)||!text||!w)return say('Connect the watch, type a message and set the minutes.');
 setTimeout(async()=>{try{await api('/send',{char:w.value,mode:'watch',text});say('Reminder sent: '+text)}catch(e){say(e.message)}},m*60000);
 say(`Reminder set for ${m} min. Keep this tab open.`)}
let songs=[];
function play(i){if(!songs[i])return;$('track').selectedIndex=i;URL.revokeObjectURL($('player').src);
 $('player').src=URL.createObjectURL(songs[i]);$('player').play().catch(()=>say('Press play on the player.'))}
$('songs').onchange=e=>{songs=[...e.target.files];$('track').replaceChildren(...songs.map(f=>new Option(f.name)));play(0)};
$('track').onchange=()=>play($('track').selectedIndex);
$('player').onended=()=>play($('track').selectedIndex+1);
setInterval(async()=>{if(!$('panel').hidden)try{$('log').textContent=(await api('/log')).join('\\n')}catch(e){}},1000);
</script>"""


async def index(_):
    return web.Response(text=PAGE, content_type="text/html")


app = web.Application(middlewares=[guard])
app.add_routes([web.get("/", index), web.get("/scan", scan), web.get("/log", log),
                web.post("/connect", connect), web.post("/send", send), web.post("/query", query)])
threading.Timer(2, webbrowser.open, [f"http://127.0.0.1:{PORT}"]).start()
web.run_app(app, host="127.0.0.1", port=PORT)
