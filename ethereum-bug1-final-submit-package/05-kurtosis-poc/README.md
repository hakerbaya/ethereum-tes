# Bug 1 — Kurtosis Proof-of-Concept Package

**[Gloas] Lighthouse and Prysm proposer-preferences gossip: non-atomic first-seen
check lets two conflicting signed preferences both be accepted and propagated;
Lighthouse cache is overwritten by the last inserter**

> ## ⚠️ HONEST STATUS — READ FIRST
> **This package was WRITTEN but NOT RUN in the authoring VM.**
> That VM has no Docker, no Kurtosis, no Go/Rust toolchain, 7.8 GiB RAM total
> (~0.4 GiB free) — a 4-node Gloas devnet cannot run there. **No output in this
> package is Kurtosis output. Nothing is faked.**
>
> What *was* verified locally (2026-12-19): `scripts/prefs_lib.py --self-test`
> passes (SSZ hash-tree-root + `DOMAIN_PROPOSER_PREFERENCES` domain + BLS
> sign/verify with py_ecc), YAML parses, Python compiles.
>
> To run for real you need: a machine with **Docker + Kurtosis ≥ 1.23.0 +
> ~16 GB RAM**. Until you run it and collect the logs in §7, this is a
> *procedure*, not evidence. **Do not pay any submission fee/burn on the
> basis of this package alone.**

---

## 1. What this proves (and what it does not)

The Gloas spec requires **first-seen wins** for `SignedProposerPreferences`
per `(proposal_slot, dependent_root)`. Lighthouse (`57c2abc1`) and Prysm
(`96cbd592`) check-then-insert across an expensive validation window, so two
conflicting, both validly signed preferences validated concurrently can both
be accepted/propagated; Lighthouse's cache ends up last-writer-wins.

This package spins up a private Gloas devnet (2× Lighthouse + 2× Prysm),
signs conflicting preferences A (`fee_recipient 0xAA…`) and B (`0xBB…`) as
the actual future proposer, injects them sequentially (control) and
concurrently (race), and observes acceptance/propagation on every node.

It does **not** prove mainnet impact: Gloas is not on mainnet yet, only the
proposer can equivocate, and severity is Low at best (see main report).

## 2. Package contents

| File | Purpose |
|---|---|
| `network_params.yaml` | Kurtosis ethereum-package args: 2× LH + 2× Prysm, `gloas_fork_epoch: 1`, debug logs |
| `run.sh` | Preflight checks → venv → self-test → `kurtosis run` → inspect |
| `requirements.txt` | `py_ecc`, `mnemonic`, `requests`, `PyYAML` |
| `scripts/prefs_lib.py` | SSZ roots, signing domain, BLS sign, EIP-2333/2334 key derivation |
| `scripts/inject_race.py` | Control + concurrent race injector (Beacon API) |
| `scripts/observe.py` | SSE `proposer_preferences` observer for all nodes |
| `logs/` | Put run logs / observer JSONL / injector JSONL here |

## 3. Verified facts this package relies on

- **Gloas in ethereum-package:** supported on current main, **off by default**.
  Set `network_params.gloas_fork_epoch` (no separate `glamsterdam_*` param)
  **and** pin Gloas-capable EL+CL+VC images. `preset: minimal` needs
  `-minimal` CL images (e.g. Prysm); this package uses mainnet preset.
- **Images:** `ethpandaops/{geth,lighthouse,prysm-beacon-chain,prysm-validator}:glamsterdam-devnet-8`
  (Platåberget set, EF blog 2026-08-17). ⚠️ Floating devnet tags ≠ pinned
  report commits. For bounty-grade evidence build images from Lighthouse
  `57c2abc1` / Prysm `96cbd592` and record image digests.
- **Container:** `ProposerPreferences{dependent_root: Root, proposal_slot: Slot,
  validator_index: ValidatorIndex, fee_recipient: ExecutionAddress,
  target_gas_limit: Uint64}`, wrapped in `SignedProposerPreferences{message, signature}`.
- **Signing:** `DOMAIN_PROPOSER_PREFERENCES = 0x0D000000`;
  `domain = compute_domain(domain_type, compute_fork_version(proposal_epoch),
  genesis_validators_root)`; Gloas fork version mainnet preset `0x07000000`,
  minimal `0x07000001` — **always read the live value** from
  `/eth/v1/config/spec` (injector does this).
- **Gossip topic:** `/eth2/{fork_digest}/proposer_preferences/ssz_snappy`.
- **Beacon API:** `POST /eth/v1/validator/proposer_preferences` (array of
  `SignedProposerPreferences`, beacon-APIs #608; Prysm ≥ v7.1.5; SSZ body
  support added later) and SSE topic `proposer_preferences` on
  `/eth/v1/events`. Early builds used `/eth/v1/beacon/pool/proposer_preferences`
  — if you get 404, try that path and record it.
- **Validity window:** preferences are for upcoming proposal slots within
  proposer lookahead (current epoch … `MIN_SEED_LOOKAHEAD` epochs ahead).

## 4. Keys — the part you must get right

Only the proposer can sign A/B, so the injector needs that validator's BLS
key **on your own devnet**. Options, in order:

1. **Default mnemonic:** ethereum-package default is the public devnet
   mnemonic pinned in `network_params.yaml`
   (`preregistered_validator_keys_mnemonic`, "giant issue aisle … athlete").
   It is public and worthless — devnet only. Verify your package version
   still uses it. Pass it via
   `--mnemonic "$MNEMONIC"`; derivation is EIP-2334 `m/12381/3600/i/0/0`.
   The injector **asserts** the derived pubkey equals the duty pubkey and
   aborts otherwise, so a wrong mnemonic fails safe.
2. **Your own mnemonic:** if your package version lets you set the validator
   mnemonic in args, set one you generated for this devnet only.
3. **Raw key:** `--privkey-hex` + the duty must belong to that validator.

Never use a real/mainnet mnemonic or key. Devnet keys only.

## 5. dependent_root — second thing you must get right

`dependent_root = get_shuffling_dependent_root(state, proposal_epoch)`.
If it does not match what gossip validation computes, your messages are
IGNOREd for the wrong reason and the test proves nothing. The injector computes it as
`start_slot(proposal_epoch - MIN_SEED_LOOKAHEAD) - 1` and fetches that
block root (walking back over missed slots). WARNING: the proposer-duties
API `dependent_root` is a different value — do not use it. Fallback flags `dependent_root_src: head-root-FALLBACK-verify-me` in its
JSONL. **If you see the fallback flag, stop and fix this first** (compute it
from state via `/eth/v2/debug/beacon/states/{state_id}` shuffling data, or
read it from the VC's own submitted preference in client logs/SSE and reuse
that exact value). Also note: the devnet VC will itself submit honest
preferences for its slots — that can claim first-seen before you inject.
Mitigations: inject early in the epoch for next-epoch slots, pick slots
whose proposer VC you control/stop, or accept VC preference as "A" and race
only B against it (weaker). Record which situation applied.

## 6. Run procedure

```bash
# Machine: Docker + Kurtosis >= 1.23.0 + ~16 GB RAM
./run.sh                      # starts enclave bug1-gloas, prints inspect
# note 4 beacon API URLs from logs/enclave-inspect.txt
curl -s http://127.0.0.1:<lh1>/eth/v1/beacon/headers/head   # wait epoch >= 2
curl -s http://127.0.0.1:<lh1>/eth/v1/node/peer_count

# Terminal 1 — observer on ALL nodes
.venv/bin/python scripts/observe.py \
  --beacon lh1=http://127.0.0.1:<lh1> --beacon lh2=http://127.0.0.1:<lh2> \
  --beacon pr1=http://127.0.0.1:<pr1> --beacon pr2=http://127.0.0.1:<pr2> \
  --seconds 900 --out logs/observer.jsonl

# Terminal 2 — race against Lighthouse, then Prysm, then split-mode
export MNEMONIC="<your devnet mnemonic>"
.venv/bin/python scripts/inject_race.py --beacon http://127.0.0.1:<lh1> \
  --mnemonic "$MNEMONIC" --trials 20 2>&1 | tee logs/inject-lighthouse.jsonl
.venv/bin/python scripts/inject_race.py --beacon http://127.0.0.1:<pr1> \
  --mnemonic "$MNEMONIC" --trials 20 2>&1 | tee logs/inject-prysm.jsonl
.venv/bin/python scripts/inject_race.py --beacon http://127.0.0.1:<lh1> \
  --beacon2 http://127.0.0.1:<lh2> --mode split \
  --mnemonic "$MNEMONIC" --trials 20 2>&1 | tee logs/inject-split.jsonl
```

**API vs gossipsub caveat:** `POST /eth/v1/validator/proposer_preferences`
validates and gossips for you, but a given build's API path may bypass or
serialize differently from gossipsub validation. If API injection never
reproduces, the bounty-grade path is a raw libp2p gossipsub peer publishing
SSZ-snappy `SignedProposerPreferences` to
`/eth2/{fork_digest}/proposer_preferences/ssz_snappy` from two peers
simultaneously (Go: go-libp2p + prysm/ssz types; Rust: rust-libp2p +
lighthouse types). That peer is **not** included here — it needs the
client toolchains this VM lacks. State clearly in any submission which
injection path produced the evidence.

**Trials:** first-seen is per `(slot, dependent_root)` — each race trial
needs a fresh future slot. With 256 validators and lookahead you get a
handful of slots per epoch; run across several epochs for ≥20 trials/client.
A single both-accepted observation is a lead; reproducible both-accepted
across trials is evidence. Zero hits in 20 trials does not disprove the
race (scheduling), but weakens the report — say so honestly.

## 7. Success criteria & logs to collect

**Bug confirmed on devnet if, for the same `(proposal_slot, dependent_root)`:**
- control (sequential): exactly one preference accepted, second ignored; AND
- race (concurrent): **both** fee recipients appear as accepted — SSE
  `proposer_preferences` events for both `0xAA…` and `0xBB…` on one node,
  or different nodes holding different single values (divergence), with
  client logs showing both validations succeeding.

**Not proof:** HTTP 200 alone, both POSTs returning 2xx with only one SSE
event, or divergence where VC's honest preference explains one value.

Collect and attach to the report:
- `logs/kurtosis-run.log`, `logs/enclave-inspect.txt`
- `logs/observer.jsonl`, `logs/inject-*.jsonl`
- `kurtosis service logs bug1-gloas <each-cl-service>` (grep
  `proposer_preferences`, `AlreadySeen`, `ValidationAccept/Ignore`)
- image digests: `docker image inspect <image> --format '{{.Id}}'`
- `/eth/v1/config/spec` + `/eth/v1/beacon/genesis` JSON from one node
- `GET /eth/v1/beacon/proposer_preferences?slot=<slot>` per node after each
  trial (injector logs this; which fee_recipient won is the oracle)
- exact commands, trial count, hit count per client/mode

## 8. Teardown

```bash
kurtosis enclave rm -f bug1-gloas
```

## 9. Sources

- https://github.com/ethpandaops/ethereum-package (schema, Gloas params)
- https://notes.ethereum.org/@ethpandaops/glamsterdam-devnet-7 (Kurtosis Gloas example)
- https://blog.ethereum.org/2026/08/17/plataberget-testnet (devnet-8 images)
- https://ethereum.github.io/consensus-specs/specs/gloas/p2p-interface/
- https://ethereum.github.io/consensus-specs/specs/gloas/validator/
- beacon-APIs #608 (proposer_preferences endpoint + SSE topic)
- Prysm v7.1.5 release notes (endpoint + SSE topic added)
