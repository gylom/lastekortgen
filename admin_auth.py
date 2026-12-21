"""App admin authentication is separate from the IIS Windows sign-in."""
import base64
import binascii
import getpass
import hashlib
import json
import secrets

from fastapi import Header, HTTPException
from settings import PRIVATE

FILE = PRIVATE / 'admin.json'


def derive(password, salt):
    return hashlib.pbkdf2_hmac('sha256', password, salt, 600_000)


def admin(encoded: str = Header('', alias='X-Lastekort-Admin')):
    if not FILE.is_file():
        raise HTTPException(503, 'Administrator må først opprettes på serveren.')
    try:
        if len(encoded) > 1024:
            raise ValueError()
        name, password = base64.b64decode(encoded, validate=True).split(b':', 1)
        if name == b'admin':
            stored = json.loads(FILE.read_text(encoding='utf-8'))
            actual = derive(password,bytes.fromhex(stored['salt']))
            if secrets.compare_digest(actual, bytes.fromhex(stored['hash'])):
                return
    except (ValueError, KeyError, binascii.Error):
        pass
    raise HTTPException(403, 'Feil brukernavn eller passord.')


def set_password(password):
    if not 14 <= len(password) <= 128:
        raise ValueError('Choose a password with 14 to 128 characters.')
    salt = secrets.token_bytes(16)
    record = {'salt':salt.hex(),'hash':derive(password.encode('utf-8'),salt).hex()}
    tmp = FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(record), encoding='utf-8')
    tmp.replace(FILE)


if __name__ == '__main__':
    first = getpass.getpass('New password for admin (14 to 128 characters): ')
    if first != getpass.getpass('Repeat password: '):
        raise SystemExit('Passwords differ. No changes were made.')
    set_password(first)
    print('Admin password saved locally.')
