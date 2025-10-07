import pytest
from app import gen_password_from_username, is_persian, detect_lang
from types import SimpleNamespace

def test_password_structure():
    username = 'alice'
    pwd = gen_password_from_username(username)
    assert pwd[:-4].lower() == username.lower()
    assert pwd[-4:].isdigit()
    assert any(c.isupper() for c in pwd[:-4])

def test_is_persian():
    assert is_persian('سلام') is True
    assert is_persian('hello') is False

def test_detect_lang_prefers_fa():
    fake_update = SimpleNamespace(effective_user=SimpleNamespace(language_code='fa'), effective_message=SimpleNamespace(text='hello'))
    assert detect_lang(fake_update) == 'fa'
