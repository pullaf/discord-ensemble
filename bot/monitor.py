"""A tiny built-in web dashboard for debugging the bot's behaviour.

Runs in the bot's own asyncio loop (no extra container). Shows, live:
  - every decision: who said what, which flow it routed to, the tier, and
    whether/why the bot responded or stayed silent
  - the replies it actually sent
  - the current active conversation flows (participants, topic, age)

Served at http://localhost:${DASHBOARD_PORT}. Polls itself every ~1.5s.
"""
from __future__ import annotations

import time
from collections import deque
from typing import Optional

from aiohttp import web

import base64
import os

from .config import cfg
from . import usermem, llm, webhooks

# Newest-first ring buffer of events.
_events: deque[dict] = deque(maxlen=500)
_flows_fn = None     # callable -> list[dict]
_personas = None     # PersonaRegistry
_guilds_fn = None    # callable -> list[(id, name)]


def log_event(**kw) -> None:
    kw["ts"] = time.time()
    _events.appendleft(kw)


def bind(flows_fn, personas, guilds_fn=None) -> None:
    global _flows_fn, _personas, _guilds_fn
    _flows_fn = flows_fn
    _personas = personas
    _guilds_fn = guilds_fn


# --------------------------------------------------------------------------- #
# HTTP handlers
# --------------------------------------------------------------------------- #
async def _api_guilds(_request):
    if _guilds_fn is None:
        return web.json_response([])
    # Emit IDs as strings — Discord snowflakes exceed JS Number.MAX_SAFE_INTEGER.
    return web.json_response([{"id": str(gid), "name": name} for gid, name in _guilds_fn()])


async def _api_events(_request):
    return web.json_response(list(_events))


async def _api_flows(_request):
    return web.json_response(_flows_fn() if _flows_fn else [])


async def _api_config(request):
    if request.method == "POST":
        try:
            data = await request.json()
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({"error": "request too large"}, status=413)
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "invalid json"}, status=400)
        changed = cfg.apply_overrides(data)
        saved = cfg.save_file()  # persist to the durable JSON file
        return web.json_response({"changed": changed, "saved": saved, "config": cfg.tunable()})
    return web.json_response(cfg.tunable())


async def _api_users(request):
    if request.method == "POST":
        try:
            data = await request.json()
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({"error": "request too large"}, status=413)
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "invalid json"}, status=400)
        if data.get("action") == "forget":
            usermem.forget(data.get("persona", ""), int(data.get("guild", 0)), int(data.get("user", 0)))
            return web.json_response({"ok": True})
        return web.json_response({"error": "unknown action"}, status=400)
    return web.json_response(usermem.snapshot())


def _kw_list(v):
    if isinstance(v, list):
        return [str(k).strip() for k in v if str(k).strip()]
    return [k.strip() for k in str(v or "").split(",") if k.strip()]


def _save_avatar(slug: str, data_url: str) -> None:
    """Decode a data: URL (pasted image) and store it for the persona."""
    try:
        b64 = data_url.split(",", 1)[1] if "," in data_url else data_url
        raw = base64.b64decode(b64)
        if 0 < len(raw) <= 8 * 1024 * 1024:
            webhooks.save_avatar_bytes(slug, raw)
    except Exception as e:  # noqa: BLE001
        print(f"[avatar] decode failed: {e}", flush=True)


async def _avatar_file(request):
    slug = request.match_info["slug"]
    path = webhooks.avatar_path(slug)
    if not os.path.exists(path):
        return web.Response(status=404)
    return web.FileResponse(path, headers={"Cache-Control": "no-cache"})


async def _api_personas(request):
    if _personas is None:
        return web.json_response([])
    if request.method == "POST":
        try:
            data = await request.json()
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({"error": "image too large (max 16 MB)"}, status=413)
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "invalid json"}, status=400)
        action = data.get("action")
        if action == "delete":
            _personas.remove(data.get("slug", ""))
            return web.json_response({"ok": True})
        if action == "generate":
            name = (data.get("name") or "").strip()
            brief = (data.get("brief") or "").strip()
            if not name:
                return web.json_response({"error": "name required"}, status=400)
            try:
                gen = await llm.generate_persona(name, brief)
            except Exception as e:  # noqa: BLE001
                return web.json_response({"error": str(e)}, status=500)
            p = _personas.create(name, gen["prompt"], gen["keywords"])
            return web.json_response({"ok": True, "slug": p.slug})
        # create or update (partial: only touch provided fields)
        slug = data.get("slug")
        name = (data.get("name") or "").strip()
        existing = _personas.get(slug) if slug else None
        if existing:
            if name:
                existing.name = name
            if "prompt" in data:
                existing.prompt = data["prompt"]
            if "keywords" in data:
                existing.keywords = [k.lower() for k in _kw_list(data["keywords"])]
            if "names" in data:
                existing.names = _kw_list(data["names"])
            if "avatar_url" in data:
                existing.avatar_url = data["avatar_url"]
            if "enabled" in data:
                existing.enabled = bool(data["enabled"])
            if "guilds" in data:
                existing.guilds = [int(g) for g in data["guilds"] if str(g).isdigit() or isinstance(g, int)]
            _personas.save(existing)
            if data.get("avatar_data"):
                _save_avatar(existing.slug, data["avatar_data"])
            return web.json_response({"ok": True, "slug": existing.slug})
        if not name:
            return web.json_response({"error": "name required"}, status=400)
        p = _personas.create(name, data.get("prompt", ""), _kw_list(data.get("keywords")),
                             data.get("avatar_url", ""))
        p.enabled = bool(data.get("enabled", True))
        _personas.save(p)
        if data.get("avatar_data"):
            _save_avatar(p.slug, data["avatar_data"])
        return web.json_response({"ok": True, "slug": p.slug})
    # GET — guild IDs as strings to avoid JS snowflake rounding.
    return web.json_response([{
        "slug": p.slug, "name": p.name, "prompt": p.prompt,
        "keywords": ", ".join(p.keywords), "names": ", ".join(p.names),
        "avatar_url": p.avatar_url, "enabled": p.enabled,
        "has_avatar": webhooks.has_local_avatar(p.slug),
        "guilds": [str(g) for g in p.guilds],
    } for p in _personas.all()])


async def _index(_request):
    return web.Response(text=_INDEX_HTML, content_type="text/html")


async def start_dashboard() -> Optional[web.AppRunner]:
    if not cfg.dashboard_enabled:
        return None
    app = web.Application(client_max_size=16 * 1024 * 1024)  # 16 MB for avatar uploads
    app.add_routes([
        web.get("/", _index),
        web.get("/api/events", _api_events),
        web.get("/api/flows", _api_flows),
        web.get("/api/guilds", _api_guilds),
        web.get("/api/config", _api_config),
        web.post("/api/config", _api_config),
        web.get("/api/users", _api_users),
        web.post("/api/users", _api_users),
        web.get("/api/personas", _api_personas),
        web.post("/api/personas", _api_personas),
        web.get("/avatars/{slug}", _avatar_file),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", cfg.dashboard_port)
    await site.start()
    print(f"[dashboard] http://localhost:{cfg.dashboard_port}", flush=True)
    return runner


# --------------------------------------------------------------------------- #
# Single-file UI
# --------------------------------------------------------------------------- #
_INDEX_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>bot monitor</title>
<style>
  :root { color-scheme: dark; }
  body { background:#0d1117; color:#c9d1d9; font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace; margin:0; padding:16px; }
  h1 { font-size:15px; margin:0 0 4px; color:#e6edf3; }
  .sub { color:#7d8590; font-size:12px; margin-bottom:14px; }
  .grid { display:grid; grid-template-columns: 2fr 1fr; gap:16px; align-items:start; }
  table { border-collapse:collapse; width:100%; }
  th,td { text-align:left; padding:4px 8px; border-bottom:1px solid #21262d; vertical-align:top; }
  th { color:#7d8590; font-weight:600; position:sticky; top:0; background:#0d1117; }
  .yes { color:#3fb950; } .no { color:#6e7681; }
  .reply td { background:#11201a; }
  .pill { padding:1px 6px; border-radius:10px; font-size:11px; background:#21262d; }
  .t-direct{color:#58a6ff;} .t-engaged{color:#3fb950;} .t-keyword{color:#d29922;} .t-solo{color:#39c5cf;}
  .t-ambient{color:#8957e5;} .t-distraction{color:#db61a2;} .t-lurk{color:#6e7681;} .t-dropped{color:#f85149;}
  .txt { color:#adbac7; } .meta { color:#7d8590; font-size:11px; }
  .card { background:#161b22; border:1px solid #21262d; border-radius:8px; padding:10px; margin-bottom:16px; }
  .flow { border-bottom:1px solid #21262d; padding:6px 0; }
  .flow:last-child{border:0;}
  a { color:#58a6ff; }
  .cfgrow { display:flex; align-items:flex-start; justify-content:space-between; gap:10px; padding:6px 0; border-bottom:1px solid #1b2128; }
  .cfgrow:last-child{ border:0; }
  .cfgrow label { color:#adbac7; }
  .cfgrow .cfgdesc { color:#6e7681; font-size:11px; line-height:1.35; margin-top:1px; max-width:330px; }
  .cfgrow input[type=number]{ width:74px; background:#0d1117; color:#c9d1d9; border:1px solid #30363d; border-radius:5px; padding:2px 5px; font:inherit; text-align:right; flex:none; }
  .cfgrow input[type=checkbox]{ flex:none; }
  button { background:#238636; color:#fff; border:0; border-radius:6px; padding:4px 12px; font:inherit; cursor:pointer; }
  button:hover{ background:#2ea043; }
  .hdr { display:flex; justify-content:space-between; align-items:center; color:#7d8590; margin-bottom:8px; }
  textarea { width:100%; box-sizing:border-box; min-height:340px; background:#0d1117; color:#c9d1d9; border:1px solid #30363d; border-radius:6px; padding:8px; font:inherit; line-height:1.5; resize:vertical; }
  .tabs { display:flex; gap:2px; margin-bottom:14px; border-bottom:1px solid #21262d; }
  .tab { padding:7px 16px; cursor:pointer; color:#7d8590; border-bottom:2px solid transparent; user-select:none; }
  .tab:hover { color:#adbac7; }
  .tab.active { color:#e6edf3; border-bottom-color:#58a6ff; }
  .panel { display:none; }
  .panel.active { display:block; }
</style></head><body>
<h1>🟢 bot monitor</h1>
<div class="sub" id="status">connecting…</div>
<div class="tabs">
  <div class="tab active" data-tab="activity" onclick="showTab('activity')">Activity</div>
  <div class="tab" data-tab="flows" onclick="showTab('flows')">Flows</div>
  <div class="tab" data-tab="memory" onclick="showTab('memory')">Memory</div>
  <div class="tab" data-tab="config" onclick="showTab('config')">Config</div>
  <div class="tab" data-tab="personas" onclick="showTab('personas')">Characters</div>
</div>

<div class="panel active" id="panel-activity">
  <table>
    <thead><tr><th>time</th><th>persona</th><th>flow</th><th>who / message</th><th>route</th><th>tier</th><th>verdict</th></tr></thead>
    <tbody id="rows"></tbody>
  </table>
</div>

<div class="panel" id="panel-flows">
  <div class="card">
    <div class="hdr"><span>ACTIVE FLOWS — conversation threads (expire after the engagement timeout of inactivity)</span></div>
    <div id="flows"></div>
  </div>
</div>

<div class="panel" id="panel-memory">
  <div class="card">
    <div class="hdr"><span>USER MEMORY — durable per-user facts (per server)</span></div>
    <div id="users"></div>
  </div>
</div>

<div class="panel" id="panel-config">
  <div class="card">
    <div class="hdr"><span>LIVE CONFIG — applies instantly &amp; persists</span>
      <span><span id="cfgmsg" class="meta"></span> <button onclick="saveCfg()">save</button></span></div>
    <div id="cfg"></div>
  </div>
</div>

<div class="panel" id="panel-personas">
  <div class="card">
    <div class="hdr"><span>CHARACTERS — webhook personas the orchestrator drives</span>
      <span><input type="text" id="newname" placeholder="name… (e.g. Sensei Yuki)"
        style="width:170px;background:#0d1117;color:#c9d1d9;border:1px solid #30363d;border-radius:5px;padding:3px 6px;font:inherit;">
        <input type="text" id="newbrief" placeholder="optional brief… (e.g. a strict but caring Japanese teacher)"
        style="width:320px;background:#0d1117;color:#c9d1d9;border:1px solid #30363d;border-radius:5px;padding:3px 6px;font:inherit;">
        <button onclick="addPersona()">+ add (AI-generate)</button>
        <span id="pmsg" class="meta"></span></span></div>
    <div id="plist"></div>
  </div>
  <div class="card" id="peditor" style="display:none;">
    <div class="hdr"><span id="petitle">edit</span>
      <span><button onclick="savePersona()">save</button>
        <button onclick="delPersona()" style="background:#6e2530;margin-left:4px;">delete</button></span></div>
    <div class="cfgrow"><div><label>name</label></div>
      <input type="text" id="pname" style="width:200px;background:#0d1117;color:#c9d1d9;border:1px solid #30363d;border-radius:5px;padding:2px 5px;font:inherit;"></div>
    <div class="cfgrow"><div><label>enabled</label></div><input type="checkbox" id="penabled"></div>
    <label class="meta">servers — guilds where this character is active <span style="color:#f85149;font-size:10px">(assign at least one, or it stays silent everywhere)</span></label>
    <div id="pguilds" style="margin:4px 0 12px;display:flex;flex-wrap:wrap;gap:6px;min-height:22px;"></div>
    <label class="meta">names — nicknames that summon this character (comma-separated; blank = use name)</label>
    <input type="text" id="pnames" style="width:100%;box-sizing:border-box;background:#0d1117;color:#c9d1d9;border:1px solid #30363d;border-radius:5px;padding:4px 6px;font:inherit;margin:2px 0 10px;">
    <label class="meta">keywords (comma-separated)</label>
    <input type="text" id="pkeywords" style="width:100%;box-sizing:border-box;background:#0d1117;color:#c9d1d9;border:1px solid #30363d;border-radius:5px;padding:4px 6px;font:inherit;margin:2px 0 10px;">
    <label class="meta">avatar — paste an image below, or give a URL</label>
    <div style="display:flex;gap:10px;align-items:center;margin:2px 0 10px;">
      <div id="pavzone" tabindex="0" title="click then paste an image (Ctrl/Cmd+V)"
        style="width:64px;height:64px;border:1px dashed #30363d;border-radius:8px;display:flex;align-items:center;justify-content:center;cursor:pointer;overflow:hidden;background:#0d1117;">
        <img id="pavprev" style="width:100%;height:100%;object-fit:cover;display:none;">
        <span id="pavhint" class="meta" style="text-align:center;font-size:10px;">paste<br>image</span>
      </div>
      <div style="flex:1;">
        <input type="text" id="pavatar" placeholder="…or https://image-url"
          style="width:100%;box-sizing:border-box;background:#0d1117;color:#c9d1d9;border:1px solid #30363d;border-radius:5px;padding:4px 6px;font:inherit;">
        <div class="meta" style="margin-top:3px;">pasted image wins over URL · cleared image stays until you paste a new one</div>
      </div>
    </div>
    <label class="meta">system prompt</label>
    <textarea id="pprompt" spellcheck="false"></textarea>
  </div>
</div>

<script>
const t = ts => new Date(ts*1000).toLocaleTimeString();
const esc = s => (s||"").replace(/[&<>]/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
const val = id => document.getElementById(id).value;
async function _forget(persona, guild, user){
  return fetch('/api/users', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({action:'forget', persona, guild, user})});
}
async function forgetUser(persona, guild, user){
  if(!confirm('Forget '+persona+'\\'s memory of this user?')) return;
  await _forget(persona, guild, user);
  tick();  // reflect the removal immediately
}
async function forgetAll(guild, user){
  if(!confirm('Forget ALL characters\\' memories of this user?')) return;
  const us = await fetch('/api/users').then(r=>r.json());
  await Promise.all(us
    .filter(u=>String(u.guild)===String(guild) && String(u.user)===String(user))
    .map(u=>_forget(u.persona, guild, user)));
  tick();
}
function showTab(name){
  document.querySelectorAll('.tab').forEach(t=>t.classList.toggle('active', t.dataset.tab===name));
  document.querySelectorAll('.panel').forEach(p=>p.classList.toggle('active', p.id==='panel-'+name));
  if(name==='config') loadCfg();
  if(name==='personas') loadPersonas();
}
let _editingSlug = null;
let _avatarData = null;   // pasted image (data URL) pending save
function _setPreview(src){
  const img=document.getElementById('pavprev'), hint=document.getElementById('pavhint');
  if(src){ img.src=src; img.style.display=''; hint.style.display='none'; }
  else { img.style.display='none'; hint.style.display=''; }
}
function _initAvatarPaste(){
  const z=document.getElementById('pavzone');
  if(!z || z._wired) return; z._wired=true;
  z.addEventListener('paste', e=>{
    for(const it of (e.clipboardData||{}).items||[]){
      if(it.type && it.type.startsWith('image/')){
        const f=it.getAsFile(); const rd=new FileReader();
        rd.onload=()=>{ _avatarData=rd.result; _setPreview(rd.result); };
        rd.readAsDataURL(f); e.preventDefault(); return;
      }
    }
  });
}
async function loadPersonas(){
  const ps = await fetch('/api/personas').then(r=>r.json());
  window._personas = ps;
  document.getElementById('plist').innerHTML = ps.length ? ps.map(p=>{
    const gc = (p.guilds||[]).length;
    const gBadge = gc ? `<span class="meta">· ${gc} server${gc>1?'s':''}</span>`
      : `<span style="color:#f85149;font-size:11px">· ⚠ no servers</span>`;
    return `<div class="flow"><b>${p.enabled?'🟢':'⚪'} ${esc(p.name)}</b> `+
      `<span class="meta">(${esc(p.slug)}) · ${esc(p.keywords)||'no keywords'}</span> ${gBadge}`+
      `<span style="float:right">`+
        `<button style="background:#30363d" onclick="editPersona('${p.slug}')">edit</button> `+
        `<button style="background:#30363d" onclick="togglePersona('${p.slug}',${p.enabled?'false':'true'})">${p.enabled?'disable':'enable'}</button>`+
      `</span></div>`;
  }).join('') : '<span class="meta">no characters yet — add one above</span>';
}
async function editPersona(slug){
  const p = (window._personas||[]).find(x=>x.slug===slug); if(!p) return;
  _editingSlug = slug; _avatarData = null;
  document.getElementById('peditor').style.display='';
  document.getElementById('petitle').textContent = 'edit — '+p.name;
  document.getElementById('pname').value = p.name;
  document.getElementById('penabled').checked = p.enabled;
  document.getElementById('pnames').value = p.names||'';
  document.getElementById('pkeywords').value = p.keywords;
  document.getElementById('pavatar').value = p.avatar_url||'';
  document.getElementById('pprompt').value = p.prompt||'';
  _initAvatarPaste();
  if(p.has_avatar) _setPreview('/avatars/'+p.slug+'?t='+Date.now());
  else if(p.avatar_url) _setPreview(p.avatar_url);
  else _setPreview(null);
  // Load guild checkboxes.
  const assignedGuilds = new Set((p.guilds||[]).map(String));
  const gz = document.getElementById('pguilds');
  gz.innerHTML = '<span class="meta" style="font-size:11px">loading…</span>';
  try {
    const guilds = await fetch('/api/guilds').then(r=>r.json());
    gz.innerHTML = guilds.length
      ? guilds.map(g=>`<label style="display:flex;align-items:center;gap:5px;background:#21262d;padding:3px 10px;border-radius:4px;cursor:pointer;user-select:none">`+
          `<input type="checkbox" name="pguild" value="${g.id}" ${assignedGuilds.has(String(g.id))?'checked':''}>`+
          `${esc(g.name)}</label>`).join('')
      : '<span class="meta">no servers found — is the bot in any server?</span>';
  } catch(e){ gz.innerHTML = '<span style="color:#f85149">failed to load servers</span>'; }
}
async function _post(body){
  const msg = document.getElementById('pmsg');
  try {
    const resp = await fetch('/api/personas', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const r = await resp.json();
    msg.textContent = r.ok ? 'saved ✓' : ('⚠ '+(r.error||'error')); msg.style.color = r.ok ? '#3fb950' : '#f85149';
    if(r.ok) await loadPersonas();
  } catch(e){ msg.textContent='⚠ '+e; msg.style.color='#f85149'; }
  setTimeout(()=>{ msg.textContent=''; }, 5000);
}
async function savePersona(){
  const guilds = [...document.querySelectorAll('#pguilds input[name=pguild]:checked')].map(i=>i.value);
  const body = {slug:_editingSlug, name:val('pname'), enabled:document.getElementById('penabled').checked,
    names:val('pnames'), keywords:val('pkeywords'), avatar_url:val('pavatar'), prompt:val('pprompt'),
    guilds};
  if(_avatarData) body.avatar_data = _avatarData;
  await _post(body);
  _avatarData = null;
}
async function togglePersona(slug,on){ await _post({slug, enabled:on}); }
async function delPersona(){
  if(!_editingSlug || !confirm('Delete this character?')) return;
  await _post({action:'delete', slug:_editingSlug});
  document.getElementById('peditor').style.display='none'; _editingSlug=null;
}
async function addPersona(){
  const name = val('newname').trim(); if(!name) return;
  const brief = val('newbrief').trim();
  const msg = document.getElementById('pmsg'); msg.textContent='generating…'; msg.style.color='#d29922';
  try {
    const r = await fetch('/api/personas', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({action:'generate', name, brief})}).then(r=>r.json());
    msg.textContent = r.ok ? ('created '+r.slug) : (r.error||'error'); msg.style.color = r.ok ? '#3fb950' : '#f85149';
    document.getElementById('newname').value=''; document.getElementById('newbrief').value=''; await loadPersonas();
    if(r.ok) editPersona(r.slug);
  } catch(e){ msg.textContent='error'; msg.style.color='#f85149'; }
}
async function tick(){
  try {
    const [ev, fl] = await Promise.all([
      fetch('/api/events').then(r=>r.json()),
      fetch('/api/flows').then(r=>r.json())
    ]);
    document.getElementById('status').textContent =
      `${ev.length} events · ${fl.length} active flow(s) · refreshed ${new Date().toLocaleTimeString()}`;
    document.getElementById('rows').innerHTML = ev.map(e=>{
      const who = esc(e.persona||'');
      if(e.type==='reply'){
        return `<tr class="reply"><td class="meta">${t(e.ts)}</td><td class="meta">${who}</td><td class="meta">${esc(e.flow)}</td>`+
               `<td class="txt">↳ ${esc(e.reply)}</td><td colspan=3 class="meta">sent</td></tr>`;
      }
      const v = e.respond ? `<span class="yes">✓ reply</span>` : `<span class="no">✗ ${esc(e.detail||'silent')}</span>`;
      return `<tr><td class="meta">${t(e.ts)}</td><td class="meta">${who}</td><td class="meta">${esc(e.flow)}</td>`+
             `<td><span class="meta">${esc(e.author)}:</span> <span class="txt">${esc(e.text)}</span></td>`+
             `<td class="meta">${esc(e.route)}</td>`+
             `<td><span class="pill t-${esc(e.tier)}">${esc(e.tier)}</span></td><td>${v}</td></tr>`;
    }).join('');
    document.getElementById('flows').innerHTML = fl.length ? fl.map(f=>{
      const spoke = f.bot_spoke_ago==null ? 'never' : f.bot_spoke_ago+'s ago';
      const recent = (f.recent||[]).map(r=>`<div class="meta" style="white-space:pre-wrap">· ${esc(r)}</div>`).join('');
      return `<div class="flow"><b>${esc(f.persona)} / ${esc(f.flow_id)}</b> `+
        `<span class="meta">· ${f.participants} ppl · ${f.messages} msgs · idle ${f.age}s · `+
        `<span style="color:${f.expires_in<30?'#f85149':'#7d8590'}">expires in ${f.expires_in}s</span> · `+
        `silence ${f.silence} · spoke ${spoke}</span>`+
        `<div class="txt">topic: ${esc(f.topic)||'<span class=meta>—</span>'}</div>${recent}</div>`;
    }).join('') : '<span class="meta">none — idle</span>';
    const us = await fetch('/api/users').then(r=>r.json());
    // Group by user (one block per person), listing each character's memory of them.
    const groups = {};
    for(const u of us){
      const k = u.guild+'/'+u.user;
      (groups[k] = groups[k] || {name:u.name, guild:u.guild, user:u.user, items:[]}).items.push(u);
    }
    const gl = Object.values(groups);
    document.getElementById('users').innerHTML = gl.length ? gl.map(g=>
      `<div class="flow"><b>${esc(g.name)}</b> `+
      `<span class="meta">· ${g.items.length} character${g.items.length>1?'s':''} remember them</span>`+
      `<button style="background:#6e2530;float:right;padding:2px 8px" onclick="forgetAll('${g.guild}','${g.user}')">forget all</button>`+
      g.items.map(u=>
        `<div style="margin:6px 0 0;padding-left:8px;border-left:2px solid #30363d">`+
        `<span class="meta">${esc(u.persona)} · ${u.pending} pending</span>`+
        `<button style="background:#6e2530;float:right;padding:1px 7px;font-size:11px" onclick="forgetUser('${esc(u.persona)}','${u.guild}','${u.user}')">forget</button>`+
        `<div class="txt" style="white-space:pre-wrap">${esc(u.facts) || '<span class="meta">no facts yet</span>'}</div></div>`
      ).join('')+
      `</div>`
    ).join('') : '<span class="meta">no one remembered yet</span>';
  } catch(err){ document.getElementById('status').textContent = 'disconnected: '+err; }
}
const CFG_HELP = {
  debounce_seconds: "Seconds of quiet to wait before reacting to non-direct messages (batches a burst into one reply). Direct @mentions/replies skip this.",
  engagement_timeout: "How long (seconds) a conversation stays 'active' before she drifts back to lurking and stops auto-continuing it.",
  semantic_threshold: "Cosine similarity 0–1 for treating a new message as the same topic/flow. Higher = stricter topic isolation.",
  p_engaged: "Chance she replies to a message in a conversation she's already part of (the back-and-forth tier).",
  p_keyword: "Chance she chimes in on a message containing one of her interest keywords (persona.py).",
  p_ambient: "Chance she randomly chimes into general chatter she isn't part of. Keep low.",
  p_distraction: "Chance she abandons her current thread to chase a brand-new topic someone drops.",
  speak_cooldown: "Seconds after she speaks during which ambient/keyword chime-ins are suppressed (anti-spam). In a busy group it also paces her engaged replies.",
  max_queued: "Max replies queued per channel. If she's this far behind, new triggers are dropped — hard cap against runaway monologuing.",
  memory_every: "Refresh a user's durable memory profile after this many of their messages (a cheap summarization call).",
  memory_idle_flush: "Also consolidate a user's pending messages into memory once they've been idle this many seconds (so a drop-and-leave still gets remembered).",
  memory_retention_days: "Backstop: forget a user ENTIRELY after this many idle days (each interaction renews it). 0 = never. Note: individual stale facts already decay automatically each time memory refreshes.",
  topic_refresh_every: "Re-embed a flow's topic from its recent transcript every N messages, so semantic routing follows the conversation as it drifts.",
  max_persona_chain: "Max consecutive character-to-character replies before they all go quiet until a human speaks again (anti-loop).",
  persona_react_window: "Characters only react to each OTHER if a human spoke within this many seconds (keeps them from chatting alone forever).",
  persona_reply_cooldown: "Minimum seconds between any two character posts in a channel (paces the group).",
  max_personas_per_msg: "At most this many characters answer a single message (prevents a pile-on).",
  reply_quote_chance: "Chance a character prepends a small '↪ replying to …' quote-link (webhooks can't do native replies). Only fires in multi-user flows.",
  active_window: "How long (seconds) a person counts as 'active' after their last message, for the quiet-channel check.",
  solo_max_humans: "If at most this many humans are active, the channel is 'quiet' and she treats your messages as aimed at her.",
  solo_p: "Reply chance in a quiet channel (no cooldown, no LLM gate) — high, since you're basically talking to her. Only applies when no other character is already engaged.",
  engaged_window: "A character counts as 'still engaged' in a channel for this many seconds after it last spoke. While someone's engaged, other characters stop treating the channel as a solo 1:1 and only chime in on genuine interest.",
  hush_reset_silence: "After a 'shut up' (a phrase or /persona hush), the channel stays quiet until a character is named again, OR it's been silent this many seconds and someone starts fresh.",
  default_language: "Language for the bot's INTERNAL text (user-memory profiles, generated personas). Replies still mirror whatever language the user writes in — this only stops memories ending up in random languages.",
  chars_per_second: "Simulated typing speed: longer replies show the typing indicator longer.",
  max_typing_delay: "Hard cap (seconds) on the simulated typing delay, however long the reply is.",
  use_llm_gate: "Use the small model as a final yes/no 'would she jump in here?' check on non-direct messages. Off = pure dice + heuristics (cheaper).",
};
async function loadCfg(){
  const c = await fetch('/api/config').then(r=>r.json());
  document.getElementById('cfg').innerHTML = Object.entries(c).map(([k,v])=>{
    const inp = (typeof v === 'boolean')
      ? `<input type="checkbox" data-k="${k}" ${v?'checked':''}>`
      : (typeof v === 'string')
      ? `<input type="text" data-k="${k}" value="${esc(v)}" style="width:120px;text-align:left">`
      : `<input type="number" step="any" data-k="${k}" value="${v}">`;
    const help = CFG_HELP[k] ? `<div class="cfgdesc">${esc(CFG_HELP[k])}</div>` : '';
    return `<div class="cfgrow"><div><label>${k}</label>${help}</div>${inp}</div>`;
  }).join('');
}
async function saveCfg(){
  const body = {};
  document.querySelectorAll('#cfg input').forEach(i=>{
    body[i.dataset.k] = (i.type==='checkbox') ? i.checked
      : (i.type==='text') ? i.value : parseFloat(i.value);
  });
  const msg = document.getElementById('cfgmsg');
  try {
    const r = await fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)}).then(r=>r.json());
    msg.textContent = r.saved ? 'saved ✓ (live)' : 'applied (file save failed)';
    msg.style.color = r.saved ? '#3fb950' : '#d29922';
  } catch(e){ msg.textContent='error'; msg.style.color='#f85149'; }
  setTimeout(()=>{ msg.textContent=''; }, 3000);
}
loadCfg();
tick(); setInterval(tick, 1500);
</script></body></html>"""
