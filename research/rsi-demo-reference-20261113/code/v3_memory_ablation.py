from concurrent.futures import ThreadPoolExecutor,as_completed
from v3_clinical_round import OUT,load,write,digest,probe,judge_one
u=next(u for u in load(OUT/'units.json') if u['unit_id']=='FUNCTION_PDAC07');v=load(OUT/'proposals/round2_metadata_clean.json')['version'];seed='1f0a4f6ce4614800';tail=load(OUT/'tail_replay/PDAC07'/v/'result.json');assert tail['complete_tail']
manifest={'unit':u['unit_id'],'intervention':'evolved Memory content only, original S0 Skill/policy/experience used for clinical decision','memory_source':v,'execution_bundle':seed,'old_memory_hash':digest(u['snapshots']['parent']['memory']),'new_memory_hash':digest(tail['memory']),'no_manual_fact_editing':True,'not_a_new_published_version':True}
write(OUT/'memory_ablation_manifest.json',manifest)
answer=probe(u,'memory_content_only',{'version':seed,'memory':tail['memory']},load(OUT/'registry/versions'/f'{seed}.json')['bundle'],output=OUT/'memory_ablation/clinical_probe.json')
with ThreadPoolExecutor(max_workers=2) as ex:
 jobs=[]
 for original in u['criteria']:
  c=load(OUT/'validated_screen'/f"{u['unit_id']}_parent_{original['criterion_id']}.json")['criterion'];jobs.append(ex.submit(judge_one,u,'memory_content_only',answer['answer'],c,'memory_ablation_judgements'))
 for f in as_completed(jobs):f.result()
print('memory-only ablation complete',flush=True)
