"""Database sessions with a 40-character cryptographic key.

Django's default key is 32 characters from a secure generator. Forty
characters from the same generator is 206 bits, which is the longest key
the session table stores.
"""

import secrets
import string

from django.contrib.sessions.backends.db import SessionStore as DatabaseSessionStore

_KEY_ALPHABET = string.ascii_lowercase + string.digits


class SessionStore(DatabaseSessionStore):
    def _get_new_session_key(self):
        while True:
            session_key = "".join(secrets.choice(_KEY_ALPHABET) for _ in range(40))
            if not self.exists(session_key):
                return session_key
