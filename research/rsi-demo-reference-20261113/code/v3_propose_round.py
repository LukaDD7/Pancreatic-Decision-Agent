import json,time,urllib.request
from v3_clinical_round import OUT,OLD,BASE,load,write,digest,API
from pdac_rsi_code.evolution import Registry

class ProposalAPI(API):
    def ask(self,system,payload):
        messages=[{'role':'system','content':system+' Return valid json.'},{'role':'user','content':json.dumps(payload,ensure_ascii=False)}];size=len(json.dumps(messages,ensure_ascii=False).encode())
        if size>self.input_bytes:raise ValueError('proposal context cap')
        body={'model':self.model,'messages':messages,'temperature':0.7,'enable_thinking':False,'max_tokens':self.output_tokens,'response_format':{'type':'json_object'}};fp=digest(body);path=self.cache/(fp+'.json')
        if path.exists():return load(path)
        req=urllib.request.Request('https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions',data=json.dumps(body).encode(),headers={'Authorization':'Bearer '+self.key,'Content-Type':'application/json'})
        with urllib.request.urlopen(req,timeout=120) as response:raw=json.load(response)
        if raw['choices'][0].get('finish_reason')=='length':raise ValueError('proposal truncated')
        result={'result':json.loads(raw['choices'][0]['message']['content']),'usage':raw.get('usage',{}),'model':raw.get('model'),'input_bytes':size,'request_hash':fp,'temperature':0.7};write(path,result);return result

def main():
    if not load(OUT/'calibration_results.json')['all_matched']:raise ValueError('source-interpretation calibration failed')
    rows=load(OUT/'validated_clinical_deltas.json');units={u['unit_id']:u for u in load(OUT/'units.json')};registry=Registry(OUT/'registry');parent=registry.active()
    protocol={'max_proposals':6,'max_rounds':2,'first_round_mechanisms':['memory.experience: evidence freshness and completed-exam awareness','skills.next_action: concrete minimal next action using existing evidence'],'source_patients':['PDAC07','PDAC10'],'partial_benefits_kept':True,'old_proposal_budget_not_modified':True,'actor_temperature':0,'proposer_temperature':0.7,'no_promotion_before_full_replay_and_review':True}
    path=OUT/'search_protocol.json'
    if path.exists() and load(path)!=protocol:raise ValueError('search protocol changed')
    write(path,protocol)
    feedback=[]
    for uid in ['FUNCTION_PDAC07','FUNCTION_PDAC10']:
        for label in ['parent','candidate']:
            answer=load(OUT/'answers'/f'{uid}_{label}.json')
            grades=[{'criterion':r['criterion_id'],'judgement':r[label]} for r in rows if r['unit_id']==uid]
            feedback.append({'source_unit':uid,'answer':answer['answer'],'retrieval_calls':len(answer['trace']),'judgements':grades,'status':'provisional independent judge + primary factual check; not MDT-certified','retained_positive':'保留有依据的病情和不确定性；只修改失败单元，不把整个回答视作负例'})
    write(OUT/'negative_item_feedback.json',{'source_patients':['PDAC07','PDAC10'],'examples':feedback,'excluded_negatives':['闭卷未背出原文','仅措辞有歧义的静态拒绝','已修复的公共Harness格式问题'],'clinical_grounding':'主助手已核查MRI返回时间、原文病灶变化及Actor未调用回源工具；具体最优取证动作仍是研究参考。'})
    api=ProposalAPI(BASE.parent/'IPMN/.env',OUT/'proposal_cache')
    results=[]
    for kind,slot,mechanism in [('memory','experience','将检查完成状态、时间及来源线索纳入可复用记忆经验；在信息可能陈旧或检查是否已做不清时主动回源，保留重要病灶反应及未知，不靠逐字背诵。'),('skill','next_action','按医生逻辑明确首要问题和最小充分行动，利用现有影像/检查再决定是否新增取证，避免重复检查和泛泛MDT。')]:
        output=OUT/'proposals'/f'{kind}.json'
        if output.exists():results.append(load(output));continue
        attempts=list((OUT/'proposal_attempts').glob('*.json'))
        if len(attempts)>=protocol['max_proposals']:raise ValueError('proposal budget exhausted')
        attempt_path=OUT/'proposal_attempts'/f'{time.time_ns()}.json';record={'kind':kind,'parent':parent,'status':'started','temperature':0.7,'feedback_hash':digest(feedback)};write(attempt_path,record)
        prompt='你是文件Memory/Skill提案器，不是临床参考答案作者。只根据开发反馈提出一个小改动。只输出JSON {content:{指定字段:字符串},reason:字符串}。不得出现病例ID、真实日期、病灶数值、固定正确Mode或特定患者答案，不改目的/Mode定义/预算/工具/评价规则。不能要求每次都开新检查或每次都回源全部历史。保留既往成功部分，临床争议不当确定负例。内容必须是可执行的条件-步骤-例外/停止规则，短于800汉字；不保证成功，不自评通过。'
        payload={'kind':kind,'only_content_key':slot,'mechanism':mechanism,'parent_bundle':registry.bundle(parent),'failure_unit_feedback':feedback,'constraints':'Mode不变也可需要复评；同样检查已完成时先明确已有证据剩什么问题；引用历史检测不能冒充当前仍高；证据充分时允许推进，不一律HOLD。Memory经验不替换患者事实。'}
        try:
            response=api.ask(prompt,payload);proposal=response['result']
            if set(proposal['content'])!={slot}:raise ValueError('wrong mutation slot')
            version=registry.propose(parent,kind,proposal['content'],['PDAC07','PDAC10'],proposal['reason'])
            result={'version':version,'kind':kind,'parent':parent,'status':'proposed_shadow_only','response':response,'sources':['PDAC07','PDAC10']}
        except (ValueError,KeyError,TypeError) as error:result={'kind':kind,'status':'rejected_static','error':str(error)}
        record.update(result);write(attempt_path,record);write(output,result);results.append(result)
        print(json.dumps(result,ensure_ascii=False),flush=True)
    write(OUT/'proposal_summary.json',results)
if __name__=='__main__':main()
