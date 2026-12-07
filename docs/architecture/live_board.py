#!/usr/bin/env python3
"""Read-only live pinboard; requires authenticated gh CLI for private repositories.
Run: python3 docs/architecture/live_board.py > /tmp/herdr-board.html
Open the HTML in a browser. No writes to GitHub or runtime.
"""
import html
import json
import re
import subprocess
from datetime import datetime, timezone

REPO = "Bbambaaamm/herdr"

def gh(*args):
    return json.loads(subprocess.check_output(["gh", "api", *args], text=True, timeout=30))

def stages(body):
    section = body.split("<!-- herdr-1.0-focus-2026-12-02 -->", 1)[1].split("<!-- /herdr-1.0-focus-2026-12-02 -->", 1)[0]
    rows = re.findall(r"^- \[[ xX]\] \*\*(S[1-8])[^\n]*?\*\*:?\s*(PASS|BLOCKED|NOT_RUN)\b[^\n]*", section, re.M)
    if [r[0] for r in rows] != ["S"+str(i) for i in range(1,9)]:
        raise ValueError("Stage format changed; inspect #53")
    return dict(rows)

def esc(v):
    return html.escape(str(v), quote=True)

def main():
    issue = gh("repos/"+REPO+"/issues/53")
    if issue["state"] != "open":
        raise ValueError("Control root no longer open; review board mapping")
    status = stages(issue["body"])
    prs = gh("repos/"+REPO+"/pulls?state=open&per_page=100")
    if len(prs) >= 100:
        raise ValueError("PR inventory may be truncated")
    head = gh("repos/"+REPO+"/commits/main")["sha"]
    names = ["Kandidáti","Fyzická akceptace","Incident UNKNOWN","Native readiness","Canary #184","Automatický následník","Recovery","Akceptace 1.0"]
    colors = {"PASS":"#a9dfa9","BLOCKED":"#f5aaaa","NOT_RUN":"#dedede"}
    out = ['<!doctype html><html lang="cs"><meta charset="utf-8"><title>Herdr nástěnka</title><style>body{background:#b88b60;font:18px system-ui;color:#222;margin:24px} h1,h2{background:#fff;padding:12px} .cards{display:flex;flex-wrap:wrap;gap:18px}.pin{background:#fff;padding:20px;box-shadow:2px 4px 8px #654;min-width:145px;border-top:8px solid #547da3}.pin:before{content:"📌 ";}a{color:#183d66}svg{width:100%;height:auto;background:#d1a77b} @media print{body{margin:0}.pin{break-inside:avoid}}</style>']
    out.append("<h1>HERDR · architektura a akceptace 1.0</h1><p>Načteno UTC: "+esc(datetime.now(timezone.utc).isoformat())+" | main: "+esc(head)+" | #53 změněno: "+esc(issue["updated_at"])+"</p>")
    out.append('<p>Stavy jsou deklarace #53, nikoli nová runtime akceptace. Modré čáry = dokumentované vazby; zelený provázek až po konkrétním ověření.</p><h2>Architektura</h2>')
    nodes = [(200,40,"Schválený vstup"),(200,120,"Hermes"),(200,200,"Herdr TaskGraph"),(200,280,"Scheduler"),(200,360,"Admission"),(200,440,"Worker / sandbox"),(200,520,"Router / nástroje"),(200,600,"Evidence / recovery"),(200,680,"Review / CI / PR"),(590,280,"Machine City"),(590,440,"Host policy / placement")]
    out.append('<svg viewBox="0 0 820 750" role="img" aria-label="Dokumentovaná architektura">')
    for a,b in [(i,i+1) for i in range(8)]+[(2,9),(7,9),(4,10)]:
        x,y,_=nodes[a]; X,Y,_=nodes[b]
        out.append(f'<line x1="{x}" y1="{y}" x2="{X}" y2="{Y}" stroke="#476b92" stroke-width="4"/>')
    for x,y,label in nodes:
        out.append(f'<rect x="{x-125}" y="{y-24}" width="250" height="48" rx="4" fill="white"/><circle cx="{x}" cy="{y-19}" r="5" fill="#476b92"/><text x="{x}" y="{y+9}" text-anchor="middle" font-size="17">{esc(label)}</text>')
    out.append('</svg><h2>Etapy S1–S8</h2><div class="cards">')
    for i,name in enumerate(names,1):
        key="S"+str(i); s=status[key]
        out.append(f'<div class="pin" style="background:{colors[s]}"><strong>{key} {esc(name)}</strong><p>{s}</p></div>')
    out.append('</div><h2>Otevřené PR — živý inventář (ne potvrzení CI)</h2><div class="cards">')
    for p in prs:
        n=int(p["number"])
        out.append(f'<div class="pin"><a href="https://github.com/{REPO}/pull/{n}">#{n} {esc(p["title"])}</a><p>{"DRAFT" if p["draft"] else "OPEN"} · {esc(p["head"]["sha"][:12])}</p></div>')
    out.append('</div><p><a href="https://github.com/'+REPO+'/issues/53">Řídicí root #53</a></p></html>')
    print("".join(out))

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("<!doctype html><meta charset=utf-8><h1>NEOVĚŘENO — aktualizace selhala</h1><p>"+esc(type(exc).__name__)+"</p>")
        raise SystemExit(1)
