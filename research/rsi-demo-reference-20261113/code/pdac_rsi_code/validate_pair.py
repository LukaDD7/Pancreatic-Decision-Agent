"""Bounded two-patient shadow demonstration; no automatic clinical approval."""
import concurrent.futures
from pathlib import Path
from .core import API,write,load,digest
from .actor import Runner
from .evolution import Registry,Evaluator

def main():
    store=Path('F:/数据/outputs/PDAC_RSI_runs_20261112');data=Path('F:/数据/outputs/PDAC_RSI_demo_v2_20261112')
    registry=Registry(store/'registry');child='0c5e433a48102da5';parent=registry.info(child)['parent'];patients=['PDAC01','PDAC07']
    plan={'parent':parent,'candidate':child,'patients':patients,'task':'B','purpose':'engineering gate demonstration, not independent clinical validation'}
    path=store/'validation_plans'/f'{child}.json'
    if path.exists() and load(path)!=plan:raise ValueError('validation plan changed')
    write(path,plan)
    previous_result=store/'validation_plans'/f'{child}_result.json'
    if previous_result.exists():print(load(previous_result),flush=True);return
    api=API(Path('F:/数据/outputs/IPMN/.env'),store/'api_cache')
    def run(version):
        reports=[];label='shadow_'+version
        for patient in patients:
            result=Runner(data,store,api,registry).run(patient,label,version,task='B')
            if not result['complete']:return {'failed':result}
            reports.append(Evaluator(data).report(store/'runs'/label,patient))
        return reports
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f=ex.submit(run,parent);g=ex.submit(run,child);a,b=f.result(),g.result()
    if isinstance(a,list) and isinstance(b,list):result=registry.gate(child,a,b)
    else:result={'status':'shadow_incomplete','parent':a,'candidate':b}
    write(store/'validation_plans'/f'{child}_result.json',result);print(result,flush=True)
if __name__=='__main__':main()
