import hashlib


def body_bytes(data):
    return {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
