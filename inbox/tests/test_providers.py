"""Offline provider-credential tests. Every key below is synthetic and every file lives in a
temporary folder; nothing reads /run/secrets or contacts a provider."""

import copy
import dataclasses
import gc
import json
import os
import pickle
import tempfile
import traceback
import unittest
import weakref
from pathlib import Path

from media_inbox import providers
from media_inbox.providers import ProviderError, Secret

KEY_A = "SYNTHETIC-TORBOX-KEY-A-0000-not-a-real-key"
KEY_B = "SYNTHETIC-TORBOX-KEY-B-1111-not-a-real-key"
BASIC = "Basic U1lOVEhFVElDOm5vdC1yZWFsLXBhc3N3b3Jk"   # base64("SYNTHETIC:not-real-password")
TMDB = "SYNTHETIC-TMDB-TOKEN-2222-not-a-real-token"

VALID = f"""
[torbox]
api_key = "{KEY_A}"

[tmdb]
api_read_token = "{TMDB}"

[[auth_profiles]]
name = "synthetic-dav"
host = "dav.example.net"
header = "Authorization: {BASIC}"
"""


class FileTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.secrets = Path(directory.name) / "secrets"
        self.secrets.mkdir(mode=0o750)
        self.path = self.secrets / "providers"

    def write(self, text, mode=0o400, path=None):
        """Replace the file atomically, as an owner rotating it would."""
        path = path or self.path
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_text(text) if isinstance(text, str) else temporary.write_bytes(text)
        temporary.chmod(mode)
        os.replace(temporary, path)

    def assertCode(self, code, call, *args, secrets=(KEY_A, KEY_B, BASIC, TMDB)):
        with self.assertRaises(ProviderError) as caught:
            call(*args)
        error = caught.exception
        self.assertEqual(str(error), code)
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)  # no chained exception holding the document
        rendered = "".join(traceback.format_exception(error)) + repr(error)
        for value in secrets:
            self.assertNotIn(value, rendered)
        return error


class SecretTests(unittest.TestCase):
    def test_never_prints_itself(self):
        secret = Secret(KEY_A)
        for text in (repr(secret), str(secret), f"{secret}", f"{secret!r}", "%s" % secret, format(secret, ">80")):
            self.assertNotIn(KEY_A, text)
        self.assertEqual(secret.reveal(), KEY_A)

    def test_refuses_serialisation_and_copies(self):
        secret = Secret(KEY_A)
        for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
            with self.assertRaises(TypeError):
                pickle.dumps(secret, protocol)
        for call in (copy.copy, copy.deepcopy):
            with self.assertRaises(TypeError):
                call(secret)
        with self.assertRaises(TypeError) as caught:
            json.dumps({"key": secret})
        self.assertNotIn(KEY_A, str(caught.exception))
        self.assertFalse(hasattr(secret, "__dict__"))


class LoadTests(FileTestCase):
    def test_valid_file(self):
        self.write(VALID)
        loaded = providers.load(self.path)
        self.assertEqual(loaded.require_torbox().api_key.reveal(), KEY_A)
        self.assertEqual(loaded.require_torbox().headers(), {"Authorization": f"Bearer {KEY_A}"})
        profile = loaded.profiles[0]
        self.assertEqual((profile.name, profile.host, profile.header), ("synthetic-dav", "dav.example.net",
                                                                         "Authorization"))
        text = repr(loaded) + str(loaded) + f"{loaded}"
        for value in (KEY_A, BASIC, TMDB):
            self.assertNotIn(value, text)
        self.assertNotIn(TMDB, repr(vars(providers)))  # tmdb is accepted but never kept
        with self.assertRaises(TypeError):
            dataclasses.asdict(loaded)                 # deep copy would expose the value
        with self.assertRaises(TypeError):
            pickle.dumps(loaded)

    def test_torbox_optional_until_required(self):
        self.write('[[auth_profiles]]\nname = "x"\nhost = "dav.example.net"\nheader = "X-Token: ' + KEY_B + '"\n')
        loaded = providers.load(self.path)
        self.assertIsNone(loaded.torbox)
        self.assertCode("torbox.api_key", loaded.require_torbox)

    def test_mount_names(self):
        self.assertCode("providers:missing", providers.load, self.path)
        self.write(VALID, path=self.secrets / "providers.toml")  # host name used inside the container
        self.assertCode("providers:mount-name", providers.load, self.path)
        self.assertEqual(providers.PROVIDERS, Path("/run/secrets/providers"))

    def test_file_type_and_mode(self):
        self.write(VALID, mode=0o644)
        self.assertCode("providers:permissions", providers.load, self.path)
        self.write(VALID, mode=0o604)
        self.assertCode("providers:permissions", providers.load, self.path)
        for mode in (0o400, 0o440, 0o600, 0o640):
            with self.subTest(mode=oct(mode)):
                self.write(VALID, mode=mode)
                self.assertEqual(providers.load(self.path).require_torbox().api_key.reveal(), KEY_A)

        self.path.unlink()
        target = self.secrets / "elsewhere"
        self.write(VALID, path=target)
        os.symlink(target, self.path)
        self.assertCode("providers:unreadable", providers.load, self.path)
        self.path.unlink()
        self.path.mkdir()
        self.assertCode("providers:unreadable", providers.load, self.path)
        self.path.rmdir()
        os.mkfifo(self.path, 0o600)
        self.assertCode("providers:unreadable", providers.load, self.path)  # O_NONBLOCK: no hang

    def test_size_and_encoding(self):
        self.write("# " + "x" * providers.MAX_BYTES + "\n")
        self.assertCode("providers:size", providers.load, self.path)
        self.write(f'[torbox]\napi_key = "{KEY_A}"\n'.encode() + b"# \xff\xfe\n")
        self.assertCode("providers:encoding", providers.load, self.path)


class ParseErrorTests(FileTestCase):
    def test_invalid_contents_name_keys_never_values(self):
        cases = [
            (f'[torbox]\napi_key = "{KEY_A}\n', "providers:syntax"),       # unterminated: decoder holds the text
            (f'[torbox]\napi_key = {KEY_A}\n', "providers:syntax"),
            (f'[torbx]\napi_key = "{KEY_A}"\n', "providers:unknown-section"),
            ('[torbox]\napi_key = "<TORBOX_API_KEY>"\n', "torbox.api_key"),
            ('[torbox]\napi_key = "short"\n', "torbox.api_key"),
            ('[torbox]\napi_key = "SYNTHETIC KEY WITH SPACES 000"\n', "torbox.api_key"),
            ('[torbox]\napi_key = 1234567890123456789\n', "torbox.api_key"),
            ('[torbox]\napi_key = "SYNTHETIC-KEY-é-000000000"\n', "torbox.api_key"),
            (f'[torbox]\napi_key = "{KEY_A}"\nextra = "{KEY_B}"\n', "torbox"),
            ('torbox = "x"\n', "torbox"),
            ('auth_profiles = "x"\n', "auth_profiles"),
            (f'[[auth_profiles]]\nname = "a"\nhost = "dav.example.net"\nheader = "X-A: {KEY_A}"\nextra = 1\n',
             "auth_profiles[0]"),
            (f'[[auth_profiles]]\nname = "a b"\nhost = "dav.example.net"\nheader = "X-A: {KEY_A}"\n',
             "auth_profiles[0].name"),
            (f'[[auth_profiles]]\nname = "a"\nhost = "*.example.net"\nheader = "X-A: {KEY_A}"\n',
             "auth_profiles[0].host"),
            (f'[[auth_profiles]]\nname = "a"\nhost = "dav.example.net:8443"\nheader = "X-A: {KEY_A}"\n',
             "auth_profiles[0].host"),
            (f'[[auth_profiles]]\nname = "a"\nhost = "10.0.0.9"\nheader = "X-A: {KEY_A}"\n',
             "auth_profiles[0].host"),
            (f'[[auth_profiles]]\nname = "a"\nhost = "dav.example.net"\nheader = "X-A {KEY_A}"\n',
             "auth_profiles[0].header"),
            (f'[[auth_profiles]]\nname = "a"\nhost = "dav.example.net"\nheader = "Host: {KEY_A}"\n',
             "auth_profiles[0].header"),
            (f'[[auth_profiles]]\nname = "a"\nhost = "dav.example.net"\nheader = "X-A: {KEY_A}\\r\\nX-B: 1"\n',
             "auth_profiles[0].header"),
            ('[[auth_profiles]]\nname = "a"\nhost = "dav.example.net"\nheader = "Authorization: <BASE64>"\n',
             "auth_profiles[0].header"),
            (f'[[auth_profiles]]\nname = "a"\nhost = "dav.example.net"\nheader = "X-A: {KEY_A}"\n'
             f'[[auth_profiles]]\nname = "a"\nhost = "files.example.net"\nheader = "X-A: {KEY_B}"\n',
             "auth_profiles.name"),
        ]
        for text, code in cases:
            with self.subTest(code=code, text=text[:40]):
                self.write(text)
                self.assertCode(code, providers.load, self.path)


class UseTests(FileTestCase):
    def test_profile_header_only_for_its_host(self):
        self.write(VALID)
        loaded = providers.load(self.path)
        self.assertEqual(loaded.headers_for("DAV.example.net.", "synthetic-dav"), {"Authorization": BASIC})
        for host in ("evil.example.net", "dav.example.net.evil.test", "example.net"):
            with self.subTest(host=host):
                self.assertCode("auth_profiles.host", loaded.headers_for, host, "synthetic-dav")
        self.assertCode("auth_profiles.name", loaded.headers_for, "dav.example.net", "other")

    def test_redact_provider_messages(self):
        key = "SYNTHETIC+KEY/WITH=SPECIALS-000"
        self.write(f'[torbox]\napi_key = "{key}"\n[[auth_profiles]]\nname = "a"\nhost = "dav.example.net"\n'
                   f'header = "Authorization: {BASIC}"\n')
        loaded = providers.load(self.path)
        message = (f"401 for https://api.torbox.example/v1/x?token={key} and "
                   f"token=SYNTHETIC%2BKEY%2FWITH%3DSPECIALS-000 with {BASIC}")
        redacted = loaded.redact(message)
        for value in (key, "SYNTHETIC%2BKEY%2FWITH%3DSPECIALS-000", BASIC):
            self.assertNotIn(value, redacted)
        self.assertEqual(redacted.count(providers.REDACTED), 3)


class RotationTests(FileTestCase):
    def test_rotation_takes_effect_and_keeps_nothing(self):
        self.write(VALID)
        old = providers.load(self.path)
        old_key = weakref.ref(old.require_torbox().api_key)
        self.assertEqual(old.require_torbox().api_key.reveal(), KEY_A)

        self.write(VALID.replace(KEY_A, KEY_B))  # the owner rotates the key
        new = providers.load(self.path)
        self.assertEqual(new.require_torbox().api_key.reveal(), KEY_B)
        self.assertEqual(old.require_torbox().api_key.reveal(), KEY_A)  # a caller's own old object only

        del old
        gc.collect()
        self.assertIsNone(old_key(), "something still holds the rotated-out key")
        module_state = [v for v in vars(providers).values()
                        if isinstance(v, (Secret, providers.Providers, providers.TorBox))]
        self.assertEqual(module_state, [])

    def test_invalid_rotation_fails_closed(self):
        self.write(VALID)
        providers.load(self.path)
        self.write('[torbox]\napi_key = "<TORBOX_API_KEY>"\n')
        self.assertCode("torbox.api_key", providers.load, self.path)
        self.write(f'[torbox]\napi_key = "{KEY_B}\n')
        self.assertCode("providers:syntax", providers.load, self.path)
        self.path.unlink()
        self.assertCode("providers:missing", providers.load, self.path)

    def test_removed_provider_is_gone(self):
        self.write(VALID)
        self.assertIsNotNone(providers.load(self.path).torbox)
        self.write('[[auth_profiles]]\nname = "a"\nhost = "dav.example.net"\nheader = "X-A: ' + KEY_B + '"\n')
        self.assertCode("torbox.api_key", providers.load(self.path).require_torbox)


if __name__ == "__main__":
    unittest.main()
