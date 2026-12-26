"""A service-account key is parsed once per process (37.5 ms each on l3novo, 25 Dec 2026), not once per person."""
import json
import time

import auth  # noqa: F401 - importing auth installs the cache
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.oauth2 import service_account


def _key_file(tmp_path, name="k.json"):
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    p = tmp_path / name
    p.write_text(json.dumps({"type": "service_account", "client_email": "sa@p.iam.gserviceaccount.com",
                             "private_key": pem, "private_key_id": name, "token_uri": "https://oauth2.googleapis.com/token",
                             "client_id": "1"}))
    return str(p)


def test_people_share_one_parsed_key_and_a_new_key_is_parsed_again(tmp_path):
    path = _key_file(tmp_path)
    a = service_account.Credentials.from_service_account_file(path, scopes=["s"]).with_subject("a@x.example")
    t = time.perf_counter()
    b = service_account.Credentials.from_service_account_file(path, scopes=["s"]).with_subject("b@x.example")
    assert time.perf_counter() - t < 0.02                      # no RSA parse the second time
    assert a.signer is b.signer and a._subject != b._subject   # one key, two people
    other = service_account.Credentials.from_service_account_file(_key_file(tmp_path, "k2.json"), scopes=["s"])
    assert other.signer is not a.signer                         # a different (or rotated) key is its own signer
    assert a.sign_bytes(b"x") and other.sign_bytes(b"x")
