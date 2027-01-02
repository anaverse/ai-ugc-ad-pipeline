# ai-ugc-ad-pipeline

**Creator-style video ads made with AI, with a person signing off every stage and a hard stop before anything expensive.**

AI can now produce a whole UGC-style ad: script, a creator's face, their voice, the lip-sync. What it can't do is know whether the hook is any good, whether the claim is legal, or whether it just spent $40 on a render nobody wanted. This pipeline splits the ad into eight stages and stops after each one for a human yes or no. Code checks the brand rules, and the talking-head render never runs without someone seeing the cost first.

I built and ran the original for an e-commerce store's paid social. This version is generic: brands are profiles, and providers sit behind small functions you can swap.

![Frames from the offline demo: hook card, product shots with motion, word-highlighted captions, CTA card and disclaimer](docs/demo-frames.png)

*Frames from `python -m ugc demo`, which renders the full edit offline. The teal frames are a stand-in for the AI creator video.*

## The eight stages

```mermaid
flowchart TD
    B[1 Brief<br/>product, persona, angle, budget] --> S[2 Script<br/>3 hooks, body, 2 CTAs + brand lint]
    S --> A[3 Avatar<br/>creator portrait]
    A --> V[4 Voice<br/>ElevenLabs + word timestamps]
    V --> G{Cost gate<br/>estimate vs budget<br/>needs --yes}
    G --> T[5 Talking head<br/>OmniHuman lip-sync]
    T --> R[6 B-roll<br/>real product photos]
    R --> X[7 Stitch<br/>ffmpeg: cuts, motion, captions, cards]
    X --> Q[8 QA<br/>format, duration, disclaimers]
```

Every stage writes its file into the job folder and stops at **in review**. Nothing runs on unapproved input. Rejecting a stage resets everything after it, and the reviewer's note goes into the next draft's prompt. A rejected brief goes back to review so you can edit `brief.json` and approve it again. Re-running a stage clears its own approval and every approval after it before it writes anything, since those were made on the old version; the job file is written atomically, so a crash part way leaves the stage unapproved rather than a new file carrying an old approval. Asking for the video estimate without `--yes` changes nothing. **One command per job at a time, enforced:** `run`, `approve` and `reject` hold a lock on the job folder for their whole run, so a second command (or a second thread in the same process) on the same job stops with "job is busy" instead of racing the budget check, the paid call or an approval.

| Stage | Output | Cost class |
|---|---|---|
| Brief | `brief.json`: the contract every stage reads | free |
| Script | `script.json`: 3 hooks, body in selling blocks, 2 CTAs | cents |
| Avatar | `avatar.png` | cents |
| Voice | `voice.mp3` + `voice.json` (every word timed) | cents |
| **Talking head** | `talking_head.mp4` | **dollars, gated** |
| B-roll | product photos | free |
| Stitch | `final.mp4` at 1080x1920 | free (ffmpeg) |
| QA | `qa.md` | free |

## The decisions that matter

- **Approval is the default, not an option.** A bad script costs nothing to redo before the render and a few dollars after it. So every stage waits for a person, and the job folder records who approved what.
- **The expensive call has its own gate.** Before the talking head renders, the pipeline shows the estimate, what's been spent and the budget. The estimate is priced from the measured length of the approved voice track, which is what the provider bills, not the brief's target. One job renders one talking head; another hook or CTA is another job with its own gate. Over budget is a hard stop, and under budget still needs `--yes` on the command line.
- **The script is linted, not just prompted.** Banned words, competitor names, contrast framing ("unlike other bottles..."), pressure tactics ("only 3 left"), claims missing their qualifier, hooks missing a layer, and scripts that won't fit the slot are all caught in code. The model gets one chance to fix what the lint finds, then a person sees it.
- **Three hooks, really different.** The first three seconds decide the ad, so the script stage writes three hooks with different angles. You pick one at approval, and the storyboard shows the exact cut before you pay for anything.
- **The voice drives the edit.** Word-level timestamps from ElevenLabs place every caption on its word (a response whose timed words don't match the line in order, or whose timing has zero-length or non-finite words, runs backwards, or ends after the line's measured audio, fails the voice stage rather than becoming a badly captioned ad, and the same rules are checked again before the paid render and in QA) and every cut between lines, so a product shot lasts exactly as long as the line about it, and lip-sync stays aligned because the talking head is cut on the same clock.
- **Real product photos over stock footage.** Shots of what the customer actually gets, with a slow push, beat generic b-roll.
- **Captions carry the ad.** Most people watch muted: short chunks, the spoken word highlighted, the hook and CTA as cards.
- **Disclaimers come from the brand, not the model.** The brand profile's disclaimers are burned into every ad whatever the script says; the script can add claim-specific ones. QA fails the ad unless each one is its own on-screen event, inside the video, for at least two seconds.
- **State is files.** A crash writes `<stage>.error.json` and stops. Resume from any stage; nothing lives in a process.

## Try it without API keys

```bash
python3 -m unittest discover -s tests          # 46 tests, no network
python3 -m ugc lint sample/job/script.json     # brand rules on the sample script
python3 -m ugc demo                            # full stitch + QA → demo-run/.../final.mp4
```

The demo needs an ffmpeg with libass for captions (`brew install ffmpeg-full` on macOS; most Linux ffmpeg builds have it). It replaces only the paid stages with labelled stand-ins; the edit, motion, captions, cards and QA are the real code.

## Run it for a brand

```bash
pip install anthropic fal-client
export ANTHROPIC_API_KEY=... ELEVENLABS_API_KEY=... FAL_KEY=...

python3 -m ugc new example insulated-bottle --angle "still cold at 5pm" --persona "commuter who carries one bag"
python3 -m ugc approve <job> brief
python3 -m ugc run <job>                         # script → review script.json and script.lint.txt
python3 -m ugc approve <job> script --hook hook_b --cta cta_a
python3 -m ugc storyboard <job>                  # the cut + cost gate, before paying
python3 -m ugc run <job>                         # avatar, then voice (approve each)
python3 -m ugc run <job> video --yes             # the gated render
python3 -m ugc run <job>                         # b-roll, stitch, QA (approve each)
python3 -m ugc reject <job> script --note "too salesy, lead with the commute"
```

A brand is a folder: copy [`brands/example/`](brands/example). `brand.toml` holds voice, audience, banned words, competitors, claim qualifiers, disclaimers, voice ids and caption style; `products.json` holds the products and their photos. The script stage is grounded in [`knowledge/ugc-ad-structure.md`](knowledge/ugc-ad-structure.md): edit it to match what wins for you.

## Code map

| Path | What |
|---|---|
| `ugc/job.py` | Job folder, stage statuses, approve, reject, reset on re-run, atomic writes, the per-job lock |
| `ugc/script.py` | Script prompt, the brand lint, variant assembly, timing estimate |
| `ugc/voice.py` | ElevenLabs with timestamps; characters to words |
| `ugc/timeline.py` | Which shot is on screen when; hook, CTA and disclaimer cards |
| `ugc/captions.py` | One ASS file: highlighted word chunks plus cards |
| `ugc/render.py` | ffmpeg commands: product motion, cuts, concat, burn, mux |
| `ugc/costs.py` | Price table, ledger, the gate |
| `ugc/qa.py` | Checks on the rendered file |
| `ugc/providers.py` | The paid calls (Anthropic, fal.ai): swap a provider here |
| `ugc/pipeline.py` | One function per stage; errors land on disk |

Prices in `ugc/costs.py` are estimates: check your providers' current pricing.

## License

[MIT](LICENSE)
