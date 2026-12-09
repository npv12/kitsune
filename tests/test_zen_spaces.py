"""Zen spaces: the profile reads, the routing rules, and the marker a tab opens at.

Zen exposes no space API to extensions, so these are the only facts available: the spaces and
their containers in zen-sessions.jsonlz4, and the routing rules Zen reads at startup.
"""

import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from kitsune import zen_spaces


def write_sessions(profile: Path, spaces: list[dict]) -> None:
    doc = {"lastCollected": 0, "tabs": [], "folders": [], "splitViewData": {}, "groups": [],
           "spaces": spaces}
    raw = json.dumps(doc).encode("utf-8")
    (profile / zen_spaces.SESSIONS_FILE).write_bytes(zen_spaces.mozlz4_encode(raw))


def write_containers(profile: Path, identities: list[tuple[int, str]]) -> None:
    (profile / "containers.json").write_text(json.dumps(
        {"identities": [{"userContextId": ident, "name": name, "public": True, "icon": "fingerprint"}
                        for ident, name in identities]}), encoding="utf-8")


def space(name: str, uuid: str, container: int) -> dict:
    return {"uuid": uuid, "name": name, "containerTabId": container, "icon": "fingerprint"}


class Mozlz4Tests(unittest.TestCase):
    def test_round_trip_over_the_literal_boundaries(self):
        for payload in (b"", b"x", b"y" * 14, b"z" * 15, b"q" * 268, bytes(range(256)) * 4):
            self.assertEqual(zen_spaces.mozlz4_decode(zen_spaces.mozlz4_encode(payload)), payload)

    def test_a_file_that_is_not_mozlz4_is_refused(self):
        with self.assertRaises(ValueError):
            zen_spaces.mozlz4_decode(b'{"not": "mozlz4"}')


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.profile = Path(self.tmp.name)
        write_sessions(self.profile, [
            space("Current", "{a}", 0),
            space("Work", "{b}", 6),
            space("Agents", "{c}", 8),
        ])
        write_containers(self.profile, [(6, "Work"), (8, "Agents")])

    def tearDown(self):
        self.tmp.cleanup()

    def test_spaces_carry_the_container_they_are_bound_to(self):
        spaces = zen_spaces.read_spaces(self.profile)
        self.assertEqual([s["name"] for s in spaces], ["Current", "Work", "Agents"])
        self.assertIsNone(spaces[0]["cookieStoreId"], "a space with no container has no jar")
        self.assertEqual(spaces[1]["cookieStoreId"], "firefox-container-6")

    def test_a_space_without_rules_is_not_targetable_yet(self):
        health = zen_spaces.rule_health(self.profile)
        self.assertTrue(health["install_needed"])
        by_name = {s["name"]: s for s in health["spaces"]}
        self.assertEqual(by_name["Work"]["rule"], "rule_missing")
        self.assertEqual(by_name["Current"]["rule"], "space_has_no_container")
        self.assertFalse(by_name["Current"]["targetable"])

    def test_install_writes_one_rule_per_bound_space_and_keeps_foreign_rules(self):
        foreign = {"id": "keep-me", "reference": "example.com", "openIn": "{b}", "matchType": "contains"}
        (self.profile / zen_spaces.ROUTING_FILE).write_bytes(zen_spaces.mozlz4_encode(json.dumps(
            {"routes": [foreign], "defaultRouteExternal": "most-recent-space"}).encode()))
        result = zen_spaces.install_rules(self.profile)
        self.assertEqual(result["added"], 2)
        self.assertTrue(result["restart_required"])
        routes, default = zen_spaces.read_rules(self.profile)
        self.assertEqual(default, "most-recent-space")
        self.assertIn(foreign, routes)
        ours = {r["reference"]: r for r in routes if r["reference"].startswith(zen_spaces.MARKER_NAMESPACE)}
        self.assertEqual(ours["kitsune-space=firefox-container-6;"]["openIn"], "{b}")
        self.assertEqual(ours["kitsune-space=firefox-container-8;"]["openIn"], "{c}")
        backups = list(self.profile.glob(zen_spaces.ROUTING_FILE + ".bak-*"))
        self.assertEqual(len(backups), 1, "the file Zen had is kept")

    def test_install_is_idempotent(self):
        zen_spaces.install_rules(self.profile)
        again = zen_spaces.install_rules(self.profile)
        self.assertEqual((again["added"], again["updated"]), (0, 0))
        self.assertFalse(again["restart_required"])
        self.assertTrue(all(s["rule"] == "ok" for s in zen_spaces.rule_health(self.profile)["spaces"]
                            if s["cookieStoreId"]))

    def test_a_rule_pointing_elsewhere_is_reported_not_trusted(self):
        (self.profile / zen_spaces.ROUTING_FILE).write_bytes(zen_spaces.mozlz4_encode(json.dumps({
            "routes": [{"id": "x", "reference": "kitsune-space=firefox-container-6;",
                        "openIn": "{c}", "matchType": "contains"}]}).encode()))
        health = zen_spaces.rule_health(self.profile)
        by_name = {s["name"]: s for s in health["spaces"]}
        self.assertEqual(by_name["Work"]["rule"], "rule_points_elsewhere")
        self.assertFalse(by_name["Work"]["targetable"])

    def test_two_spaces_on_one_container_cannot_be_told_apart(self):
        write_sessions(self.profile, [
            space("Current", "{a}", 0),
            space("One", "{b}", 6),
            space("Two", "{d}", 6),
        ])
        health = zen_spaces.rule_health(self.profile)
        by_name = {s["name"]: s for s in health["spaces"]}
        self.assertEqual(by_name["One"]["rule"], "container_shared_by_spaces")
        self.assertTrue(health["problems"])

    def test_resolve_space_by_name_and_id(self):
        self.assertEqual(zen_spaces.resolve_space("agents", self.profile)["uuid"], "{c}")
        self.assertEqual(zen_spaces.resolve_space("{b}", self.profile)["name"], "Work")

    def test_resolve_refuses_an_unknown_or_untargetable_space(self):
        with self.assertRaises(zen_spaces.SpaceError) as unknown:
            zen_spaces.resolve_space("Nope", self.profile)
        self.assertEqual(unknown.exception.code, "space_not_found")
        with self.assertRaises(zen_spaces.SpaceError) as no_container:
            zen_spaces.resolve_space("Current", self.profile)
        self.assertEqual(no_container.exception.code, "space_has_no_container")
        self.assertIn("Current", no_container.exception.hint)

    def test_the_marker_rule_is_terminated_so_containers_do_not_overlap(self):
        self.assertEqual(zen_spaces.marker_url("firefox-container-1"),
                         "about:blank#kitsune-space=firefox-container-1;")
        self.assertEqual(zen_spaces.marker_reference("firefox-container-1"),
                         "kitsune-space=firefox-container-1;")

    def test_summary_names_every_space_and_never_raises(self):
        summary = zen_spaces.summary(self.profile)
        self.assertEqual([s["name"] for s in summary["spaces"]], ["Current", "Work", "Agents"])
        self.assertTrue(summary["install_needed"])
        missing = zen_spaces.summary(self.profile / "nope")
        self.assertEqual(missing["code"], "zen_sessions_missing")


class PlacementTests(unittest.TestCase):
    """The bridge half: a space name becomes a container and a marker, or a refusal that says why."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.profile = Path(self.tmp.name)
        write_sessions(self.profile, [space("Current", "{a}", 0), space("Agents", "{c}", 8)])
        write_containers(self.profile, [(8, "Agents")])
        self.patch = unittest.mock.patch.object(zen_spaces, "resolve_profile", return_value=self.profile)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_the_first_named_open_writes_the_rules_and_asks_for_a_restart(self):
        from kitsune import bridge
        body = {"url": "https://example.com"}
        status, payload = bridge.place_in_space(body, "Agents")
        self.assertEqual(status, 409)
        self.assertEqual(payload["code"], "zen_rules_written")
        self.assertTrue(payload["retryable"])
        self.assertTrue((self.profile / zen_spaces.ROUTING_FILE).is_file(), "the rules Zen needs are on disk")
        self.assertNotIn("cookieStoreId", body, "no tab is opened into the wrong space meanwhile")

    def test_once_the_rules_exist_the_tab_opens_at_the_marker(self):
        from kitsune import bridge
        zen_spaces.install_rules(self.profile)
        body = {"url": "https://example.com"}
        self.assertIsNone(bridge.place_in_space(body, "Agents"))
        self.assertEqual(body["cookieStoreId"], "firefox-container-8")
        self.assertEqual(body["spaceMarker"], "about:blank#kitsune-space=firefox-container-8;")
        self.assertEqual(body["space"], "Agents")

    def test_a_space_without_a_container_is_refused_by_name(self):
        from kitsune import bridge
        status, payload = bridge.place_in_space({"url": "https://example.com"}, "Current")
        self.assertEqual((status, payload["code"]), (409, "space_has_no_container"))

    def test_an_unknown_space_lists_the_real_ones(self):
        from kitsune import bridge
        status, payload = bridge.place_in_space({"url": "https://example.com"}, "Nope")
        self.assertEqual((status, payload["code"]), (409, "space_not_found"))
        self.assertIn("Agents", payload["error"])


if __name__ == "__main__":
    unittest.main()
