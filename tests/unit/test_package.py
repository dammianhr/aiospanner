import aiospanner


def test_version_is_exposed() -> None:
    assert aiospanner.__version__
