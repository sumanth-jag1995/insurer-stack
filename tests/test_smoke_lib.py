from pathlib import Path

import pytest

from scripts.smoke_lib import Checks, env_file_arg, read_env_key

ROOT = Path(__file__).resolve().parent.parent


def test_env_file_arg_defaults_to_repo_env_and_accepts_a_path(tmp_path):
    assert env_file_arg([]) == ROOT / ".env"
    other = tmp_path / "project.env"
    assert env_file_arg(["--env-file", str(other)]) == other


def test_read_env_key_names_the_key_and_never_a_value(tmp_path):
    env = tmp_path / ".env"
    env.write_bytes(b"\xef\xbb\xbfFIRST=dummy-one\nOTHER=dummy=two\n")
    assert read_env_key(env, "FIRST") == "dummy-one"
    assert read_env_key(env, "OTHER") == "dummy=two"
    with pytest.raises(SystemExit) as err:
        read_env_key(env, "ABSENT")
    assert "ABSENT" in str(err.value)
    assert "dummy" not in str(err.value)


def test_read_env_key_missing_file_exits_with_a_message(tmp_path):
    with pytest.raises(SystemExit) as err:
        read_env_key(tmp_path / "nope.env", "ABSENT")
    assert "nope.env" in str(err.value)


@pytest.mark.parametrize(("ok", "code"), [(True, 0), (False, 1)])
def test_checks_finish_exit_code_reflects_failures(capsys, ok, code):
    checks = Checks()
    checks.check("first", ok, "detail")
    checks.check("second", True)
    with pytest.raises(SystemExit) as err:
        checks.finish()
    assert err.value.code == code
    assert f"[{'PASS' if ok else 'FAIL'}] first - detail" in capsys.readouterr().out
