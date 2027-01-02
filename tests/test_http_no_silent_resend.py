"""F-tamper (VM, 29 Nov 2026): httplib2 re-sent a write whose reply was lost, so one messages.insert landed twice."""
import http.client

import pytest

import auth


class Conn:
    def __init__(self):
        self.sent, self.sock = 0, object()

    def connect(self):
        self.sock = object()

    def close(self):
        self.sock = None

    def request(self, *a, **k):
        self.sent += 1

    def getresponse(self):
        if self.sent == 1:
            raise http.client.RemoteDisconnected("closed")
        raise AssertionError("re-sent")


def test_a_write_is_never_resent_by_httplib2():
    conn = Conn()
    with pytest.raises(ConnectionResetError):
        auth._http()._conn_request(conn, "/upload", "POST", b"x", {})
    assert conn.sent == 1
    assert "getresponse" not in vars(conn) or vars(conn)["getresponse"].__name__ != "once"


def test_a_read_keeps_httplib2s_stale_connection_resend():
    conn = Conn()
    with pytest.raises(AssertionError, match="re-sent"):
        auth._http()._conn_request(conn, "/files", "GET", None, {})
    assert conn.sent == 2
