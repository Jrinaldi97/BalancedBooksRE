"""The same local checks protect both native and standalone clients."""

import os

import pytest

from app.portfolio.private_files import private_text


@pytest.mark.skipif(os.name != "posix", reason="Local POSIX credentials")
@pytest.mark.parametrize("tighten", [False, True])
def test_owner_only_files_with_another_name_are_not_private(tmp_path, tighten):
    target = tmp_path / "private"
    target.write_text("original")
    target.chmod(0o600)
    path = tmp_path / "linked"
    path.hardlink_to(target)
    for candidate in (path, target):
        with pytest.raises(ValueError, match="single link"):
            private_text(candidate, tighten=tighten)
    path.unlink()
    assert private_text(target, tighten=tighten) == "original"
