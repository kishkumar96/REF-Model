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

WIND_COLS = ["WindSpeed", "Danger", "Country", "Buildings", "Population"]
REGION_COLS = ["Country", "Region", "Overall_Winds", "Max_WindSpeed_knots", "Exposed_Population",
               "Population_in_Track_Uncertainty", "Population_in_Floodplains", "Buildings_in_Floodplains",
               "Exposed_Schools", "Schools_in_Track_Uncertainty"]
KT = {"Possible Gale Winds": 34, "Gale Winds": 34, "Possible Storm Winds": 48, "Storm Winds": 48,
      "Possible Hurricane Winds": 64, "Hurricane Winds": 64}
GOOD = {"Forecast_Points": 21, "Percent_With_Max_Wind_Data": 100, "Percent_With_Gale_Wind_Data": 100,
        "Percent_With_Storm_Wind_Data": 80, "Percent_With_Hurricane_Wind_Data": 50, "Max_Wind_Speed": 90,
        "Average_Max_Wind_Speed": 70, "Summary": "High wind radius data for 100% of forecast points"}
MISSING = dict(GOOD, Percent_With_Max_Wind_Data=0, Percent_With_Gale_Wind_Data=0, Percent_With_Storm_Wind_Data=0,
               Percent_With_Hurricane_Wind_Data=0, Summary="Missing wind radius data")


def exp(country, cls, people, kt=None, region=None):
    """one exposed class of a country, and one region holding it"""
    return (country, cls, people, KT.get(cls, 0) if kt is None else kt, region or f"{cls[:6]}-{country[:4]}")


CK_STORM = [exp("Cook Islands", "Storm Winds", 463, region="Pukapuka")]
CK_POSS_STORM = [exp("Cook Islands", "Possible Storm Winds", 338, region="Manihiki"),
                 exp("Cook Islands", "Gale Winds", 533, region="Pukapuka")]
CK_GALE = [exp("Cook Islands", "Gale Winds", 463, region="Pukapuka")]
CK_CLEAR = []
SAMOA = [exp("Samoa", "Gale Winds", 90000, region="Upolu")]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {"PUBLISH_COUNTRIES": "3", "ALERT_STATE_FILE": os.path.join(self.tmp.name, "state.json"),
                    "REF_TRACK_LOOKUP": "0"}
        self.hour = 0

    def run_folder(self, exposures, quality=GOOD, hours_back=None):
        """a run folder 6 h after the previous one (or hours_back before the first)"""
        h = self.hour if hours_back is None else -hours_back
        if hours_back is None:
            self.hour += 6
        stamp = f"202611{15 + (h + 48) // 24 - 2:02d}{(h + 48) % 24:02d}"
        d = os.path.join(self.tmp.name, f"{stamp}_Xavier_{stamp[:8]}T{stamp[8:]}0000Z")
        os.makedirs(d)

        def write(name, cols, rows):
            with open(os.path.join(d, name), "w", encoding="utf-8-sig", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=cols)
                w.writeheader()
                w.writerows(rows)
        wind = [{"WindSpeed": kt or "", "Danger": cls, "Country": c, "Buildings": people, "Population": people}
                for c, cls, people, kt, _ in exposures]
        wind.append({"WindSpeed": "", "Danger": "Not exposed", "Country": "Cook Islands", "Buildings": 9999,
                     "Population": 9999})
        regions = [{"Country": c, "Region": r, "Overall_Winds": cls, "Max_WindSpeed_knots": kt,
                    "Exposed_Population": 0 if cls == "Track Uncertainty" else people,
                    "Population_in_Track_Uncertainty": people if cls == "Track Uncertainty" else 0,
                    "Population_in_Floodplains": 0, "Buildings_in_Floodplains": 0, "Exposed_Schools": 0,
                    "Schools_in_Track_Uncertainty": 0} for c, cls, people, kt, r in exposures]
        regions.append({"Country": "Cook Islands", "Region": "Rarotonga"})
        write("total-by-windspeed.csv", WIND_COLS, wind)
        write("regional-summary.csv", REGION_COLS, regions)
        if quality:
            write("hazard-intensity-metadata.csv", list(quality), [quality])
        return d

    def replay(self, *runs, env=None):
        """changes after each run, as if each alert had been delivered"""
        state, out = {}, []
        for run in runs:
            exposures, quality = run if isinstance(run, tuple) else (run, GOOD)
            ev = ref_alert.evaluate(self.run_folder(exposures, quality), state, env or self.env)
            state["xavier"] = ev["storm_state"]
            out.append([k for k, _, _ in ev["changes"]])
        return out


class DataSeparation(Base):
    def test_a_withheld_country_never_appears_in_the_card_or_the_email(self):
        ev = ref_alert.evaluate(self.run_folder(CK_STORM + SAMOA), {}, self.env)
        blob = json.dumps(ev["card"]) + ev["text"]
        for word in ("Samoa", "Upolu", "90,000"):
            self.assertNotIn(word, blob)
        self.assertIn("Cook Islands", blob)

    def test_a_released_country_does_appear(self):
        self.env["PUBLISH_COUNTRIES"] = "3,5"
        self.assertIn("Samoa", ref_alert.evaluate(self.run_folder(CK_STORM + SAMOA), {}, self.env)["text"])

    def test_an_unrecognised_country_is_dropped(self):
        self.env["PUBLISH_COUNTRIES"] = "1,2,3,4,5"
        ev = ref_alert.evaluate(self.run_folder(CK_STORM + [exp("Atlantis", "Gale Winds", 5)]), {}, self.env)
        self.assertNotIn("Atlantis", json.dumps(ev["card"]) + ev["text"])

    def test_withholding_a_country_later_says_nothing_about_it(self):
        both = dict(self.env, PUBLISH_COUNTRIES="3,5")
        state = {}
        for env in (both, self.env, self.env, self.env):      # Samoa released, then withheld for 3 tracks
            ev = ref_alert.evaluate(self.run_folder(CK_STORM + SAMOA), state, env)
            state["xavier"] = ev["storm_state"]
            if env is not both:
                self.assertNotIn("Samoa", json.dumps(ev["card"]) + ev["text"])
        self.assertNotIn("Samoa", json.dumps(state))

    def test_the_default_publish_list_matches_push_runs(self):
        self.assertEqual(ref_alert.publish_ids({}), {3, 5})


class Wording(Base):
    def test_possible_is_kept_in_the_headline_the_country_label_and_the_breakdown(self):
        ev = ref_alert.evaluate(self.run_folder(CK_POSS_STORM), {}, self.env)
        self.assertEqual(ev["title"], "TC Xavier: possible storm-force winds (≥48 kt) forecast for Cook Islands")
        self.assertIn("Cook Islands: Possible storm-force winds", ev["text"])
        self.assertIn("338 people · 338 buildings in possible storm-force winds (≥48 kt)", ev["text"])
        self.assertIn("533 people · 533 buildings in gale-force winds (≥34 kt)", ev["text"])

    def test_class_speeds_are_thresholds_never_upper_limits(self):
        ev = ref_alert.evaluate(self.run_folder(CK_POSS_STORM), {}, self.env)
        blob = json.dumps(ev["card"], ensure_ascii=False) + ev["text"]
        self.assertNotIn("up to", blob)
        self.assertNotIn("km/h", blob)
        self.assertIn("≥48 kt", blob)

    def test_the_radius_of_maximum_winds_carries_its_peak_and_band(self):
        c = ref_alert.summarise(self.run_folder([exp("Cook Islands", "Radius of Maximum Winds", 70, kt=50)]), {3})
        self.assertEqual(c["Cook Islands"]["band"], 3)
        self.assertIn("forecast peak about 50 kt", ref_alert.country_label(c["Cook Islands"]))

    def test_possible_hurricane_is_a_hurricane_class(self):
        c = ref_alert.summarise(self.run_folder([exp("Cook Islands", "Possible Hurricane Winds", 9)]), {3})
        self.assertEqual(c["Cook Islands"]["band"], 4)
        self.assertEqual(ref_alert.country_label(c["Cook Islands"]), "possible hurricane-force winds")

    def test_track_uncertainty_alone(self):
        ev = ref_alert.evaluate(self.run_folder([exp("Cook Islands", "Track Uncertainty", 249)]), {}, self.env)
        self.assertIn("inside the track uncertainty only", ev["title"])

    def test_floodplains_are_not_called_a_flood_forecast(self):
        self.assertIn("not a flood forecast", ref_alert.evaluate(self.run_folder(CK_STORM), {}, self.env)["text"])

    def test_a_next_step_is_given(self):
        ev = ref_alert.evaluate(self.run_folder(CK_STORM), {}, self.env)
        self.assertIn("follow the national meteorological service", ev["text"])

    def test_the_forecast_window_comes_from_the_track_record(self):
        track = {"geometry": {"features": [{"properties": {"Time": "2026-11-16T12:00:00Z"}},
                                           {"properties": {"Time": "2026-11-21T00:00:00Z"}}]}}
        ev = ref_alert.evaluate(self.run_folder(CK_STORM), {}, self.env, track=track)
        self.assertIn("Forecast track 16 Nov 12:00 to 21 Nov 00:00 UTC", ev["text"])

    def test_no_track_record_says_so(self):
        self.assertIn("window not available", ref_alert.evaluate(self.run_folder(CK_STORM), {}, self.env)["text"])


class ReviewFixes(Base):
    def test_an_unknown_wind_class_is_flagged_not_called_gale_force(self):
        ev = ref_alert.evaluate(self.run_folder([exp("Cook Islands", "Extreme Winds", 120, kt=0)]), {}, self.env)
        blob = json.dumps(ev["card"], ensure_ascii=False) + ev["text"]
        self.assertNotIn("gale-force", blob)
        self.assertIn("unrecognised wind class (\u201cExtreme Winds\u201d)", blob)
        self.assertIn("does not recognise (Extreme Winds)", ev["quality_warning"])
        self.assertTrue(ev["teams_due"])                # still counted as exposure: never silently dropped
        self.assertNotIn("hazard data incomplete", ev["title"])

    def test_a_known_class_raises_no_class_warning(self):
        ev = ref_alert.evaluate(self.run_folder(CK_STORM), {}, self.env)
        self.assertIsNone(ev["quality_warning"])

    def test_the_email_says_no_teams_post_only_when_there_is_none(self):
        state = {}
        ev = ref_alert.evaluate(self.run_folder(CK_STORM), state, self.env)
        state["xavier"] = ev["storm_state"]
        quiet = ref_alert.evaluate(self.run_folder(CK_STORM), state, self.env)
        self.assertIn("(no Teams post)", quiet["text"])
        every = ref_alert.evaluate(self.run_folder(CK_STORM), state, dict(self.env, TEAMS_ONLY_ON_CHANGE="0"))
        self.assertTrue(every["teams_due"])
        self.assertIn("No significant change", every["text"])
        self.assertNotIn("no Teams post", every["text"])

    def test_the_subtitle_reads_as_people_in_the_radius_of_maximum_winds(self):
        ev = ref_alert.evaluate(self.run_folder([exp("Cook Islands", "Radius of Maximum Winds", 70, kt=50),
                                                 exp("Cook Islands", "Gale Winds", 1, region="Aitu")]), {}, self.env)
        subtitle = ref_alert.headline("Xavier", ev["current"])[1]
        self.assertEqual(subtitle, "Cook Islands: 70 people in the radius of maximum winds; "
                                   "1 person in gale-force winds.")
        self.assertNotIn("winds winds", subtitle)


class WarningLinks(Base):
    def test_off_by_default(self):
        ev = ref_alert.evaluate(self.run_folder(CK_STORM), {}, self.env)
        self.assertNotIn("Official warnings", json.dumps(ev["card"]) + ev["text"])

    def test_on_when_asked(self):
        self.env["REF_WARNING_LINKS"] = "1"
        ev = ref_alert.evaluate(self.run_folder(CK_STORM), {}, self.env)
        self.assertIn("[RSMC Nadi (Fiji Meteorological Service)](https://www.met.gov.fj)", json.dumps(ev["card"]))
        self.assertIn("RSMC Nadi (Fiji Meteorological Service) <https://www.met.gov.fj>", ev["text"])


class Changes(Base):
    def test_first_then_silent_when_nothing_changes(self):
        self.assertEqual(self.replay(CK_STORM, CK_STORM), [["first"], []])

    def test_a_rise_is_reported_at_once(self):
        self.assertEqual(self.replay(CK_GALE, CK_STORM), [["first"], ["up"]])

    def test_possible_and_definite_share_a_band(self):
        possible = [exp("Cook Islands", "Possible Storm Winds", 463, region="Pukapuka")]
        self.assertEqual(self.replay(CK_STORM, possible), [["first"], []])

    def test_a_one_track_dip_is_not_reported_and_does_not_reset_the_baseline(self):
        self.assertEqual(self.replay(CK_STORM, CK_GALE, CK_STORM), [["first"], [], []])

    def test_a_drop_that_lasts_two_tracks_is_reported(self):
        self.assertEqual(self.replay(CK_STORM, CK_GALE, CK_GALE), [["first"], [], ["down"]])

    def test_clearing_only_after_two_tracks_and_worded_carefully(self):
        self.assertEqual(self.replay(CK_STORM, CK_CLEAR, CK_CLEAR), [["first"], [], ["outside"]])
        state = {}
        for rows in (CK_STORM, CK_CLEAR, CK_CLEAR):
            ev = ref_alert.evaluate(self.run_folder(rows), state, self.env)
            state["xavier"] = ev["storm_state"]
        self.assertIn("no exposure identified in the current REF wind and track-uncertainty footprints", ev["text"])
        self.assertNotIn("no longer affected", ev["text"])

    def test_a_one_track_absence_is_not_new_when_it_comes_back(self):
        self.assertEqual(self.replay(CK_STORM, CK_CLEAR, CK_STORM), [["first"], [], []])

    def test_people_must_change_by_the_percentage_and_the_floor(self):
        small, a_bit, much = ([exp("Cook Islands", "Storm Winds", n, region="Pukapuka")] for n in (100, 140, 400))
        self.assertEqual(self.replay(small, a_bit, much), [["first"], [], ["higher"]])

    def test_a_region_without_people_entering_the_wind_areas_is_not_news(self):
        motu = CK_STORM + [exp("Cook Islands", "Gale Winds", 0, region="Motu Tou")]
        self.assertEqual(self.replay(CK_STORM, motu), [["first"], []])

    def test_nothing_is_said_about_a_storm_that_never_touches_a_released_country(self):
        self.assertEqual(self.replay(CK_CLEAR, CK_CLEAR), [[], []])


class HazardQuality(Base):
    def test_missing_wind_radii_is_news_and_is_said_up_front(self):
        self.assertEqual(self.replay(CK_STORM, (CK_STORM, MISSING)), [["first"], ["data"]])
        ev = ref_alert.evaluate(self.run_folder(CK_CLEAR, MISSING), {}, self.env)
        self.assertIn("hazard data incomplete", ev["title"])
        self.assertIn("Missing wind radius data", ev["text"])

    def test_missing_data_does_not_count_towards_a_drop_or_clearing(self):
        runs = [CK_STORM, (CK_CLEAR, MISSING), (CK_CLEAR, MISSING), (CK_CLEAR, MISSING), CK_STORM]
        self.assertEqual(self.replay(*runs), [["first"], ["data"], [], [], ["data"]])

    def test_the_banner_is_never_green_when_the_data_is_incomplete(self):
        ev = ref_alert.evaluate(self.run_folder(CK_CLEAR, MISSING), {}, self.env)
        self.assertEqual(ev["card"]["body"][0]["style"], "warning")

    def test_an_old_run_without_the_metadata_file_gets_a_note_not_a_warning(self):
        ev = ref_alert.evaluate(self.run_folder(CK_STORM, quality=None), {}, self.env)
        self.assertIsNone(ev["quality_warning"])
        self.assertIn("quality not reported", ev["text"])


class Advise(Base):
    def setUp(self):
        super().setUp()
        self.env.update(NOTIFY_EMAIL="a@example.org", TEAMS_WEBHOOK_URL="https://example.invalid/hook")
        self.emails, self.cards = [], []
        self.teams_ok = self.email_ok = True
        p1 = unittest.mock.patch.object(notify_email, "send", self.fake_email)
        p2 = unittest.mock.patch.object(notify_email, "send_teams", self.fake_teams)
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)

    def fake_email(self, subject, body, env=None):
        self.emails.append(subject)
        return (self.email_ok, "fake")

    def fake_teams(self, subject, body, env=None, card=None, **kw):
        self.cards.append(card)
        return (self.teams_ok, "fake")

    def advise(self, rows, quality=GOOD):
        return ref_alert.cmd_advise(self.run_folder(rows, quality), "77", self.env)

    def test_a_change_goes_to_email_and_teams_as_a_card(self):
        self.assertEqual(self.advise(CK_STORM), 0)
        self.assertEqual(len(self.emails), 1)
        self.assertIn("Track 77", json.dumps(self.cards[0]))

    def test_no_change_is_email_only(self):
        self.advise(CK_STORM); self.advise(CK_STORM)
        self.assertEqual((len(self.emails), len(self.cards)), (2, 1))

    def test_teams_only_a_quiet_run_is_done_not_a_failure(self):
        del self.env["NOTIFY_EMAIL"]
        self.assertEqual(self.advise(CK_STORM), 0)
        self.assertEqual(self.advise(CK_STORM), 0)       # nothing due: exit 0, so no plain message follows
        self.assertEqual(len(self.cards), 1)

    def test_teams_only_a_lasting_drop_is_reported(self):
        del self.env["NOTIFY_EMAIL"]
        for rows in (CK_STORM, CK_GALE, CK_GALE):
            self.assertEqual(self.advise(rows), 0)
        self.assertEqual(len(self.cards), 2)
        self.assertIn("DOWN", json.dumps(self.cards[1]))

    def test_teams_on_every_run_when_asked(self):
        self.env["TEAMS_ONLY_ON_CHANGE"] = "0"
        self.advise(CK_STORM); self.advise(CK_STORM)
        self.assertEqual(len(self.cards), 2)

    def test_an_undelivered_card_is_exit_1_and_the_same_run_is_sent_on_retry(self):
        self.teams_ok = False
        d = self.run_folder(CK_STORM)
        self.assertEqual(ref_alert.cmd_advise(d, "77", self.env), 1)
        self.teams_ok = True
        self.assertEqual(ref_alert.cmd_advise(d, "77", self.env), 0)
        self.assertEqual(len(self.cards), 2)
        self.assertIn("FIRST", json.dumps(self.cards[1]))

    def test_a_failed_email_beside_a_posted_card_is_not_retried(self):
        self.email_ok = False
        self.assertEqual(self.advise(CK_STORM), 0)

    def test_email_only_and_it_failed_is_exit_1(self):
        del self.env["TEAMS_WEBHOOK_URL"]
        self.email_ok = False
        self.assertEqual(self.advise(CK_STORM), 1)

    def test_a_repair_upload_of_the_same_run_sends_nothing_again(self):
        d = self.run_folder(CK_STORM)
        ref_alert.cmd_advise(d, "77", self.env); ref_alert.cmd_advise(d, "77", self.env)
        self.assertEqual((len(self.emails), len(self.cards)), (1, 1))

    def test_an_older_run_retried_after_a_newer_one_is_superseded(self):
        self.advise(CK_STORM)
        older = self.run_folder(CK_GALE, hours_back=6)
        self.assertEqual(ref_alert.cmd_advise(older, "76", self.env), 0)
        self.assertEqual(len(self.emails), 1)

    def test_missing_hazard_data_is_sent_even_with_no_exposure(self):
        self.advise(CK_CLEAR, quality=MISSING)
        self.assertEqual((len(self.emails), len(self.cards)), (1, 1))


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
        # posted as given, plus the text Teams shows where it cannot draw a card (pop-ups, the missed-activity email)
        self.assertEqual(seen["body"]["attachments"][0]["content"], {"fallbackText": "[REF pipeline] s", **card})
        self.assertNotIn("fallbackText", card)


class Dashboard(Base):
    def test_the_buttons_open_the_live_dashboard_country_page(self):
        ev = ref_alert.evaluate(self.run_folder(CK_STORM), {}, self.env)
        self.assertEqual([a["url"] for a in ev["card"]["actions"]],
                         ["https://opmthredds.gem.spc.int/partner2/cook-islands"])


if __name__ == "__main__":
    unittest.main()
