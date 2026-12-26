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
        # The exact-pinned omni pair keeps two previous versions, so
        # nothing here is pruned yet.
        self.assertEqual(assets_to_prune(assets, current), [])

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

    def test_uninstallable_n_minus_1_never_counts_as_the_fallback(self):
        # GUI -28 cannot be installed (nonexistent javascriptcoregtk-4.1
        # dep); publishing -30 must keep installable -29, prune -28,
        # and not let -28 consume the fallback slot.
        current = [pkg("omniroute-rust", "1.2.3-30"), pkg("omniroute-rust-gui", "1.2.3-30")]
        assets = [
            pkg("omniroute-rust", "1.2.3-27"), pkg("omniroute-rust", "1.2.3-28"),
            pkg("omniroute-rust", "1.2.3-30"),
            pkg("omniroute-rust-gui", "1.2.3-28"),
            pkg("omniroute-rust-gui", "1.2.3-28") + ".sig",
            pkg("omniroute-rust-gui", "1.2.3-29"),
            pkg("omniroute-rust-gui", "1.2.3-30"),
        ]
        self.assertEqual(
            assets_to_prune(assets, current),
            [pkg("omniroute-rust-gui", "1.2.3-28"),
             pkg("omniroute-rust-gui", "1.2.3-28") + ".sig"],
        )

    def test_rollback_pair_survives_and_older_pair_is_pruned(self):
        current = [pkg("omniroute-rust", "1.2.3-32"), pkg("omniroute-rust-gui", "1.2.3-32")]
        assets = [pkg(name, f"1.2.3-{rel}")
                  for rel in (29, 30, 31, 32)
                  for name in ("omniroute-rust", "omniroute-rust-gui")]
        self.assertEqual(
            sorted(assets_to_prune(assets, current)),
            [pkg("omniroute-rust", "1.2.3-29"),
             pkg("omniroute-rust-gui", "1.2.3-29")],
        )

    def test_uninstallable_current_is_kept_until_superseded(self):
        # The database still points at the bad current, so its asset
        # stays; the installable predecessors are kept as fallback.
        current = [pkg("omniroute-rust-gui", "1.2.3-28")]
        assets = [pkg("omniroute-rust-gui", f"1.2.3-{rel}") for rel in (26, 27, 28)]
        # -27 is also known-uninstallable and pruned; -26 is the
        # installable fallback and stays.
        self.assertEqual(assets_to_prune(assets, current),
                         [pkg("omniroute-rust-gui", "1.2.3-27")])

    def test_other_packages_keep_one_previous(self):
        current = [pkg("pacz-bin", "0.3.1-3")]
        assets = [pkg("pacz-bin", f"0.3.1-{rel}") for rel in (1, 2, 3)]
        self.assertEqual(assets_to_prune(assets, current), [pkg("pacz-bin", "0.3.1-1")])

    def test_refuses_without_current_packages(self):
        with self.assertRaises(ValueError):
            assets_to_prune([pkg("pacz-bin", "0.3.1-1")], ["repository/*.pkg.tar.zst"])

class GuardTests(unittest.TestCase):
    def test_garbage_current_entry_refuses_to_prune(self):
        assets = [pkg("foo", "2-1"), pkg("bar", "1-1")]
        with self.assertRaisesRegex(ValueError, "unparseable current"):
            assets_to_prune(assets, [pkg("foo", "2-1"), "GARBAGE"])
        with self.assertRaises(ValueError):
            assets_to_prune(assets, [pkg("foo", "2-1") + ".sig"])

    def test_partial_current_list_mass_prune_guard(self):
        assets = [pkg(name, "1-1") for name in
                  ("a-bin", "b-bin", "c-bin", "d-bin", "e-bin")]
        with self.assertRaisesRegex(ValueError, "mass prune"):
            assets_to_prune(assets, [pkg("a-bin", "1-1")])
        # Explicit escape hatch for a deliberate mass removal.
        prune = assets_to_prune(assets, [pkg("a-bin", "1-1")],
                                allow_mass_prune=True)
        self.assertEqual(len(prune), 4)
        # Removing one of two is a normal deletion, not mass prune.
        self.assertEqual(
            assets_to_prune(assets[:2], [pkg("a-bin", "1-1")]),
            [pkg("b-bin", "1-1")])

    def test_orphan_sig_does_not_eat_fallback_slot(self):
        current = [pkg("foo", "2-1")]
        assets = [pkg("foo", "2-1"), pkg("foo", "2-1") + ".sig",
                  pkg("foo", "1.5-1") + ".sig",  # orphan: no package
                  pkg("foo", "1-1"), pkg("foo", "1-1") + ".sig"]
        self.assertEqual(assets_to_prune(assets, current),
                         [pkg("foo", "1.5-1") + ".sig"])

    def test_equal_vercmp_tie_break_is_deterministic(self):
        current = [pkg("foo", "2-1")]
        assets = [pkg("foo", "2-1"), pkg("foo", "1.01-1"),
                  pkg("foo", "1.1-1")]
        self.assertEqual(vercmp("1.01-1", "1.1-1"), 0)
        for ordered in (assets, list(reversed(assets))):
            self.assertEqual(assets_to_prune(ordered, current),
                             [pkg("foo", "1.01-1")])

    def test_vercmp_without_pkgrel_and_bad_epoch(self):
        self.assertEqual(vercmp("1.0", "1.0-1"), 0)
        self.assertLess(vercmp("1.0", "1.0.1-1"), 0)
        with self.assertRaises(ValueError):
            vercmp("x:1-1", "1-1")
        with self.assertRaises(ValueError):
            vercmp("9999999999:1-1", "1-1")

    def test_asset_path_compared_by_basename(self):
        current = [pkg("foo", "2-1")]
        assets = [f"repo/{pkg('foo', '2-1')}", pkg("foo", "1-1"),
                  pkg("foo", "0.9-1")]
        self.assertEqual(assets_to_prune(assets, current),
                         [pkg("foo", "0.9-1")])
        self.assertIsNone(parse_package_filename("repo/" + pkg("foo", "2-1")))
        self.assertIsNone(parse_package_filename(pkg("-foo", "2-1")))
        self.assertIsNone(parse_package_filename("foo-..-1-x86_64.pkg.tar.zst"))



class MassDeletionTokenTests(unittest.TestCase):
    """B4: the committed token authorises retention pruning too."""

    def assets(self, names):
        return [pkg(name, "1-1") for name in names] + \
            [pkg(name, "1-1") + ".sig" for name in names]

    def test_token_names_allow_mass_prune(self):
        names = [f"p{i}-bin" for i in range(10)]
        prune = assets_to_prune(
            self.assets(names), [pkg("p0-bin", "1-1")],
            allow_mass_prune=set(names[1:]))
        self.assertEqual(len(prune), 18)

    def test_partial_token_still_refuses(self):
        names = [f"p{i}-bin" for i in range(10)]
        with self.assertRaisesRegex(ValueError, "mass prune"):
            assets_to_prune(self.assets(names), [pkg("p0-bin", "1-1")],
                            allow_mass_prune={"p1-bin"})

    def test_delete_everything_with_token(self):
        names = ["a-bin", "b-bin"]
        prune = assets_to_prune(self.assets(names), [],
                                allow_mass_prune=set(names))
        self.assertEqual(sorted(prune), sorted(self.assets(names)))
        with self.assertRaises(ValueError):
            assets_to_prune(self.assets(names), [],
                            allow_mass_prune={"a-bin"})


if __name__ == "__main__":
    unittest.main()
