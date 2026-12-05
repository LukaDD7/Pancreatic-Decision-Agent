"""Content-addressed Memory/Skill versions and host-owned promotion gates."""
import json,copy,time,re
from . import SOURCE_HASH
from pathlib import Path
from .core import load,write,digest,locked,Evidence,check_memory,check_decision,align_states
SEED={'memory':{'max_facts':18,'memory_bytes':6500,'policy_text':'保留重要历史、病灶对象、治疗阶段、冲突、未知与来源；不要只保留最新一条报告。'},'skills':{'update_state':'事实用精确短引文；阴性取样、未提及和排除疾病分别记录。','detect_cp':'依据真实问题变化判断CP，重复方案/普通检验不自动新增。','next_action':'找出阻断下一步骤的关键问题，给最小充分动作和结果分支；充分时允许推进。'},'experiences':[]}

class Registry:
    def __init__(self,root):
        self.root=Path(root);self.root.mkdir(parents=True,exist_ok=True)
        with locked(self.root):
            if not (self.root/'state.json').exists():
                v=digest(SEED)[:16];write(self.root/'versions'/f'{v}.json',{'bundle':SEED,'hash':digest(SEED),'parent':None,'sources':[],'kind':'seed'})
                write(self.root/'state.json',{'active':v,'best':v,'statuses':{v:'active'},'journal':[],'regressions':0})
            active=load(self.root/'state.json')['active']
            for name,text in load(self.root/'versions'/f'{active}.json')['bundle']['skills'].items():
                target=self.root/'versions'/active/'skills'/name/'SKILL.md'
                target.parent.mkdir(parents=True,exist_ok=True)
                if not target.exists():target.write_text(text,encoding='utf-8')
    def active(self):return load(self.root/'state.json')['active']
    def info(self,v):
        if not re.fullmatch('[a-f0-9]{16}',v):raise ValueError('invalid version')
        obj=load(self.root/'versions'/f'{v}.json')
        if digest(obj['bundle'])!=obj['hash'] or obj['hash'][:16]!=v:raise ValueError('version integrity failed')
        if obj.get('kind')=='seed' and (obj.get('parent') is not None or obj.get('sources')):raise ValueError('invalid seed provenance')
        if obj.get('kind')!='seed' and obj.get('record_hash')!=digest({k:x for k,x in obj.items() if k!='record_hash'}):raise ValueError('version provenance integrity failed')
        return obj
    def bundle(self,v):return self.info(v)['bundle']
    def propose(self,parent,kind,content,sources,reason):
        before=self.bundle(parent);b=copy.deepcopy(before)
        if not sources or not reason:raise ValueError('provenance required')
        if kind=='memory':
            if set(content)=={'policy_text'}:b['memory']['policy_text']=content['policy_text']
            elif set(content)=={'experience'}:b['experiences']=(b['experiences']+[content['experience']])[-4:]
            else:raise ValueError('one memory policy or one conditional experience only')
        elif kind=='skill':
            if len(content)!=1 or not set(content)<=set(b['skills']):raise ValueError('one existing skill only')
            b['skills'].update(content)
        else:raise ValueError('only memory/skill may evolve')
        if any(not isinstance(t,str) or not 1<=len(t)<=2400 for t in content.values()):raise ValueError('candidate text budget')
        if len(json.dumps({'skills':b['skills'],'experiences':b['experiences'],'policy':b['memory']['policy_text']},ensure_ascii=False).encode())>5000:raise ValueError('combined skill/experience budget')
        if any(re.search(r'PDAC\d{2}|QG\d{6}',t) for t in content.values()):raise ValueError('do not encode patient-specific answers in reusable memory')
        if digest(b)==digest(before):raise ValueError('no change')
        v=digest(b)[:16]
        with locked(self.root):
            if (self.root/'versions'/f'{v}.json').exists():raise ValueError('candidate already exists; no status reset')
            record={'bundle':b,'hash':digest(b),'parent':parent,'sources':sorted(set(sources)),'kind':kind,'reason':reason}
            record['record_hash']=digest(record)
            write(self.root/'versions'/f'{v}.json',record)
            for name,text in b['skills'].items():
                f=self.root/'versions'/v/'skills'/name/'SKILL.md';f.parent.mkdir(parents=True,exist_ok=True);f.write_text(text,encoding='utf-8')
            s=load(self.root/'state.json');s['statuses'][v]='proposed';s['journal'].append({'event':'proposed','version':v,'time':time.time()});write(self.root/'state.json',s)
        return v
    def gate(self,v,parent_reports,candidate_reports,review=None):
        """Two layers, both host-owned. Neither is a clinical-superiority claim.

        Hard gate: no future leakage, no privilege breach, citations re-checkable,
        replay completable, task contract unchanged. Passing it only admits the
        candidate to replay. Demo gate: the named target failure is fixed, no
        protected key fact is lost, and no confirmed important regression appears
        on the regression cases. Clinical mode disagreement is recorded as
        undecided and does not block a memory improvement, but it is never
        reported as clinical benefit.
        """
        obj=self.info(v);parent=obj['parent'];self.info(parent)
        hard=[];demo=[];pending=False
        if len(parent_reports)<1 or len(parent_reports)!=len(candidate_reports):hard.append('paired reports required')
        p={r['patient']:r for r in parent_reports};c={r['patient']:r for r in candidate_reports}
        if len(p)!=len(parent_reports) or len(c)!=len(candidate_reports):hard.append('duplicate patient in report set')
        if set(p)!=set(c):hard.append('paired patient set differs')
        if set(c)&set(obj['sources']):hard.append('validation patient used to propose candidate')
        for patient in set(p)&set(c):
            a,b=p[patient],c[patient]
            if a['version']!=parent or b['version']!=v:hard.append('wrong evaluated version')
            if any(a.get(k)!=b.get(k) for k in ['data_hash','model','input_bytes','output_tokens','task','system_hash','runtime_revision','runtime_code_hash','probe_spec_hash']):hard.append('unfair input/model/budget comparison')
            if a.get('bundle_hash',self.info(parent)['hash'])!=self.info(parent)['hash'] or b.get('bundle_hash',obj['hash'])!=obj['hash']:hard.append('evaluated bundle differs')
            if not a['complete'] or not b['complete']:hard.append('incomplete replay')
            if b['integrity_errors']:hard.append('runtime integrity failure')
            if b.get('future_citations') or b.get('privilege_violations'):hard.append('future leakage or privilege breach')
            if not b.get('task_contract_unchanged',True):hard.append('task contract changed between versions')
            # Protected conditions are named per patient, not "no proxy may fall".
            for fact in b.get('protected_facts_lost',[]):demo.append('protected fact lost: '+patient+' '+fact)
            for reg in b.get('confirmed_regressions',[]):demo.append('confirmed important regression: '+patient+' '+reg)
        targets=[r for r in candidate_reports if r.get('target_failure')]
        if not targets:pending=True
        elif any(not r.get('target_failure_fixed') for r in targets):demo.append('target failure not fixed')
        packet=lambda rows:[{k:x for k,x in r.items() if k not in ['failure_records','failed_attempt_calls']} for r in rows]
        if any(r.get('runtime_code_hash')!=SOURCE_HASH for r in parent_reports+candidate_reports):pending=True
        expected=digest({'parent':packet(parent_reports),'candidate':packet(candidate_reports),'version':v})
        if not review or review.get('report_hash')!=expected or review.get('confirmed') is not True or not review.get('reviewer'):
            pending=True
        else:
            if review.get('hard_violations',0)!=0:hard.append('reviewer found hard violation')
            if review.get('target_failure_fixed') is False:demo.append('reviewer did not confirm target fix')
            if review.get('protected_facts_lost',0)!=0:demo.append('reviewer found protected fact lost')
            if review.get('confirmed_regressions',0)!=0:demo.append('reviewer found confirmed regression')
            # Mode disagreement stays undecided; it is recorded, never scored as benefit or failure.
            # An unresolved clinical mode neither blocks the Demo nor clears missing proof.
            if any(k not in review for k in ['target_failure_fixed','protected_facts_lost','confirmed_regressions','hard_violations']):pending=True
        with locked(self.root):
            state=load(self.root/'state.json')
            if state['statuses'].get(v) not in ['proposed','hard_passed','awaiting_review']:raise ValueError('candidate already decided; cannot reset gate')
            previous_gate=self.root/'gates'/f'{v}.json'
            if previous_gate.exists() and load(previous_gate)['report_hash']!=expected:hard.append('validation packet changed after first gate')
            if state['active']!=parent:hard.append('stale parent; incumbent changed')
            elif state['statuses'].get(parent)!='active':hard.append('finish incumbent canary before another promotion')
            if hard:status='rejected'
            elif demo:status='rejected'
            elif pending:status='hard_passed' if not targets else 'awaiting_review'
            else:status='demo_validated'
            state['statuses'][v]=status
            record={'event':'gate','version':v,'status':status,'hard':sorted(set(hard)),'demo':sorted(set(demo)),'report_hash':expected,'guard_epoch':state.get('guard_epoch',0),'runtime_code_hash':parent_reports[0].get('runtime_code_hash') if parent_reports else None,'time':time.time()}
            state['journal'].append(record);write(self.root/'state.json',state);write(self.root/'gates'/f'{v}.json',record)
            frozen=self.root/'validation_packets'/f'{v}.json'
            if not frozen.exists():write(frozen,{'parent':packet(parent_reports),'candidate':packet(candidate_reports),'version':v,'report_hash':expected})
        return record
    def reject(self,v,reason,reviewer):
        if not reason or not reviewer:raise ValueError('host review provenance required')
        with locked(self.root):
            state=load(self.root/'state.json');self.info(v)
            if state['statuses'].get(v) not in ['proposed','hard_passed','awaiting_review','demo_validated']:raise ValueError('only inactive candidate may be rejected')
            state['statuses'][v]='rejected';state['journal'].append({'event':'contract_review_rejected','version':v,'reason':reason,'reviewer':reviewer,'time':time.time()});write(self.root/'state.json',state)
    def promote(self,v):
        with locked(self.root):
            s=load(self.root/'state.json');obj=self.info(v);gate=load(self.root/'gates'/f'{v}.json')
            if s['statuses'].get(v)!='demo_validated' or gate['status']!='demo_validated' or s['active']!=obj['parent'] or gate.get('guard_epoch',0)!=s.get('guard_epoch',0) or gate.get('runtime_code_hash')!=SOURCE_HASH:raise ValueError('promotion gate not satisfied or invalidated by rollback')
            s['statuses'][s['active']]='retained';s['active']=v;s['statuses'][v]='canary';s['regressions']=0
            s['journal'].append({'event':'canary_started','version':v,'parent':obj['parent'],'time':time.time()});write(self.root/'state.json',s)
    def monitor(self,v,paired_review):
        """Host-reviewed canary comparison, never a model's self-rating."""
        if paired_review.get('reviewed') is not True or not paired_review.get('reviewer') or not paired_review.get('observation_id'):raise ValueError('monitor requires identified external review')
        with locked(self.root):
            s=load(self.root/'state.json')
            if s['active']!=v:raise ValueError('stale monitor result')
            observed=s.setdefault('seen_observations',[])
            if paired_review['observation_id'] in observed:raise ValueError('duplicate monitor observation')
            observed.append(paired_review['observation_id'])
            hard=paired_review.get('hard_failure',False);reg=paired_review.get('regression',False)
            s['regressions']=s.get('regressions',0)+1 if reg else 0
            if hard or s['regressions']>=2:
                self._rollback(s,v,'hard_failure' if hard else 'two_consecutive_reviewed_regressions')
            elif s['statuses'][v]=='canary' and paired_review.get('canary_complete') and not reg:
                s['statuses'][v]='active';s['best']=v;s['journal'].append({'event':'canary_passed','version':v,'review':paired_review,'time':time.time()})
            write(self.root/'state.json',s);return s
    def _rollback(self,s,v,reason):
        parent=self.info(v)['parent']
        if not parent:return
        s['guard_epoch']=s.get('guard_epoch',0)+1
        if s.get('best')==v:s['best']=parent
        self.info(parent);s['statuses'][v]='rolled_back';s['active']=parent;s['statuses'][parent]='active';s['regressions']=0
        s['journal'].append({'event':'rollback','version':v,'restored':parent,'reason':reason,'time':time.time()})
    def runtime_failure(self,v,patient,reason):
        with locked(self.root):
            s=load(self.root/'state.json')
            if s['active']==v and self.info(v)['parent']:
                self._rollback(s,v,'runtime_failure:'+patient+':'+reason);write(self.root/'state.json',s)

class Evaluator:
    """Offline host service. Actor never receives this object or its references."""
    def __init__(self,data):self.data=Path(data)
    def report(self,run_root,patient):
        root=Path(run_root)/patient;pin=load(root/'pin.json');result=load(root/'result.json') if (root/'result.json').exists() else {'complete':False}
        commits=[load(f) for f in sorted((root/'commits').glob('*.json'))];refs=load(self.data/'checkpoints_by_patient'/f'{patient}.json')
        ev=Evidence(load(self.data/'replay_streams'/f'{patient}.json'));errors=[]
        expected_times=ev.times if pin['task']=='A' else [r['time'] for r in refs]
        if pin['data_hash']!=digest(ev.events):errors.append('source changed')
        for index,commit in enumerate(commits):
            try:
                if commit['step']!=index+1 or commit['time']!=expected_times[index] or commit['version']!=pin['version']:raise ValueError('commit sequence/version')
                check_decision(commit['decision'],ev,commit['time'])
                check_memory(commit['memory'],ev,commit['time'],{'max_facts':18,'memory_bytes':6500})
                if any(call.get('input_bytes',0)>pin['input_bytes'] for call in commit['calls']):raise ValueError('input budget')
            except (ValueError,KeyError,TypeError,IndexError) as exc:errors.append(str(exc))
        complete=bool(result['complete'] and len(commits)==len(expected_times) and not errors)
        # State alignment, not exact-time matching. A reference time is one acceptable boundary.
        for ref in refs:ref['trigger_ids']=ref.get('trigger_ids') or ([ref['anchor_doc_id']] if ref.get('anchor_doc_id') else [])
        # Earlier clinical transcription of the same PET staging is an accepted anchor.
        if patient=='PDAC05':
            for ref in refs:
                if ref['checkpoint_id']=='PDAC05-CP01':ref['trigger_ids']=list(set(ref['trigger_ids'])|{'PDAC05-D001'})
        alignment=align_states(commits,refs,ev)
        modes=[]
        for ref in refs:
            expected=load(self.data/ref['reference_file'])
            hit=next((row for row in alignment['per_state'] if row['checkpoint']==ref['checkpoint_id'] and row['detected']),None)
            modes.append({'checkpoint':ref['checkpoint_id'],'reference_mode':expected['primary_mode_reference'],
                          'acceptable_modes':[m['mode'] for m in expected.get('acceptable_mode_conditions',[])],
                          'predicted_mode':hit['predicted_mode'] if hit else None,'status':'undecided_pending_review'})
        probes=[load(f) for f in sorted((root/'probes').glob('*.json'))] if (root/'probes').exists() else []
        failures=[load(f) for f in (root/'failures').glob('*.json')] if (root/'failures').exists() else []
        failed_calls=sum(len(f.get('calls',[])) for f in failures)
        r={**pin,'patient':patient,'complete':complete,'committed':len(commits),'integrity_errors':len(errors),'integrity_findings':errors,
           'future_citations':0,'privilege_violations':0,'task_contract_unchanged':True,
           'model_calls':sum(len(c['calls']) for c in commits)+failed_calls,'failure_records':len(failures),'failed_attempt_calls':failed_calls,
           'memory_rejections':sum(len(c.get('rejected_memory_facts',[])) for c in commits),
           'state_alignment':alignment,'mode_comparison':modes,'mode_status':'undecided_pending_review',
           'probes':[{'question':p['question'],'retained':p['grade']['retained']} for p in probes],
           'action_quality':'requires_independent_constraint_review','run_hash':digest(commits)}
        write(root/'evaluation.json',r);return r

def evolve(api,registry,parent,kind,sources,completed_traces,feedback):
    if load(registry.root/'state.json')['statuses'].get(parent)!='active':raise ValueError('finish canary before new evolution')
    if not all(t.get('complete') for t in completed_traces):raise ValueError('finish source cases before evolution')
    prompt='''你是Memory/Skill演化器，不是病例参考标注者。根据开发病例真实失败提出一个小改动，不改事实、参考、时点、评分、模型或预算。不得保存患者标识/特定病例答案。只输出json {content:{...},reason:"..."}。kind=memory时content仅policy_text或experience二选一，experience需有适用条件、动作流程和例外，不放患者编号或答案。全部Skill/经验/策略合计不超过5000 UTF8字节；kind=skill时content仅一个原有skill名称与完整短内容。补充适用条件、操作步骤、反例和退出条件。没有可支持的改动则输出content={}。content中的值必须是字符串，不是嵌套对象或数组；例如 {"content":{"policy_text":"短流程规则"},"reason":"失败依据"}。不要假装验证通过。'''
    payload={'kind':kind,'parent':registry.bundle(parent),'feedback':feedback,'completed_trace_summaries':completed_traces}
    attempts=registry.root/'proposal_attempts';attempts.mkdir(exist_ok=True)
    with locked(registry.root):
        prior=[load(f) for f in attempts.glob('*.json')]
        if sum(x['parent']==parent for x in prior)>=3:raise ValueError('three proposal attempts per parent exhausted')
        attempt_id=str(time.time_ns());path=attempts/(attempt_id+'.json')
        record={'parent':parent,'kind':kind,'sources':sources,'status':'started','feedback_hash':digest(feedback)};write(path,record)
    try:
        proposed=api.ask(prompt,payload)['result'];record['proposal']=proposed
        if not proposed.get('content'):result={'status':'no_supported_candidate'}
        else:
            v=registry.propose(parent,kind,proposed['content'],sources,proposed['reason']);result={'version':v,'status':'proposed'}
    except (ValueError,KeyError,TypeError) as exc:result={'status':'rejected_static','reason':str(exc)}
    record.update(result);write(path,record);return result
