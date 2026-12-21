import pytest

from lab_adaption.worker_adaption import Worker

normalize = Worker._normalize_protocol_identifier


@pytest.mark.parametrize("listed", ["04 _washopt_0", "_washopt_0", "_washopt_0.prog", "washopt_0"])
def test_bluewasher_names_match_with_or_without_the_firmware_underscore(listed):
    # the BlueWasher firmware stores "washopt_0" as "_washopt_0.prog" and lists it as "04 _washopt_0"
    assert normalize(listed, "BlueWasher") == normalize("washopt_0", "BlueWasher")


def test_other_devices_keep_a_leading_underscore():
    assert normalize("protocols/_x.LHC", "Washer") == "_x"
