from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from exegesis_textual.services import credentials
from exegesis_textual.services import projects
from exegesis_textual.services.project_security import PROJECT_KEYRING_SERVICE
from exegesis_textual.workflow.mistral_chat import MistralChatBackend


class ProviderKeychainItemTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("exegesis_textual.services.projects.first_run_test_profile", return_value=None))
        self.enterContext(patch.object(credentials.Path, "home", return_value=self.home))
        self.enterContext(patch.object(credentials.sys, "platform", "darwin"))
        self.enterContext(patch.object(credentials.KeyringCredentialStore, "_keyring", return_value=self))
        self.enterContext(patch.object(credentials, "_write_macos_provider_item", side_effect=self.write_bundle))
        self.store = credentials.ProviderKeyringCredentialStore()
        self.keys = {}
        self.reads = []
        self.writes = []
        self.denied = None
        self.write_fails = False
        self.bundle = (credentials.KEYRING_SERVICE, credentials.PROVIDER_BUNDLE_ACCOUNT)

    def get_password(self, service, account):
        item = (service, account)
        self.reads.append(item)
        if item == self.denied:
            raise PermissionError("Private Keychain error")
        return self.keys.get(item)

    def delete_password(self, service, account):
        del self.keys[service, account]

    def write_bundle(self, service, value, *, exists):
        self.assertEqual(service, self.bundle[0])
        self.assertEqual(exists, self.bundle in self.keys)
        self.writes.append(exists)
        if self.write_fails:
            raise OSError("Private Keychain error")
        self.keys[self.bundle] = value

    async def test_refresh_reads_one_item_and_only_caches_presence(self):
        self.keys[self.bundle] = json.dumps({"mistral": "first", "openai": "second"})
        backend = MistralChatBackend(self.store)
        await backend.refresh_credentials()
        self.assertTrue(backend.has_api_key("mistral"))
        self.assertTrue(backend.has_api_key("openai"))
        self.assertFalse(backend.has_api_key("claude"))
        self.assertEqual(self.reads, [self.bundle])
        self.assertTrue(all(type(value) is bool for value in backend._credential_presence.values()))

    def test_import_is_one_time_and_keeps_legacy_entries_for_rollback(self):
        legacy = {(self.bundle[0], "claude"): "legacy", (self.bundle[0], "openai"): "another"}
        self.keys.update(legacy)
        self.assertTrue(self.store.presence()["claude"])
        self.assertEqual(self.writes, [False])
        self.assertEqual({item: self.keys[item] for item in legacy}, legacy)
        self.reads.clear()
        self.assertTrue(credentials.ProviderKeyringCredentialStore().presence()["openai"])
        self.assertEqual(self.reads, [self.bundle])

    def test_update_and_clear_keep_other_keys_and_do_not_resurrect_old_values(self):
        self.keys[self.bundle] = json.dumps({"claude": "old", "openai": "keep"})
        self.keys[self.bundle[0], "claude"] = "legacy"
        self.store.set_secret("claude", "new")
        self.assertEqual(json.loads(self.keys[self.bundle]), {"claude": "new", "openai": "keep"})
        self.store.delete_secret("claude")
        self.assertEqual(json.loads(self.keys[self.bundle]), {"openai": "keep"})
        self.assertNotIn((self.bundle[0], "claude"), self.keys)
        self.store.delete_secret("openai")
        self.assertEqual(self.keys[self.bundle], "{}")
        self.assertEqual(self.writes, [True, True, True])

    def test_denial_and_bad_bundle_do_not_fall_back_to_old_items(self):
        self.keys[self.bundle] = '{"claude": true}'
        with self.assertRaisesRegex(credentials.CredentialStoreError, "could not be read"):
            self.store.presence()
        self.denied = self.bundle
        with self.assertRaisesRegex(credentials.CredentialStoreError, "unavailable"):
            self.store.presence()
        self.assertEqual(self.reads, [self.bundle, self.bundle])
        self.assertEqual(self.writes, [])

    def test_partial_legacy_access_and_failed_write_preserve_old_items(self):
        self.keys[self.bundle[0], "mistral"] = "legacy"
        self.denied = (self.bundle[0], "claude")
        with self.assertRaises(credentials.CredentialStoreError):
            self.store.presence()
        self.assertEqual(self.writes, [])
        self.denied = None
        self.write_fails = True
        with self.assertRaises(credentials.CredentialStoreError):
            self.store.presence()
        self.assertEqual(self.keys, {(self.bundle[0], "mistral"): "legacy"})

    def test_empty_first_run_does_not_create_item_and_project_store_stays_separate(self):
        self.assertFalse(any(self.store.presence().values()))
        self.assertEqual(self.writes, [])
        project_item = (PROJECT_KEYRING_SERVICE, "project-id")
        self.keys[project_item] = "project-password"
        project_store = credentials.KeyringCredentialStore(PROJECT_KEYRING_SERVICE)
        self.assertEqual(project_store.get_secret("project-id"), "project-password")
        self.assertEqual(self.reads[-1], project_item)

    def test_packaged_preview_profile_never_reads_or_changes_normal_provider_bundle(self):
        profile = "7" * 32
        preview_bundle = (f"{self.bundle[0]}.developer-preview.{profile}", self.bundle[1])
        normal = json.dumps({"claude": "normal"})
        self.keys[self.bundle] = normal
        with patch.dict(os.environ, {projects.RELEASE_MODE_ENV: "1", projects.DEVELOPER_PREVIEW_PROFILE_ENV: profile}), \
                patch.object(self, "bundle", preview_bundle):
            store = credentials.ProviderKeyringCredentialStore()
            self.assertFalse(store.presence()["claude"])
            store.set_secret("claude", "disposable")
            self.assertTrue(credentials.ProviderKeyringCredentialStore().presence()["claude"])
            store.delete_secret("claude")
            self.assertFalse(store.presence()["claude"])
            self.assertEqual(projects.textual_settings_path().parent.name, profile)
            self.assertEqual(projects.textual_projects_dir().parent.name, profile)
            self.assertEqual(credentials.KeyringCredentialStore(PROJECT_KEYRING_SERVICE)._service, PROJECT_KEYRING_SERVICE)
        self.assertNotIn(self.bundle, self.reads)
        self.assertEqual(self.keys[self.bundle], normal)

    def test_invalid_preview_profile_fails_closed(self):
        with patch.dict(os.environ, {projects.RELEASE_MODE_ENV: "1", projects.DEVELOPER_PREVIEW_PROFILE_ENV: "../normal"}):
            with self.assertRaisesRegex(ValueError, "Invalid macOS Developer preview profile"):
                credentials.ProviderKeyringCredentialStore()
        self.assertEqual(self.reads, [])


class ProviderCredentialStoreSelectionTests(unittest.TestCase):
    def test_macos_construction_selects_the_bundled_keychain_store(self):
        with patch("exegesis_textual.services.projects.first_run_test_profile", return_value=None), \
                patch.object(credentials.sys, "platform", "darwin"):
            store = credentials.ProviderKeyringCredentialStore()
        self.assertIs(type(store), credentials.MacOSBundledProviderCredentialStore)
        self.assertIsInstance(store, credentials.ProviderKeyringCredentialStore)

    def test_other_platforms_read_one_keyring_item_per_provider(self):
        secrets = {(credentials.KEYRING_SERVICE, "openai"): "synthetic", (credentials.KEYRING_SERVICE, "claude"): "  "}
        reads = []

        def get_password(service, account):
            reads.append(account)
            if account == "google":
                raise PermissionError("Private keyring error")
            return secrets.get((service, account))

        fake = SimpleNamespace(get_password=get_password)
        with patch("exegesis_textual.services.projects.first_run_test_profile", return_value=None), \
                patch.object(credentials.sys, "platform", "linux"), \
                patch.object(credentials.KeyringCredentialStore, "_keyring", return_value=fake):
            store = credentials.ProviderKeyringCredentialStore()
            presence = store.presence()
        self.assertIs(type(store), credentials.ProviderKeyringCredentialStore)
        self.assertFalse(hasattr(store, "_load_bundle"))
        self.assertEqual(presence, {account: account == "openai" for account in credentials.PROVIDER_CREDENTIAL_ACCOUNTS})
        self.assertNotIn(credentials.PROVIDER_BUNDLE_ACCOUNT, reads)


@unittest.skipUnless(credentials.sys.platform == "darwin", "macOS Security API")
class MacOSProviderItemWriteTests(unittest.TestCase):
    def test_existing_item_is_updated_in_place_and_new_item_is_added(self):
        from keyring.backends.macOS import api

        found = SimpleNamespace(CFRelease=Mock(), CFDataCreate=Mock(return_value=101))
        security = SimpleNamespace(SecItemUpdate=Mock(return_value=0))
        add = Mock(return_value=0)
        with patch.multiple(api, _found=found, _sec=security, SecItemAdd=add,
                            create_query=Mock(side_effect=[201, 202, 203]), k_=Mock(return_value=301)):
            credentials._write_macos_provider_item("test-service", "{}", exists=True)
            self.assertNotIn("kSecValueData", api.create_query.call_args_list[0].kwargs)
            self.assertEqual(api.create_query.call_args_list[1].kwargs["kSecValueData"].value, 101)
            security.SecItemUpdate.assert_called_once_with(201, 202)
            add.assert_not_called()

            credentials._write_macos_provider_item("test-service", "{}", exists=False)
            self.assertEqual(api.create_query.call_args.kwargs["kSecAttrAccount"], credentials.PROVIDER_BUNDLE_ACCOUNT)
            self.assertEqual(api.create_query.call_args.kwargs["kSecValueData"].value, 101)
            add.assert_called_once_with(203, None)
        self.assertEqual([call.args[0] for call in found.CFRelease.call_args_list], [202, 201, 101, 203, 101])
