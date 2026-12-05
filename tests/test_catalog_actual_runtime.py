"""Actual pinned tools and compiled artifacts; run in runtime-image CI."""
import os

import pytest

from app.judge_catalog import CATALOG_DIGEST, PROFILES
from app.sandbox import Sandbox
from test_sandbox import source

pytestmark=[pytest.mark.sandbox,pytest.mark.skipif(os.environ.get('RUN_SANDBOX_TESTS')!='1',reason='Build the pinned catalog runtime images first')]


def code_for(language):
    if language in {'c99','c11','c17'}:
        standard={'c99':'199901L','c11':'201112L','c17':'201710L'}[language]
        return '#include <stdio.h>\n#if __GNUC__ != 11 || __GNUC_MINOR__ != 1 || __STDC_VERSION__ != '+standard+'\n#error Unexpected compiler or standard\n#endif\nint main(void){puts("42");}\n'
    if language.startswith('cpp'):
        major,minor=(14,2) if language=='cpp23' else (11,1)
        standard={'cpp14':'201402L','cpp17':'201703L','cpp20':'202002L','cpp23':'202100L'}[language]
        return '#include <iostream>\n#if __GNUC__ != '+str(major)+' || __GNUC_MINOR__ != '+str(minor)+' || __cplusplus < '+standard+'\n#error Unexpected compiler or standard\n#endif\nint main(){std::cout<<42<<"\\n";}\n'
    if language.startswith('python') or language=='pypy3':
        version={'python311':(3,11,17),'python313':(3,13,1),'python314':(3,14,10),'pypy3':(3,10,14)}[language]
        return 'import sys\nassert sys.version_info[:3] == '+repr(version)+'\n'+('assert sys.pypy_version_info[:3] == (7,3,17)\n' if language=='pypy3' else '')+'print(42)\n'
    if language in {'java8','java17','java21','java25'}:
        version={'java8':'16.0.1','java17':'17.0.21.1','java21':'21.0.12.1','java25':'25.0.5.1'}[language]
        return 'public class Main{public static void main(String[] a){if(!System.getProperty("java.version").startsWith("'+version+'"))throw new AssertionError("JDK version");System.out.println(42);}}'
    if language.startswith('kotlin'):
        version,jdk=('1.9.10','1.8.0_472') if language=='kotlin' else ('2.4.21','21.0.12.1')
        return 'fun main(){check(KotlinVersion.CURRENT.toString()=="'+version+'");check(System.getProperty("java.version").startsWith("'+jdk+'"));println(42)}'
    if language in {'javascript','typescript'}:
        return 'if(process.versions.node!=="16.13.1")throw new Error("Node version");console.log(42);'
    if language=='csharp':
        return 'if(System.Environment.Version.ToString()!="6.0.1")throw new System.Exception("Runtime version");var limits=System.IO.File.ReadAllLines("/proc/self/limits");var row=System.Array.Find(limits,line=>line.StartsWith("Max open files"));var parts=row.Split((char[]?)null,System.StringSplitOptions.RemoveEmptyEntries);if(parts[3]!="128"||parts[4]!="128")throw new System.Exception("Runtime descriptor limit");System.Console.WriteLine(42);'
    if language=='go':
        return 'package main\nimport("fmt";"runtime")\nfunc main(){if runtime.Version()!="go1.25.1"{panic("Go version")};fmt.Println(42)}'
    if language=='rust2024':
        return 'fn main(){let r#gen: i64=42;println!("{}",r#gen);}'
    raise AssertionError(language)


@pytest.mark.parametrize('language',list(PROFILES))
def test_actual_catalog_version_and_artifact_survive_separate_runs(problem,language):
    engine=Sandbox()
    try:
        item=source(problem,PROFILES[language]['sourceName'],code_for(language),language)
        program=engine.compile(item,[])
        assert engine.compile(item,[]) is program
        assert program.runtime_profile_id==PROFILES[language]['profile_id']
        assert program.catalog_digest==CATALOG_DIGEST
        for _ in range(2):
            result=engine.run(program,cpu_ms=5000,memory_mb=1024)
            assert result['status']=='ok' and result['exit_code']==0,result
            assert result['output']==b'42\n'
            assert result['cpu_ms']>0 and result['memory_kb']>0
    finally:
        engine.close()
