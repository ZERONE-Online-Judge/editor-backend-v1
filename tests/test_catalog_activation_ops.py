import copy
import importlib.util
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('activation', ROOT/'deploy/ops/catalog_activation.py')
activation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(activation)


class ActivationTests(unittest.TestCase):
    def setUp(self):
        self.plan = json.loads((ROOT/'deploy/ops/catalog-backend-activation-plan.json').read_bytes())
        self.plan.update(activation_approved=True, root_go_reference='root-test-only', root_proof_sha256='e'*64)
        self.mainref = {'object': {'sha': self.plan['target_main_sha']}}
        self.main = {'sha':self.plan['target_main_sha'], 'tree': {'sha':self.plan['expected_tree']}}
        self.feature = {'sha':self.plan['tested_feature_sha'], 'tree': {'sha':self.plan['expected_tree']}}
        self.run = {'id':self.plan['tested_ci_run'], 'head_sha':self.plan['tested_feature_sha'],
                    'status':'completed', 'conclusion':'success', 'path':'.github/workflows/ci.yml',
                    'event':'push', 'repository':{'full_name':self.plan['repository']}}
        self.jobs = [{'name':n,'status':'completed','conclusion':'success'} for n in ['test','blue-green-smoke']]
    def validate(self):
        return activation.validate_remote(self.plan,'backend',self.mainref,self.main,self.feature,self.run,self.jobs)
    def test_exact_tested_main_tree_is_required(self):
        self.assertTrue(self.validate()['main_ref_and_tested_tree_equal'])
    def test_prepared_plan_cannot_execute(self):
        prepared=json.loads((ROOT/'deploy/ops/catalog-backend-activation-plan.json').read_bytes())
        prepared.update(activation_approved=False,root_go_reference=None,root_proof_sha256=None)
        with self.assertRaisesRegex(ValueError,'activation_not_approved'):
            activation.validate_plan(prepared,'backend')
    def test_main_ref_lease_cannot_move(self):
        self.mainref['object']['sha']='a'*40
        with self.assertRaisesRegex(ValueError,'main_ref_moved'):self.validate()
    def test_main_tree_tamper(self):
        self.main['tree']['sha']='a'*40
        with self.assertRaisesRegex(ValueError,'main_tree_changed'):self.validate()
    def test_feature_tree_tamper(self):
        self.feature['tree']['sha']='a'*40
        with self.assertRaisesRegex(ValueError,'tested_tree_differs'):self.validate()
    def test_exact_ci_identity_and_all_success(self):
        for key,value in [('head_sha','a'*40),('conclusion','failure'),('status','in_progress'),('event','pull_request'),('path','different.yml')]:
            with self.subTest(key=key):
                original=self.run[key];self.run[key]=value
                with self.assertRaisesRegex(ValueError,'tested_ci_not_successful'):self.validate()
                self.run[key]=original
    def test_required_jobs_cannot_be_missing_duplicate_or_failed(self):
        for jobs in [self.jobs[:1],self.jobs+self.jobs[:1],[dict(self.jobs[0],conclusion='failure'),self.jobs[1]]]:
            with self.subTest(jobs=jobs):
                with self.assertRaisesRegex(ValueError,'required_test_job_not_successful'):
                    activation.validate_remote(self.plan,'backend',self.mainref,self.main,self.feature,self.run,jobs)
    def test_origin_cannot_use_public_gate_or_external_target(self):
        for origin in ['https://editor.zoj.kr','http://127.0.0.1:8090','http://10.10.10.118:8090.evil']:
            self.plan['maintenance_origin']=origin
            with self.assertRaisesRegex(ValueError,'wrong_maintenance_origin'):self.validate()
    def test_no_duplicate_ci_cancel_or_automatic_old_resume(self):
        for key in ['duplicate_main_ci_cancel','automatic_old_writer_restart']:
            self.plan[key]=True
            with self.assertRaises(ValueError):self.validate()
            self.plan[key]=False
    def test_handoff_requires_same_root_proof_and_target(self):
        handoff={'approved_phase':'handoff','mutations_approved':True,'release_approved':True,
                 'root_proof_sha256':self.plan['root_proof_sha256'],
                 'target_main_sha':self.plan['target_main_sha'],'target_backend_main_sha':self.plan['target_main_sha']}
        activation.validate_handoff_link(self.plan,handoff)
        for key,value in [('root_proof_sha256','d'*64),('target_main_sha','a'*40),('release_approved',False)]:
            altered=dict(handoff);altered[key]=value
            with self.assertRaises(ValueError):activation.validate_handoff_link(self.plan,altered)
    def test_workflow_uses_normal_exact_main_steps(self):
        source=(ROOT/'.github/workflows/catalog-backend-activation.yml').read_text()
        self.assertIn('group: editor-backend-production',source)
        self.assertIn('runs-on: [self-hosted, zoj-editor, editor-backend]',source)
        self.assertIn('environment: production',source)
        self.assertIn('EDITOR_DEPLOY_PUBLIC_ORIGIN: http://10.10.10.118:8090',source)
        self.assertIn('ref: ${{ steps.guard.outputs.target_main_sha }}',source)
        self.assertIn('working-directory: release',source)
        self.assertIn("bash deploy/deploy-main.sh backend '${{ steps.guard.outputs.target_main_sha }}'",source)
        for stage in ['stage','finish','rollback']:
            self.assertIn('configure-problems.py '+stage,source)
        self.assertNotIn('actions: write',source)
        self.assertNotIn('/cancel',source)
        self.assertLess(source.index('Verify exact Main'),source.index('Release only'))
        self.assertLess(source.index('Release only'),source.index('Consume an explicitly'))
        self.assertLess(source.index('Consume an explicitly'),source.index('Deploy the tested'))

if __name__=='__main__':unittest.main()
