"""Offline tests: no API keys, no network, no ffmpeg (the demo covers rendering)."""
from __future__ import annotations

import copy
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

from ugc import brand as brands, captions, costs, pipeline, providers, qa, render, script as scripts, timeline, voice
from ugc.job import STAGES, Job, JobBusy, hold

ROOT = Path(__file__).resolve().parent.parent
BRAND = brands.load(ROOT / "brands", "example")
SCRIPT = json.loads((ROOT / "sample/job/script.json").read_text())
BRIEF = json.loads((ROOT / "sample/job/brief.json").read_text())


class ScriptLintTests(unittest.TestCase):
    def test_sample_script_passes(self):
        r = scripts.lint(SCRIPT, BRAND, 30)
        self.assertTrue(r.ok, r.text())

    def mutate(self, path, value):
        s = copy.deepcopy(SCRIPT)
        target = s
        for k in path[:-1]:
            target = target[k]
        target[path[-1]] = value
        return scripts.lint(s, BRAND, 30)

    def test_banned_word(self):
        r = self.mutate(["hooks", 0, "verbal"], "A guaranteed cold drink.")
        self.assertIn('banned word "guaranteed"', r.text())

    def test_competitor_and_contrast(self):
        r = self.mutate(["body", 0, "line"], "Unlike other bottles, this beats my old Acme Flask.")
        self.assertTrue(any("competitor" in e for e in r.errors))
        self.assertTrue(any("contrast framing" in e for e in r.errors))

    def test_missing_hedge(self):
        r = self.mutate(["body", 4, "line"], "Fully leak-proof, so it rides in my bag.")
        self.assertIn('"leak-proof" needs "lid closed"', r.text())

    def test_pressure_tactic(self):
        r = self.mutate(["ctas", 0, "verbal"], "Buy now, only 3 left!")
        self.assertTrue(any("pressure tactic" in e for e in r.errors))

    def test_hook_needs_all_three_layers(self):
        r = self.mutate(["hooks", 1, "visual"], "")
        self.assertIn("hook_b: hook missing visual", r.text())

    def test_too_long_for_slot(self):
        r = self.mutate(["body", 0, "line"], " ".join(["word"] * 60))
        self.assertTrue(any("runs ~" in e and "cut words" in e for e in r.errors))

    def test_parse_strips_fences(self):
        self.assertEqual(scripts.parse('```json\n{"a": 1}\n```'), {"a": 1})


class TimingAndCaptionTests(unittest.TestCase):
    def test_chars_to_words(self):
        align = {"characters": list("Hi there"),
                 "character_start_times_seconds": [0, .1, .2, .3, .4, .5, .6, .7],
                 "character_end_times_seconds": [.1, .2, .3, .4, .5, .6, .7, .8]}
        self.assertEqual(voice.chars_to_words(align, offset=10),
                         [{"word": "Hi", "start": 10, "end": 10.2}, {"word": "there", "start": 10.3, "end": 10.8}])

    @staticmethod
    def align(text, starts=None, ends=None):
        n = len(text)
        return {"characters": list(text),
                "character_start_times_seconds": starts or [round(i * 0.1, 3) for i in range(n)],
                "character_end_times_seconds": ends or [round(i * 0.1 + 0.08, 3) for i in range(n)]}

    def test_alignment_is_validated(self):
        good = self.align("Hi there")
        voice.validate_alignment(good, "Hi there")
        voice.validate_alignment(self.align("hi, there!"), "Hi there.")   # case and punctuation don't count
        bad = [
            None, {},
            {**good, "character_end_times_seconds": good["character_end_times_seconds"][:7]},   # ragged arrays
            {"characters": [], "character_start_times_seconds": [], "character_end_times_seconds": []},
            {k: v for k, v in good.items() if k != "characters"},
            {**good, "character_start_times_seconds": [0.5] * 8},                              # start after end
        ]
        for a in bad:
            with self.assertRaises(ValueError, msg=a):
                voice.validate_alignment(a, "Hi there")
        with self.assertRaises(ValueError):
            voice.validate_alignment(good, "Hi there friend")             # covers fewer words than the line

    def test_alignment_words_must_match_the_line_in_order(self):
        # Same word count, different words: a count check alone would pass this.
        with self.assertRaises(ValueError) as e:
            voice.validate_alignment(self.align("Hi where"), "Hi there")
        self.assertIn("differ", str(e.exception))
        with self.assertRaises(ValueError):
            voice.validate_alignment(self.align("there Hi"), "Hi there")  # right words, wrong order

    def test_alignment_timing_must_run_forward_with_real_durations(self):
        n = len("Hi there")
        zero = self.align("Hi there", [0.0] * n, [0.0] * n)                # every word zero length
        backwards = self.align("Hi there", [round(0.7 - i * 0.1, 3) for i in range(n)],
                               [round(0.78 - i * 0.1, 3) for i in range(n)])
        for a in (zero, backwards):
            with self.assertRaises(ValueError, msg=a):
                voice.validate_alignment(a, "Hi there")

    def test_infinite_or_nan_timestamps_are_rejected(self):
        n = len("Hi there")
        starts = [round(i * 0.1, 3) for i in range(n)]
        ends = [round(i * 0.1 + 0.08, 3) for i in range(n)]
        for bad in (float("inf"), float("nan")):
            e2 = ends[:-1] + [bad]
            with self.assertRaises(ValueError, msg=bad):
                voice.validate_alignment(self.align("Hi there", starts, e2), "Hi there")
        words = [{"word": "Hi", "start": 0.0, "end": 0.2}, {"word": "there", "start": 0.3, "end": float("inf")}]
        self.assertTrue(voice.timing_problems(words))

    def test_words_must_end_inside_the_line_audio(self):
        words = [{"word": "Hi", "start": 1.0, "end": 1.2}, {"word": "there", "start": 1.3, "end": 2.9}]
        voice.check_within(words, 1.0, 2.0)                       # ends at 2.9 <= 1.0 + 2.0 + tolerance
        with self.assertRaises(ValueError):
            voice.check_within(words, 1.0, 1.5)                   # audio stops at 2.5s
        lines = [{"line": "Hi there", "start": 1.0, "end": 2.5}]
        self.assertTrue(any("past the line" in p for p in qa.check_words([dict(w, line=0) for w in words], lines)))

    def test_qa_rechecks_words_against_lines(self):
        lines = scripts.assemble(SCRIPT, "hook_a", "cta_a")
        ws = voice.estimate_timing(lines)
        self.assertEqual(qa.check_words(ws, lines), [])
        swapped = copy.deepcopy(ws)
        swapped[1]["word"] = "nonsense"
        self.assertTrue(any("differ" in p for p in qa.check_words(swapped, lines)))
        overlap = copy.deepcopy(ws)
        overlap[3]["start"] = overlap[2]["start"]
        self.assertTrue(any("before the previous word ends" in p for p in qa.check_words(overlap, lines)))
        flat = copy.deepcopy(ws)
        flat[0]["end"] = flat[0]["start"]
        self.assertTrue(any("no duration" in p for p in qa.check_words(flat, lines)))
        self.assertTrue(any("line 0 has no timed words" in p
                            for p in qa.check_words([w for w in ws if w["line"] != 0], lines)))

    def test_chunks_break_on_punctuation_and_lines(self):
        ws = [{"word": w, "line": ln} for w, ln in [("I", 0), ("left", 0), ("this.", 0), ("Every", 1), ("bottle", 1),
                                                     ("I", 1), ("owned", 1)]]
        self.assertEqual([[w["word"] for w in c] for c in captions.chunks(ws, 3)],
                         [["I", "left", "this."], ["Every", "bottle", "I"], ["owned"]])

    def test_ass_has_highlight_overlays_and_disclaimer(self):
        lines = scripts.assemble(SCRIPT, "hook_a", "cta_a")
        ws = voice.estimate_timing(lines)
        total = lines[-1]["end"] + scripts.TAIL_SEC
        ass = captions.build(ws, timeline.overlays(lines, SCRIPT["disclaimers"], total))
        self.assertIn("PlayResY: 1920", ass)
        self.assertIn("Cold for 24 hours?", ass)                 # hook card
        self.assertIn(SCRIPT["disclaimers"][0], ass)
        self.assertEqual(ass.count(",Caption,"), len(ws))        # one event per spoken word
        self.assertIn("(", captions.esc("{x}"))                  # braces can't inject ASS tags

    def test_storyboard_and_lint_agree_on_length(self):
        lines = scripts.assemble(SCRIPT, "hook_a", "cta_a")
        est = scripts.estimate_seconds(copy.deepcopy(lines))
        voice.estimate_timing(lines)
        self.assertAlmostEqual(est, lines[-1]["end"] + scripts.TAIL_SEC, delta=0.3)


class DisclaimerTests(unittest.TestCase):
    def build(self, required, total_shift=0.0):
        lines = scripts.assemble(SCRIPT, "hook_a", "cta_a")
        ws = voice.estimate_timing(lines)
        total = lines[-1]["end"] + scripts.TAIL_SEC
        return captions.build(ws, timeline.overlays(lines, required, total + total_shift)), total

    def test_brand_disclaimers_are_required_even_if_the_script_drops_them(self):
        no_disclaimers = {**SCRIPT, "disclaimers": []}
        req = pipeline.required_disclaimers(BRAND, no_disclaimers)
        self.assertEqual(req, BRAND.disclaimers)
        self.assertTrue(req)
        both = pipeline.required_disclaimers(BRAND, SCRIPT)
        self.assertEqual(both, BRAND.disclaimers + SCRIPT["disclaimers"])

    def test_qa_checks_each_disclaimer_as_a_timed_event(self):
        req = pipeline.required_disclaimers(BRAND, SCRIPT)
        ass, total = self.build(req)
        self.assertEqual(qa.check_disclaimers(ass, req, total), [])
        ass_missing, _ = self.build(req[:1])
        self.assertIn("missing", qa.check_disclaimers(ass_missing, req, total)[0])
        # Text in a caption or comment is not a disclaimer event.
        self.assertTrue(qa.check_disclaimers(ass_missing + f"; {req[1]}\n", req, total))
        # Overlay runs past the end of the video: clipped to under 2s on screen.
        ass_late, _ = self.build(req, total_shift=2.0)
        self.assertTrue(any("on screen" in p for p in qa.check_disclaimers(ass_late, req, total)))


class TimelineTests(unittest.TestCase):
    def test_segments_cover_the_ad_and_merge_talking_head(self):
        lines = scripts.assemble(SCRIPT, "hook_a", "cta_a")
        voice.estimate_timing(lines)
        total = lines[-1]["end"] + scripts.TAIL_SEC
        segs = timeline.segments(lines, ["a.png", "b.png"], total)
        self.assertEqual(segs[0]["start"], 0.0)
        self.assertAlmostEqual(segs[-1]["end"], total, places=2)
        for a, b in zip(segs, segs[1:]):
            self.assertEqual(a["end"], b["start"])               # no gaps, no overlaps
            self.assertFalse(a["kind"] == b["kind"] == "talking_head")
        self.assertEqual([s["kind"] for s in segs],
                         ["talking_head", "product", "product", "talking_head", "product", "talking_head"])
        self.assertEqual([s.get("image") for s in segs if s["kind"] == "product"], ["a.png", "b.png", "a.png"])


class RenderCommandTests(unittest.TestCase):
    def test_kenburns_frame_count(self):
        args = render.kenburns("p.png", 2.5, "out.mp4")
        self.assertEqual(args[args.index("-frames:v") + 1], "75")
        self.assertIn("zoompan", args[args.index("-vf") + 1])

    def test_concat_list_quotes_paths(self):
        self.assertEqual(render.concat_quote("/jobs/Sam's edits/a.mp4"), "'/jobs/Sam'\\''s edits/a.mp4'")
        with self.assertRaises(ValueError):
            render.concat_quote("/jobs/two\nlines/a.mp4")

    def test_final_uses_voice_as_master_audio(self):
        args = render.final("base.mp4", "voice.mp3", "c.ass", "final.mp4")
        self.assertEqual(args[args.index("-map", args.index("-map") + 1) + 1], "1:a")
        self.assertIn("ass=c.ass", args)


# What an SDK reply looks like: a list of typed blocks, where a thinking block has no `.text`.
THINKING = SimpleNamespace(type="thinking", thinking="", signature="sig")


def text_block(text):
    return SimpleNamespace(type="text", text=text)


def fake_anthropic(create):
    """Stand in for the SDK: `create` gets the request's keyword arguments and returns a reply."""
    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    return mock.patch.dict(sys.modules, {"anthropic": SimpleNamespace(Anthropic=lambda: client)})


def reply(*blocks, stop_reason="end_turn"):
    return lambda **kw: SimpleNamespace(content=list(blocks), stop_reason=stop_reason)


def thinks_first(answer, answer_tokens, thinking_tokens=3000):
    """A model whose thinking uses up part of max_tokens before the answer starts."""
    def create(**kw):
        if kw["max_tokens"] < thinking_tokens + answer_tokens:
            return SimpleNamespace(content=[THINKING], stop_reason="max_tokens")
        return SimpleNamespace(content=[THINKING, text_block(answer)], stop_reason="end_turn")
    return create


class CompleteTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test"})
        env.start()
        self.addCleanup(env.stop)

    def test_plain_reply(self):
        with fake_anthropic(reply(text_block("Hello."))):
            self.assertEqual(providers.complete("s", "u"), "Hello.")

    def test_skips_thinking_and_joins_the_text_blocks(self):
        with fake_anthropic(reply(THINKING, text_block("Hello "), text_block("there."))):
            self.assertEqual(providers.complete("s", "u"), "Hello there.")

    def test_cut_off_reply_names_the_limit(self):
        for blocks in ([THINKING], [THINKING, text_block("Half an ans")]):
            with self.subTest(blocks=len(blocks)), fake_anthropic(reply(*blocks, stop_reason="max_tokens")):
                with self.assertRaisesRegex(ValueError, "max_tokens"):
                    providers.complete("s", "u")

    def test_refused_or_empty_reply_names_the_stop_reason(self):
        for blocks, stop in (([], "refusal"), ([text_block("I can")], "refusal"), ([THINKING], "end_turn")):
            with self.subTest(stop=stop, blocks=len(blocks)), fake_anthropic(reply(*blocks, stop_reason=stop)):
                with self.assertRaisesRegex(ValueError, stop):
                    providers.complete("s", "u")

    def test_limit_leaves_room_for_thinking(self):
        with fake_anthropic(thinks_first(json.dumps(SCRIPT), 3000)):
            self.assertEqual(scripts.parse(providers.complete("s", "u")), SCRIPT)


class JobAndCostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.job = Job.create(self.tmp.name, copy.deepcopy(BRIEF))

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_stage_runs_before_earlier_ones_are_approved(self):
        with self.assertRaises(PermissionError):
            self.job.ready_to_run("script")
        self.job.approve("brief")
        self.job.ready_to_run("script")
        with self.assertRaises(PermissionError):
            self.job.ready_to_run("voice")

    def test_reject_resets_downstream_and_keeps_the_note(self):
        self.job.approve("brief")
        for s in ("script", "avatar"):
            self.job.mark(s, "in_review")
            self.job.approve(s)
        self.job.reject("script", "too salesy")
        self.assertEqual([self.job.status(s) for s in STAGES[1:4]], ["pending", "pending", "pending"])
        self.assertEqual(self.job.brief["human_notes"][0]["note"], "too salesy")
        _, user = scripts.prompt(self.job.brief, BRAND, "guide")
        self.assertIn("too salesy", user)                        # the next draft sees the feedback

    def test_cost_gate(self):
        costs.log(self.job, "script", 0.04)
        g = costs.gate(self.job)
        self.assertEqual(g.estimate, costs.estimate_video(30, 1))
        self.assertIn("brief duration", g.basis)
        self.assertFalse(g.over_budget)
        self.job.brief["budget_usd"] = 4
        self.assertTrue(costs.gate(self.job).over_budget)

    def test_gate_prices_the_measured_voice_not_the_brief(self):
        self.job.path("voice.mp3").write_bytes(b"x")
        g = costs.gate(self.job, probe=lambda p: {"format": {"duration": "41.5"}})
        self.assertEqual((g.seconds, g.basis), (41.5, "measured voice track"))
        self.assertEqual(g.estimate, costs.estimate_video(41.5, 1))
        self.assertGreater(g.estimate, costs.estimate_video(30, 1))

    def test_cost_inputs_must_be_positive_and_finite(self):
        for bad in (0, -5, float("nan"), float("inf"), "abc", None):
            with self.assertRaises(ValueError):
                costs.estimate_video(bad, 1)
        for bad in (0, -1, 1.5, True):
            with self.assertRaises(ValueError):
                costs.estimate_video(30, bad)
        for field_, bad in (("duration_sec", 0), ("budget_usd", -1), ("duration_sec", float("nan"))):
            b = copy.deepcopy(BRIEF) | {"job_id": f"bad-{field_}-{bad}", field_: bad}
            with self.assertRaises(ValueError):
                Job.create(self.tmp.name, b)

    def test_rejected_brief_can_be_edited_and_approved_again(self):
        self.job.approve("brief")
        self.job.mark("script", "in_review")
        self.job.reject("brief", "wrong angle")
        self.assertEqual(self.job.status("brief"), "in_review")   # not a dead-end pending
        self.assertEqual(self.job.status("script"), "pending")
        self.job.approve("brief")
        self.assertEqual(self.job.next_stage(), "script")

    def test_rerunning_an_approved_stage_invalidates_later_approvals(self):
        self.job.approve("brief")
        for s in ("script", "avatar", "voice"):
            self.job.mark(s, "approved")
        pipeline.run(self.job, BRAND, "script", complete=lambda s, u: json.dumps(SCRIPT))
        self.assertEqual(self.job.status("script"), "in_review")
        self.assertEqual([self.job.status(s) for s in ("avatar", "voice")], ["pending", "pending"])
        self.assertEqual(self.job.brief["stages"]["avatar"]["reset_because"], "script changed")

    def test_rerun_clears_the_stage_own_approval_before_writing(self):
        self.job.approve("brief")
        self.job.mark("script", "approved")
        self.job.mark("avatar", "approved")
        seen = {}

        def crash(system, user):
            # What a resumed run would find on disk if the process died right now.
            on_disk = json.loads(self.job.path("brief.json").read_text())["stages"]
            seen.update(script=on_disk["script"]["status"], avatar=on_disk["avatar"]["status"])
            raise RuntimeError("process killed")

        with self.assertRaises(RuntimeError):
            pipeline.run(self.job, BRAND, "script", complete=crash)
        self.assertEqual(seen, {"script": "pending", "avatar": "pending"})
        self.assertNotEqual(Job.load(self.job.dir).status("script"), "approved")

    def test_artifact_writes_are_atomic(self):
        target = self.job.path("brief.json")
        before = target.read_text()
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.job.mark("brief", "approved")
        self.assertEqual(target.read_text(), before)              # old file intact, never half-written
        self.assertEqual([p.name for p in self.job.dir.iterdir() if p.name.endswith(".tmp")], [])

    def test_declined_video_estimate_changes_nothing(self):
        for s in STAGES:
            self.job.brief["stages"][s] = {"status": "approved"}
        self.job.save()
        self.job.path("voice.mp3").write_bytes(b"x")
        before = self.job.path("brief.json").read_text()
        with self.assertRaises(PermissionError):
            pipeline.run(self.job, BRAND, "video", probe=lambda p: {"format": {"duration": "30.2"}})
        self.assertEqual(self.job.path("brief.json").read_text(), before)
        self.assertEqual([Job.load(self.job.dir).status(s) for s in STAGES], ["approved"] * len(STAGES))

    def test_video_needs_explicit_yes(self):
        for s in STAGES[:4]:
            self.job.brief["stages"][s] = {"status": "approved"}
        self.job.save()
        self.job.path("voice.mp3").write_bytes(b"x")
        with self.assertRaises(PermissionError) as e:
            pipeline.run(self.job, BRAND, "video", probe=lambda p: {"format": {"duration": "30.2"}})
        self.assertIn("--yes", str(e.exception))
        self.assertEqual(self.job.status("video"), "pending")    # a refusal is not a failure

    def test_second_command_on_a_busy_job_is_refused(self):
        # Another process holds the lock (a separate open file description conflicts like one).
        fd = os.open(self.job.path(".lock"), os.O_RDWR | os.O_CREAT)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            before = self.job.path("brief.json").read_text()
            with self.assertRaises(JobBusy):
                pipeline.run(self.job, BRAND, "script")
            with self.assertRaises(JobBusy):
                costs.log(self.job, "script", 0.02)
            self.assertEqual(self.job.path("brief.json").read_text(), before)
            self.assertFalse(self.job.path("cost.json").exists())
        finally:
            os.close(fd)
        with hold(self.job.dir):                                   # free again once released
            with hold(self.job.dir):                               # and re-entrant in one thread
                pass

    def test_lock_is_not_shared_with_another_thread(self):
        # Two threads in one process must not both enter the same job (same spend read twice).
        seen = []

        def other():
            try:
                with hold(self.job.dir):
                    seen.append("entered")
            except JobBusy:
                seen.append("busy")

        with hold(self.job.dir):
            t = threading.Thread(target=other)
            t.start()
            t.join()
        self.assertEqual(seen, ["busy"])
        t = threading.Thread(target=other)                         # free once released
        t.start()
        t.join()
        self.assertEqual(seen, ["busy", "entered"])

    def test_cli_refuses_a_busy_job_from_another_process(self):
        holder = subprocess.Popen(
            [sys.executable, "-c", "import sys,time; from ugc.job import hold\n"
             "with hold(sys.argv[1]):\n print('held', flush=True); time.sleep(30)", str(self.job.dir)],
            cwd=ROOT, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            r = subprocess.run([sys.executable, "-m", "ugc", "approve", str(self.job.dir), "brief"],
                               cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(r.returncode, 1)
            self.assertIn("job is busy", r.stderr)
            self.assertEqual(Job.load(self.job.dir).status("brief"), "in_review")
        finally:
            holder.kill()
            holder.wait()
            holder.stdout.close()

    def test_two_confirmed_renders_cannot_exceed_the_budget(self):
        for s in STAGES[:4]:
            self.job.brief["stages"][s] = {"status": "approved"}
        self.job.brief["budget_usd"] = 6.0                         # one 30.2s render ($4.83) fits, two don't
        self.job.save()
        self.job.path("voice.mp3").write_bytes(b"x")
        probe = lambda p: {"format": {"duration": "30.2"}}  # noqa: E731
        renders = []
        with mock.patch.object(pipeline.providers, "talking_head", lambda *a: renders.append(a)):
            pipeline.run(self.job, BRAND, "video", confirmed=True, probe=probe)
            with self.assertRaises(PermissionError) as e:
                pipeline.run(self.job, BRAND, "video", confirmed=True, probe=probe)
        self.assertIn("Over budget", str(e.exception))
        self.assertEqual(len(renders), 1)
        self.assertLessEqual(costs.spent(self.job), 6.0)

    def test_video_refuses_unusable_voice_timing(self):
        for s in STAGES[:4]:
            self.job.brief["stages"][s] = {"status": "approved"}
        self.job.save()
        self.job.path("voice.mp3").write_bytes(b"x")
        self.job.path("voice.json").write_text(json.dumps({
            "lines": [{"line": "Hi there", "start": 0.0, "end": 1.0}],
            "words": [{"word": "Hi", "start": 0.0, "end": 0.2, "line": 0},
                      {"word": "there", "start": 0.3, "end": 1e309, "line": 0}]}))
        with self.assertRaises(PermissionError) as e:
            pipeline.run(self.job, BRAND, "video", confirmed=True, probe=lambda p: {"format": {"duration": "1.0"}})
        self.assertIn("timing is unusable", str(e.exception))

    def test_script_stage_repairs_once(self):
        self.job.approve("brief")
        bad = copy.deepcopy(SCRIPT)
        bad["hooks"][0]["verbal"] = "A guaranteed cold drink."
        replies = iter([json.dumps(bad), json.dumps(SCRIPT)])
        prompts = []
        out = pipeline.stage_script(self.job, BRAND, complete=lambda s, u: prompts.append(u) or next(replies))
        self.assertIn("SCRIPT OK", out)
        self.assertEqual(self.job.status("script"), "in_review")
        self.assertIn("banned word", prompts[1])
        self.assertEqual(len(json.loads(self.job.path("cost.json").read_text())["entries"]), 2)


if __name__ == "__main__":
    unittest.main()
