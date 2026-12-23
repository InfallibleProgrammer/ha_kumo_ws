"""Local request signatures, compared with the ones pykumo makes."""

import pytest

from custom_components.ha_kumo_ws.pykumo2.local.signing import compute_token, decode_credentials

STATUS = b'{"c":{"indoorUnit":{"status":{}}}}'
HEAT = b'{"c":{"indoorUnit":{"status":{"mode":"heat"}}}}'


# Made-up credentials. The signatures come from PyKumoBase._token in dlarrick/pykumo e756fd2.
@pytest.mark.parametrize(
    ("password", "crypto_serial", "body", "signature"),
    [
        (
            "cGFzc3dvcmQ=",
            "0123456789abcdef01",
            STATUS,
            "fda918610c77fe305ce2879b40a5aa691656f7ce5883cd888c7f339c8f4acc7b",
        ),
        (
            "cGFzc3dvcmQ=",
            "0123456789abcdef01",
            HEAT,
            "7db2d7a3372f3f80f0003e781d40db9fde1fc8e0f256f7b5638d43481ac0e41c",
        ),
        (
            "yMnKy8zNzs/Q0dLT1NXW19jZ2tvc3d7f4OHi4+Tl5uc=",
            "fedcba98765432100f1e2d",
            STATUS,
            "f90e2151ee51d0a6bd6c4cc66c393c6fe50a5df9bdb07772e1b0a675bde0df71",
        ),
        (
            "cGFzc3dvcmQ=",
            "0123456789abcdef02",
            STATUS,
            "95a38c6d2f1b6d00f9b42e932966ce4c99ee1dd67f51ae77fe0c2357c911e50b",
        ),
    ],
)
def test_signature_matches_pykumo(
    password: str, crypto_serial: str, body: bytes, signature: str
) -> None:
    assert compute_token(*decode_credentials(password, crypto_serial), body) == signature


@pytest.mark.parametrize(
    ("password", "crypto_serial", "error"),
    [
        ("not base64!", "0123456789abcdef01", "invalid_password"),
        ("cGFzc3dvcmQ=", "not hex", "invalid_crypto_serial"),
        ("cGFzc3dvcmQ=", "0123456789abcdef", "crypto_serial_too_short"),
    ],
)
def test_unusable_credentials_are_refused(password: str, crypto_serial: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        decode_credentials(password, crypto_serial)
