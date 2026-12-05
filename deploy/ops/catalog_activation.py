"""Verify one reviewed Editor release before using the normal coordinator."""
import argparse
import json
import os
from pathlib import Path
import re
import urllib.request

HEX40 = re.compile(r'[a-f0-9]{40}')
HEX64 = re.compile(r'[a-f0-9]{64}')
ORIGIN = 'http://10.10.10.118:8090'
REPOS = {'backend': 'ZERONE-Online-Judge/editor-backend-v1',
         'frontend': 'ZERONE-Online-Judge/editor-frontend-v1'}
EXPECTED_JOBS = {'backend': {'test', 'blue-green-smoke'}, 'frontend': {'build'}}


def require(value, code):
    if not value:
        raise ValueError(code)


def validate_plan(plan, component):
    require(plan.get('schema') == 'zoj-editor-catalog-activation/v1', 'unknown_activation_plan')
    require(plan.get('component') == component, 'wrong_component')
    require(plan.get('activation_approved') is True and bool(plan.get('root_go_reference')),
            'activation_not_approved')
    require(isinstance(plan.get('root_proof_sha256'), str)
            and HEX64.fullmatch(plan['root_proof_sha256']), 'invalid_root_proof')
    for key in ['target_main_sha', 'tested_feature_sha', 'expected_tree']:
        require(isinstance(plan.get(key), str) and HEX40.fullmatch(plan[key]), 'invalid_commit_identity')
    require(type(plan.get('tested_ci_run')) is int and plan['tested_ci_run'] > 0, 'invalid_tested_run')
    require(plan.get('repository') == REPOS[component], 'wrong_repository')
    require(plan.get('maintenance_origin') == ORIGIN, 'wrong_maintenance_origin')
    require(plan.get('automatic_old_writer_restart') is False, 'automatic_old_resume_forbidden')
    if component == 'backend':
        require(plan.get('release_owned_hold') is True, 'owned_hold_release_required')
        require(plan.get('duplicate_main_ci_run') == 47508014274
                and plan.get('duplicate_main_ci_cancel') is False, 'duplicate_ci_must_remain_untouched')
        require(plan.get('failed_main_deploy_job') == 145652762793, 'wrong_historical_deploy_job')
    else:
        require(plan.get('release_owned_hold') is False, 'frontend_must_not_release_hold')


def validate_remote(plan, component, main_ref, main_commit, feature_commit, run, jobs):
    validate_plan(plan, component)
    require(main_ref.get('object', {}).get('sha') == plan['target_main_sha'], 'main_ref_moved')
    require(main_commit.get('sha') == plan['target_main_sha']
            and main_commit.get('tree', {}).get('sha') == plan['expected_tree'], 'main_tree_changed')
    require(feature_commit.get('sha') == plan['tested_feature_sha']
            and feature_commit.get('tree', {}).get('sha') == plan['expected_tree'], 'tested_tree_differs')
    require(run.get('id') == plan['tested_ci_run'] and run.get('head_sha') == plan['tested_feature_sha']
            and run.get('status') == 'completed' and run.get('conclusion') == 'success'
            and run.get('path') == '.github/workflows/ci.yml'
            and run.get('event') in {'push', 'workflow_dispatch'}
            and run.get('repository', {}).get('full_name') == REPOS[component], 'tested_ci_not_successful')
    for name in EXPECTED_JOBS[component]:
        matches = [row for row in jobs if row.get('name') == name]
        require(len(matches) == 1 and matches[0].get('status') == 'completed'
                and matches[0].get('conclusion') == 'success', 'required_test_job_not_successful')
    return {'passed': True, 'component': component, 'target_main_sha': plan['target_main_sha'],
            'tested_feature_sha': plan['tested_feature_sha'], 'expected_tree': plan['expected_tree'],
            'tested_ci_run': plan['tested_ci_run'], 'root_proof_sha256': plan['root_proof_sha256'],
            'maintenance_origin': ORIGIN, 'main_ref_and_tested_tree_equal': True,
            'cancelled_ci': False, 'application_or_database_mutation': False}


def validate_handoff_link(plan, handoff):
    require(handoff.get('approved_phase') == 'handoff'
            and handoff.get('mutations_approved') is True
            and handoff.get('release_approved') is True, 'handoff_not_approved')
    require(handoff.get('root_proof_sha256') == plan['root_proof_sha256']
            and handoff.get('target_main_sha') == plan['target_main_sha']
            and handoff.get('target_backend_main_sha') == plan['target_main_sha'],
            'handoff_activation_proof_differs')


def read_api(repository, suffix):
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'zoj-catalog-activation'}
    if os.environ.get('GH_TOKEN'):
        headers['Authorization'] = 'Bearer ' + os.environ['GH_TOKEN']
    request = urllib.request.Request('https://api.github.com/repos/' + repository + suffix,
                                     headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=30) as response:
        raw = response.read(4 * 1024**2 + 1)
    require(len(raw) <= 4 * 1024**2, 'oversized_github_response')
    return json.loads(raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', required=True, type=Path)
    parser.add_argument('--component', required=True, choices=REPOS)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--handoff-plan', type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    plan = json.loads(args.plan.read_bytes())
    validate_plan(plan, args.component)
    if args.component == 'backend':
        require(args.handoff_plan is not None, 'handoff_plan_required')
        validate_handoff_link(plan, json.loads(args.handoff_plan.read_bytes()))
    repo = REPOS[args.component]
    report = validate_remote(plan, args.component,
        read_api(repo, '/git/ref/heads/main'),
        read_api(repo, '/git/commits/' + plan['target_main_sha']),
        read_api(repo, '/git/commits/' + plan['tested_feature_sha']),
        read_api(repo, '/actions/runs/' + str(plan['tested_ci_run'])),
        read_api(repo, '/actions/runs/' + str(plan['tested_ci_run']) + '/jobs?per_page=100')['jobs'])
    args.output.write_text(json.dumps(report, sort_keys=True) + '\n')
    args.output.chmod(0o600)
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf8') as target:
        target.write('target_main_sha=' + plan['target_main_sha'] + '\n')
        target.write('expected_tree=' + plan['expected_tree'] + '\n')
    print('Exact Main/tree and all required tested feature jobs verified; no deployment started.')


if __name__ == '__main__':
    main()
