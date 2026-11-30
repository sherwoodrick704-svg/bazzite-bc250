#!/usr/bin/env python3
import os, time, json, glob, threading, subprocess, pwd
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT        = int(os.environ.get("PORT", "8089"))
RETENTION_S = int(os.environ.get("RETENTION_H", "12")) * 3600
MAX_VIEW_S  = int(os.environ.get("MAX_VIEW_MIN", "180")) * 60
SNAPSHOT    = os.environ.get("SNAPSHOT", "/var/home/bazzite/bc250-resmon.json")
SCLK_MAX    = int(os.environ.get("SCLK_MAX", "2150"))

_lock = threading.Lock()
samples = deque()
markers = deque()
_prev_cpu = {}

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
    return {"ts": time.time(), "cpu": tot, "coremax": cmax, "sclk": sclk, "gload": gload,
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
    cpu_pcts()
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
    return {"cur": cur, "count": len(snap),
            "chart": {"labels": labels, "cpu": ser("cpu"), "coremax": ser("coremax"),
                      "gload": ser("gload"), "ctemp": ser("ctemp"), "gtemp": ser("gtemp"), "fanpct": ser("fanpct")},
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
<div class=sub>Real sensors: CPU load, GPU clock, temps, SoC power, and fan speed.</div>
<button id=mark onclick="mark()">MARK A HITCH (tap now)</button>
<div style="display:flex;gap:12px;margin-bottom:16px">
 <button id=killrd onclick="killRD()" style="flex:1;padding:14px;font-size:15px;font-weight:700;color:#fff;background:#7c3aed;border:none;border-radius:12px;cursor:pointer">Kill RetroDECK</button>
 <button id=rebootb onclick="rebootBtn()" style="flex:1;padding:14px;font-size:15px;font-weight:700;color:#fff;background:#b45309;border:none;border-radius:12px;cursor:pointer">Reboot</button>
</div>
<div class=row>
 <div class=card><div class=k>CPU total</div><div class="v blue" id=cpu>-</div></div>
 <div class=card><div class=k>Hottest core</div><div class="v amber" id=coremax>-</div></div>
 <div class=card><div class=k>GPU clock</div><div class="v purple" id=sclk>-</div></div>
 <div class=card><div class=k>SoC power</div><div class="v cyan" id=power>-</div></div>
 <div class=card><div class=k>CPU temp</div><div class="v red" id=ctemp>-</div></div>
 <div class=card><div class=k>GPU temp</div><div class="v red" id=gtemp>-</div></div>
 <div class=card><div class=k>Fan</div><div class="v green" id=fan>-</div></div>
 <div class=card><div class=k>Load</div><div class=v id=load>-</div></div>
</div>
<div class=ranges>
 <button class=rng data-s=600 onclick="setRange(600)">10 min</button>
 <button class="rng on" data-s=1800 onclick="setRange(1800)">30 min</button>
 <button class=rng data-s=3600 onclick="setRange(3600)">1 hour</button>
 <button class=rng data-s=10800 onclick="setRange(10800)">3 hours</button>
</div>
<div class=wrap><canvas id=chart></canvas></div>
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
function setRange(s){RANGE=s;document.querySelectorAll('.rng').forEach(function(b){b.classList.toggle('on',(+b.dataset.s)===s)});tick();}
var chart;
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
 chart.options.scales.x.min=cutoff;chart.options.scales.x.max=nowms;chart.update('none');
}
tick();setInterval(tick,2000);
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

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def _send(self, body, ctype):
        self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        if self.path.startswith("/data"):
            self._send(json.dumps(build_data()).encode(), "application/json")
        elif self.path.startswith("/mark"):
            self._send(json.dumps(add_marker()).encode(), "application/json")
        else:
            self._send(PAGE.encode(), "text/html; charset=utf-8")

    def do_POST(self):
        if self.path.startswith("/kill-retrodeck"):
            self._send(json.dumps(kill_retrodeck()).encode(), "application/json")
        elif self.path.startswith("/reboot"):
            self._send(json.dumps(do_reboot()).encode(), "application/json")
        else:
            self.send_response(404); self.end_headers()

def main():
    threading.Thread(target=sampler, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("BC250 resource monitor v4 on :%d" % PORT, flush=True)
    srv.serve_forever()

if __name__ == "__main__":
    main()
