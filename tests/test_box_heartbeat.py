"""Lesson 85: nothing off the box noticed it was gone for two days. box_heartbeat.decide tells once when the box has
been down DOWN_AFTER_MIN, once when it is back, and never on every check in between."""
import importlib.util
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("box_heartbeat", os.path.join(ROOT, "scripts", "box_heartbeat.py"))
hb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hb)


def test_down_is_told_once_after_the_wait_and_back_once():
    s, said = hb.decide({}, True, 0, 900)
    assert said is None
    s, said = hb.decide(s, False, 60, 900)
    assert said is None                                   # a blip is not an outage
    s, said = hb.decide(s, False, 1000, 900)
    assert said and "has not answered for 16 min" in said
    s, said = hb.decide(s, False, 1300, 900)
    assert said is None                                   # told once, not every five minutes
    s, said = hb.decide(s, True, 2000, 900)
    assert said and "answers again" in said
    s, said = hb.decide(s, True, 2300, 900)
    assert said is None


def test_a_short_outage_says_nothing_at_all():
    s, _ = hb.decide({}, False, 0, 900)
    s, said = hb.decide(s, True, 300, 900)
    assert said is None


def test_a_tcp_check_reads_a_listening_port_as_up_and_a_closed_one_as_down():
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    assert hb.check(f"tcp://127.0.0.1:{port}", timeout=2)
    srv.close()
    assert not hb.check(f"tcp://127.0.0.1:{port}", timeout=2)
