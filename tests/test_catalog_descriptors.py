"""Our descriptor decoder must preserve the identities our encoder can express.

This is an internal roundtrip assertion, not proof that Polygon accepts every
type string or executes the same compiler version as ZOJ.
"""
import pytest
from app.judge_catalog import ACTIVE_LANGUAGES, PROFILES
from app.packages import SOURCE_TYPES, guess_language


@pytest.mark.parametrize('language',[value for value in ACTIVE_LANGUAGES
                                  if value not in {'python313','python314','kotlin24'}])
def test_distinct_descriptor_types_decode_without_changing_the_source_identity(language):
    assert guess_language(PROFILES[language]['sourceName'],SOURCE_TYPES[language])==language


def test_external_family_descriptors_do_not_claim_distinct_versions():
    assert SOURCE_TYPES['python311']==SOURCE_TYPES['python313']==SOURCE_TYPES['python314']
    assert SOURCE_TYPES['kotlin']==SOURCE_TYPES['kotlin24']
