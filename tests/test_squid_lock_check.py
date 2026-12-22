from types import SimpleNamespace

import pytest

from lab_adaption.worker_adaption import Worker


def worker_with_lock_owner(get_owner) -> Worker:
    client = SimpleNamespace(StageController=SimpleNamespace(LockOwner=SimpleNamespace(get=get_owner)))
    worker = object.__new__(Worker)
    worker.get_client = lambda device_name: client
    return worker


@pytest.mark.parametrize("owner", ["noone", "sila_server"])
def test_no_problem_unless_another_client_holds_the_lock(owner):
    assert worker_with_lock_owner(lambda: owner)._check_squid_lock("Squid1") == ""


def test_lock_of_another_client_is_reported():
    assert "Squid1 is locked" in worker_with_lock_owner(lambda: "other")._check_squid_lock("Squid1")


def test_failed_lock_query_is_reported():
    def fail():
        raise ConnectionError("microscope unreachable")

    assert "microscope unreachable" in worker_with_lock_owner(fail)._check_squid_lock("Squid1")
