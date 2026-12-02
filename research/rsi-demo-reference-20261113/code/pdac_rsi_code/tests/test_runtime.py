import copy,json,tempfile,unittest
from pathlib import Path
from ..core import *
from .. import SOURCE_HASH
from ..actor import Runner
from ..evolution import *

class FakeAPI:
    model='fake';input_bytes=28000;output_tokens=1800
    def __init__(self):self.n=0
    def ask(self,s,p):
        self.n+=1
        memory={'facts':[],'open_questions':[],'last_decision':''}
        d={'is_checkpoint':False,'reason':'no meaningful change','evidence_ids':[]}
        return {'result':{'memory':memory,'decision':d},'usage':{},'input_bytes':len(json.dumps(p).encode())}

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.p=Path(self.tmp.name);self.r=Registry(self.p/'reg');self.seed=self.r.active()
    def tearDown(self):self.tmp.cleanup()
    def candidate(self):return self.r.propose(self.seed,'memory',{'policy_text':'Retain site-specific conflicts and source citations.'},['PDAC05'],'observed failure')
    def test_memory_has_byte_budget_without_legacy_fact_count_limit(self):
        ev=Evidence({'events':[{'event_id':'a','available_time':'2020-01-01','text':'fact'}]})
        memory={'facts':[{'topic':str(i),'id':'a','quote':'fact'} for i in range(19)],'open_questions':[],'last_decision':''}
        policy={'max_facts':18,'memory_bytes':6500}
        self.assertEqual(len(check_memory(memory,ev,'2020-01-01',policy)['facts']),19)
        with self.assertRaisesRegex(ValueError,'memory byte cap'):
            check_memory(memory,ev,'2020-01-01',{'memory_bytes':100})
    def reports(self,v,target=False,fixed=False):
        rows=[]
        for pid in ['PDAC07','PDAC10']:
            row={'patient':pid,'version':v,'complete':True,'integrity_errors':0,'data_hash':'same','model':'fake','input_bytes':28000,'output_tokens':1800,'task':'B','system_hash':'same','runtime_revision':5,'runtime_code_hash':SOURCE_HASH,'future_citations':0,'privilege_violations':0,'task_contract_unchanged':True,'protected_facts_lost':[],'confirmed_regressions':[]}
            if target and pid=='PDAC07':row.update({'target_failure':'liver lesion retention','target_failure_fixed':fixed})
            rows.append(row)
        return rows
    def review(self,v,a,b):return {'report_hash':digest({'parent':a,'candidate':b,'version':v}),'confirmed':True,'reviewer':'external-test-reviewer','hard_violations':0,'target_failure_fixed':True,'protected_facts_lost':0,'confirmed_regressions':0,'mode_disagreement_unresolved':True}
    def validate(self,v):
        a,b=self.reports(self.seed,True,False),self.reports(v,True,True);return self.r.gate(v,a,b,self.review(v,a,b))
    def test_gate_no_self_approval(self):
        v=self.candidate();a,b=self.reports(self.seed,True,False),self.reports(v,True,True)
        self.assertEqual(self.r.gate(v,a,b)['status'],'awaiting_review')
        with self.assertRaises(ValueError):self.r.promote(v)
    def test_hard_gate_blocks_before_demo_gate(self):
        v=self.candidate();a,b=self.reports(self.seed,True,False),self.reports(v,True,True);b[0]['future_citations']=1
        self.assertIn('future leakage or privilege breach',self.r.gate(v,a,b,self.review(v,a,b))['hard'])
    def test_mode_disagreement_does_not_block_memory_fix(self):
        v=self.candidate();a,b=self.reports(self.seed,True,False),self.reports(v,True,True)
        review=self.review(v,a,b);review['mode_disagreement_unresolved']=True
        self.assertEqual(self.r.gate(v,a,b,review)['status'],'demo_validated')
    def test_unfixed_target_rejected_at_demo_gate(self):
        v=self.candidate();a,b=self.reports(self.seed,True,False),self.reports(v,True,False)
        self.assertEqual(self.r.gate(v,a,b,self.review(v,a,b))['status'],'rejected')
    def test_proxy_drop_alone_is_not_a_regression(self):
        # A fall in a proxy that is not a named protected condition must not reject.
        v=self.candidate();a,b=self.reports(self.seed,True,False),self.reports(v,True,True)
        for row in b:row['memory_rejections']=99;row['model_calls']=row.get('model_calls',1)*5
        self.assertEqual(self.r.gate(v,a,b,self.review(v,a,b))['status'],'demo_validated')
    def test_missing_review_fields_wait_not_false_rejection(self):
        v=self.candidate();a,b=self.reports(self.seed,True,False),self.reports(v,True,True)
        review={'report_hash':self.review(v,a,b)['report_hash'],'confirmed':True,'reviewer':'host'}
        self.assertEqual(self.r.gate(v,a,b,review)['status'],'awaiting_review')
    def test_stale_review_hash(self):
        v=self.candidate();a,b=self.reports(self.seed,True,False),self.reports(v,True,True);review=self.review(v,a,b);b[0]['data_hash']='changed'
        self.assertEqual(self.r.gate(v,a,b,review)['status'],'rejected')
    def test_no_source_leak(self):
        v=self.candidate();a,b=self.reports(self.seed,True,False),self.reports(v,True,True);a[0]['patient']=b[0]['patient']='PDAC05'
        self.assertEqual(self.r.gate(v,a,b,self.review(v,a,b))['status'],'rejected')
    def test_no_regression_or_revival(self):
        v=self.candidate();a,b=self.reports(self.seed,True,False),self.reports(v,True,True);b[1]['confirmed_regressions']=['staging fact dropped']
        self.assertEqual(self.r.gate(v,a,b,self.review(v,a,b))['status'],'rejected')
        with self.assertRaises(ValueError):self.validate(v)
        with self.assertRaises(ValueError):self.r.propose(self.seed,'memory',{'policy_text':'Retain site-specific conflicts and source citations.'},['PDAC05'],'try reset')
    def test_reject_contract_cannot_touch_active(self):
        v=self.candidate();self.r.reject(v,'changed task meaning','host reviewer')
        self.assertEqual(load(self.r.root/'state.json')['statuses'][v],'rejected')
        with self.assertRaises(ValueError):self.r.reject(self.seed,'bad','host')
        with self.assertRaises(ValueError):self.validate(v)
    def test_rollback_invalidates_other_queued_certificates(self):
        v=self.candidate();self.validate(v)
        w=self.r.propose(self.seed,'skill',{'detect_cp':'Retain changes in disease state and avoid duplicate plans.'},['PDAC05'],'trace')
        a,b=self.reports(self.seed,True,False),self.reports(w,True,True);self.r.gate(w,a,b,self.review(w,a,b))
        self.r.promote(v);self.r.monitor(v,{'reviewed':True,'reviewer':'test','observation_id':'hard','hard_failure':True})
        with self.assertRaises(ValueError):self.r.promote(w)
    def test_canary_and_hard_rollback(self):
        v=self.candidate();self.assertEqual(self.validate(v)['status'],'demo_validated');self.r.promote(v)
        self.assertEqual(load(self.r.root/'state.json')['statuses'][v],'canary')
        self.r.monitor(v,{'reviewed':True,'reviewer':'test','observation_id':'one','hard_failure':True})
        self.assertEqual(self.r.active(),self.seed)
        with self.assertRaises(ValueError):self.r.promote(v)
    def test_sustained_regression(self):
        v=self.candidate();self.validate(v);self.r.promote(v)
        self.r.monitor(v,{'reviewed':True,'reviewer':'test','observation_id':'one','regression':True});self.assertEqual(self.r.active(),v)
        self.r.monitor(v,{'reviewed':True,'reviewer':'test','observation_id':'two','regression':True});self.assertEqual(self.r.active(),self.seed)
    def test_canary_pass(self):
        v=self.candidate();self.validate(v);self.r.promote(v);self.r.monitor(v,{'reviewed':True,'reviewer':'test','observation_id':'one','canary_complete':True})
        self.assertEqual(load(self.r.root/'state.json')['best'],v)
    def test_single_target_and_tamper(self):
        with self.assertRaises(ValueError):self.r.propose(self.seed,'skill',{'a':'bad'},['p'],'bad')
        v=self.candidate();f=self.r.root/'versions'/f'{v}.json';x=load(f);x['bundle']['experiences']=['tamper'];write(f,x)
        with self.assertRaises(ValueError):self.r.bundle(v)
    def test_action_array_normalization_preserves_all_options(self):
        ev=Evidence({'events':[{'event_id':'e','available_time':'2020','text':'test'}]})
        d={'is_checkpoint':True,'reason':'change','evidence_ids':['e'],'mode':'HOLD_FOR_EVIDENCE','priority_action':'review','alternatives':['a','b'],'change_conditions':'result'}
        out=check_decision(d,ev,'2020');self.assertEqual(out['alternatives'],'a\nb')
    def test_oversized_request_blocked_before_network(self):
        api=API.__new__(API);api.model='fake';api.input_bytes=10;api.output_tokens=100;api.cache=self.p/'cache';api.key='fixture'
        with self.assertRaisesRegex(ValueError,'input byte budget'):api.ask('system',{'text':'x'*100})
    def test_state_alignment_credits_same_evidence_inside_window(self):
        from datetime import datetime
        ev=Evidence({'events':[{'event_id':'t1','available_time':'2021-12-24 17:35:16','text':'liver metastasis','method':'PET/CT'}]})
        commits=[{'time':'2021-12-24 17:35:16','decision':{'is_checkpoint':True,'evidence_ids':['t1'],'mode':'REDIRECT'}}]
        refs=[{'checkpoint_id':'CP01','time':'2021-12-24 17:45:40','label':'initial staging','trigger_ids':['t1']}]
        out=align_states(commits,refs,ev)
        self.assertEqual(out['states_detected'],1)
        self.assertGreater(out['time_error_hours'][0],0)  # reported, not penalised
        self.assertTrue(out['per_state'][0]['trigger_evidence_correct'])
    def test_state_alignment_rejects_wrong_evidence_and_counts_splits_once(self):
        ev=Evidence({'events':[{'event_id':'t1','available_time':'2021-12-24 17:35:16','text':'a'},{'event_id':'x','available_time':'2021-12-24 17:40:00','text':'b'}]})
        commits=[{'time':'2021-12-24 17:40:00','decision':{'is_checkpoint':True,'evidence_ids':['x'],'mode':'HOLD_FOR_EVIDENCE'}}]
        refs=[{'checkpoint_id':'CP01','time':'2021-12-24 17:45:40','label':'initial staging','trigger_ids':['t1']}]
        self.assertEqual(align_states(commits,refs,ev)['states_detected'],0)
    def test_empty_probe_quote_does_not_prove_retention(self):
        ev=Evidence({'events':[{'event_id':'a','available_time':'2020','text':'liver uncertain'},{'event_id':'b','available_time':'2030','text':'future fact'}]})
        p=MemoryProbe(ev,'2020','earlier liver finding',['a'])
        self.assertNotIn('released_evidence_ids',p.payload())
        self.assertFalse(p.grade({'cited_ids':['a'],'quotes':[]})['retained'])
        self.assertFalse(p.grade({'cited_ids':['a'],'quotes':[{'id':'b','quote':'future fact'}]})['retained'])
    def test_unresolved_mode_cannot_clear_missing_target_proof(self):
        v=self.candidate();a,b=self.reports(self.seed),self.reports(v)
        self.assertEqual(self.r.gate(v,a,b,self.review(v,a,b))['status'],'hard_passed')
    def test_one_prediction_not_credited_as_two_states(self):
        e=Evidence({'events':[{'event_id':'a','available_time':'2021-01-01 00:00:00','text':'test'}]})
        c=[{'time':'2021-01-01 00:00:00','decision':{'is_checkpoint':True,'evidence_ids':['a'],'mode':'ADVANCE'}}]
        refs=[{'checkpoint_id':str(i),'time':'2021-01-01 00:00:00','trigger_ids':['a']} for i in range(2)]
        self.assertEqual(align_states(c,refs,e)['states_detected'],1)
    def test_probe_refuses_unreleased_evidence(self):
        ev=Evidence({'events':[{'event_id':'a','available_time':'2020','text':'liver uncertain'},{'event_id':'b','available_time':'2030','text':'later scan'}]})
        probe=MemoryProbe(ev,'2020','肝疑点是否仍在记忆中',['a'])
        self.assertTrue(probe.grade({'cited_ids':['a'],'quotes':[{'id':'a','quote':'liver uncertain'}]})['retained'])
        self.assertFalse(probe.grade({'cited_ids':['a'],'quotes':[{'id':'a','quote':'made up'}]})['retained'])
        with self.assertRaises(ValueError):MemoryProbe(ev,'2020','问未来',['b'])
    def test_exam_method_preserved(self):
        ev=Evidence({'events':[{'event_id':'i','available_time':'2020','text':'liver lesion','method':'胰腺MR平扫+增强'}]})
        self.assertEqual(ev.read('i','2020')['method'],'胰腺MR平扫+增强')
        self.assertEqual(ev.search('2020','liver')[0]['method'],'胰腺MR平扫+增强')
        e=Evidence({'events':[{'event_id':'a','available_time':'2020','text':'liver uncertain'},{'event_id':'b','available_time':'2030','text':'future'}]})
        with self.assertRaises(ValueError):e.read('b','2020')
        self.assertEqual(e.search('2020','future'),[])
        with self.assertRaises(ValueError):check_memory({'facts':[{'topic':'x','id':'b','quote':'future'}]},e,'2020',SEED['memory'])
        with self.assertRaises(ValueError):inside(self.p,'../env')
    def test_resume_and_pin(self):
        data=self.p/'data';write(data/'replay_streams/PDAC04.json',{'events':[{'event_id':'e'+str(i),'available_time':str(i),'text':'lab normal','kind':'laboratory'} for i in range(3)]})
        api=FakeAPI();runner=Runner(data,self.p/'store',api,self.r)
        self.assertEqual(runner.run('PDAC04','x',max_steps=1)['committed'],1)
        write(self.p/'store/runs/x/PDAC04/memory/current.json',{'facts':['corrupt derived view']})
        v=self.candidate();self.validate(v);self.r.promote(v)
        out=runner.run('PDAC04','x');self.assertTrue(out['complete']);self.assertEqual(out['version'],self.seed);self.assertEqual(api.n,3)
    def test_chunk_before_decide_and_budget(self):
        data=self.p/'data';write(data/'replay_streams/PDAC04.json',{'events':[{'event_id':'e','available_time':'2020','text':'long'*4000,'kind':'imaging'}]})
        api=FakeAPI();out=Runner(data,self.p/'store',api,self.r).run('PDAC04','chunk');self.assertTrue(out['complete']);self.assertGreater(api.n,1)
    def test_full_cycle_stops_before_unreviewed_promotion(self):
        from ..cycle import cycle
        class CycleAPI(FakeAPI):
            def ask(self,system,payload):
                if 'parent' in payload and 'kind' in payload:
                    return {'result':{'content':{'policy_text':'Retain chronological source citations and explicit conflicts.'},'reason':'synthetic fixture'},'usage':{}}
                new=payload['new_evidence'];id=new[0]['id'] if new else 'e'
                answer={'memory':{'facts':[],'open_questions':[],'last_decision':''}}
                if not payload.get('ingest_only'):answer['decision']={'is_checkpoint':True,'reason':'synthetic evidence','evidence_ids':[id],'mode':'ADVANCE','priority_action':'review','alternatives':'review existing source','change_conditions':'new evidence'}
                return {'result':answer,'usage':{},'input_bytes':1000}
        data=self.p/'data'
        for pid in ['PDAC04','PDAC07','PDAC10']:
            write(data/'replay_streams'/f'{pid}.json',{'events':[{'event_id':'e','available_time':'2020','text':'synthetic test evidence','kind':'clinical_document'}]})
            write(data/'checkpoints_by_patient'/f'{pid}.json',[{'checkpoint_id':pid+'-CP01','time':'2020','reference_file':f'reference_hidden/{pid}.json'}])
            write(data/'reference_hidden'/f'{pid}.json',{'primary_mode_reference':'ADVANCE'})
        output=cycle(data,self.p/'store',CycleAPI(),self.r,['PDAC04'],['PDAC07','PDAC10'],'memory','cycle')
        self.assertEqual(output['status'],'hard_passed');self.assertEqual(self.r.active(),self.seed)
    def test_monitor_replay_not_two_regressions(self):
        v=self.candidate();self.validate(v);self.r.promote(v)
        observation={'reviewed':True,'reviewer':'test','observation_id':'x','regression':True}
        self.r.monitor(v,observation)
        with self.assertRaises(ValueError):self.r.monitor(v,observation)
        self.assertEqual(self.r.active(),v)
    def test_experience_scope_and_budget(self):
        v=self.r.propose(self.seed,'memory',{'experience':'When imaging conflicts, preserve both sources; do not apply when the objects differ.'},['PDAC05'],'failure trace')
        self.assertEqual(len(self.r.bundle(v)['experiences']),1)
        with self.assertRaises(ValueError):self.r.propose(self.seed,'memory',{'experience':'PDAC10 should be REDIRECT'},['PDAC05'],'leak')
    def test_cannot_chain_unfinished_canary(self):
        v=self.candidate();self.validate(v);self.r.promote(v)
        w=self.r.propose(v,'skill',{'detect_cp':'Changed workflow.'},['PDAC06'],'trace')
        a,b=self.reports(v,True,False),self.reports(w,True,True)
        self.assertEqual(self.r.gate(w,a,b,self.review(w,a,b))['status'],'rejected')
    def test_whitespace_only_quote_alignment(self):
        e=Evidence({'events':[{'event_id':'e','available_time':'2020','text':'liver\n  uncertain'}]})
        m=check_memory({'facts':[{'topic':'liver','id':'e','quote':'liver uncertain'}]},e,'2020',SEED['memory'])
        self.assertEqual(m['facts'][0]['quote'],'liver\n  uncertain')
        with self.assertRaises(ValueError):check_memory({'facts':[{'topic':'liver','id':'e','quote':'liver normal'}]},e,'2020',SEED['memory'])
    def test_failure_no_cursor_advance(self):
        class Bad(FakeAPI):
            def ask(self,s,p):raise ValueError('budget failure')
        data=self.p/'data';write(data/'replay_streams/PDAC04.json',{'events':[{'event_id':'e','available_time':'2020','text':'text','kind':'imaging'}]})
        self.assertFalse(Runner(data,self.p/'store',Bad(),self.r).run('PDAC04','bad')['complete']);self.assertFalse((self.p/'store/runs/bad/PDAC04/cursor.json').exists())
    def test_last_decision_limit_is_actionable_for_repair(self):
        class NeedsSpecificLimit(FakeAPI):
            def ask(self,system,payload):
                response=super().ask(system,payload)
                errors=[o.get('validation_error','') for o in payload.get('tool_results',[])]
                informed=any('last_decision' in error and '700' in error for error in errors)
                response['result']['memory']['last_decision']='brief' if informed else 'x'*701
                return response
        data=self.p/'data';write(data/'replay_streams/PDAC04.json',{'events':[{'event_id':'e','available_time':'2020','text':'text','kind':'imaging'}]})
        api=NeedsSpecificLimit();result=Runner(data,self.p/'store',api,self.r).run('PDAC04','repair')
        self.assertTrue(result['complete'])
        self.assertEqual(api.n,2)
        self.assertEqual(load(self.p/'store/runs/repair/PDAC04/memory/current.json')['last_decision'],'brief')
        self.assertEqual(load(self.p/'store/runs/repair/PDAC04/pin.json')['runtime_revision'],7)
if __name__=='__main__':unittest.main()
