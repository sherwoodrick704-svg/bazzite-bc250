#!/usr/bin/env python3
import os, re, time, json, glob, threading, subprocess, pwd
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT        = int(os.environ.get("PORT", "8089"))
RETENTION_S = int(os.environ.get("RETENTION_H", "12")) * 3600
MAX_VIEW_S  = int(os.environ.get("MAX_VIEW_MIN", "180")) * 60
SNAPSHOT    = os.environ.get("SNAPSHOT", "/var/home/bazzite/bc250-resmon.json")
SCLK_MAX    = int(os.environ.get("SCLK_MAX", "2150"))
STAY_AWAKE  = "/var/home/bazzite/stay-awake"
SKIP_IF     = ("lo","veth","docker","virbr","br-","tailscale","wg","cni","flannel","tun","tap")

_lock = threading.Lock()
samples = deque()
markers = deque()
_prev_cpu = {}
_prev_net = None
_upd = {"state": "idle", "log": ""}
HEALTH = {"ts": 0, "items": [], "image": "?", "version": "?"}
_hlock = threading.Lock()

def cpu_pcts():
    global _prev_cpu
    out = {}
    try:
        with open("/proc/stat") as f:
            for line in f:
                if not line.startswith("cpu"):
                    continue
                p = line.split()
                v = list(map(int, p[1:]))
                idle = v[3] + (v[4] if len(v) > 4 else 0)
                total = sum(v)
                prev = _prev_cpu.get(p[0])
                _prev_cpu[p[0]] = (total, idle)
                if prev:
                    dt = total - prev[0]; di = idle - prev[1]
                    out[p[0]] = 100.0 * (dt - di) / dt if dt > 0 else 0.0
    except Exception:
        pass
    tot = out.get("cpu")
    cores = [v for k, v in out.items() if k != "cpu"]
    cmax = max(cores) if cores else None
    return (round(tot, 1) if tot is not None else None,
            round(cmax, 1) if cmax is not None else None)

def hwmon_temp(name):
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            if open(h + "/name").read().strip() == name:
                return round(int(open(h + "/temp1_input").read().strip()) / 1000.0, 1)
        except Exception:
            pass
    return None

def _fan_hwmon():
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        if os.path.exists(h + "/pwm2") and os.path.exists(h + "/fan2_input"):
            return h
    return None

def fan_rpm():
    h = _fan_hwmon()
    if h:
        try: return int(open(h + "/fan2_input").read().strip())
        except Exception: pass
    return None

def fan_pct():
    h = _fan_hwmon()
    if h:
        try: return round(int(open(h + "/pwm2").read().strip()) / 255.0 * 100.0)
        except Exception: pass
    return None

def gpu_freq_fallback():
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            if open(h + "/name").read().strip() == "amdgpu":
                return round(int(open(h + "/freq1_input").read().strip()) / 1e6)
        except Exception:
            pass
    return None

def read_pm_info():
    for p in glob.glob("/sys/kernel/debug/dri/*/amdgpu_pm_info"):
        try:
            txt = open(p).read()
        except Exception:
            continue
        if "SCLK" not in txt:
            continue
        d = {}
        for line in txt.splitlines():
            s = line.strip()
            if s.endswith("(SCLK)"):
                try: d["sclk"] = int(float(s.split()[0]))
                except Exception: pass
            elif "current SoC" in s:
                try: d["power"] = round(float(s.split()[0]), 1)
                except Exception: pass
            elif s.startswith("GPU Temperature"):
                try: d["gtemp"] = float(s.split(":")[1].strip().split()[0])
                except Exception: pass
        return d
    return {}

def _nics():
    out = []
    for d in glob.glob("/sys/class/net/*"):
        n = os.path.basename(d)
        if n.startswith(SKIP_IF) or not os.path.exists(d + "/statistics/rx_bytes"):
            continue
        out.append(n)
    return out

def net_rates():
    """Download/upload in Mbit/s summed across real NICs, since the previous sample."""
    global _prev_net
    rx = tx = 0
    for n in _nics():
        try:
            rx += int(open("/sys/class/net/%s/statistics/rx_bytes" % n).read())
            tx += int(open("/sys/class/net/%s/statistics/tx_bytes" % n).read())
        except Exception:
            pass
    now = time.time(); prev = _prev_net; _prev_net = (now, rx, tx)
    if not prev or now <= prev[0]:
        return None, None
    dt = now - prev[0]
    return (round(max(0, rx - prev[1]) * 8 / dt / 1e6, 1),
            round(max(0, tx - prev[2]) * 8 / dt / 1e6, 1))

def link_info():
    """e.g. 'enp4s0 1 Gb/s' for each NIC that is up."""
    parts = []
    for n in _nics():
        try:
            if open("/sys/class/net/%s/operstate" % n).read().strip() != "up":
                continue
            sp = int(open("/sys/class/net/%s/speed" % n).read().strip())
            if sp <= 0:
                parts.append(n)
            else:
                parts.append("%s %s" % (n, ("%g Gb/s" % (sp / 1000)) if sp >= 1000 else ("%d Mb/s" % sp)))
        except Exception:
            parts.append(n)
    return ", ".join(parts) or None

def load_avg():
    try: return float(open("/proc/loadavg").read().split()[0])
    except Exception: return None

def sample_now():
    tot, cmax = cpu_pcts()
    pm = read_pm_info()
    sclk = pm.get("sclk")
    if sclk is None:
        sclk = gpu_freq_fallback()
    gload = round(min(100.0, 100.0 * sclk / SCLK_MAX), 1) if sclk is not None else None
    gt = hwmon_temp("amdgpu")
    rx, tx = net_rates()
    return {"rx": rx, "tx": tx, "ts": time.time(), "cpu": tot, "coremax": cmax, "sclk": sclk, "gload": gload,
            "ctemp": hwmon_temp("k10temp"), "gtemp": gt if gt is not None else pm.get("gtemp"),
            "power": pm.get("power"), "fan": fan_rpm(), "fanpct": fan_pct(), "load": load_avg()}

def prune(now):
    cut = now - RETENTION_S
    while samples and samples[0]["ts"] < cut:
        samples.popleft()
    while markers and markers[0]["ts"] < cut:
        markers.popleft()

def snap_save():
    try:
        with _lock:
            data = {"samples": list(samples)[-8000:], "markers": list(markers)}
        tmp = SNAPSHOT + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, SNAPSHOT)
    except Exception:
        pass

def snap_load():
    try:
        d = json.load(open(SNAPSHOT))
        for s in d.get("samples", []):
            samples.append(s)
        for m in d.get("markers", []):
            markers.append(m)
    except Exception:
        pass

def sampler():
    cpu_pcts(); net_rates()
    snap_load()
    time.sleep(1)
    last_save = 0.0
    while True:
        s = sample_now()
        with _lock:
            samples.append(s); prune(s["ts"])
        if s["ts"] - last_save > 15:
            snap_save(); last_save = s["ts"]
        time.sleep(1)

def add_marker():
    s = None
    with _lock:
        if samples:
            s = samples[-1]
    m = {"ts": time.time()}
    if s:
        for k in ("cpu", "coremax", "sclk", "gtemp", "ctemp", "power", "fan"):
            m[k] = s.get(k)
    with _lock:
        markers.append(m)
    return m

def build_data():
    now = time.time()
    with _lock:
        snap = [s for s in samples if s["ts"] > now - MAX_VIEW_S]
        mk = list(markers)
    cur = snap[-1] if snap else {}
    labels = [int(s["ts"] * 1000) for s in snap]
    def ser(key): return [s.get(key) for s in snap]
    mk_sorted = sorted(mk, key=lambda m: m["ts"], reverse=True)
    return {"cur": cur, "count": len(snap), "link": link_info(),
            "stayawake": os.path.exists(STAY_AWAKE), "update": dict(_upd),
            "chart": {"labels": labels, "cpu": ser("cpu"), "coremax": ser("coremax"),
                      "gload": ser("gload"), "ctemp": ser("ctemp"), "gtemp": ser("gtemp"), "fanpct": ser("fanpct"),
                      "rx": ser("rx"), "tx": ser("tx")},
            "markers": [{"ts": int(m["ts"]*1000), "cpu": m.get("cpu"), "coremax": m.get("coremax"),
                         "sclk": m.get("sclk"), "gtemp": m.get("gtemp"), "ctemp": m.get("ctemp"),
                         "power": m.get("power"), "fan": m.get("fan")} for m in mk_sorted],
            "marker_ts": [int(m["ts"]*1000) for m in mk]}

PAGE = """<!DOCTYPE html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>BC250 Resource Monitor</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>
:root{--bg:#0b0f17;--card:#141b26;--line:#1f2937;--txt:#e5e7eb;--muted:#8b97a7;
--amber:#fbbf24;--red:#f87171;--blue:#60a5fa;--purple:#a78bfa;--cyan:#22d3ee;--green:#34d399}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);
font:14px/1.4 system-ui,Segoe UI,Roboto,sans-serif;padding:16px}
h1{font-size:18px;margin:0 0 2px}.sub{color:var(--muted);font-size:12px;margin-bottom:14px}
.row{display:flex;flex-wrap:wrap;gap:12px;margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 16px;min-width:105px;flex:1}
.k{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.05em}
.v{font-size:22px;font-weight:600;margin-top:4px}
.blue{color:var(--blue)}.amber{color:var(--amber)}.red{color:var(--red)}.purple{color:var(--purple)}.cyan{color:var(--cyan)}.green{color:var(--green)}
.wrap{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;margin-bottom:16px}
canvas{width:100%!important;height:300px!important}
button#mark{width:100%;padding:18px;font-size:19px;font-weight:700;color:#fff;background:#b91c1c;
border:none;border-radius:12px;margin-bottom:16px;cursor:pointer}button#mark:active{background:#7f1d1d}
.ranges{display:flex;gap:8px;margin-bottom:12px;flex-wrap:wrap}
.rng{background:var(--card);border:1px solid var(--line);color:var(--muted);border-radius:8px;padding:8px 14px;font-size:13px;cursor:pointer}
.rng.on{background:#1e3a5f;border-color:#3b82f6;color:#fff;font-weight:600}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line)}
th{color:var(--muted);font-weight:500;font-size:11px;text-transform:uppercase}
.hot{color:var(--red);font-weight:600}.note{color:var(--muted);font-size:12px}
</style></head><body>
<h1>BC250 Resource Monitor</h1>
<div class=sub>Real sensors: CPU load, GPU clock, temps, SoC power, fan speed, and network traffic.</div>
<button id=mark onclick="mark()">MARK A HITCH (tap now)</button>
<div style="display:flex;gap:12px;margin-bottom:16px">
 <button id=killrd onclick="killRD()" style="flex:1;padding:14px;font-size:15px;font-weight:700;color:#fff;background:#7c3aed;border:none;border-radius:12px;cursor:pointer">Kill RetroDECK</button>
 <button id=rebootb onclick="rebootBtn()" style="flex:1;padding:14px;font-size:15px;font-weight:700;color:#fff;background:#b45309;border:none;border-radius:12px;cursor:pointer">Reboot</button>
</div>
<div style="display:flex;gap:12px;margin-bottom:16px">
 <button id=stayb onclick="stayBtn()" style="flex:1;padding:14px;font-size:15px;font-weight:700;color:#fff;background:#334155;border:none;border-radius:12px;cursor:pointer">Stay Awake: off</button>
 <button id=updb onclick="updBtn()" style="flex:1;padding:14px;font-size:15px;font-weight:700;color:#fff;background:#0f766e;border:none;border-radius:12px;cursor:pointer">Update</button>
</div>
<div class=wrap id=health>
 <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
  <b id=hsum>System health: checking...</b>
  <button class=rng onclick="loadHealth(1)">Re-check</button>
 </div>
 <details id=hdet style="margin-top:6px"><summary class=note style="cursor:pointer">Show all checks</summary><div id=hlist style="margin-top:6px;font-size:13px;line-height:1.6"></div></details>
</div>
<div id=updlog class=wrap style="display:none;white-space:pre-wrap;font:12px/1.4 ui-monospace,monospace;color:var(--muted)"></div>
<div class=row>
 <div class=card><div class=k>CPU total</div><div class="v blue" id=cpu>-</div></div>
 <div class=card><div class=k>Hottest core</div><div class="v amber" id=coremax>-</div></div>
 <div class=card><div class=k>GPU clock</div><div class="v purple" id=sclk>-</div></div>
 <div class=card><div class=k>SoC power</div><div class="v cyan" id=power>-</div></div>
 <div class=card><div class=k>CPU temp</div><div class="v red" id=ctemp>-</div></div>
 <div class=card><div class=k>GPU temp</div><div class="v red" id=gtemp>-</div></div>
 <div class=card><div class=k>Fan</div><div class="v green" id=fan>-</div></div>
 <div class=card><div class=k>Load</div><div class=v id=load>-</div></div>
 <div class=card><div class=k>Download</div><div class="v blue" id=rx>-</div></div>
 <div class=card><div class=k>Upload</div><div class="v green" id=tx>-</div></div>
</div>
<div class=sub id=link style="margin-top:-8px">Link: -</div>
<div class=ranges>
 <button class=rng data-s=600 onclick="setRange(600)">10 min</button>
 <button class="rng on" data-s=1800 onclick="setRange(1800)">30 min</button>
 <button class=rng data-s=3600 onclick="setRange(3600)">1 hour</button>
 <button class=rng data-s=10800 onclick="setRange(10800)">3 hours</button>
</div>
<div class=wrap><canvas id=chart></canvas></div>
<div class=wrap><canvas id=netchart style="height:200px!important"></canvas></div>
<div class=wrap>
 <div style="margin-bottom:8px"><b>Hitch markers</b> <span class=note>-- what the box was doing each time you tapped.</span></div>
 <table><thead><tr><th>Time</th><th>CPU %</th><th>Core %</th><th>GPU MHz</th><th>GPU C</th><th>CPU C</th><th>Watts</th><th>Fan RPM</th></tr></thead>
 <tbody id=tb></tbody></table>
</div>
<script>
var RANGE=1800;
function ft(ms){return new Date(ms).toLocaleTimeString()}
function pv(v,s){return v==null?'-':(v+(s||''))}
async function mark(){await fetch('/mark');setTimeout(tick,150)}
async function killRD(){var b=document.getElementById('killrd');var t=b.textContent;b.textContent='Killing...';
 try{var r=await (await fetch('/kill-retrodeck',{method:'POST'})).json();b.textContent=r.ok?'Killed':'Not running';}
 catch(e){b.textContent='Error';}setTimeout(function(){b.textContent=t;},2000);}
var _rb=false,_rbt;
function rebootBtn(){var b=document.getElementById('rebootb');
 if(!_rb){_rb=true;b.textContent='Tap again to REBOOT';b.style.background='#dc2626';
  _rbt=setTimeout(function(){_rb=false;b.textContent='Reboot';b.style.background='#b45309';},3000);return;}
 clearTimeout(_rbt);_rb=false;b.textContent='Rebooting...';fetch('/reboot',{method:'POST'});}
async function stayBtn(){try{await fetch('/stay-awake',{method:'POST'});}catch(e){}tick();}
var _ud=false,_udt;
function updBtn(){var b=document.getElementById('updb');
 if(!_ud){_ud=true;b.textContent='Tap again: update + reboot';b.style.background='#dc2626';
  _udt=setTimeout(function(){_ud=false;b.textContent='Update';b.style.background='#0f766e';},3000);return;}
 clearTimeout(_udt);_ud=false;b.style.background='#0f766e';fetch('/update',{method:'POST'}).then(function(){tick()});}
function esc(t){return String(t).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
async function loadHealth(f){var s=document.getElementById('hsum');s.textContent='System health: checking...';s.style.color='';
 try{var h=await (await fetch('/health'+(f?'?fresh=1':''))).json();var it=h.items||[],bad=it.filter(function(x){return !x.ok});
  s.textContent=bad.length?('System health: '+bad.length+' issue'+(bad.length>1?'s':'')+' ('+(it.length-bad.length)+'/'+it.length+' OK)'):('System health: all good ('+it.length+'/'+it.length+')');
  s.style.color=bad.length?'var(--red)':'var(--green)';
  var g='',html='<div class=note>Image version '+esc(h.version)+'</div>';
  it.forEach(function(x){if(x.group!==g){g=x.group;html+='<div style="margin-top:6px"><b>'+esc(g)+'</b></div>'}
   html+='<div>'+(x.ok?'&#9989;':'&#10060;')+' '+esc(x.name)+(x.detail?' <span class=note>- '+esc(x.detail)+'</span>':'')+'</div>'});
  document.getElementById('hlist').innerHTML=html;if(bad.length)document.getElementById('hdet').open=true;
 }catch(e){s.textContent='System health: check failed';s.style.color='var(--red)'}}
function rate(v){return v==null?'-':(v>=1000?(v/1000).toFixed(2)+' Gb/s':v+' Mb/s')}
function setRange(s){RANGE=s;document.querySelectorAll('.rng').forEach(function(b){b.classList.toggle('on',(+b.dataset.s)===s)});tick();}
var chart,netchart;
async function tick(){
 var d=await (await fetch('/data')).json();var c=d.cur||{};
 document.getElementById('cpu').textContent=pv(c.cpu,'%');
 var cm=document.getElementById('coremax');cm.textContent=pv(c.coremax,'%');cm.className='v '+((c.coremax||0)>=90?'red':'amber');
 document.getElementById('sclk').textContent=pv(c.sclk,' MHz');
 document.getElementById('power').textContent=pv(c.power,' W');
 document.getElementById('ctemp').textContent=pv(c.ctemp,' C');
 document.getElementById('gtemp').textContent=pv(c.gtemp,' C');
 document.getElementById('fan').textContent=pv(c.fan,' RPM');
 document.getElementById('load').textContent=pv(c.load,'');
 document.getElementById('rx').textContent=rate(c.rx);
 document.getElementById('tx').textContent=rate(c.tx);
 document.getElementById('link').textContent='Link: '+(d.link||'-');
 var sb=document.getElementById('stayb');sb.textContent='Stay Awake: '+(d.stayawake?'ON':'off');sb.style.background=d.stayawake?'#16a34a':'#334155';
 var u=d.update||{},ul=document.getElementById('updlog'),ub=document.getElementById('updb');
 if(u.state&&u.state!=='idle'){ul.style.display='block';ul.textContent=u.log||'';}
 if(!_ud){ub.textContent=u.state==='running'?'Updating...':u.state==='rebooting'?'Rebooting...':'Update';}
 var tb=document.getElementById('tb');tb.innerHTML='';
 d.markers.forEach(function(m){var tr=document.createElement('tr');
  tr.innerHTML='<td>'+ft(m.ts)+'</td><td'+(m.cpu>=90?" class=hot":"")+'>'+pv(m.cpu,'%')+'</td>'+
   '<td'+(m.coremax>=90?" class=hot":"")+'>'+pv(m.coremax,'%')+'</td><td>'+pv(m.sclk,'')+'</td>'+
   '<td>'+pv(m.gtemp,'')+'</td><td>'+pv(m.ctemp,'')+'</td><td>'+pv(m.power,'')+'</td><td>'+pv(m.fan,'')+'</td>';
  tb.appendChild(tr)});
 if(d.markers.length===0){tb.innerHTML='<tr><td colspan=8 class=note>No hitches marked. Everything smooth.</td></tr>'}
 var L=d.chart.labels;
 var nowms=Date.now(), cutoff=nowms-RANGE*1000;
 function pts(a){var r=[];for(var i=0;i<a.length;i++){if(L[i]>=cutoff)r.push({x:L[i],y:a[i]})}return r}
 var mset=d.marker_ts.filter(function(t){return t>=cutoff}).map(function(t){return{x:t,y:100}});
 if(!chart){
  chart=new Chart(document.getElementById('chart'),{type:'line',
   data:{datasets:[
     {label:'CPU %',data:pts(d.chart.cpu),borderColor:'#60a5fa',borderWidth:1,pointRadius:0,tension:.2,spanGaps:true},
     {label:'Hottest core %',data:pts(d.chart.coremax),borderColor:'#fbbf24',borderWidth:1,pointRadius:0,tension:.2,spanGaps:true},
     {label:'GPU clock %',data:pts(d.chart.gload),borderColor:'#a78bfa',borderWidth:1,pointRadius:0,tension:.2,spanGaps:true},
     {label:'Fan %',data:pts(d.chart.fanpct),borderColor:'#34d399',borderWidth:1,pointRadius:0,tension:.2,spanGaps:true},
     {label:'CPU temp C',data:pts(d.chart.ctemp),borderColor:'#f87171',borderWidth:1,pointRadius:0,tension:.2,spanGaps:true,yAxisID:'y2'},
     {label:'GPU temp C',data:pts(d.chart.gtemp),borderColor:'#fb923c',borderWidth:1,pointRadius:0,tension:.2,spanGaps:true,yAxisID:'y2'},
     {label:'hitch',data:mset,borderColor:'#ef4444',backgroundColor:'#ef4444',showLine:false,pointRadius:5,pointStyle:'triangle'}]},
   options:{animation:false,responsive:true,maintainAspectRatio:false,
    scales:{x:{type:'linear',min:cutoff,max:nowms,ticks:{callback:ft,maxTicksLimit:8,color:'#8b97a7'},grid:{color:'#1f2937'}},
      y:{min:0,max:100,title:{display:true,text:'% (CPU / GPU / Fan)',color:'#8b97a7'},ticks:{color:'#8b97a7'},grid:{color:'#1f2937'}},
      y2:{position:'right',min:0,max:110,title:{display:true,text:'temp C',color:'#8b97a7'},ticks:{color:'#8b97a7'},grid:{display:false}}},
    plugins:{legend:{labels:{color:'#8b97a7',boxWidth:12}}}}});
 }else{
  chart.data.datasets[0].data=pts(d.chart.cpu);chart.data.datasets[1].data=pts(d.chart.coremax);
  chart.data.datasets[2].data=pts(d.chart.gload);chart.data.datasets[3].data=pts(d.chart.fanpct);
  chart.data.datasets[4].data=pts(d.chart.ctemp);chart.data.datasets[5].data=pts(d.chart.gtemp);
  chart.data.datasets[6].data=mset;
 }
 var nd=[pts(d.chart.rx),pts(d.chart.tx)];
 if(!netchart){
  netchart=new Chart(document.getElementById('netchart'),{type:'line',
   data:{datasets:[
     {label:'Download Mb/s',data:nd[0],borderColor:'#60a5fa',backgroundColor:'rgba(96,165,250,.15)',fill:true,borderWidth:1,pointRadius:0,tension:.2,spanGaps:true},
     {label:'Upload Mb/s',data:nd[1],borderColor:'#34d399',borderWidth:1,pointRadius:0,tension:.2,spanGaps:true}]},
   options:{animation:false,responsive:true,maintainAspectRatio:false,
    scales:{x:{type:'linear',min:cutoff,max:nowms,ticks:{callback:ft,maxTicksLimit:8,color:'#8b97a7'},grid:{color:'#1f2937'}},
      y:{min:0,title:{display:true,text:'network Mb/s',color:'#8b97a7'},ticks:{color:'#8b97a7'},grid:{color:'#1f2937'}}},
    plugins:{legend:{labels:{color:'#8b97a7',boxWidth:12}}}}});
 }else{netchart.data.datasets[0].data=nd[0];netchart.data.datasets[1].data=nd[1];}
 netchart.options.scales.x.min=cutoff;netchart.options.scales.x.max=nowms;netchart.update('none');
 chart.options.scales.x.min=cutoff;chart.options.scales.x.max=nowms;chart.update('none');
}
tick();setInterval(tick,2000);
loadHealth(0);setInterval(function(){loadHealth(0)},300000);
</script></body></html>"""


def _bazzite_uid():
    try: return pwd.getpwnam("bazzite").pw_uid
    except Exception: return 1000

def kill_retrodeck():
    uid = _bazzite_uid()
    try:
        r = subprocess.run(["runuser","-u","bazzite","--","env",
            "XDG_RUNTIME_DIR=/run/user/%d" % uid,
            "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/%d/bus" % uid,
            "flatpak","kill","net.retrodeck.retrodeck"],
            capture_output=True, text=True, timeout=15)
        return {"ok": r.returncode == 0, "out": (r.stdout + r.stderr).strip()[:200]}
    except Exception as e:
        return {"ok": False, "out": str(e)[:200]}

def do_reboot():
    try:
        subprocess.Popen(["systemctl","reboot"]); return {"ok": True}
    except Exception as e:
        return {"ok": False, "out": str(e)[:200]}

def toggle_stay_awake():
    try:
        if os.path.exists(STAY_AWAKE):
            os.remove(STAY_AWAKE)
        else:
            open(STAY_AWAKE, "w").close()
            try:
                pw = pwd.getpwnam("bazzite"); os.chown(STAY_AWAKE, pw.pw_uid, pw.pw_gid)
            except Exception:
                pass
        return {"ok": True, "on": os.path.exists(STAY_AWAKE)}
    except Exception as e:
        return {"ok": False, "out": str(e)[:200]}

def _run_update():
    """Pull the newest image; reboot into it only if one was actually staged."""
    _upd.update(state="running", log="Checking for a new image...")
    try:
        p = subprocess.Popen(["rpm-ostree", "upgrade", "--unchanged-exit-77"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        tail = []
        for line in p.stdout:
            line = line.strip()
            if line:
                tail = (tail + [line])[-6:]; _upd["log"] = "\n".join(tail)
        rc = p.wait()
        if rc == 77:
            _upd.update(state="current", log="Already on the newest image. Nothing to do.")
        elif rc == 0:
            _upd.update(state="rebooting", log="New image staged. Rebooting into it now...")
            time.sleep(3); subprocess.Popen(["systemctl", "reboot"])
        else:
            _upd.update(state="error", log=("Update failed (exit %d)\n" % rc) + _upd["log"])
    except Exception as e:
        _upd.update(state="error", log=str(e)[:300])

def start_update():
    if _upd["state"] in ("running", "rebooting"):
        return {"ok": False, "out": "already running"}
    threading.Thread(target=_run_update, daemon=True).start()
    return {"ok": True}

def _run(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return 1, str(e)

def _active(unit):
    return _run(["systemctl", "is-active", unit])[1].strip() == "active"

def _from_image(unit):
    return _run(["systemctl", "show", "-p", "FragmentPath", "--value", unit])[1].strip().startswith("/usr/lib")

def _read(path):
    try: return open(path).read()
    except Exception: return ""

def _def_iface():
    out = _run(["ip", "-o", "route", "get", "1.1.1.1"])[1].split()
    return out[out.index("dev") + 1] if "dev" in out else "enp4s0"

def run_health():
    """Verify every BC250 customization survived the last update."""
    items = []
    def add(group, name, ok, detail=""):
        items.append({"group": group, "name": name, "ok": bool(ok), "detail": str(detail or "")})
    img, ver = "?", "?"
    try:
        d = json.loads(_run(["rpm-ostree", "status", "--booted", "--json"], 30)[1])["deployments"][0]
        img = d.get("container-image-reference", "?"); ver = d.get("version", "?")
    except Exception:
        pass
    add("Image", "Custom BC250 image", "sherwoodrick704-svg/bazzite-bc250" in img, "version %s" % ver)
    n = os.cpu_count() or 0
    det = "%d threads (want 16)" % n
    if n != 16 and "0xFF" in _run(["/usr/libexec/bc250/bc250-8core-unlock", "status"])[1]:
        det = "%d threads - unlock is armed, tap Reboot to restore 8 cores" % n
    add("CPU / GPU", "8-core unlock", n == 16, det)
    add("CPU / GPU", "Unlock service runs from image", _active("bc250-8core-unlock") and _from_image("bc250-8core-unlock"))
    add("CPU / GPU", "GPU governor", _active("cyan-skillfish-governor-smu"))
    add("CPU / GPU", "Memory kernel args", "ttm.pages_limit=3959290" in _read("/proc/cmdline"))
    add("Fan", "Fan driver (nct6687)", any(l.startswith("nct6687 ") for l in _read("/proc/modules").splitlines()))
    add("Fan", "Fan curve service runs from image", _active("bc250-fan") and _from_image("bc250-fan"))
    rpm = fan_rpm()
    add("Fan", "Fan spinning", (rpm or 0) > 0, "%s RPM" % rpm)
    a = _read("/usr/libexec/bc250/bc250-autosleep.sh")
    add("Auto-sleep", "Service runs from image", _active("bc250-autosleep") and _from_image("bc250-autosleep"))
    add("Auto-sleep", "Watches downloads, disk, all network ports", "DISK_KBPS" in a and "/sys/class/net/*" in a)
    add("Auto-sleep", "Stays awake while a game runs", "steam_game" in a and "GPU_BUSY_MHZ" in a)
    add("Auto-sleep", "Stay Awake switch supported", "NOSLEEP" in a, "currently ON" if os.path.exists(STAY_AWAKE) else "currently off")
    add("Dashboard", "Dashboard runs from image", _from_image("bc250-resmon"), "v6")
    ifc = _def_iface()
    add("Wake-on-LAN", "Network card armed (Wake-on: g)", "Wake-on: g" in _run(["ethtool", ifc])[1], ifc)
    rc, con = _run(["nmcli", "-g", "GENERAL.CONNECTION", "device", "show", ifc])
    con = con.strip() if rc == 0 else ""
    nmw = _run(["nmcli", "-g", "802-3-ethernet.wake-on-lan", "connection", "show", con])[1] if con else ""
    add("Wake-on-LAN", "Network profile keeps WoL", "magic" in nmw, con)
    add("Wake-on-LAN", "Re-arms when network comes up", os.access("/usr/lib/NetworkManager/dispatcher.d/99-bc250-wol", os.X_OK))
    add("Wake-on-LAN", "Re-arms after sleep", os.access("/usr/lib/systemd/system-sleep/bc250-resume.sh", os.X_OK))
    add("Streaming", "Sunshine running", _run(["pgrep", "-x", "sunshine"])[0] == 0)
    sc = _read("/var/home/bazzite/.config/sunshine/sunshine.conf")
    add("Streaming", "Sunshine settings", bool(re.search(r"^\s*encoder\s*=\s*software", sc, re.M)) and
        bool(re.search(r"^\s*max_bitrate\s*=\s*20000", sc, re.M)), "software encoder, 20 Mbps cap")
    tip = _run(["tailscale", "ip", "-4"])[1].strip().splitlines()
    tip = tip[0] if tip and tip[0].startswith("100.") else ""
    add("Streaming", "Tailscale (remote play)", _active("tailscaled") and bool(tip), tip)
    left = sorted(os.path.basename(x) for x in glob.glob("/etc/systemd/system/bc250-*.service"))
    add("Leftovers", "No old /etc copies overriding the image", not left, ", ".join(left))
    return {"ts": time.time(), "items": items, "image": img, "version": ver}

def get_health(fresh=False):
    with _hlock:
        if fresh or time.time() - HEALTH["ts"] > 60:
            HEALTH.update(run_health())
        return dict(HEALTH)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def _send(self, body, ctype):
        self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        if self.path.startswith("/data"):
            self._send(json.dumps(build_data()).encode(), "application/json")
        elif self.path.startswith("/health"):
            self._send(json.dumps(get_health("fresh=1" in self.path)).encode(), "application/json")
        elif self.path.startswith("/mark"):
            self._send(json.dumps(add_marker()).encode(), "application/json")
        else:
            self._send(PAGE.encode(), "text/html; charset=utf-8")

    def do_POST(self):
        if self.path.startswith("/kill-retrodeck"):
            self._send(json.dumps(kill_retrodeck()).encode(), "application/json")
        elif self.path.startswith("/reboot"):
            self._send(json.dumps(do_reboot()).encode(), "application/json")
        elif self.path.startswith("/stay-awake"):
            self._send(json.dumps(toggle_stay_awake()).encode(), "application/json")
        elif self.path.startswith("/update"):
            self._send(json.dumps(start_update()).encode(), "application/json")
        else:
            self.send_response(404); self.end_headers()

def main():
    threading.Thread(target=sampler, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("BC250 resource monitor v6 on :%d" % PORT, flush=True)
    srv.serve_forever()

if __name__ == "__main__":
    main()
