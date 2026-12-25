from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest
from app import parallel
from app.config import get_settings
from app.pipeline import Pipeline
from test_tool_batch_transport import setup


def test_process_budget_cancels_waiters_and_returns_every_reservation(monkeypatch):
    monkeypatch.setattr(parallel,'MEMORY_BUDGET_BYTES',1024)
    blocked=threading.Event();cancelled=threading.Event();entered=threading.Event()
    def check():
        blocked.set()
        if cancelled.is_set():raise RuntimeError('cancelled before input read')
    def waiter():
        with parallel.memory_budget(512,check):entered.set()
    with parallel.memory_budget(1024,lambda:None):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(waiter)
            assert blocked.wait(2)
            cancelled.set()
            with pytest.raises(RuntimeError,match='before input read'):future.result(timeout=2)
        assert parallel.transfer_budget.used==1024
    assert not entered.is_set() and parallel.transfer_budget.used==0
    with pytest.raises(ValueError):
        with parallel.memory_budget(512,lambda:None):raise ValueError('execution failed')
    assert parallel.transfer_budget.used==0


def test_oversized_single_estimate_runs_exclusively_without_changing_original_caps(monkeypatch):
    monkeypatch.setattr(parallel,'MEMORY_BUDGET_BYTES',1024)
    waiting=threading.Event();entered=threading.Event()
    def other():
        with parallel.memory_budget(1,lambda:waiting.set()):entered.set()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with parallel.memory_budget(4096,lambda:None):
            assert parallel.transfer_budget.used==1024
            future=pool.submit(other)
            assert waiting.wait(2) and not entered.is_set()
        future.result(timeout=2)
    assert entered.is_set() and parallel.transfer_budget.used==0


def test_twelve_large_input_callers_are_limited_before_any_file_read(setup,monkeypatch):
    sandbox,_=setup
    entered=threading.Event();release=threading.Event();lock=threading.Lock()
    active=0;maximum=0;count=0
    folders=[]
    for _ in range(12):
        folder=sandbox.new_folder()
        with (folder/'large.bin').open('wb') as output:output.truncate(512*1024**2)
        folders.append(folder)
    def execute(folder,*args,**kwargs):
        nonlocal active,maximum,count
        with lock:
            active+=1;maximum=max(maximum,active);count+=1
            if active==2:entered.set()
        try:
            assert release.wait(5)
            return folder.name
        finally:
            with lock:active-=1
    monkeypatch.setattr(sandbox,'_execute',execute)
    with ThreadPoolExecutor(max_workers=12) as pool:
        futures=[pool.submit(sandbox.execute,folder,['generator'],output_bytes=1024,tool_kind='generator') for folder in folders]
        try:
            assert entered.wait(5)
            with lock:assert active==count==2
            assert parallel.transfer_budget.used==2*parallel.memory_required(512*1024**2,1024,32*1024**2)
        finally:release.set()
        assert len([future.result(timeout=5) for future in futures])==12
    assert maximum==2 and parallel.transfer_budget.used==0


def test_preparation_only_uses_twelve_for_known_small_or_bounded_generated_cases(monkeypatch):
    p=Pipeline.__new__(Pipeline)
    p.parallelism=4;p.preparation_parallelism=12
    sizes={'small':1,'large':65*1024**2}
    def blob_path(sha):
        if sha=='missing':raise FileNotFoundError()
        return SimpleNamespace(stat=lambda:SimpleNamespace(st_size=sizes[sha]))
    monkeypatch.setattr('app.pipeline.blob_path',blob_path)
    assert p.preparation_workers([{'input_sha':'small','answer_sha':'small'}])==12
    assert p.preparation_workers([{'input_sha':'large'}])==4
    assert p.preparation_workers([{'input_sha':'missing'}])==4
    assert p.preparation_workers([{'input_sha':None,'answer_sha':None}])==12
    assert p.parallelism==4
    assert get_settings().execution_concurrency==4 and get_settings().judge_concurrency==3
