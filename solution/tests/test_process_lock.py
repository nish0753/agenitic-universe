from solution.runtime.process_lock import ProcessLocked, process_lock


def test_process_lock_excludes_second_process(tmp_path):
    lock_path = tmp_path / "dispatcher.lock"

    with process_lock(lock_path):
        try:
            with process_lock(lock_path):
                raise AssertionError("second lock unexpectedly acquired")
        except ProcessLocked:
            pass


def test_process_lock_releases_after_context(tmp_path):
    lock_path = tmp_path / "dispatcher.lock"

    with process_lock(lock_path):
        pass
    with process_lock(lock_path):
        pass
