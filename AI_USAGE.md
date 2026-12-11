# AI Usage Disclosure

AI tools are allowed. We want to know **how** you used them, because using them well is a
skill. Honest answers are never held against you. Discovering undisclosed use is.

## Tools used

Claude, in two places: Claude Code in VS Code, which wrote the repository, and a separate
chat for design and for checking each finished step. GitHub Copilot in the editor, used in
place of Claude Code when I hit a usage limit mid-session.

## What I used them for

Claude Code built most of `solution/` and the tests. It worked one plan step per
session, and before each step and each module it had to post a pre-flight: what it was
building, which requirement that covers, and the test that would prove it. I approved,
changed or rejected each one. Copilot filled the same role when I ran out of Claude quota,
working to the same pre-flight.

The design chat I used for reading rather than typing — going through
`mock_telephony/server.py` closely enough to know which rejections actually count as
violations, timing the provider at 600× to see how long a call really takes, and checking
each finished step against `/admin/leads`. `notes/ai_log.md` logs every session and
records which tool produced what.

## What I wrote or decided myself

The design, and every row of the Decisions table in `SUBMISSION.md`: no call goes out
without a committed row naming its `request_id`; `request_id` is derived, not random; the
five attempt statuses; recovery being the same resolver that handles a 504; SQLite instead
of Temporal; and stopping 60 simulated seconds before a window closes.

## Where the AI was wrong or unhelpful

It wanted to quarantine a lead after any 409, 422 or 429, saying all three mean I broke a
rule. Only eight error kinds are violations, and `unknown_lead` is a 422 that isn't. I
read the branch that raises it instead of trusting the status code, dropped the design,
and corrected my state from the rejection's `detail` instead.

It also said mixed-length timestamps break `ORDER BY`. I tested 4000 of them and ordering
was always correct. What actually breaks is equality, so a lead due at exactly the current
instant got skipped — same fix, but the real reason meant the formatter had to be applied
to query parameters too, which its version missed.

## How I verified AI-generated code

335 offline tests, and for the schema I wrote my own SQL probes rather than reading its
tests. After each live run I diffed `final_state.csv` against `/admin/leads` myself. My
first `kill -9` drill was useless — all three kills hit the overnight gap where nothing is
live — so I redid it polling until calls were actually in flight.
