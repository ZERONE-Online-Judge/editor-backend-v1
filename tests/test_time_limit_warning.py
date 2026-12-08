import copy
import threading

import pytest

from app.time_limit_warning import annotate, effective_time_limit_ms
from app import judge_bridge
from test_judge_bridge import fixture_data, record


@pytest.mark.parametrize('cpu,warning', [(849, False), (850, True), (1000, True), (1004, True)])
def test_warning_is_informational_at_150ms_and_keeps_original_case(cpu, warning):
    case = {'testset': 'tests', 'index': 1, 'verdict': 'AC', 'cpu_ms': cpu, 'score': 100}
    before = copy.deepcopy(case)
    value = annotate(case, 1000)
    assert case == before and value['verdict'] == 'AC' and value['score'] == 100
    assert ('time_limit_warning' in value) is warning
    if warning:
        assert value['time_limit_warning'] == {'code': 'near_time_limit', 'time_limit_ms': 1000,
            'cpu_ms': cpu, 'remaining_ms': 1000-cpu, 'threshold_ms': 150}


@pytest.mark.parametrize('verdict,cpu', [('TLE', 999), ('WA', 900), ('AC', None), ('AC', float('nan')), ('AC', True)])
def test_missing_measurements_and_other_verdicts_do_not_warn(verdict, cpu):
    assert 'time_limit_warning' not in annotate({'verdict': verdict, 'cpu_ms': cpu}, 1000)


def test_effective_limit_uses_language_correction_explicit_override_and_disable():
    doc = {'info': {'time_limit_ms': 1000, 'memory_limit_mb': 128}, 'language_resource_limits': {}}
    assert effective_time_limit_ms(doc, 'java8') == 3000
    doc['language_resource_limits'] = {'java8': {'disable_auto_adjustment': True}}
    assert effective_time_limit_ms(doc, 'java8') == 1000
    doc['language_resource_limits']['java8']['time_limit_ms'] = 700
    assert effective_time_limit_ms(doc, 'java8') == 700
    doc['language_resource_limits']['java8']['time_limit_ms'] = 50
    assert effective_time_limit_ms(doc, 'java8') == 100


def test_near_limit_AC_verification_still_passes_and_retains_warning(problem, tmp_path, monkeypatch):
    p = fixture_data(problem, tmp_path)
    p.doc['info']['time_limit_ms'] = 1000
    response = record()
    for case in response['result']['testcase_results']:
        case['runtime_ms'] = 900
    monkeypatch.setattr(judge_bridge, 'remote', lambda *a, **k: copy.deepcopy(response))
    result = judge_bridge.verify_solution(p, object(), 'main.cpp', threading.Event())
    assert result['matched'] and result['complete'] and result['expectations_complete']
    assert len(result['warnings']) == len(result['cases']) == 3
    assert all(c['verdict'] == 'AC' and c['time_limit_warning']['remaining_ms'] == 100 for c in result['cases'])
    assert p.doc['info']['time_limit_ms'] == 1000


def warning_fixture(tag='TL', count=50):
    doc={'testsets':{'tests':{'groups':{}}}}
    source={'tag':tag}
    selected={'tests':[{'index':i,'group':''} for i in range(1,count+1)]}
    cases=[{'testset':'tests','index':i,'verdict':'AC','cpu_ms':1} for i in range(1,count+1)]
    return doc,source,selected,cases


def cpu_timeout(case, cpu=1020, *, origin='cpu'):
    case.update(verdict='TLE',cpu_ms=cpu,timing_evidence={'timeout_origin':origin,'cpu_runtime_ms':cpu,'cpu_limit_ms':1000})


def test_all_boundary_tle_warns_but_one_native_robust_timeout_suppresses():
    from app.time_limit_warning import verification_warnings
    doc,source,selected,cases=warning_fixture()
    cpu_timeout(cases[0]);cpu_timeout(cases[1])
    warnings=verification_warnings(doc,source,selected,cases)
    assert {w['code'] for w in warnings}=={'boundary_tle','low_verdict_coverage'}
    assert next(w for w in warnings if w['code']=='low_verdict_coverage')['coverage_percent']==4
    cpu_timeout(cases[1],1100)
    assert {w['code'] for w in verification_warnings(doc,source,selected,cases)}=={'low_verdict_coverage'}


def test_unknown_wall_and_mismatched_confirmation_never_claim_boundary():
    from app.time_limit_warning import timeout_classification
    case={};cpu_timeout(case,1020,origin='wall')
    assert timeout_classification(case)=='unknown'
    cpu_timeout(case)
    case['timing_evidence'].update(initial_attempt={'guest_cpu':1,'isolate_box_id':101},
        confirmation_affinity='same_guest_cpu',confirmation_attempt={'guest_cpu':2,'isolate_box_id':101,
        'status':'time_limit_exceeded','timeout_origin':'cpu','cpu_runtime_ms':1020,'cpu_limit_ms':1000})
    assert timeout_classification(case)=='unknown'
    case['timing_evidence']['confirmation_attempt']['guest_cpu']=1
    assert timeout_classification(case)=='boundary'


def test_coverage_uses_all_executed_cases_and_exact_ten_percent_does_not_warn():
    from app.time_limit_warning import verification_warnings
    doc,source,selected,cases=warning_fixture('WA')
    cases[0]['verdict']='WA'
    warning=verification_warnings(doc,source,selected,cases)[0]
    assert warning['detected_case_count']==1 and warning['observed_case_count']==warning['selected_case_count']==50
    assert warning['coverage_percent']==2
    for case in cases[:5]:case['verdict']='WA'
    assert verification_warnings(doc,source,selected,cases)==[]


def test_partial_unexecuted_and_compile_index_zero_never_finalize_aggregate_warnings():
    from app.time_limit_warning import verification_warnings
    doc,source,selected,cases=warning_fixture()
    cpu_timeout(cases[0])
    assert verification_warnings(doc,source,selected,cases[:2])==[]
    assert verification_warnings(doc,source,selected,[{'testset':'tests','index':0,'verdict':'CE'}])==[]
    doc,source,selected,cases=warning_fixture('MA')
    cases[0]=annotate(cases[0]|{'cpu_ms':900},1000)
    assert verification_warnings(doc,source,selected,cases[:2])==[]
    assert verification_warnings(doc,source,selected,cases)[0]['code']=='near_time_limit'


def test_expected_tle_accepted_cases_do_not_get_ac_time_warning():
    case={'testset':'tests','index':1,'verdict':'AC','cpu_ms':990}
    assert 'time_limit_warning' not in annotate(case,1000,expected_ac=False)


def test_scope_incomplete_cannot_finalize_even_if_all_selected_rows_exist():
    from app.time_limit_warning import verification_warnings
    doc,source,selected,cases=warning_fixture()
    cpu_timeout(cases[0])
    assert verification_warnings(doc,source,selected,cases,complete=False)==[]


def test_group_override_detected_union_uses_whole_solution_denominator():
    from app.time_limit_warning import verification_warnings
    doc,source,selected,cases=warning_fixture('MA')
    selected['tests'][0]['group']='wrong'
    source['group_tags']={'tests':{'wrong':'WA'}}
    cases[0]['verdict']='WA'
    warning=verification_warnings(doc,source,selected,cases)[0]
    assert warning['code']=='low_verdict_coverage' and warning['coverage_percent']==2
    assert warning['detected_case_count']==1 and warning['observed_case_count']==50


def test_zero_wrong_detections_is_truthfully_zero_percent_without_changing_verdicts():
    from app.time_limit_warning import verification_warnings
    doc,source,selected,cases=warning_fixture('WA')
    warnings=verification_warnings(doc,source,selected,cases)
    assert warnings[0]['coverage_percent']==0 and warnings[0]['detected_case_count']==0
    assert all(case['verdict']=='AC' for case in cases)
