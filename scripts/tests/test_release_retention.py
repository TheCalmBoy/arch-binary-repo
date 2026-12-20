import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

from release_retention import assets_to_prune, parse_package_filename, vercmp  # noqa: E402


def pkg(name, version, arch="x86_64"):
    return f"{name}-{version}-{arch}.pkg.tar.zst"


class ParseTests(unittest.TestCase):
    def test_hyphenated_names_and_signatures(self):
        self.assertEqual(
            parse_package_filename(pkg("omniroute-rust-gui", "1.2.3-23") + ".sig"),
            ("omniroute-rust-gui", "1.2.3-23", "x86_64"),
        )
        self.assertIsNone(parse_package_filename("myrepo.db.tar.zst"))
        self.assertIsNone(parse_package_filename("status.json"))


class VercmpTests(unittest.TestCase):
    def test_release_and_epoch_ordering(self):
        self.assertGreater(vercmp("1.2.3-10", "1.2.3-9"), 0)
        self.assertGreater(vercmp("1:1.0-1", "9.9-9"), 0)
        self.assertLess(vercmp("1.0rc1-1", "1.0-1"), 0)
        self.assertEqual(vercmp("1.2.3-23", "1.2.3-23"), 0)


class RetentionTests(unittest.TestCase):
    def test_previous_version_survives_the_publish_that_replaces_it(self):
        current = [pkg("omniroute-rust", "1.2.3-23"), pkg("omniroute-rust-gui", "1.2.3-23")]
        assets = [
            "myrepo.db", "myrepo.db.sig", "status.json",
            pkg("omniroute-rust", "1.2.3-21"), pkg("omniroute-rust", "1.2.3-21") + ".sig",
            pkg("omniroute-rust", "1.2.3-22"), pkg("omniroute-rust", "1.2.3-22") + ".sig",
            pkg("omniroute-rust", "1.2.3-23"), pkg("omniroute-rust", "1.2.3-23") + ".sig",
            pkg("omniroute-rust-gui", "1.2.3-22"), pkg("omniroute-rust-gui", "1.2.3-22") + ".sig",
            pkg("omniroute-rust-gui", "1.2.3-23"), pkg("omniroute-rust-gui", "1.2.3-23") + ".sig",
        ]
        self.assertEqual(
            assets_to_prune(assets, current),
            [pkg("omniroute-rust", "1.2.3-21"), pkg("omniroute-rust", "1.2.3-21") + ".sig"],
        )

    def test_removed_package_is_pruned_and_unchanged_package_kept(self):
        current = [pkg("pacz-bin", "0.3.1-1")]
        assets = [
            pkg("pacz-bin", "0.3.1-1"), pkg("pacz-bin", "0.3.1-1") + ".sig",
            pkg("gone-bin", "1.0-1"), pkg("gone-bin", "1.0-1") + ".sig",
        ]
        self.assertEqual(
            assets_to_prune(assets, current),
            [pkg("gone-bin", "1.0-1"), pkg("gone-bin", "1.0-1") + ".sig"],
        )

    def test_refuses_without_current_packages(self):
        with self.assertRaises(ValueError):
            assets_to_prune([pkg("pacz-bin", "0.3.1-1")], ["repository/*.pkg.tar.zst"])


if __name__ == "__main__":
    unittest.main()
