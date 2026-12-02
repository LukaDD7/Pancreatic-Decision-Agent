import argparse,json
from pathlib import Path
from .core import API,load,write
from .actor import Runner
from .evolution import Registry,Evaluator,evolve
from .cycle import cycle
DEFAULT_DATA=Path('F:/数据/outputs/PDAC_RSI_demo_v2_20261112')
DEFAULT_STORE=Path('F:/数据/outputs/PDAC_RSI_runs_20261112')
def main():
    p=argparse.ArgumentParser();p.add_argument('--data',type=Path,default=DEFAULT_DATA);p.add_argument('--store',type=Path,default=DEFAULT_STORE)
    sub=p.add_subparsers(dest='cmd',required=True)
    a=sub.add_parser('run');a.add_argument('patient');a.add_argument('--run-id',required=True);a.add_argument('--version');a.add_argument('--max-steps',type=int);a.add_argument('--task',choices=['A','B'],default='A');a.add_argument('--model',default='qwen3.8-flash')
    a=sub.add_parser('evaluate');a.add_argument('patient');a.add_argument('--run-id',required=True)
    a=sub.add_parser('evolve');a.add_argument('--kind',choices=['memory','skill'],required=True);a.add_argument('--run-id',required=True);a.add_argument('--patients',nargs='+',required=True);a.add_argument('--feedback',type=Path,required=True)
    a=sub.add_parser('gate');a.add_argument('version');a.add_argument('--parent-run',required=True);a.add_argument('--candidate-run',required=True);a.add_argument('--patients',nargs='+',required=True);a.add_argument('--review',type=Path)
    a=sub.add_parser('reject');a.add_argument('version');a.add_argument('--reason',required=True);a.add_argument('--reviewer',required=True)
    a=sub.add_parser('promote');a.add_argument('version')
    a=sub.add_parser('monitor');a.add_argument('version');a.add_argument('--review',type=Path,required=True)
    a=sub.add_parser('cycle');a.add_argument('--sources',nargs='+',required=True);a.add_argument('--validation',nargs='+',required=True);a.add_argument('--kind',choices=['memory','skill'],required=True);a.add_argument('--label',required=True)
    sub.add_parser('status')
    args=p.parse_args();r=Registry(args.store/'registry');e=Evaluator(args.data)
    if args.cmd=='run':
        api=API(Path('F:/数据/outputs/IPMN/.env'),args.store/'api_cache',args.model)
        result=Runner(args.data,args.store,api,r).run(args.patient,args.run_id,args.version,args.max_steps,args.task)
    elif args.cmd=='cycle':
        api=API(Path('F:/数据/outputs/IPMN/.env'),args.store/'api_cache');result=cycle(args.data,args.store,api,r,args.sources,args.validation,args.kind,args.label)
    elif args.cmd=='evaluate':result=e.report(args.store/'runs'/args.run_id,args.patient)
    elif args.cmd=='evolve':
        traces=[];versions=set()
        for patient in args.patients:
            root=args.store/'runs'/args.run_id/patient;t=load(root/'result.json');pin=load(root/'pin.json');versions.add(pin['version']);traces.append({**t,'patient':patient,'memory':load(root/'memory/current.json')})
        if len(versions)!=1:raise ValueError('source versions differ')
        api=API(Path('F:/数据/outputs/IPMN/.env'),args.store/'api_cache');result=evolve(api,r,versions.pop(),args.kind,args.patients,traces,load(args.feedback))
    elif args.cmd=='gate':
        parent=[e.report(args.store/'runs'/args.parent_run,x) for x in args.patients];cand=[e.report(args.store/'runs'/args.candidate_run,x) for x in args.patients]
        result=r.gate(args.version,parent,cand,load(args.review) if args.review else None)
    elif args.cmd=='reject':r.reject(args.version,args.reason,args.reviewer);result={'status':'rejected','version':args.version}
    elif args.cmd=='promote':r.promote(args.version);result={'active':r.active()}
    elif args.cmd=='monitor':result=r.monitor(args.version,load(args.review))
    else:result=load(args.store/'registry/state.json')
    print(json.dumps(result,ensure_ascii=False,indent=2))
if __name__=='__main__':main()
