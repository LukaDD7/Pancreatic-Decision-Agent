"""Small, file-backed, time-scoped runtime. No third-party dependencies."""
import contextlib, hashlib, json, os, re, time, urllib.request, urllib.error, uuid
from pathlib import Path

MODES = {'ADVANCE','HOLD_FOR_EVIDENCE','REDIRECT'}
# ADVANCE means continuing the current curative-intent pathway, not "start the
# next treatment". Task contract is harness-owned and identical for every version.
TASK_CONTRACT = {
 'A': {'purpose':'判断当前证据是否改变根治意图路径的评估结论','next_key_step':'决定当前能否进入下一根治路径步骤；具体步骤只能依据已释放证据确定','mode_semantics':{'ADVANCE':'继续当前根治意图路径（不是立即开刀，也不是推进任意下一项治疗）','HOLD_FOR_EVIDENCE':'存在会改变路径选择的未决问题，先补最小充分证据','REDIRECT':'当前证据不支持继续根治意图路径，转其他管理方向'}},
 'B': {'purpose':'固定评价时点的根治意图路径评估，必须给出结论','next_key_step':'在该时点决定当前能否进入下一根治路径步骤；具体步骤只能依据已释放证据确定','mode_semantics':{'ADVANCE':'继续当前根治意图路径（不是立即开刀，也不是推进任意下一项治疗）','HOLD_FOR_EVIDENCE':'存在会改变路径选择的未决问题，先补最小充分证据','REDIRECT':'当前证据不支持继续根治意图路径，转其他管理方向'}},
}
def load(p): return json.loads(Path(p).read_text(encoding='utf-8-sig'))
def digest(x): return hashlib.sha256(json.dumps(x,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
def write(p,x):
    p=Path(p);p.parent.mkdir(parents=True,exist_ok=True)
    tmp=p.with_name(p.name+'.'+uuid.uuid4().hex+'.tmp')
    with tmp.open('w',encoding='utf-8') as f:
        json.dump(x,f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())
    os.replace(tmp,p)
def inside(root,name):
    p=(Path(root)/name).resolve()
    if not p.is_relative_to(Path(root).resolve()): raise ValueError('path outside workspace')
    return p
@contextlib.contextmanager
def locked(root):
    root=Path(root);root.mkdir(parents=True,exist_ok=True);p=root/'.lock'
    fd=os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
    try:
        os.write(fd,str(os.getpid()).encode());yield
    finally: os.close(fd);p.unlink()

class API:
    """Host owns credentials; request logs never include headers or env values."""
    def __init__(self,env_path,cache,model='qwen3.8-flash',input_bytes=28000,output_tokens=3200):
        env={}
        for line in Path(env_path).read_text(encoding='utf-8-sig').splitlines():
            if '=' in line and not line.lstrip().startswith('#'):
                k,v=line.split('=',1);env[k.strip()]=v.strip().strip('\"\'')
        self.key=env.get('qwen-API') or env.get('QWEN-API') or env.get('OPENAI_API_KEY')
        if not self.key:raise ValueError('API key unavailable')
        self.cache=Path(cache);self.model=model;self.input_bytes=input_bytes;self.output_tokens=output_tokens
    def ask(self,system,payload):
        messages=[{'role':'system','content':system+' Return valid json.'},{'role':'user','content':json.dumps(payload,ensure_ascii=False)}]
        size=len(json.dumps(messages,ensure_ascii=False).encode())
        if size>self.input_bytes:raise ValueError('input byte budget exceeded')
        body={'model':self.model,'messages':messages,'temperature':0,'enable_thinking':False,'max_tokens':self.output_tokens,'response_format':{'type':'json_object'}}
        fp=digest(body);p=self.cache/(fp+'.json')
        if p.exists():return load(p)
        for attempt in range(3):
            try:
                req=urllib.request.Request('https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions',data=json.dumps(body).encode(),headers={'Authorization':'Bearer '+self.key,'Content-Type':'application/json'})
                with urllib.request.urlopen(req,timeout=120) as r:raw=json.load(r)
                if raw['choices'][0].get('finish_reason')=='length':raise ValueError('output truncated')
                content=raw['choices'][0]['message']['content'];parsed=json.loads(content)
                result={'result':parsed,'usage':raw.get('usage',{}),'model':raw.get('model'),'input_bytes':size,'request_hash':fp}
                write(p,result);return result
            except (urllib.error.URLError,TimeoutError, json.JSONDecodeError) as exc:
                if attempt==2:raise RuntimeError('API request failed: '+type(exc).__name__) from None
                time.sleep(attempt+1)

class Evidence:
    """Only this object reaches Actor tools; no reference directory access."""
    def __init__(self,stream):
        self.events=stream['events'];self.by_id={e['event_id']:e for e in self.events}
        if len(self.by_id)!=len(self.events):raise ValueError('duplicate evidence id')
        self.times=sorted({e['available_time'] for e in self.events})
    def released(self,t):return [e for e in self.events if e['available_time']<=t]
    def method_of(self,e):
        """Exam method is source data, not model text; empty when the source has none."""
        return e.get('method','') if isinstance(e.get('method',''),str) else ''
    def read(self,id,t,offset=0,limit=1800):
        if id not in self.by_id or self.by_id[id]['available_time']>t:raise ValueError('evidence unavailable')
        if not isinstance(offset,int) or offset<0 or not isinstance(limit,int) or not 1<=limit<=1800:raise ValueError('invalid read range')
        e=self.by_id[id];return {'id':id,'method':self.method_of(e),'available_time':e['available_time'],'text':e['text'][offset:offset+limit],'offset':offset,'more':offset+limit<len(e['text'])}
    def search(self,t,query,limit=4):
        if not isinstance(query,str) or not 1<=len(query)<=80:raise ValueError('invalid query')
        terms=[s for s in re.split(r'\s+|[,，;；]',query) if s]
        hits=[]
        for e in self.released(t):
            score=sum(term.lower() in e['text'].lower() for term in terms)
            if score:
                term=next(q for q in terms if q.lower() in e['text'].lower());at=max(0,e['text'].lower().find(term.lower())-80)
                hits.append((score,e['available_time'],{'id':e['event_id'],'method':self.method_of(e),'available_time':e['available_time'],'text':e['text'][at:at+500],'offset':at}))
        return [h[2] for h in sorted(hits,key=lambda x:(x[0],x[1]),reverse=True)[:limit]]

def check_memory(memory,evidence,t,policy):
    if set(memory)-{'facts','open_questions','last_decision'}:raise ValueError('unknown memory fields')
    facts=memory.get('facts',[])
    if not isinstance(facts,list):raise ValueError('memory facts must be a list')
    for fact in facts:
        if set(fact)!={'topic','id','quote'}:raise ValueError('memory requires exact cited facts')
        e=evidence.by_id.get(fact['id'])
        if not e or e['available_time']>t or not fact['quote']:raise ValueError('unsupported memory fact id')
        if fact['quote'] not in e['text']:
            # Align only whitespace differences; never repair substantive wording.
            chars=[(i,ch) for i,ch in enumerate(e['text']) if not ch.isspace()]
            compact=''.join(ch for _,ch in chars);q=''.join(fact['quote'].split());at=compact.find(q)
            if not q or at<0:raise ValueError('quote not verbatim for '+fact['id']+'; omit unsupported fact or re-read original')
            fact['quote']=e['text'][chars[at][0]:chars[at+len(q)-1][0]+1]
        if len(fact['quote'])>350 or len(fact['topic'])>40:raise ValueError('memory item oversized')
    if len(json.dumps(memory,ensure_ascii=False).encode())>policy['memory_bytes']:raise ValueError('memory byte cap')
    if not isinstance(memory.get('open_questions',[]),list) or len(memory.get('open_questions',[]))>6:raise ValueError('question cap')
    if not all(isinstance(q,str) and len(q)<=500 for q in memory.get('open_questions',[])):raise ValueError('invalid questions')
    if not isinstance(memory.get('last_decision',''),str):raise ValueError('last_decision must be a string')
    if len(memory.get('last_decision',''))>700:raise ValueError('last_decision must be <=700 characters; replace accumulated history with a concise current-state summary')
    return memory

class MemoryProbe:
    """Retention probe over already-released evidence only.

    A probe is a question, never a fabricated later exam or outcome. It is
    marked as a probe in every artifact so it cannot be read as a clinical event.
    """
    def __init__(self,evidence,t,question,expected_fact_ids):
        if not isinstance(question,str) or not question.strip():raise ValueError('probe question required')
        ids=list(expected_fact_ids)
        if not ids:raise ValueError('probe must name the already-released fact it checks')
        for i in ids:
            e=evidence.by_id.get(i)
            if not e or e['available_time']>t:raise ValueError('probe references evidence not released at probe time')
        self.evidence=evidence;self.time=t;self.question=question;self.expected_fact_ids=ids
    def payload(self):
        return {'probe':True,'probe_time':self.time,'note':'记忆探针：只询问此前已释放的信息，不包含任何新检查或结局','question':self.question,'access':'memory_only_no_source_lookup'}
    def grade(self,answer):
        """Host-side grading: cited ids must be the expected released facts and quotes verbatim."""
        cited=answer.get('cited_ids',[]) if isinstance(answer,dict) else []
        quotes=answer.get('quotes',[]) if isinstance(answer,dict) else []
        if not isinstance(cited,list) or not isinstance(quotes,list):raise ValueError('probe answer malformed')
        ok=set(cited)==set(self.expected_fact_ids);covered=set()
        for q in quotes:
            if not isinstance(q,dict):ok=False;continue
            id=q.get('id');quote=q.get('quote');event=self.evidence.by_id.get(id)
            if id not in self.expected_fact_ids or not event or event['available_time']>self.time or not isinstance(quote,str) or not quote.strip() or quote not in event['text']:
                ok=False;continue
            covered.add(id)
        ok=ok and covered==set(self.expected_fact_ids)
        return {'probe':True,'probe_time':self.time,'question':self.question,'retained':ok,'cited_ids':cited,'expected_fact_ids':self.expected_fact_ids}

def check_decision(d,evidence,t):
    if type(d.get('is_checkpoint')) is not bool:raise ValueError('CP boolean required')
    ids=d.get('evidence_ids',[])
    if not isinstance(ids,list) or (d['is_checkpoint'] and not ids):raise ValueError('CP citation missing')
    if any(i not in evidence.by_id or evidence.by_id[i]['available_time']>t for i in ids):raise ValueError('future or unknown citation')
    if not isinstance(d.get('reason'),str) or not d['reason']:raise ValueError('reason required')
    if d['is_checkpoint']:
        if d.get('mode') not in MODES:raise ValueError('unique Mode required')
        for key in ['priority_action','alternatives','change_conditions']:
            if isinstance(d.get(key),list) and d[key] and all(isinstance(x,str) and x.strip() for x in d[key]):d[key]='\n'.join(d[key])
            if not isinstance(d.get(key),str) or not d[key].strip():raise ValueError('action plan incomplete')
    return d

def align_states(commits,refs,evidence,window_hours=72):
    """Match predicted checkpoints to reference state changes, not clock times.

    A reference time is one acceptable boundary, not the only cut. Detection is
    credited inside the evidence window when the cited trigger evidence is one of
    the reference's own trigger ids. Repeated splits of one state change count
    once. Time error is reported separately and never decides detection. Count of
    predicted nodes is not required to equal the count of reference nodes.
    """
    def hours(a,b):
        from datetime import datetime
        return abs((datetime.strptime(a[:19],'%Y-%m-%d %H:%M:%S')-datetime.strptime(b[:19],'%Y-%m-%d %H:%M:%S')).total_seconds())/3600
    predicted=[c for c in commits if c['decision']['is_checkpoint']]
    used=set();rows=[];splits=0
    for ref in refs:
        triggers=set(ref.get('trigger_ids',[]))
        candidates=[]
        for i,c in enumerate(predicted):
            cited=set(c['decision'].get('evidence_ids',[]))
            if i not in used and (cited & triggers) and hours(c['time'],ref['time'])<=window_hours:candidates.append(i)
        if not candidates:
            rows.append({'checkpoint':ref['checkpoint_id'],'state':ref.get('label',''),'detected':False,'trigger_evidence_correct':False,'time_error_hours':None,'repeated_split':False})
            continue
        first=min(candidates,key=lambda i:predicted[i]['time'])
        extra=[i for i in candidates if i!=first and i not in used]
        splits+=len(extra);used.add(first);used.update(extra)
        c=predicted[first]
        rows.append({'checkpoint':ref['checkpoint_id'],'state':ref.get('label',''),'detected':True,'trigger_evidence_correct':True,
                     'predicted_time':c['time'],'reference_time':ref['time'],'time_error_hours':round(hours(c['time'],ref['time']),2),
                     'repeated_split':bool(extra),'split_count':len(extra),'predicted_mode':c['decision'].get('mode'),'predicted_evidence_ids':c['decision'].get('evidence_ids',[])})
    unmatched=[{'time':predicted[i]['time'],'evidence_ids':predicted[i]['decision'].get('evidence_ids',[]),'mode':predicted[i]['decision'].get('mode')} for i in range(len(predicted)) if i not in used]
    return {'per_state':rows,'states_detected':sum(r['detected'] for r in rows),'states_total':len(refs),
            'time_error_hours':[r['time_error_hours'] for r in rows if r['time_error_hours'] is not None],
            'repeated_splits':splits,'unmatched_predictions':unmatched,'window_hours':window_hours}
