"""RAG lab page: http://127.0.0.1:8090 - compare a model's answers with and without retrieved context.

Each question is answered in two steps: (1) the retrieval service finds the matching scheme chunks, (2) Ollama
answers using only those chunks (or, with the checkbox off, without them). This is a lab tool that calls Ollama
directly; the app's assistant is recommendation-service POST /v1/assistant (llm-gateway alias "assistant").
Stdlib only:  python scripts/rag_chat.py [--port 8090] [--model llama3.2:3b-instruct-q4_K_M]
              [--retrieval http://127.0.0.1:8014]   (8014 = docker-compose.chat.yml, 8004 = native stack)
"""
import argparse
import json
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OLLAMA = "http://127.0.0.1:11434"
SYSTEM = (
    "You are ADHIKAR, an assistant for Indian government welfare schemes. Answer ONLY from the numbered context "
    "passages. Cite passages like [1]. If the context does not contain the answer, say you don't know. "
    "Reply in the user's language, briefly."
)

PAGE = r"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ADHIKAR RAG Lab</title>
<style>
:root{--bg:#f6f7f9;--fg:#1b1f24;--card:#fff;--me:#1f6feb;--line:#dde1e6;--mut:#6a737d}
@media(prefers-color-scheme:dark){:root{--bg:#0f1318;--fg:#e6e9ed;--card:#1a2028;--line:#2b333d;--mut:#8b95a1}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;display:flex;flex-direction:column;height:100vh}
header{padding:12px 16px;border-bottom:1px solid var(--line);background:var(--card);display:flex;gap:12px;align-items:center;flex-wrap:wrap}
header b{font-size:17px}header small{color:var(--mut)}header label{margin-left:auto;font-size:13px;color:var(--mut)}
#log{flex:1;overflow-y:auto;padding:16px;display:flex;flex-direction:column;gap:12px}
.m{max-width:min(760px,92%);padding:10px 14px;border-radius:12px;white-space:pre-wrap;word-wrap:break-word}
.u{align-self:flex-end;background:var(--me);color:#fff}.a{align-self:flex-start;background:var(--card);border:1px solid var(--line)}
.src{margin-top:8px;font-size:12.5px;color:var(--mut)}.src details{margin-top:4px}.src summary{cursor:pointer}
form{display:flex;gap:8px;padding:12px 16px;border-top:1px solid var(--line);background:var(--card)}
input[type=text]{flex:1;padding:10px 12px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--fg);font:inherit}
button{padding:10px 18px;border:0;border-radius:8px;background:var(--me);color:#fff;font:inherit;cursor:pointer}button:disabled{opacity:.5}
</style>
<header><b>ADHIKAR RAG Lab</b><small id="info"></small><label><input type="checkbox" id="rag" checked> use retrieved context (RAG)</label></header>
<div id="log"><div class="m a">Ask about any scheme, e.g. “Who is eligible for Ayushman Bharat?” or “What documents do I need for Atal Pension?”</div></div>
<form id="f"><input type="text" id="q" placeholder="Type your question…" autocomplete="off" autofocus><button id="b">Send</button></form>
<script>
const log=document.getElementById('log'),q=document.getElementById('q'),b=document.getElementById('b'),hist=[];
fetch('/api/info').then(r=>r.json()).then(i=>document.getElementById('info').textContent='model: '+i.model);
function add(cls,text){const d=document.createElement('div');d.className='m '+cls;d.textContent=text;log.appendChild(d);log.scrollTop=log.scrollHeight;return d}
document.getElementById('f').onsubmit=async e=>{
  e.preventDefault();const text=q.value.trim();if(!text)return;q.value='';b.disabled=true;
  add('u',text);const out=add('a','Thinking…');
  try{
    const r=await fetch('/api/chat',{method:'POST',headers:{'content-type':'application/json'},
      body:JSON.stringify({message:text,history:hist,rag:document.getElementById('rag').checked})});
    const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);
    out.textContent=j.answer;hist.push({role:'user',content:text},{role:'assistant',content:j.answer});
    if(j.sources&&j.sources.length){const s=document.createElement('div');s.className='src';
      s.append('Sources: ');j.sources.forEach((c,i)=>{const d=document.createElement('details');
        const sm=document.createElement('summary');sm.textContent='['+(i+1)+'] '+c.name+' — '+c.section;
        const p=document.createElement('div');p.textContent=c.text;d.append(sm,p);s.append(d)});out.append(s)}
  }catch(err){out.textContent='Error: '+err.message}
  b.disabled=false;q.focus();log.scrollTop=log.scrollHeight};
</script></html>"""


def post(url, body, timeout=300):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def answer(message, history, rag, model, retrieval):
    chunks = []
    if rag:
        chunks = post(f"{retrieval}/v1/search", {"query": message, "top_k": 6, "max_chunks_per_scheme": 2}, 60)["chunks"]
    context = "\n\n".join(
        f"[{i}] {(c.get('meta') or {}).get('name', c['scheme_id'])} / {c.get('section', '')}\n{c['text']}"
        for i, c in enumerate(chunks, 1)
    )
    system = SYSTEM + ("\n\nContext:\n" + context if rag else "")
    msgs = [{"role": "system", "content": system}, *history[-6:], {"role": "user", "content": message}]
    r = post(f"{OLLAMA}/api/chat", {"model": model, "messages": msgs, "stream": False, "options": {"num_ctx": 4096}})
    sources = [
        {"name": (c.get("meta") or {}).get("name", c["scheme_id"]), "section": c.get("section", ""), "text": c["text"]}
        for c in chunks
    ]
    return {"answer": r["message"]["content"], "sources": sources}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--model", default="llama3.2:3b-instruct-q4_K_M")
    ap.add_argument("--retrieval", default="http://127.0.0.1:8014", help="retrieval-service base URL")
    args = ap.parse_args()
    retrieval = args.retrieval.rstrip("/")
    model, port = args.model, args.port

    class H(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/api/info":
                self._send(200, {"model": model})
            else:
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")

        def do_POST(self):
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
                self._send(200, answer(req["message"], req.get("history", []), req.get("rag", True), model, retrieval))
            except Exception as e:  # noqa: BLE001 - surfaced in the chat bubble
                self._send(502, {"error": f"{type(e).__name__}: {e}"})

        def log_message(self, *a):
            pass

    print(f"ADHIKAR RAG lab on http://127.0.0.1:{port}  (model {model})")
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()


if __name__ == "__main__":
    main()
