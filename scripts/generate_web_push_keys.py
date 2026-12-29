"""Generate a persistent VAPID key pair locally. Never commit the private key."""
import base64
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

def encode(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")

if __name__ == "__main__":
    private = ec.generate_private_key(ec.SECP256R1())
    print("PUSH_VAPID_PUBLIC_KEY=" + encode(private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)))
    print("PUSH_VAPID_PRIVATE_KEY=" + encode(private.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())))
