from app.core.security import create_access_token, decode_access_token, hash_password, verify_password


def test_password_and_jwt_roundtrip():
    hashed = hash_password("secret")
    assert verify_password("secret", hashed)
    assert not verify_password("wrong", hashed)
    assert decode_access_token(create_access_token("42"))["sub"] == "42"
