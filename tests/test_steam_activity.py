"""steam-activity.py of the Games extension: real sessions from Steam's reaper processes, and the play time the
sessions do not explain (played while the shell was off) put on the day the game was last played."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "extensions/games/scripts/steam-activity.py"
spec = importlib.util.spec_from_file_location("steam_activity", SCRIPT)
sa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sa)

NOW = 1_800_000_000


def empty() -> dict:
    return {"snapshot": {}, "days": {}, "sessions": {}, "active": {}}


def day(ts: int) -> str:
    return datetime.fromtimestamp(ts).date().isoformat()


class Sessions(unittest.TestCase):
    def poll(self, state, now, running):
        with mock.patch.object(sa, "running_app_ids", return_value=set(running)):
            sa.poll(state, now)

    def test_a_game_seen_then_gone_leaves_a_session(self):
        s = empty()
        self.poll(s, NOW, {"10"})
        self.poll(s, NOW + 120, {"10"})
        self.assertEqual(s["active"]["10"], {"start": NOW, "seen": NOW + 120})
        self.poll(s, NOW + 240, set())
        self.assertEqual(s["sessions"]["10"], [{"start": NOW, "end": NOW + 120}])
        self.assertEqual(s["active"], {})

    def test_a_session_under_a_minute_is_not_kept(self):
        s = empty()
        self.poll(s, NOW, {"10"})
        self.poll(s, NOW + 30, {"10"})
        self.poll(s, NOW + 60, set())
        self.assertNotIn("10", s["sessions"])

    def test_a_long_gap_closes_the_session_at_the_last_sight(self):
        # The shell was off (or asleep) longer than POLL_GAP: the game is still running, but what happened in between
        # is not a session we saw; a new one starts
        s = empty()
        self.poll(s, NOW, {"10"})
        self.poll(s, NOW + 100, {"10"})
        later = NOW + 100 + sa.POLL_GAP + 1
        self.poll(s, later, {"10"})
        self.assertEqual(s["sessions"]["10"], [{"start": NOW, "end": NOW + 100}])
        self.assertEqual(s["active"]["10"], {"start": later, "seen": later})

    def test_tracked_time_is_clipped_to_the_window_and_counts_the_running_one(self):
        s = empty()
        s["sessions"]["10"] = [{"start": NOW, "end": NOW + 600}]
        s["active"]["10"] = {"start": NOW + 1000, "seen": NOW + 1300}
        self.assertEqual(sa.tracked_seconds(s, "10", NOW + 300, NOW + 1200), 300 + 200)
        self.assertEqual(sa.tracked_seconds(s, "99", NOW, NOW + 1000), 0)


class Snapshot(unittest.TestCase):
    def test_the_first_snapshot_is_only_a_baseline(self):
        s = empty()
        sa.snapshot(s, NOW, [[10, 500, NOW - 86400]])
        self.assertEqual(s["snapshot"]["10"], [500, NOW])
        self.assertEqual(s["days"], {})

    def test_play_with_the_shell_off_goes_to_the_last_played_day(self):
        s = empty()
        s["snapshot"]["10"] = [500, NOW - 7 * 86400]
        last = NOW - 2 * 86400
        sa.snapshot(s, NOW, [[10, 560, last]])
        self.assertEqual(s["days"]["10"], {day(last): 60})
        self.assertEqual(s["snapshot"]["10"], [560, NOW])

    def test_what_the_sessions_saw_is_not_counted_twice(self):
        s = empty()
        s["snapshot"]["10"] = [500, NOW - 86400]
        s["sessions"]["10"] = [{"start": NOW - 3600, "end": NOW - 1800}]  # 30 minutes seen
        sa.snapshot(s, NOW, [[10, 560, NOW - 1800]])
        self.assertEqual(s["days"]["10"], {day(NOW - 1800): 30})

    def test_all_of_it_seen_adds_nothing_and_a_minute_of_rounding_is_ignored(self):
        s = empty()
        s["snapshot"]["10"] = [500, NOW - 86400]
        s["sessions"]["10"] = [{"start": NOW - 3600, "end": NOW - 60}]  # 59 minutes seen, Steam says 60
        sa.snapshot(s, NOW, [[10, 560, NOW - 60]])
        self.assertEqual(s["days"], {})

    def test_an_old_scalar_or_broken_baseline_is_replaced_without_counting(self):
        # From since=0 the sessions would swallow the whole delta (and leave the heatmap empty): baseline only
        for prev in (500, [500, 0], [500], "x", [None, None]):
            s = empty()
            s["snapshot"]["10"] = prev
            sa.snapshot(s, NOW, [[10, 900, NOW]])
            self.assertEqual(s["days"], {}, prev)
            self.assertEqual(s["snapshot"]["10"], [900, NOW], prev)

    def test_no_change_keeps_the_baseline_time(self):
        s = empty()
        s["snapshot"]["10"] = [500, NOW - 86400]
        sa.snapshot(s, NOW, [[10, 500, NOW - 86400]])
        self.assertEqual(s["snapshot"]["10"], [500, NOW - 86400])

    def test_malformed_entries_are_skipped(self):
        s = empty()
        sa.snapshot(s, NOW, [[10], "x", None, ["a", "b", "c"], [11, 30, None]])
        self.assertEqual(list(s["snapshot"]), ["11"])


class Prune(unittest.TestCase):
    def test_keeps_about_a_year(self):
        s = empty()
        old, recent = NOW - (sa.KEEP_DAYS + 5) * 86400, NOW - 86400
        s["days"] = {"10": {day(old): 30, day(recent): 20}, "11": {day(old): 5}}
        s["sessions"] = {"10": [{"start": old, "end": old + 600}, {"start": recent, "end": recent + 600}],
                         "11": [{"start": old, "end": old + 600}]}
        sa.prune(s, NOW)
        self.assertEqual(s["days"], {"10": {day(recent): 20}})
        self.assertEqual(s["sessions"], {"10": [{"start": recent, "end": recent + 600}]})


class Command(unittest.TestCase):
    """The script as the extension runs it, in an isolated state folder (Steam is not running there)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        self.env = {**os.environ, "HOME": self.tmp.name, "XDG_STATE_HOME": str(self.state)}

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, *args, stdin=""):
        p = subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin, env=self.env,
                           capture_output=True, text=True, check=True)
        return json.loads(p.stdout)

    def test_snapshot_reads_the_library_from_stdin(self):
        games = json.dumps([[10, 500, 0], [20, 30, 0]])
        out = self.run_script("snapshot", stdin=games)
        self.assertEqual(out, {"days": {}, "sessions": {}, "active": {}})
        saved = json.loads((self.state / "sylenara/steam-activity.json").read_text())
        self.assertEqual(sorted(saved["snapshot"]), ["10", "20"])

    def test_a_broken_state_file_starts_again(self):
        (self.state / "sylenara").mkdir()
        (self.state / "sylenara/steam-activity.json").write_text("[not json")
        self.assertEqual(self.run_script("poll"), {"days": {}, "sessions": {}, "active": {}})

    def test_bad_json_on_stdin_is_an_empty_library(self):
        self.assertEqual(self.run_script("snapshot", stdin="{nope")["days"], {})


if __name__ == "__main__":
    unittest.main()
