"""Exercise the policy script without changing the host network."""

import shutil
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/hooks/network.sh"
MOCK = r"""
id() { echo 1234; }
ip() {
    case "$*" in
        "-4 rule show pref 30467") echo "$LOCAL_RULE" ;;
        "-4 rule show pref 30468") echo "$WAN_RULE" ;;
        "-4 route show table 48468") echo "$ROUTE" ;;
        "-4 route show table main default") echo "$DEFAULT" ;;
        "-4 rule add pref 30468 "*) echo "$*"; test -z "$FAIL" ;;
        *) echo "$*" ;;
    esac
}
export -f id ip
exec bash "$1" "$2"
"""
MATCH = "uidrange 1234-1234 ipproto tcp dport 443"
LOCAL = f"30467: from all {MATCH} lookup main suppress_prefixlength 0"
WAN = f"30468: from all {MATCH} lookup 48468"
ROUTE = "default via 192.0.2.1 dev lab0 mtu 1240 advmss 1200"


@unittest.skipUnless(
    sys.platform == "linux" and shutil.which("bash"), "Linux runner scripts"
)
class NetworkTests(unittest.TestCase):
    def policy(self, action, *, active=False, **values):
        env = dict.fromkeys(("LOCAL_RULE", "WAN_RULE", "ROUTE", "FAIL"), "")
        env["DEFAULT"] = "default via 192.0.2.2 dev lab1 proto dhcp"
        if active:
            env.update(LOCAL_RULE=LOCAL, WAN_RULE=WAN, ROUTE=ROUTE)
        env.update(values)
        return subprocess.run(
            ["bash", "-c", MOCK, "test", str(SCRIPT), action],
            text=True,
            capture_output=True,
            check=False,
            env=env,
        )

    def test_only_runner_https_and_main_precedence(self):
        result = self.policy("start")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertIn("mtu 1240 advmss 1200 table 48468", lines[0])
        self.assertIn(f"{MATCH} lookup main suppress_prefixlength 0", lines[1])
        self.assertIn(f"{MATCH} lookup 48468", lines[2])

    def test_refresh_tracks_gateway_without_duplicating_rules(self):
        result = self.policy("refresh", active=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("replace default via 192.0.2.2 dev lab1", result.stdout)
        self.assertNotIn("rule add", result.stdout)

    def test_stop_or_lost_gateway(self):
        for action in ("stop", "refresh"):
            result = self.policy(action, active=True, DEFAULT="")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.count("rule del"), 2)
            self.assertIn("route del default table 48468", result.stdout)

    def test_conflicts_do_not_mutate_routes(self):
        for action in ("start", "stop", "refresh"):
            for field in ("LOCAL_RULE", "WAN_RULE", "ROUTE"):
                result = self.policy(action, **{field: "foreign entry"})
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_partial_failure_rolls_back(self):
        result = self.policy("start", FAIL="yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rule del pref 30467", result.stdout)
        self.assertIn("route del default table 48468", result.stdout)
