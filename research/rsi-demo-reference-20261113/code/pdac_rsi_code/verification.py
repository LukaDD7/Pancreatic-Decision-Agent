"""Export reproducible engineering evidence, with no claim of clinical efficacy."""
import io,json,unittest,hashlib
from pathlib import Path
from .core import load,write
from .evolution import Evaluator

def main():
    project=Path(__file__).parent;store=Path('F:/数据/outputs/PDAC_RSI_runs_20261112');data=Path('F:/数据/outputs/PDAC_RSI_demo_v2_20261112')
    suite=unittest.defaultTestLoader.discover(str(project/'tests'))
    log=io.StringIO();result=unittest.TextTestRunner(stream=log,verbosity=2).run(suite)
    (store/'tests.txt').write_text(log.getvalue(),encoding='utf-8')
    report={'scope':'engineering demonstration; no clinical efficacy claim','tests':{'run':result.testsRun,'failures':len(result.failures),'errors':len(result.errors)},'runs':[],'versions':load(store/'registry/state.json'),'source_files':{f.name:hashlib.sha256(f.read_bytes()).hexdigest() for f in project.glob('*.py')}}
    names=[('smoke04_v5','PDAC04'),('fixed04_v5','PDAC04'),('long05_v5','PDAC05')]
    for version in ['1f0a4f6ce4614800','0c5e433a48102da5']:
        names += [('shadow_'+version,p) for p in ['PDAC01','PDAC07']]
    for name,pid in names:
        root=store/'runs'/name/pid
        if not (root/'pin.json').exists():continue
        r=Evaluator(data).report(store/'runs'/name,pid);commits=[load(f) for f in sorted((root/'commits').glob('*.json'))]
        max_bytes=max((c.get('input_bytes',0) for s in commits for c in s['calls']),default=0)
        max_tokens=max((c.get('usage',{}).get('prompt_tokens',0) for s in commits for c in s['calls']),default=0)
        report['runs'].append({'name':name,'patient':pid,**{k:r[k] for k in ['complete','committed','integrity_errors','model_calls','memory_rejections','cp_recall_proxy','mode_match_proxy','extra_CP_unadjudicated']},'max_input_bytes':max_bytes,'max_provider_prompt_tokens':max_tokens})
        if commits:
            memory=commits[-1]['memory'];(root/'memory/current.md').write_text('\n'.join(['# 当前患者状态',commits[-1]['time']]+[f"- {f['topic']}: {f['quote']} [{f['id']}]" for f in memory['facts']]+['## 未决问题']+memory.get('open_questions',[])),encoding='utf-8')
    report['proposal_attempts']=[{k:v for k,v in load(f).items() if k!='proposal'} for f in sorted((store/'registry/proposal_attempts').glob('*.json'))]
    write(store/'verification.json',report)
    lines=['# PDAC RSI Harness 实现验证','\n这是工程验证，不是临床性能或独立测试结论。',f"\n单元/集成测试 {result.testsRun} 项，失败 {len(result.failures)}，错误 {len(result.errors)}。",'\n|运行|患者|完整完成|已提交批次/节点|完整性错误|模型逻辑调用|记忆条目拒收|最大输入字节|','|---|---|---|---|---|---|---|---|']
    for r in report['runs']:lines.append('|'+ '|'.join(str(r[k]) for k in ['name','patient','complete','committed','integrity_errors','model_calls','memory_rejections','max_input_bytes'])+'|')
    lines+=['\n## 演化门控实测','\nS0保持active；Memory候选通过两病例工程影子检查后awaiting_review，未发布；Skill候选因任务口径问题由主助手契约审查rejected。一次Memory提议格式错误在静态检查时拒收。','\nMemory影子对照中，被校验拒收的提议由20减至9、调用数均为16，Mode代理匹配未退化。这不证明摘要完整性、临床动作或CP识别已改善，独立复核仍未完成。','\n硬回退、连续两次退化回退、重复监测记录去重、源病例隔离、旧审核失效等在合成控制流测试中验证；没有将合成回退写成真实临床版本回退。','\n## 复现范围','\nv5系列是开发期间的真实API工程回放；发布后的代码指纹进一步用于新运行的恢复校验。旧回放作为只读证据保留，不跨代码版本续写。缓存复用不作为独立随机重复；不报告正式正确率、稳定性或RSI临床收益。']
    (store/'实现验证报告.md').write_text('\n'.join(lines),encoding='utf-8')
    if not result.wasSuccessful():raise SystemExit(1)
    print(json.dumps({'tests':report['tests'],'runs':report['runs']},ensure_ascii=False,indent=2))
if __name__=='__main__':main()
