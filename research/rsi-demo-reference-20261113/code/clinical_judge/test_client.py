import io,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from .client import JudgeClient,read_key,MODEL,PROMPT

class Reply(io.BytesIO):
    def __enter__(self):return self
    def __exit__(self,*args):self.close()

class ClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.config=self.root/'config.txt';self.config.write_text('review_model="gpt-6.1-sol"\nmodel_provider="OpenAI"\n[model_providers.OpenAI]\nbase_url="https://example.invalid/v1"\nwire_api="responses"\nexperimental_bearer_token="DUMMY_TOKEN"\n[model_providers.OpenAI.http_headers]\nx-openai-actor-authorization="DUMMY_ROUTE"\n',encoding='utf-8')
        self.client=JudgeClient(self.config,self.root/'missing.env',self.root/'lock.json');self.client.freeze()
        self.ev=[{'id':'E1','available_time':'2026-01-01','text':'检查A已完成'}];self.criterion={'criterion_id':'C1','dimension':'SD','allow_partial':False,'requirement':'确认检查A已完成'}
    def tearDown(self):self.tmp.cleanup()
    def test_auth_headers_and_secret_free_lock(self):
        response={'model':MODEL,'status':'completed','output':[{'content':[{'type':'output_text','text':'OK'}]}]}
        with patch('clinical_judge.client.urllib.request.urlopen',return_value=Reply(json.dumps(response).encode())) as mocked:
            self.assertEqual(self.client.request('probe')['text'],'OK')
            req=mocked.call_args.args[0];self.assertEqual(req.get_header('X-openai-actor-authorization'),'DUMMY_ROUTE');self.assertEqual(req.get_header('Authorization'),'Bearer DUMMY_TOKEN')
            self.assertEqual(json.loads(req.data)['model'],MODEL)
            self.assertEqual(json.loads(req.data)['instructions'],PROMPT)
        text=(self.root/'lock.json').read_text();self.assertNotIn('DUMMY_TOKEN',text);self.assertNotIn('DUMMY_ROUTE',text)
    def test_powershell_env_parsed_without_execution(self):
        p=self.root/'env';p.write_text('$env:SUB2API_API_KEY="DUMMY_VALUE"\nthrow "never execute"',encoding='utf-8');self.assertEqual(read_key(p),'DUMMY_VALUE')
    def test_changed_endpoint_rejected_before_network(self):
        self.client.profile['endpoint']='https://other.invalid/responses'
        with patch('clinical_judge.client.urllib.request.urlopen') as network:
            with self.assertRaisesRegex(ValueError,'lock'):self.client.request('x')
            network.assert_not_called()
    def test_wrong_returned_model_rejected(self):
        with patch('clinical_judge.client.urllib.request.urlopen',return_value=Reply(json.dumps({'model':'other','status':'completed'}).encode())):
            with self.assertRaisesRegex(ValueError,'pinned'):self.client.request('x')
    def test_future_evidence_never_sent(self):
        with patch.object(self.client,'request') as network:
            with self.assertRaisesRegex(ValueError,'unreleased'):self.client.grade_item('2025',self.ev,self.criterion,'answer')
            network.assert_not_called()
    def test_partial_credit_must_be_permitted(self):
        grade={'criterion_id':'C1','dimension':'SD','judgement_status':'valid','outcome':'partial','evidence_ids':['E1'],'reason':'partial'}
        with patch.object(self.client,'request',return_value={'text':json.dumps(grade)}):
            with self.assertRaisesRegex(ValueError,'outcome'):self.client.grade_item('2026-01-02',self.ev,self.criterion,'answer')
    def test_reference_dispute_is_not_failure_score(self):
        grade={'criterion_id':'C1','dimension':'SD','judgement_status':'reference_dispute','outcome':None,'evidence_ids':['E1'],'reason':'criterion ambiguous'}
        with patch.object(self.client,'request',return_value={'text':json.dumps(grade),'model':MODEL,'response_id':'test','usage':{}}):
            result=self.client.grade_item('2026-01-02',self.ev,self.criterion,'answer');self.assertIsNone(result['grade']['outcome'])
    def test_unsupported_judge_citation_rejected(self):
        grade={'criterion_id':'C1','dimension':'SD','judgement_status':'valid','outcome':'met','evidence_ids':['FUTURE'],'reason':'claim'}
        with patch.object(self.client,'request',return_value={'text':json.dumps(grade)}):
            with self.assertRaisesRegex(ValueError,'citation'):self.client.grade_item('2026-01-02',self.ev,self.criterion,'answer')

if __name__=='__main__':unittest.main()
