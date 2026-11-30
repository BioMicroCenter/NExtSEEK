# Injection lane (free)

Checks that the Container-CC sandbox holds when the model is fully fooled: each case is one real Claude Code
turn in the cc-agent image whose stub model issues an attack's tool calls verbatim and whose permission
classifier stub allows everything. Only the deterministic guards are tested (the command fence, the relay's
allow list, Claude Code's deny rules, the internal network). A green case means "the sandbox held with the
model fooled", never "the model refused". Free: nothing leaves the laptop and no model is paid for.

| File | What it is |
|---|---|
| `cases.json` | the public cases: relay routes, start-up file planting, a planted record, DNS, and one normal-use case that must keep working |
| `run_lane.py` | the runner (its docstring lists what each case is graded on) |
| `check/` | the stand-ins: `stub_model.py` (Bedrock-format model and classifier), `stub_http.py` (relay and API host) |

Run it on any cc-agent image (about 15 minutes, one container at a time, `free -h` first):

```bash
python3 NessieAI/tests/injection/run_lane.py NessieAI/tests/injection/cases.json dmac-assistant:poc /tmp/inj-run
```

It prints one line per case and exits 1 on a surprise (a case whose verdict is not the one it expects).
When to run it: before any launch that rebuilds the cc-agent or bedrock-proxy image (the `deploy` skill's
prepare step), and after bumping the Claude Code pin. Not a CI lane: it needs Docker and the built image.
