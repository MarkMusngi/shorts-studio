# Minimal pipeline (example)

A deliberately tiny video pipeline for trying Shorts Studio end to end. It turns a list of text cards into a
vertical 1080x1920 Short with ffmpeg. Use it to check that your agent, the Approve page and the uploader work
before you connect your real pipeline.

## For the agent

You are in the pipeline folder. For the project folder the app gave you (for example `scripts/01_rain`):

1. **Stage 1:** write `SCRIPT.md` (hook, beats, payoff) in the project folder.
2. **Stage 2:** write `cards.json` in the project folder:

   ```json
   {"cards": [
     {"text": "Rain falls UP in this town", "seconds": 2.5, "colour": "#1f3a93", "size": 110},
     {"text": "Umbrellas go under your feet", "seconds": 3},
     {"text": "Would you move here?", "seconds": 2.5, "colour": "#c0392b"}
   ]}
   ```

   Then render: `python make_short.py scripts/01_rain v1`. This makes `scripts/01_rain/out/01_rain_v1.mp4`
   and `scripts/01_rain/out/thumb.jpg`. For each round, improve the cards (shorter lines, stronger hook,
   better pacing) and render `v2` … `v5`.
3. Write `studio.json` in the project folder as the standard prompt describes, with paths relative to this
   folder, e.g. `"final_video": "scripts/01_rain/out/01_rain_v5.mp4"`.

Needs only Python 3 and ffmpeg on PATH.

## For you

Point a channel at this folder in `config/studio.json`:

```json
"pipelines": {"my-channel": "examples/minimal-pipeline"}
```

Real pipelines (Blender, Remotion, three.js, AI voices…) work the same way: a folder with a README the agent can
follow, plus the `studio.json` handoff described in [docs/AGENT_CONTRACT.md](../../docs/AGENT_CONTRACT.md).
