"""Live dust path (owner decision 2026-10-17: main-only $90 on BSC after the $10 round trip passed, design spec).

The paper runner stays the brain: every step it writes `live_target.json` (the main/dust primary book's latest action).
`follower.LiveFollower` mirrors that target on the real position through exec.sender (pause / exact approvals / caps /
per-tx preflight / audit / zero residual). Separate process and state directory; it never writes `m4/paper_state/`.
"""
