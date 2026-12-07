from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from pathlib import Path
from datetime import date, datetime, timezone
from contextlib import contextmanager
import sqlite3, uuid, re, json, os, hashlib, hmac, secrets, time
from dotenv import load_dotenv

BASE=Path(__file__).parent
load_dotenv(BASE / ".env")
DB=BASE/'lawgic.db'
UPLOADS=BASE/'uploads'; UPLOADS.mkdir(exist_ok=True)
app=FastAPI(title='Lawgic API', version='1.0.0', description='Legal document extraction, smart-contract drafting, AI assistant and accounts API')
app.add_middleware(CORSMiddleware, allow_origins=['*'], allow_methods=['*'], allow_headers=['*'])

@contextmanager
def conn():
    c=sqlite3.connect(DB); c.row_factory=sqlite3.Row
    try:
        yield c; c.commit()
    finally: c.close()

with conn() as c:
    c.execute('''CREATE TABLE IF NOT EXISTS contracts(id TEXT PRIMARY KEY, filename TEXT, raw_text TEXT, terms TEXT, status TEXT, created_at TEXT)''')

class Review(BaseModel):
    terms: dict
    reviewer_note: str=''
MONTHS={m:i+1 for i,m in enumerate('jan feb mar apr may jun jul aug sep oct nov dec'.split())}
AR_DIGITS=str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹','01234567890123456789')

def now_utc():
    """Naive UTC ISO string (the UI appends 'Z' when it displays it)."""
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()

def find_dates(text):
    out=set()
    def add(i,y,m,d):
        try:
            if 2000<y<2100: out.add((i,date(y,m,d)))
        except ValueError: pass
    for x in re.finditer(r'(\d{4})-(\d{2})-(\d{2})',text): add(x.start(),int(x[1]),int(x[2]),int(x[3]))
    for x in re.finditer(r'(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([A-Za-z]{3,9})\.?,?\s+(\d{4})',text): add(x.start(),int(x[3]),MONTHS.get(x[2][:3].lower(),0),int(x[1]))
    for x in re.finditer(r'([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})',text): add(x.start(),int(x[3]),MONTHS.get(x[1][:3].lower(),0),int(x[2]))
    for x in re.finditer(r'(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})',text): add(x.start(),int(x[3]),int(x[2]),int(x[1]))
    return sorted(out)

def pick_deadline(text):
    dates=find_dates(text)
    if not dates: return None
    for k in re.finditer(r'deadline|due|deliver|complet|launch|activate|no later than|before|until',text,re.I):
        for d in dates:
            if 0<=d[0]-k.start()<140: return d[1]
    return dates[0][1]

def extract(text):
    """Rule-based fallback extraction (used when no AI key is configured or the AI call fails)."""
    text=text.translate(AR_DIGITS); found=[]; missing=[]
    p=re.search(r'between\s+(.+?)\s+and\s+(.+?)(?=\s*[,.;(\n]|\s+(?:to|for|shall|will|agree)\b|$)',text,re.I)
    parties=[p.group(1).strip(),p.group(2).strip()] if p and len(p.group(1))<60 and len(p.group(2))<60 else ['','']
    (found if parties[0] else missing).append('parties')
    cur='USD'; amount=0.0
    m=re.search(r'(\d[\d,]*(?:\.\d+)?)\s*(USDC|USDT|USD|EGP|dollars?)\b',text,re.I)
    if m: amount=float(m.group(1).replace(',','')); cur=m.group(2).upper()[:4] if m.group(2).upper()!='DOLLARS' and m.group(2).upper()!='DOLLAR' else 'USD'
    else:
        m=re.search(r'(USDC|USDT|USD|EGP)\s*(\d[\d,]*(?:\.\d+)?)',text,re.I) or re.search(r'\$\s?(\d[\d,]*(?:\.\d+)?)',text)
        if m: amount=float(m.group(m.lastindex).replace(',','')); cur=m.group(1).upper() if m.lastindex==2 else 'USD'
    (found if amount>0 else missing).append('amount')
    dl=pick_deadline(text)
    (found if dl else missing).append('deadline')
    pen=re.search(r'(\d+(?:\.\d+)?)\s*%\s*(?:per|a|each|/)\s*day',text,re.I)
    bps=round(float(pen.group(1))*100) if pen and 0<float(pen.group(1))<=100 else 0
    (found if bps else missing).append('penalty')
    return {'parties':parties,'amount':amount,'currency':cur,'deadline':dl.isoformat() if dl else None,'penalty_bps':bps,'found':found,'missing':missing,'review_status':'pending','source_text':text[:10000]}

SYSTEM_PROMPT=("You are a careful legal-document data extraction assistant. "
 "Extract facts only; do not give legal advice, infer missing values, or rewrite obligations. "
 "If a value is absent or ambiguous, use null/empty and list it in missing. "
 "Return JSON keys: parties (array of exactly two strings, empty strings if unknown), "
 "amount (number or 0 if unknown), currency (string), deadline (YYYY-MM-DD or null), "
 "penalty_bps (integer basis points per day, 0 if absent), found (array of field names), "
 "missing (array of field names), clause_evidence (object mapping field to short exact quote), "
 "ambiguities (array of short strings). Do not fabricate quotes.")

def ai_config():
    """Pick the AI provider from .env. Supports OpenAI (sk-...) and Google Gemini / Vertex express keys (AIza... / AQ....)."""
    provider=os.getenv("AI_PROVIDER","").strip().lower()
    openai_key=os.getenv("OPENAI_API_KEY","").strip()
    gemini_key=(os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not provider:
        provider="gemini" if gemini_key else ("openai" if openai_key else "none")
    key=gemini_key if provider=="gemini" else openai_key if provider=="openai" else ""
    if not key: provider="none"
    return provider,key

def call_gemini(system,user,key,json_mode=True):
    import urllib.request, urllib.error
    model=os.getenv("GEMINI_MODEL","gemini-2.5-flash")
    vertex=f"https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent?key={key}"
    studio=f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    custom=os.getenv("GEMINI_BASE_URL","").rstrip("/")
    urls=[f"{custom}/{model}:generateContent"] if custom else ([vertex,studio] if key.startswith("AQ.") else [studio,vertex])
    body=json.dumps({"systemInstruction":{"parts":[{"text":system}]},
          "contents":[{"role":"user","parts":[{"text":user}]}],
          "generationConfig":({"temperature":0,"responseMimeType":"application/json"} if json_mode else {"temperature":0.3})}).encode()
    errors=[]
    for url in urls:
        host=url.split("/")[2]
        req=urllib.request.Request(url,data=body,headers={"Content-Type":"application/json","x-goog-api-key":key})
        try:
            with urllib.request.urlopen(req,timeout=90) as r: data=json.load(r)
            return data["candidates"][0]["content"]["parts"][0]["text"]
        except urllib.error.HTTPError as e:
            errors.append(f"{host} HTTP {e.code}: {e.read().decode('utf-8','ignore')[:200]}")
        except Exception as e:
            errors.append(f"{host}: {e}")
    raise RuntimeError(" | ".join(errors).replace(key,"***"))

def call_openai(system,user,key,json_mode=True):
    from openai import OpenAI
    client=OpenAI(api_key=key)
    response=client.chat.completions.create(model=os.getenv("OPENAI_MODEL","gpt-4.1-mini"),temperature=0 if json_mode else 0.3,
        **({"response_format":{"type":"json_object"}} if json_mode else {}),
        messages=[{"role":"system","content":system},{"role":"user","content":user}])
    return response.choices[0].message.content or "{}"

def ai_json(system,user,json_mode=True):
    provider,key=ai_config()
    if provider=="gemini": return provider,call_gemini(system,user,key,json_mode)
    if provider=="openai": return provider,call_openai(system,user,key,json_mode)
    raise RuntimeError("No AI key configured")

def extract_with_ai(text):
    """Extract contract facts with the configured AI provider; never invent absent terms."""
    provider,_=ai_config()
    if provider=="none":
        return extract(text), "rules_fallback"
    try:
        provider,raw=ai_json(SYSTEM_PROMPT,"Extract these terms from the contract. Preserve the original meaning.\n\n"+text[:45000])
        raw=raw.strip()
        if raw.startswith("```"): raw=re.sub(r"^```(?:json)?|```$","",raw,flags=re.M).strip()
        data=json.loads(raw or "{}")
        parties=data.get("parties") or ["",""]
        if not isinstance(parties,list): parties=["",""]
        parties=(parties+["",""])[:2]
        amount=float(data.get("amount") or 0)
        bps=int(data.get("penalty_bps") or 0)
        deadline=data.get("deadline") or None
        if deadline:
            try: date.fromisoformat(deadline)
            except Exception: deadline=None
        found=data.get("found") if isinstance(data.get("found"),list) else []
        missing=data.get("missing") if isinstance(data.get("missing"),list) else []
        return ({"parties":[str(x or "") for x in parties],"amount":amount,
                 "currency":str(data.get("currency") or "USD").upper(),"deadline":deadline,
                 "penalty_bps":max(0,bps),"found":found,"missing":missing,
                 "review_status":"pending","source_text":text[:10000],
                 "clause_evidence":data.get("clause_evidence") or {},
                 "ambiguities":data.get("ambiguities") or []}, provider)
    except Exception as e:
        # Keep the demo usable if the key, network, quota, or response fails.
        fallback=extract(text)
        fallback["ai_error"]=str(e)[:500]
        return fallback, "rules_fallback"

def text_from_file(path, filename):
    ext=Path(filename).suffix.lower()
    if ext=='.txt': return path.read_text(encoding='utf-8',errors='ignore')
    if ext=='.pdf':
        try:
            from pypdf import PdfReader
            return '\n'.join(page.extract_text() or '' for page in PdfReader(str(path)).pages)
        except Exception as e: raise HTTPException(400, f'Could not read PDF text: {e}')
    if ext=='.docx':
        try:
            from docx import Document
            d=Document(str(path)); return '\n'.join(p.text for p in d.paragraphs)
        except Exception as e: raise HTTPException(400, f'Could not read DOCX: {e}')
    raise HTTPException(415,'Supported files: PDF, DOCX, TXT')

@app.get('/')
def root():
    if (BASE/'lawgic.html').exists(): return RedirectResponse('/app')
    return {'name':'Lawgic API','status':'running','docs':'/docs'}
@app.get('/app')
def web_app():
    f=BASE/'lawgic.html'
    if not f.exists(): raise HTTPException(404,'Put lawgic.html next to main.py')
    return FileResponse(f)
@app.get('/health')
def health():
    provider,key=ai_config()
    return {'ok':True,'database':'sqlite','ai_configured':bool(key),'kb_entries':len(KB),'ai_provider':provider if key else 'rules_fallback'}
@app.get('/ai/ping')
def ai_ping():
    """Quick check that the configured key really works (sends a tiny request)."""
    provider,key=ai_config()
    if not key: return {'ok':False,'provider':'none','error':'No API key in backend/.env'}
    try:
        _,raw=ai_json('Reply with JSON only.','Return {"pong": true}')
        return {'ok':True,'provider':provider,'reply':raw[:200]}
    except Exception as e:
        return {'ok':False,'provider':provider,'error':str(e)[:500]}
@app.post('/contracts/upload')
async def upload(file: UploadFile=File(...)):
    name=Path(file.filename or 'contract.txt').name
    if Path(name).suffix.lower() not in {'.pdf','.docx','.txt'}: raise HTTPException(415,'Upload PDF, DOCX, or TXT')
    cid=str(uuid.uuid4()); path=UPLOADS/(cid+Path(name).suffix.lower()); data=await file.read()
    if len(data)>12*1024*1024: raise HTTPException(413,'Maximum upload size is 12 MB')
    path.write_bytes(data); raw=text_from_file(path,name)
    with conn() as c: c.execute('INSERT INTO contracts VALUES(?,?,?,?,?,?)',(cid,name,raw,'{}','uploaded',now_utc()))
    return {'id':cid,'filename':name,'characters':len(raw),'text':raw[:30000]}
@app.post('/contracts/{cid}/extract')
def extract_contract(cid:str, body:dict|None=None):
    with conn() as c: row=c.execute('SELECT * FROM contracts WHERE id=?',(cid,)).fetchone()
    if not row: raise HTTPException(404,'Contract not found')
    raw=(body or {}).get('text') or row['raw_text']; terms,provider=extract_with_ai(raw)
    terms['extraction_provider']=provider
    with conn() as c: c.execute('UPDATE contracts SET raw_text=?,terms=?,status=? WHERE id=?',(raw,json.dumps(terms),'extracted',cid))
    return {'contract_id':cid,'terms':terms,'provider':provider}
@app.post('/contracts/text')
def create_from_text(body:dict):
    raw=str(body.get('text','')).strip(); name=str(body.get('filename','Pasted contract'))
    if len(raw)<20: raise HTTPException(400,'Contract text must contain at least 20 characters')
    cid=str(uuid.uuid4()); terms,provider=extract_with_ai(raw); terms['extraction_provider']=provider
    with conn() as c: c.execute('INSERT INTO contracts VALUES(?,?,?,?,?,?)',(cid,name,raw,json.dumps(terms),'extracted',now_utc()))
    return {'contract_id':cid,'filename':name,'terms':terms,'provider':provider}
@app.get('/contracts/{cid}/terms')
def get_terms(cid:str):
    with conn() as c: row=c.execute('SELECT * FROM contracts WHERE id=?',(cid,)).fetchone()
    if not row: raise HTTPException(404,'Contract not found')
    return {'contract_id':cid,'filename':row['filename'],'status':row['status'],'terms':json.loads(row['terms'])}
@app.post('/contracts/{cid}/review')
def review(cid:str, body:Review):
    t=body.terms.copy(); t['review_status']='approved'; t['reviewer_note']=body.reviewer_note
    with conn() as c:
        if not c.execute('SELECT id FROM contracts WHERE id=?',(cid,)).fetchone(): raise HTTPException(404,'Contract not found')
        c.execute('UPDATE contracts SET terms=?,status=? WHERE id=?',(json.dumps(t),'reviewed',cid))
    return {'contract_id':cid,'status':'reviewed','terms':t}
def _name(s): return re.sub(r'[^\w .,&-]','',str(s or ''))[:40] or 'Party'

def build_solidity(t,filename='contract'):
    """Escrow contract matching what the web UI previews (late penalty + optional arbitration)."""
    arb=t.get('dispute')=='arb' if t.get('dispute') else bool(re.search('arbitrat',t.get('source_text','') or '',re.I))
    p=(list(t.get('parties') or [])+['',''])[:2]
    amount=float(t['amount']); d=date.fromisoformat(t['deadline'])
    ts=int(datetime(d.year,d.month,d.day,tzinfo=timezone.utc).timestamp()); bps=int(t['penalty_bps'])
    amt=f"{int(amount):_} * 10**6" if amount==int(amount) else str(int(round(amount*10**6)))
    L=["// SPDX-License-Identifier: MIT","pragma solidity ^0.8.20;","","interface IERC20 {",
       "    function transfer(address to, uint256 amount) external returns (bool);",
       "    function transferFrom(address from, address to, uint256 amount) external returns (bool);","}","",
       f"/// Draft generated by Lawgic from {_name(filename)}. Review and audit before deployment.","contract EscrowAgreement {",
       "    enum State { Created, Funded, Delivered, Disputed, Settled }","",
       "    IERC20  public immutable usdc;",f"    address public immutable client;    // {_name(p[0])} (Cl. 1)",
       f"    address public immutable provider;  // {_name(p[1] or 'Provider')} (Cl. 1)"]
    if arb: L.append("    address public immutable arbiter;   // named in Cl. 7.2")
    L+=["",f"    uint256 public constant AMOUNT = {amt};  // Cl. 4.1 (6-decimal token)",
        f"    uint256 public constant DEADLINE = {ts};  // Cl. 4.2, {d.isoformat()} 00:00 UTC",
        f"    uint256 public constant PENALTY_BPS_PER_DAY = {bps};  // Cl. 4.3"]
    if arb: L.append("    uint256 public constant DISPUTE_WINDOW = 14 days;  // Cl. 7.2")
    L+=["","    State public state;","    uint256 public deliveredAt;","",
        f"    constructor(address _usdc, address _client, address _provider{', address _arbiter' if arb else ''}) {{",
        "        require(_usdc != address(0) && _client != address(0) && _provider != address(0), \"zero address\");",
        f"        usdc = IERC20(_usdc); client = _client; provider = _provider;{' arbiter = _arbiter;' if arb else ''}","    }","",
        "    function fund() external {","        require(msg.sender == client && state == State.Created, \"not allowed\");",
        "        require(usdc.transferFrom(client, address(this), AMOUNT), \"transfer failed\");","        state = State.Funded;","    }","",
        "    function markDelivered() external {","        require(msg.sender == provider && state == State.Funded, \"not allowed\");",
        "        deliveredAt = block.timestamp;","        state = State.Delivered;","    }","",
        "    function penalty() public view returns (uint256) {","        if (deliveredAt <= DEADLINE) return 0;",
        "        uint256 bps = ((deliveredAt - DEADLINE) / 1 days) * PENALTY_BPS_PER_DAY;","        if (bps > 10_000) bps = 10_000;",
        "        return AMOUNT * bps / 10_000;","    }",""]
    if arb:
        L+=["    function release() external {","        require(state == State.Delivered && block.timestamp >= deliveredAt + DISPUTE_WINDOW, \"too early\");",
            "        _pay(AMOUNT - penalty());","    }","",
            "    function dispute() external {","        require(msg.sender == client && state == State.Delivered, \"not allowed\");",
            "        require(block.timestamp < deliveredAt + DISPUTE_WINDOW, \"window closed\");","        state = State.Disputed;","    }","",
            "    function resolve(uint256 toProvider) external {","        require(msg.sender == arbiter && state == State.Disputed, \"not allowed\");",
            "        require(toProvider <= AMOUNT, \"too much\");","        _pay(toProvider);","    }"]
    else:
        L+=["    // Cl. 7.2 (\"act in good faith\") can't be enforced by code.","    // Disputes are handled off-chain, so release is immediate.",
            "    function release() external {","        require(state == State.Delivered, \"not delivered\");","        _pay(AMOUNT - penalty());","    }"]
    L+=["","    function _pay(uint256 toProvider) private {","        state = State.Settled;",
        "        if (toProvider > 0) require(usdc.transfer(provider, toProvider), \"transfer failed\");",
        "        if (AMOUNT > toProvider) require(usdc.transfer(client, AMOUNT - toProvider), \"transfer failed\");","    }","}"]
    return "\n".join(L)

@app.post('/contracts/{cid}/generate')
def generate(cid:str):
    with conn() as c: row=c.execute('SELECT * FROM contracts WHERE id=?',(cid,)).fetchone()
    if not row: raise HTTPException(404,'Contract not found')
    t=json.loads(row['terms'])
    if t.get('review_status')!='approved': raise HTTPException(409,'Human review is required before generation')
    try:
        if float(t.get('amount') or 0)<=0: raise ValueError('The escrow amount must be greater than zero')
        date.fromisoformat(t.get('deadline') or '')
        if int(t.get('penalty_bps') or 0)<0: raise ValueError('Penalty cannot be negative')
    except ValueError as e: raise HTTPException(422,f'Fix the contract terms first: {e or "invalid deadline"}')
    return {'contract_id':cid,'filename':'EscrowAgreement.sol','solidity':build_solidity(t,row['filename']),'warning':'Draft only. Not audited, not deployed, and not legal advice.'}
class Sim(BaseModel):
    scenario: str=Field(pattern='^(ontime|late)$')
    amount: float|None=None
    penalty_bps: int|None=None
@app.post('/contracts/{cid}/simulate')
def simulate(cid:str, body:Sim):
    with conn() as c: row=c.execute('SELECT * FROM contracts WHERE id=?',(cid,)).fetchone()
    if not row: raise HTTPException(404,'Contract not found')
    t=json.loads(row['terms']); days=0 if body.scenario=='ontime' else 10
    amount=float(body.amount if body.amount is not None else (t.get('amount') or 0)); bps=int(body.penalty_bps if body.penalty_bps is not None else (t.get('penalty_bps') or 0))
    penalty=min(amount,amount*bps*days/10000)
    return {'contract_id':cid,'scenario':body.scenario,'days_late':days,'penalty':round(penalty,2),'provider_receives':round(amount-penalty,2),'client_receives':round(penalty,2),'execution':'local rule simulation; no blockchain transaction'}
@app.get('/contracts/{cid}/report')
def report(cid:str):
    with conn() as c: row=c.execute('SELECT * FROM contracts WHERE id=?',(cid,)).fetchone()
    if not row: raise HTTPException(404,'Contract not found')
    return {'contract_id':cid,'filename':row['filename'],'status':row['status'],'terms':json.loads(row['terms']),'created_at':row['created_at'],'limitations':['Extraction uses an AI model when a key is configured, otherwise deterministic text patterns. Neither is legal advice.','Simulation is not an on-chain transaction.','A qualified lawyer must review the document and generated code.']}
@app.get('/contracts')
def list_contracts():
    with conn() as c: rows=c.execute('SELECT id,filename,status,created_at FROM contracts ORDER BY created_at DESC').fetchall()
    return [dict(r) for r in rows]

# ======================= knowledge base (shared with the web UI) =======================
try: KBD=json.loads((BASE/'kb_data.json').read_text(encoding='utf-8'))
except Exception: KBD={'KB':[],'TPL':[],'READY':[]}
KB=KBD.get('KB',[]); TPL=KBD.get('TPL',[])
DISCLAIMER='General information only, not legal advice. Verify with official sources and a qualified lawyer.'

def _n(s): return re.sub(r'[\u064B-\u0652\u0640]','',(s or '').lower()).replace('أ','ا').replace('إ','ا').replace('آ','ا').replace('ى','ي').replace('ة','ه')
def _tok(q): return [re.sub(r'^ال','',w) for w in re.split(r'[^a-z0-9\u0621-\u064A]+',_n(q)) if len(w)>1]
def kb_search(q,n=3):
    T=_tok(q); res=[]
    for e in KB:
        k,t,d=_n(e['k']),_n(' '.join(e['t'])),_n(' '.join(e['d'])); s=sum((3 if w in k else 0)+(2 if w in t else 0)+(1 if w in d else 0) for w in T)
        if s: res.append((s,e))
    return [e for _,e in sorted(res,key=lambda x:-x[0])[:n]]
def is_ar(s): return bool(re.search(r'[\u0600-\u06FF]',s or ''))

def local_answer(q,context=''):
    ar=is_ar(q); i=1 if ar else 0; hits=kb_search(q,2)
    if hits: return '\n\n'.join(f"{e['t'][i]}: {e['d'][i]}" for e in hits), hits
    return ('ما لقيتش إجابة في المكتبة المحلية. جرّب كلمات مثل: العقد الذكي، الشرط الجزائي، التوقيع الإلكتروني، التحكيم.' if ar else
            'No answer in the local library. Try words like smart contract, penalty, e-signature or arbitration.'), []

ASK_SYSTEM=("You are Lawgic's assistant for electronic contracts, e-signatures, smart-contract escrow and general contract drafting. "
 "Reply in the same language as the question (Arabic or English), clearly and concisely (under 220 words). "
 "Give general legal information, not legal advice; say when something depends on the jurisdiction and recommend a lawyer for decisions. "
 "Do not invent statutes, article numbers or case law: if unsure, say so. Use the reference notes when they are relevant.")

def kb_notes(hits): return '\n'.join(f"- {e['t'][0]}: {e['d'][0]}" for e in hits)

class AskBody(BaseModel):
    question: str=Field(min_length=2,max_length=2000)
    context: str=Field(default='',max_length=12000)
class ResearchBody(BaseModel):
    query: str=Field(min_length=2,max_length=500)
class DraftBody(BaseModel):
    type: str=Field(default='Service Agreement',max_length=80)
    details: str=Field(default='',max_length=6000)

@app.post('/ask')
def ask(body:AskBody):
    q=body.question.strip(); hits=kb_search(q,3); provider,key=ai_config()
    if key:
        try:
            prompt=(f"Question: {q}\n"+(f"\nContract context:\n{body.context[:8000]}\n" if body.context else '')+(f"\nReference notes:\n{kb_notes(hits)}\n" if hits else ''))
            _,text=ai_json(ASK_SYSTEM,prompt,json_mode=False)
            return {'answer':text.strip(),'source':'ai','provider':provider,'matches':[e['t'][0] for e in hits]}
        except Exception as e: err=str(e)[:200]
    else: err='No AI key configured'
    ans,h=local_answer(q,body.context)
    return {'answer':('📚 Local library answer (AI not connected)\n\n' if not is_ar(q) else '📚 إجابة من المكتبة المحلية (الـ AI غير متصل)\n\n')+ans,'source':'local','matches':[e['t'][0] for e in h],'ai_error':err}

RESEARCH_SYSTEM=(ASK_SYSTEM+" Return JSON with keys: summary (string), key_points (array of strings), considerations (array), verify (array of things to check in official sources), suggested_sources (array of source types, not URLs), disclaimer (string).")

@app.post('/research')
def research(body:ResearchBody):
    q=body.query.strip(); hits=kb_search(q,4); provider,key=ai_config()
    if key:
        try:
            _,raw=ai_json(RESEARCH_SYSTEM,f"Topic: {q}\n\nReference notes:\n{kb_notes(hits)}")
            raw=re.sub(r'^```(?:json)?|```$','',raw.strip(),flags=re.M).strip(); d=json.loads(raw)
            lst=lambda k:[str(x) for x in d.get(k,[])] if isinstance(d.get(k),list) else []
            return {'summary':str(d.get('summary','')),'key_points':lst('key_points'),'considerations':lst('considerations'),'verify':lst('verify'),'suggested_sources':lst('suggested_sources'),'disclaimer':str(d.get('disclaimer') or DISCLAIMER),'source':'ai'}
        except Exception: pass
    i=1 if is_ar(q) else 0
    if not hits:
        return {'summary':'No match in the local library. Connect an AI key in .env for open-ended research.' if not i else 'لا توجد نتيجة في المكتبة المحلية. فعّل مفتاح AI في ملف .env للبحث المفتوح.','key_points':[],'considerations':[],'verify':['Official legislation and a qualified lawyer'],'suggested_sources':['Official gazette / legislation portal','ITIDA (Egypt)','UNCITRAL texts'],'disclaimer':DISCLAIMER,'source':'local'}
    return {'summary':f"{hits[0]['t'][i]}: {hits[0]['d'][i]}",'key_points':[f"{e['t'][i]}: {e['d'][i]}" for e in hits[1:]],
            'considerations':['Match the clause to the governing law and the parties’ locations.','Write terms that are measurable, so a smart contract can enforce them.'] if not i else ['طابق البند مع القانون الواجب التطبيق ومواقع الأطراف.','اكتب شروطاً قابلة للقياس ليتمكن العقد الذكي من تنفيذها.'],
            'verify':['Current text of the cited laws and regulations.','Whether the rule applies to your type of contract.'],'suggested_sources':['Official gazette / legislation portal','ITIDA (Egypt)','UNCITRAL Model Law on Electronic Commerce'],'disclaimer':DISCLAIMER,'source':'local'}

DRAFT_SYSTEM=("You draft first-draft contracts. Return JSON: title (string), sections (array of {heading, body}), placeholders (array of strings for missing facts, written like [Party A]), "
 "notes (array of points for the reviewing lawyer), disclaimer (string). Use [square-bracket] placeholders instead of inventing facts. Write in the language of the details (default English).")
TPL_MAP={'service':0,'non-disclosure':1,'employment':2,'consultancy':3,'sale':4,'lease':5}

@app.post('/draft')
def draft(body:DraftBody):
    kind=body.type.strip(); provider,key=ai_config()
    if key:
        try:
            _,raw=ai_json(DRAFT_SYSTEM,f"Document type: {kind}\nDetails: {body.details or '(none given)'}")
            raw=re.sub(r'^```(?:json)?|```$','',raw.strip(),flags=re.M).strip(); d=json.loads(raw)
            secs=[{'heading':str(s.get('heading','')),'body':str(s.get('body',''))} for s in d.get('sections',[]) if isinstance(s,dict)]
            if secs: return {'type':kind,'title':str(d.get('title') or kind),'sections':secs,'placeholders':[str(x) for x in d.get('placeholders',[])],'notes':[str(x) for x in d.get('notes',[])],'disclaimer':str(d.get('disclaimer') or DISCLAIMER),'source':'ai'}
        except Exception: pass
    idx=next((v for k,v in TPL_MAP.items() if k in kind.lower()),None)
    if idx is not None and idx<len(TPL):
        lines=[l for l in TPL[idx]['en'].split('\n') if l.strip()]; title=lines[0].title(); rest=lines[1:]
    else:
        title=kind; rest=['Date: [date]','To: [recipient]','Subject: [subject]','Dear [name],',(body.details or '[Write the purpose of the letter here]'),'Sincerely,','[Your name]']
    secs=[]
    for l in rest:
        m=re.match(r'^(\d+)\.\s*([^:]{2,30}):\s*(.*)$',l)
        secs.append({'heading':m.group(2) if m else '','body':m.group(3) if m else l})
    if body.details: secs.append({'heading':'Details provided','body':body.details})
    ph=sorted(set(re.findall(r'\[[^\]]+\]',' '.join(s['body'] for s in secs))))
    return {'type':kind,'title':title,'sections':secs,'placeholders':ph,'notes':['Built from the local template because no AI key is configured.','Check figures, dates and governing law with a qualified lawyer.'],'disclaimer':DISCLAIMER,'source':'local'}

@app.get('/library')
def library(): return {'templates':[{'title':t['t'],'en':t['en'],'ar':t['ar']} for t in TPL],'ready_contracts':KBD.get('READY',[]),'topics':len(KB)}

# ======================= accounts =======================
with conn() as c:
    c.execute('CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, name TEXT, salt TEXT, hash TEXT, provider TEXT, created_at TEXT)')
    c.execute('CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id TEXT, created_at TEXT)')

def _hash(pw,salt): return hashlib.pbkdf2_hmac('sha256',pw.encode(),bytes.fromhex(salt),200_000).hex()
def _session(uid):
    tok=secrets.token_urlsafe(32)
    with conn() as c: c.execute('INSERT INTO sessions VALUES(?,?,?)',(tok,uid,now_utc()))
    return tok

class AuthBody(BaseModel):
    id: str=Field(min_length=3,max_length=120)
    password: str=Field(min_length=6,max_length=200)
    name: str=Field(default='',max_length=80)

@app.post('/auth/register')
def register(b:AuthBody):
    uid=b.id.strip().lower()
    if '@' in uid and not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$',uid): raise HTTPException(400,'That email does not look right')
    salt=secrets.token_hex(16)
    with conn() as c:
        if c.execute('SELECT 1 FROM users WHERE id=?',(uid,)).fetchone(): raise HTTPException(409,'This account already exists. Sign in instead.')
        name=b.name.strip() or uid.split('@')[0]
        c.execute('INSERT INTO users VALUES(?,?,?,?,?,?)',(uid,name,salt,_hash(b.password,salt),'password',now_utc()))
    return {'id':uid,'name':name,'token':_session(uid)}

@app.post('/auth/login')
def login(b:AuthBody):
    uid=b.id.strip().lower()
    with conn() as c: u=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
    if not u or u['provider']!='password' or not hmac.compare_digest(u['hash'],_hash(b.password,u['salt'])): raise HTTPException(401,'Wrong username or password.')
    return {'id':uid,'name':u['name'],'token':_session(uid)}

# ---- OAuth (Google + GitHub). Apple needs an Apple Developer account. Set keys in .env ----
PUBLIC=os.getenv('PUBLIC_URL','http://127.0.0.1:8000').rstrip('/'); OSTATE={}
OAUTH={'google':dict(auth='https://accounts.google.com/o/oauth2/v2/auth',token='https://oauth2.googleapis.com/token',scope='openid email profile',id='GOOGLE_CLIENT_ID',secret='GOOGLE_CLIENT_SECRET'),
       'github':dict(auth='https://github.com/login/oauth/authorize',token='https://github.com/login/oauth/access_token',scope='read:user user:email',id='GITHUB_CLIENT_ID',secret='GITHUB_CLIENT_SECRET')}
def _page(body,msg=''):
    payload=json.dumps(body).replace('<','\\u003c')
    return HTMLResponse(f"<!doctype html><meta charset=utf-8><body style='font:16px system-ui;background:#02040a;color:#eaf6ff;padding:24px'><p>{msg or 'Signed in. You can close this window.'}</p><script>try{{window.opener&&window.opener.postMessage({payload},'*')}}catch(e){{}};{'setTimeout(()=>window.close(),600)' if body.get('email') else ''}</script>")
def _http(url,data=None,headers=None):
    import urllib.request, urllib.parse
    h={'Accept':'application/json','User-Agent':'Lawgic'}; h.update(headers or {})
    req=urllib.request.Request(url,data=urllib.parse.urlencode(data).encode() if data else None,headers=h)
    with urllib.request.urlopen(req,timeout=20) as r: return json.load(r)

@app.get('/auth/{provider}/login')
def oauth_login(provider:str):
    import urllib.parse
    if provider=='apple': return _page({},'Sign in with Apple needs an Apple Developer account (Services ID + private key). Not configured yet.')
    cfg=OAUTH.get(provider)
    if not cfg: raise HTTPException(404,'Unknown provider')
    if not os.getenv(cfg['id']) or not os.getenv(cfg['secret']): return _page({},f"{provider.title()} sign-in is not configured. Add {cfg['id']} and {cfg['secret']} to backend/.env.")
    st=secrets.token_urlsafe(16); OSTATE[st]=time.time()
    for k in [k for k,v in OSTATE.items() if time.time()-v>600]: OSTATE.pop(k,None)
    q=urllib.parse.urlencode({'client_id':os.getenv(cfg['id']),'redirect_uri':f'{PUBLIC}/auth/{provider}/callback','response_type':'code','scope':cfg['scope'],'state':st})
    return RedirectResponse(cfg['auth']+'?'+q)

@app.get('/auth/{provider}/callback')
def oauth_callback(provider:str,code:str='',state:str=''):
    cfg=OAUTH.get(provider)
    if not cfg or OSTATE.pop(state,None) is None or not code: return _page({},'Sign-in failed (invalid or expired request). Close this window and try again.')
    try:
        tok=_http(cfg['token'],{'client_id':os.getenv(cfg['id']),'client_secret':os.getenv(cfg['secret']),'code':code,'redirect_uri':f'{PUBLIC}/auth/{provider}/callback','grant_type':'authorization_code'})['access_token']
        a={'Authorization':'Bearer '+tok}
        if provider=='google': u=_http('https://www.googleapis.com/oauth2/v3/userinfo',headers=a); email,name=u.get('email'),u.get('name')
        else:
            u=_http('https://api.github.com/user',headers=a); email,name=u.get('email'),u.get('name') or u.get('login')
            if not email: email=next((e['email'] for e in _http('https://api.github.com/user/emails',headers=a) if e.get('primary')),None)
        if not email: raise ValueError('No email returned by provider')
        uid=email.lower(); name=name or uid.split('@')[0]
        with conn() as c: c.execute('INSERT OR IGNORE INTO users VALUES(?,?,?,?,?,?)',(uid,name,'','',provider,now_utc()))
        return _page({'lawgic_auth':True,'email':uid,'name':name,'token':_session(uid)})
    except Exception as e: return _page({},'Sign-in failed: '+str(e)[:150])
