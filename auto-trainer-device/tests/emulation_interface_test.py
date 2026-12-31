import math

from autotrainer.device import MagnetDigitalInputs, emulation_interface


def test_emulated_headbar_switch_always_reads_open(monkeypatch):
    # random() == 0 would have closed both inputs
    monkeypatch.setattr(emulation_interface, "random", lambda: 0.0)
    iface = emulation_interface.EmulationInterface()
    iface._last_status_message = -math.inf  # the next read sends the status messages
    inputs = [message for message in iface.read() if isinstance(message, MagnetDigitalInputs)]
    assert len(inputs) == 1
    assert inputs[0].continuity_0 is False
