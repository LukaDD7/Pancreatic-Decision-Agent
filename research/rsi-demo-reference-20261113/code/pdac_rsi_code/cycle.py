"""Case-end evolution orchestration; no model controls promotion."""
from .core import write
from .actor import Runner
from .evolution import Evaluator,evolve

def cycle(data,store,api,registry,sources,validation,kind,label):
    if len(set(validation))<2 or set(sources)&set(validation):raise ValueError('need two disjoint validation patients')
    parent=registry.active();runner=Runner(data,store,api,registry);evaluator=Evaluator(data);traces=[];feedback=[]
    for patient in sources:
        name=label+'_source'
        result=runner.run(patient,name,parent,task='B')
        if not result['complete']:return {'status':'source_incomplete','result':result}
        report=evaluator.report(store/'runs'/name,patient)
        traces.append({**result,'patient':patient})
        feedback.append({'patient':patient,'memory_rejections':report['memory_rejections'],'reference_matches_proxy':report['mode_comparison'],'limits':'research reference, not independently certified action correctness'})
    proposal=evolve(api,registry,parent,kind,sources,traces,feedback)
    if proposal['status']!='proposed':return proposal
    child=proposal['version'];paired={parent:[],child:[]}
    for version,role in [(parent,'parent'),(child,'candidate')]:
        for patient in validation:
            for task in ['A','B']:
                name=f'{label}_{role}_{task}'
                result=runner.run(patient,name,version,task=task)
                if not result['complete']:return {'status':'shadow_incomplete','version':version,'patient':patient,'task':task,'result':result}
                report=evaluator.report(store/'runs'/name,patient)
                if task=='B':paired[version].append(report)
    # The unreviewed packet never promotes. Host reviewer must inspect A and B outputs.
    gate=registry.gate(child,paired[parent],paired[child])
    report={'status':gate['status'],'version':child,'parent':parent,'gate':gate,'A_runs':[label+'_parent_A',label+'_candidate_A'],'B_runs':[label+'_parent_B',label+'_candidate_B']}
    write(store/'cycles'/f'{label}.json',report);return report
