def test_fails_on_purpose():
    """Throwaway check that CI reports a failing test (#282). Never merge."""
    assert False
