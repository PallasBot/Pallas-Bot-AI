from unittest.mock import Mock

import pytest

from app import cli


@pytest.mark.parametrize(
    ("args", "target"),
    [(["restart", "media"], "media"), (["status"], "all"), (["purge-stale"], "all"), (["purge-stale", "fast"], "fast")],
)
def test_cli_dispatches_in_python(monkeypatch, args, target):
    run = Mock(return_value=1)
    monkeypatch.setattr(cli, "control", run)
    assert cli.main(args) == 1
    run.assert_called_once_with(args[0], target)
