"""Database sessions with a 40-character cryptographic key.

Django's default key is 32 characters from a secure generator. Forty
characters from the same generator is 206 bits, which is the longest key
the session table stores.
"""

import secrets

from django.contrib.sessions.backends.db import SessionStore as DatabaseSessionStore


class SessionStore(DatabaseSessionStore):
    def _get_new_session_key(self):
        # 30 bytes is 40 characters and 240 bits. Mixed case stays distinct
        # because the session key column uses a binary collation.
        while True:
            session_key = secrets.token_urlsafe(30)
            if len(session_key) == 40 and not self.exists(session_key):
                return session_key
