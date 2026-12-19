# How Agentic OS built WalkSim

WalkSim is a browser app in which a 2D biped learns to walk. Agentic OS built it on
2026-12-08 from three short messages. Nobody wrote any of its code by hand. The numbers
below come from the agents' audit logs (`.aos/runs/<goal>/audit.jsonl`), read through
agentd's API.

![The biped walking](media/walksim-walking.gif)

[Training video (MP4, 3x speed)](media/walksim-training.mp4): the policy starts by falling
over, and within about 130 generations it walks more than 11 m.

## At a glance

| | |
|---|---|
| Messages from the user | 3 |
| Agent run time | **43 min 21 s** (three runs) |
| Wall clock, first message to final result | 77 min (including the time the user took to reply) |
| Agents started | 13: 3 managers (Opus 5.5), 5 seniors (Sonnet 5.5), 5 juniors (Haiku 5.5) |
| Model turns | 164 |
| Tool calls | 145, including 60 shell commands in the sandbox |
| Critic council reviews (Six Thinking Hats) | 7 |
| Cost | $5.11 API-equivalent; it ran on a Claude subscription |
| Output | `sim.js` (physics, policy and trainer, 205 dense lines), `index.html` (UI, 110 lines), 3 test scripts, a README with results |

## The three runs

| Run | The user's message | Time | Agents | Cost | Outcome |
|---|---|---|---|---|---|
| 1 | "build a simulation platform for training human how to walk" | 20.1 min | manager + 2 seniors | $2.15 | Stopped at its $2 budget with the physics, policy and trainer drafted |
| 2 | "continue even if it exceeded" | 9.0 min | manager + 4 juniors | $1.05 | Finished the UI; the council ran 3 review rounds |
| 3 | "yes complete the whole thing autonomously just give me the end result" | 14.2 min | manager + 3 seniors + 1 junior | $1.91 | Every fix the council asked for was made; training re-run with identical numbers |

## What the agents built

- **Physics** (`sim.js`): their own 2D position-based rigid-body simulation of a torso,
  2 thighs and 2 shins, with joint limits (hip -60..90°, knee 0..150°), gravity, ground
  friction, 10 substeps per 1/60 s, and PD motors with clamped torque.
- **Policy:** an MLP with 14 inputs (joint angles and velocities, torso angle and rate,
  foot contacts, gait phase), 16 tanh units, and 4 target joint angles as outputs.
- **Trainer:** OpenAI-ES with antithetic sampling, rank shaping and Adam.
- **Reward design:** distance with a look-back so that a final dive earns nothing, a small
  energy penalty and a capped bonus for alternating steps. The episode ends if the
  biped kneels or crawls. The README records that an earlier survival bonus made the
  biped learn to stand still, which is why it was removed.
- **UI:** a canvas with a scrolling camera, Start/Pause, a fast-training toggle, Watch
  best, sliders for population, sigma and motor strength, a live fitness chart, and
  Save/Load of the weights as JSON with validation.

## Honest notes

- **The council never gave a final "approve".** In both later runs its last verdict was
  "revise". The only open point was that nobody had opened the real `index.html` in a
  browser: at the time, the agents' sandbox had no headless browser that could load local
  files. The agents said so plainly in their answer instead of claiming it worked.
- **Checked afterwards (2026-12-19):** the shipped `index.html` was opened in headless
  Chromium (Playwright) and trained in fast mode. After 128 generations, about 2 minutes,
  the best walker covered **11.76 m**, with **no console or page errors**. The video and
  GIF above come from that session. The agents' own reference run reached 14.44 m after
  150 generations (seed 1, population 128).
- The learned gait is a bouncy run or skip with a short airborne phase, not a human walk.
  The agents' README says this too.
- Agentic OS has improved since then. Agents can now test pages in a sandboxed browser,
  and they mark every claim with the evidence behind it.

## Run it

Open `index.html` (with `sim.js` next to it) in any browser, then click **Start training**.
Switch to **Speed: fast training**, wait for about 150 generations, then click **Watch best**.
