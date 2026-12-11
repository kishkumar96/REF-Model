"""ref_alert.py on small made-up run folders: nothing here touches the network or a real credential.

  python3 -m unittest discover -s tests -v
"""
import csv
import json
import os
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import notify_email  # noqa: E402
import ref_alert  # noqa: E402

COLS = ["Country", "Region", "Overall_Winds", "Max_WindSpeed_knots", "Max_WindSpeed_kmph", "Exposed_Buildings",
        "Exposed_Population", "Population_in_Track_Uncertainty", "Buildings_In_Track_Uncertainty",
        "Population_in_Floodplains", "Exposed_Schools", "Schools_in_Track_Uncertainty"]


def row(country, region, winds="", kt=0, people=0, cone=0, schools=0):
    return {"Country": country, "Region": region, "Overall_Winds": winds, "Max_WindSpeed_knots": kt or "",
            "Max_WindSpeed_kmph": round(kt * 1.852) if kt else "", "Exposed_Buildings": people,
            "Exposed_Population": people, "Population_in_Track_Uncertainty": cone,
            "Buildings_In_Track_Uncertainty": cone, "Population_in_Floodplains": 0, "Exposed_Schools": schools,
            "Schools_in_Track_Uncertainty": 0}


CK_STORM = [row("Cook Islands", "Pukapuka", "Storm Winds", 50, 463, schools=1), row("Cook Islands", "Rarotonga")]
CK_GALE = [row("Cook Islands", "Pukapuka", "Gale Winds", 40, 463), row("Cook Islands", "Rarotonga")]
SAMOA = [row("Samoa", "Upolu", "Gale Winds", 40, 90000)]
CK_CLEAR = [row("Cook Islands", "Pukapuka"), row("Cook Islands", "Rarotonga")]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {"PUBLISH_COUNTRIES": "3", "ALERT_STATE_FILE": os.path.join(self.tmp.name, "state.json")}
        self.hour = 0

    def run_folder(self, rows):
        """a run folder 6 h after the previous one"""
        stamp = f"202611{15 + self.hour // 24:02d}{self.hour % 24:02d}"
        d = os.path.join(self.tmp.name, f"{stamp}_Xavier_{stamp[:8]}T{stamp[8:]}0000Z")
        self.hour += 6
        os.makedirs(d)
        with open(os.path.join(d, "regional-summary.csv"), "w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=COLS)
            w.writeheader()
            w.writerows(rows)
        return d

    def replay(self, *runs):
        """changes after each run, as if each alert had been delivered"""
        state, out = {}, []
        for rows in runs:
            ev = ref_alert.evaluate(self.run_folder(rows), state, self.env)
            state["xavier"] = ev["storm_state"]
            out.append([k for k, _, _ in ev["changes"]])
        return out


class DataSeparation(Base):
    def test_a_withheld_country_never_appears_in_the_card_or_the_email(self):
        ev = ref_alert.evaluate(self.run_folder(CK_STORM + SAMOA), {}, self.env)
        blob = json.dumps(ev["card"]) + ev["text"]
        self.assertNotIn("Samoa", blob)
        self.assertNotIn("Upolu", blob)
        self.assertNotIn("90,000", blob)
        self.assertIn("Cook Islands", blob)

    def test_a_released_country_does_appear(self):
        self.env["PUBLISH_COUNTRIES"] = "3,5"
        ev = ref_alert.evaluate(self.run_folder(CK_STORM + SAMOA), {}, self.env)
        self.assertIn("Samoa", ev["text"])

    def test_an_unrecognised_country_is_dropped(self):
        self.env["PUBLISH_COUNTRIES"] = "1,2,3,4,5"
        ev = ref_alert.evaluate(self.run_folder(CK_STORM + [row("Atlantis", "X", "Gale Winds", 40, 5)]), {}, self.env)
        self.assertNotIn("Atlantis", json.dumps(ev["card"]) + ev["text"])

    def test_the_default_publish_list_matches_push_runs(self):
        self.assertEqual(ref_alert.publish_ids({}), {3, 5})


class Bands(Base):
    def test_the_band_comes_from_the_peak_wind_not_the_class_name(self):
        rmw = [row("Cook Islands", "Nassau", "Radius of Maximum Winds", 50, 70)]
        c = ref_alert.summarise(self.run_folder(rmw), {3})["Cook Islands"]
        self.assertEqual(ref_alert.BAND_LABEL[c["band"]], "storm-force winds")

    def test_hurricane_force_from_64_knots(self):
        c = ref_alert.summarise(self.run_folder([row("Cook Islands", "Nassau", "Hurricane Winds", 64, 70)]), {3})
        self.assertEqual(c["Cook Islands"]["band"], 4)

    def test_track_uncertainty_alone_is_its_own_band(self):
        c = ref_alert.summarise(self.run_folder([row("Cook Islands", "Manihiki", "Track Uncertainty", cone=249)]), {3})
        self.assertEqual(c["Cook Islands"]["band"], 1)
        self.assertIn("track uncertainty only", ref_alert.headline("Xavier", c)[0])


class Changes(Base):
    def test_first_then_silent_when_nothing_changes(self):
        self.assertEqual(self.replay(CK_STORM, CK_STORM), [["first"], []])

    def test_a_rise_is_reported_at_once(self):
        self.assertEqual(self.replay(CK_GALE, CK_STORM), [["first"], ["up"]])

    def test_a_one_track_dip_is_not_reported_and_does_not_reset_the_baseline(self):
        # storm -> gale (1 track) -> storm: no "down", and the return is not an "up"
        self.assertEqual(self.replay(CK_STORM, CK_GALE, CK_STORM), [["first"], [], []])

    def test_a_drop_that_lasts_two_tracks_is_reported(self):
        self.assertEqual(self.replay(CK_STORM, CK_GALE, CK_GALE), [["first"], [], ["down"]])

    def test_eased_only_after_two_clear_tracks(self):
        self.assertEqual(self.replay(CK_STORM, CK_CLEAR, CK_CLEAR), [["first"], [], ["eased"]])

    def test_a_one_track_absence_is_not_new_when_it_comes_back(self):
        self.assertEqual(self.replay(CK_STORM, CK_CLEAR, CK_STORM), [["first"], [], []])

    def test_people_must_change_by_the_percentage_and_the_floor(self):
        small = [row("Cook Islands", "Pukapuka", "Storm Winds", 50, 100)]
        a_bit_more = [row("Cook Islands", "Pukapuka", "Storm Winds", 50, 140)]   # +40 %, but only 40 people
        much_more = [row("Cook Islands", "Pukapuka", "Storm Winds", 50, 400)]
        self.assertEqual(self.replay(small, a_bit_more, much_more), [["first"], [], ["higher"]])

    def test_a_region_without_people_entering_the_wind_areas_is_not_news(self):
        motu = CK_STORM + [row("Cook Islands", "Motu Tou", "Gale Winds", 40, 0)]
        self.assertEqual(self.replay(CK_STORM, motu), [["first"], []])

    def test_nothing_is_said_about_a_storm_that_never_touches_a_released_country(self):
        self.assertEqual(self.replay(CK_CLEAR, CK_CLEAR), [[], []])


class Advise(Base):
    def setUp(self):
        super().setUp()
        self.env.update(NOTIFY_EMAIL="a@example.org", TEAMS_WEBHOOK_URL="https://example.invalid/hook")
        self.emails, self.cards = [], []
        self.teams_ok = True
        p1 = unittest.mock.patch.object(notify_email, "send", lambda s, b, env=None: (self.emails.append(s), (True, "fake"))[1])
        p2 = unittest.mock.patch.object(notify_email, "send_teams", self.fake_teams)
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)

    def fake_teams(self, subject, body, env=None, card=None, **kw):
        self.cards.append(card)
        return (self.teams_ok, "fake")

    def advise(self, rows):
        return ref_alert.cmd_advise(self.run_folder(rows), "77", self.env)

    def test_a_change_goes_to_email_and_teams_as_a_card(self):
        self.assertEqual(self.advise(CK_STORM), 0)
        self.assertEqual(len(self.emails), 1)
        self.assertEqual(self.cards[0]["type"], "AdaptiveCard")
        self.assertIn("Track 77", json.dumps(self.cards[0]))

    def test_no_change_is_email_only(self):
        self.advise(CK_STORM)
        self.advise(CK_STORM)
        self.assertEqual((len(self.emails), len(self.cards)), (2, 1))

    def test_teams_on_every_run_when_asked(self):
        self.env["TEAMS_ONLY_ON_CHANGE"] = "0"
        self.advise(CK_STORM)
        self.advise(CK_STORM)
        self.assertEqual(len(self.cards), 2)

    def test_the_buttons_open_the_live_dashboard_country_page(self):
        self.advise(CK_STORM)
        self.assertEqual([a["url"] for a in self.cards[0]["actions"]],
                         ["https://opmthredds.gem.spc.int/partner2/cook-islands"])

    def test_a_card_that_did_not_reach_teams_is_tried_again_next_time(self):
        self.teams_ok = False
        self.advise(CK_STORM)
        self.teams_ok = True
        self.advise(CK_STORM)
        self.assertEqual(len(self.cards), 2)         # the second run is still "first" for Teams

    def test_a_repair_upload_of_the_same_run_sends_nothing_again(self):
        d = self.run_folder(CK_STORM)
        ref_alert.cmd_advise(d, "77", self.env)
        ref_alert.cmd_advise(d, "77", self.env)
        self.assertEqual((len(self.emails), len(self.cards)), (1, 1))

    def test_nothing_delivered_is_exit_1_so_the_watcher_falls_back(self):
        self.env.pop("NOTIFY_EMAIL")
        self.teams_ok = False
        self.assertEqual(self.advise(CK_STORM), 1)


class TeamsCardIsPostedAsGiven(unittest.TestCase):
    def test_send_teams_posts_a_ready_made_card_unchanged(self):
        seen = {}

        class Resp:
            status = 202
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def opener(req, timeout=0):
            seen["body"] = json.loads(req.data)
            return Resp()
        card = {"type": "AdaptiveCard", "version": "1.4", "body": [{"type": "TextBlock", "text": "hi"}]}
        sent, _ = notify_email.send_teams("s", "b", {"TEAMS_WEBHOOK_URL": "https://example.invalid/x"}, opener, card=card)
        self.assertTrue(sent)
        self.assertEqual(seen["body"]["attachments"][0]["content"], card)


if __name__ == "__main__":
    unittest.main()
