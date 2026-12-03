"""Local-only registration consent checks; no AWS writes or OAuth requests."""
import asyncio
import os
import unittest
from unittest.mock import patch

os.environ['DOCSTORE'] = 'memory'
os.environ['AWS_EC2_METADATA_DISABLED'] = 'true'
import main
from fastapi import HTTPException
from pydantic import ValidationError


class PrivacyConsentTests(unittest.TestCase):
    def setUp(self):
        self.saved_db = main.db
        self.addCleanup(setattr, main, 'db', self.saved_db)
        with patch.object(main.firestore._MemoryBackend, '_load'), patch.object(main.firestore._MemoryBackend, '_save'):
            main.db = main.firestore.Client(main.firestore._MemoryBackend())
        self.save_patch = patch.object(main.db._backend, '_save')
        self.save_patch.start()
        self.addCleanup(self.save_patch.stop)
        self.user = {'uid': 'privacy-test-' + main.uuid.uuid4().hex, 'email': 'test@example.test'}

    def accept(self, accepted=True, version=main.PRIVACY_POLICY_VERSION):
        return asyncio.run(main.accept_privacy_policy(
            main.PrivacyConsentRequest(accepted=accepted, version=version), self.user))

    def test_new_profile_requires_consent(self):
        with self.assertRaises(HTTPException) as error:
            main._ensure_user_doc(self.user)
        self.assertEqual(error.exception.status_code, 403)
        self.assertFalse(main.db.collection('users').document(self.user['uid']).get().exists)

    def test_decline_or_old_version_does_not_create_profile(self):
        for accepted, version in [(False, main.PRIVACY_POLICY_VERSION), (True, 'old')]:
            with self.assertRaises(HTTPException) as error:
                self.accept(accepted, version)
            self.assertEqual(error.exception.status_code, 400)
        self.assertFalse(main.db.collection('users').document(self.user['uid']).get().exists)

    def test_boolean_must_be_explicit(self):
        with self.assertRaises(ValidationError):
            main.PrivacyConsentRequest(accepted='true', version=main.PRIVACY_POLICY_VERSION)

    def test_consent_creates_profile_and_preserves_timestamp_on_retry(self):
        self.assertEqual(self.accept()['status'], 'success')
        profile = main._ensure_user_doc(self.user)
        self.assertEqual(profile['privacy_policy_version'], main.PRIVACY_POLICY_VERSION)
        self.assertIsNotNone(profile['privacy_accepted_at'])
        self.accept()
        self.assertEqual(main._ensure_user_doc(self.user)['privacy_accepted_at'], profile['privacy_accepted_at'])

    def test_existing_profile_gets_consent_without_losing_data(self):
        main.db.collection('users').document(self.user['uid']).set({'nickname': '原本的暱稱'})
        self.accept()
        profile = main._ensure_user_doc(self.user)
        self.assertEqual(profile['nickname'], '原本的暱稱')
        self.assertEqual(profile['privacy_policy_version'], main.PRIVACY_POLICY_VERSION)

    def test_storage_failure_does_not_complete_registration(self):
        with patch.object(main, 'db') as database:
            database.collection.side_effect = RuntimeError('storage unavailable')
            with self.assertRaises(HTTPException) as error:
                self.accept()
        self.assertEqual(error.exception.status_code, 503)

    def test_identity_is_required(self):
        for header in [None, 'Bearer invalid-token']:
            with self.assertRaises(HTTPException) as error:
                main.verify_token(header)
            self.assertEqual(error.exception.status_code, 401)


if __name__ == '__main__':
    unittest.main()
