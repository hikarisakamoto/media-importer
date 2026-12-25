import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from media_inbox.settings import ConfigError, Settings, address, check_mounts, flag
from test_support import ENV_EXAMPLE, fixture


ENV = {
    "LIBRARY_ID": "37d35b16-9752-4c72-8503-84d0e06b445a",
    "PUBLIC_ORIGIN": "https://media.example.test",
}


class SettingsTests(unittest.TestCase):
    def test_stack_example(self):
        env = {}
        for line in fixture(self, ENV_EXAMPLE).read_text().splitlines():
            assignment = line.partition("#")[0].strip()
            if assignment:
                key, value = assignment.split("=", 1)
                self.assertNotIn(key, env)
                env[key] = value
        settings = Settings.from_env(env)
        self.assertEqual(settings.public_origin, "https://media.example.test")
        self.assertFalse(settings.import_auto_accept)
        self.assertFalse(settings.allow_http)
        self.assertIn(443, settings.allowed_ports)
        self.assertEqual((settings.min_free_gib, settings.downloads_max_gib, settings.library_soft_gib,
                          settings.max_job_gib, settings.max_queue, settings.submissions_per_hour),
                         (200, 150, 350, 120, 100, 60))
        self.assertEqual((settings.rpc_host, settings.rpc_port), ("engine-rpc", 6800))
        self.assertEqual((settings.backup_at, settings.backup_grace), ((3, 30), 600))
        self.assertEqual(settings.torbox_auth, "disabled")
        self.assertEqual(address(env, "INBOX_GATEWAY"), "10.90.0.2")
        self.assertFalse(flag(env, "INBOX_SETUP"))
        # The relay addresses in the example are valid once the provider is enabled.
        enabled = Settings.from_env(env | {"TORBOX_AUTH": "query", "TORBOX_LIFETIME_SECONDS": "3600"})
        self.assertEqual((enabled.relay_bind, enabled.relay_peer), ("10.90.1.3", "10.90.1.2"))
        # The example sets these keys and no others (TORBOX_LIFETIME_SECONDS stays commented out).
        self.assertEqual(set(env), {
            "LIBRARY_ID", "PUBLIC_ORIGIN", "INBOX_GATEWAY", "MEDIA_MIN_FREE_GIB", "MEDIA_DOWNLOADS_MAX_GIB",
            "MEDIA_LIBRARY_SOFT_GIB", "MAX_JOB_GIB", "MAX_QUEUE", "SUBMISSIONS_PER_HOUR", "ALLOW_HTTP",
            "ALLOWED_PORTS", "ARIA2_RPC_HOST", "ARIA2_RPC_PORT", "TORBOX_AUTH", "TORBOX_SPLITS", "RELAY_BIND",
            "RELAY_PEER", "BACKUP_SLOT_UTC", "BACKUP_GRACE_SECONDS", "IMPORT_AUTO_ACCEPT", "INBOX_SETUP",
            "DEVICE_APPROVAL"})
        self.assertEqual(Settings.from_env(env).device_approval, "off")
        for mode in ("cookie", "header"):
            self.assertEqual(Settings.from_env(env | {"DEVICE_APPROVAL": mode}).device_approval, mode)

    def test_invalid_fields(self):
        for key, value in [
            ("LIBRARY_ID", "<generated>"),
            ("PUBLIC_ORIGIN", "https://user@example.test"),
            ("PUBLIC_ORIGIN", "https://example.test/path"),
            ("PUBLIC_ORIGIN", "https://example.test:65536"),
            ("ALLOW_HTTP", "yes"),
            ("IMPORT_AUTO_ACCEPT", "1"),
            ("DEVICE_APPROVAL", "true"),
            ("DEVICE_APPROVAL", "Header"),
            ("DEVICE_APPROVAL", ""),
            ("MAX_JOB_GIB", "151"),
            ("MAX_QUEUE", "0"),
            ("ALLOWED_PORTS", "443,65536"),
            ("ALLOWED_PORTS", "443,"),
            ("TORBOX_AUTH", "bearer"),
            ("TORBOX_AUTH", "Query"),
        ]:
            with self.subTest(key=key, value=value):
                with self.assertRaisesRegex(ConfigError, f"^{key}$"):
                    Settings.from_env(ENV | {key: value})

    def test_keys_it_does_not_read_are_ignored(self):
        # The environment holds more than the inbox's settings, and an env file written for an
        # earlier build may still set a retired key such as JELLYFIN_NOTIFY: neither stops startup.
        expected = Settings.from_env(ENV)
        for value in ("false", "true", "synthetic-invalid-value"):
            with self.subTest(value=value):
                self.assertEqual(Settings.from_env(ENV | {"JELLYFIN_NOTIFY": value, "UNRELATED": value}),
                                 expected)
        self.assertNotIn("jellyfin_notify", Settings.__slots__)

    def test_relay_addresses_are_required_with_the_provider(self):
        enabled = ENV | {"TORBOX_AUTH": "query", "TORBOX_LIFETIME_SECONDS": "600",
                         "RELAY_BIND": "10.90.1.3", "RELAY_PEER": "10.90.1.2"}
        settings = Settings.from_env(enabled)
        self.assertEqual((settings.relay_bind, settings.relay_peer), ("10.90.1.3", "10.90.1.2"))
        for key in ("RELAY_BIND", "RELAY_PEER"):
            for value in (None, "", "engine", "0.0.0.0", "224.0.0.1", "10.90.1.0/28", "10.90.1.300", "::1"):
                env = enabled | {key: value}
                if value is None:
                    del env[key]
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ConfigError, f"^{key}$"):
                    Settings.from_env(env)
        disabled = Settings.from_env(ENV | {"RELAY_BIND": "not used"})
        self.assertEqual((disabled.relay_bind, disabled.relay_peer), (None, None))

    def test_engine_rpc_target(self):
        settings = Settings.from_env(ENV)
        self.assertEqual((settings.rpc_host, settings.rpc_port), ("engine-rpc", 6800))
        settings = Settings.from_env(ENV | {"ARIA2_RPC_HOST": "aria2.internal", "ARIA2_RPC_PORT": "16800"})
        self.assertEqual((settings.rpc_host, settings.rpc_port), ("aria2.internal", 16800))
        for key, value in (("ARIA2_RPC_HOST", ""), ("ARIA2_RPC_HOST", "a/b"), ("ARIA2_RPC_HOST", "engine:6800"),
                           ("ARIA2_RPC_PORT", "0"), ("ARIA2_RPC_PORT", "65536"), ("ARIA2_RPC_PORT", "rpc")):
            with self.subTest(key=key, value=value), self.assertRaisesRegex(ConfigError, f"^{key}$"):
                Settings.from_env(ENV | {key: value})

    def test_backup_slot_and_grace(self):
        settings = Settings.from_env(ENV)
        self.assertEqual((settings.backup_at, settings.backup_grace), ((3, 30), 600))
        settings = Settings.from_env(ENV | {"BACKUP_SLOT_UTC": "22:05", "BACKUP_GRACE_SECONDS": "1800"})
        self.assertEqual((settings.backup_at, settings.backup_grace), ((22, 5), 1800))
        self.assertEqual(Settings.from_env(ENV | {"BACKUP_SLOT_UTC": "00:00"}).backup_at, (0, 0))
        for key, value in (("BACKUP_SLOT_UTC", ""), ("BACKUP_SLOT_UTC", "3:30"), ("BACKUP_SLOT_UTC", "24:00"),
                           ("BACKUP_SLOT_UTC", "03:60"), ("BACKUP_SLOT_UTC", "03:30:00"), ("BACKUP_SLOT_UTC", "０３:３０"),
                           ("BACKUP_GRACE_SECONDS", "0"), ("BACKUP_GRACE_SECONDS", "86401"),
                           ("BACKUP_GRACE_SECONDS", "10m")):
            with self.subTest(key=key, value=value), self.assertRaisesRegex(ConfigError, f"^{key}$"):
                Settings.from_env(ENV | {key: value})

    def test_missing_and_empty_mounts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("aria2_rpc_secret", "providers", "inbox_secret_key", "inbox_link_key"):
                with self.assertRaisesRegex(ConfigError, f"^{name}$"):
                    check_mounts(root)
                (root / name).touch()
                with self.assertRaisesRegex(ConfigError, f"^{name}$"):
                    check_mounts(root)
                (root / name).write_text("fixture")
            check_mounts(root)

    def test_cli_reports_only_the_invalid_field(self):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "media_inbox", "--check-config"],
            env=ENV | {"MAX_QUEUE": "synthetic-invalid-value"},
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "MAX_QUEUE\n")

    def test_cli_refuses_a_provider_mode_without_a_transport(self):
        # Only "query" has an API transport; "bearer" must fail here, not later at --serve.
        result = subprocess.run(
            [sys.executable, "-B", "-m", "media_inbox", "--check-config"],
            env=ENV | {"TORBOX_AUTH": "bearer", "TORBOX_LIFETIME_SECONDS": "600",
                       "RELAY_BIND": "10.90.1.3", "RELAY_PEER": "10.90.1.2"},
            capture_output=True, text=True,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "", "TORBOX_AUTH\n"))

    def test_cli_names_a_missing_relay_address(self):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "media_inbox", "--check-config"],
            env=ENV | {"TORBOX_AUTH": "query", "TORBOX_LIFETIME_SECONDS": "600", "RELAY_BIND": "10.90.1.3"},
            capture_output=True, text=True,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "", "RELAY_PEER\n"))
