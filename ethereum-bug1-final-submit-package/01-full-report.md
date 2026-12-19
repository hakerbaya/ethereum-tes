# [Gloas] Lighthouse and Prysm proposer-preferences gossip: non-atomic first-seen check lets two conflicting signed preferences both be accepted and propagated; Lighthouse cache is overwritten by the last inserter

## Summary

The Gloas p2p specification requires **first-seen wins** for signed proposer preferences: for a given `(proposal_slot, dependent_root)`, only the first valid preferences are accepted and gossiped, and later conflicting preferences must be ignored.

Lighthouse and Prysm both implement this as a **check-then-insert sequence with expensive validation in between** (fork-choice / state load / proposer lookup / BLS signature verification). The "already seen?" check and the cache insert are not atomic. If two conflicting, both validly signed preferences for the same `(proposal_slot, dependent_root, validator_index)` — differing only in `fee_recipient` — are validated concurrently, both pass the seen-check before either inserts. Both are then accepted and propagated, violating the spec's first-seen rule.

The two clients then diverge further:

- **Lighthouse:** preferences and the seen-set live behind two separate locks, and `insert_preferences` is an unconditional map insert. The second inserter **overwrites** the first, so the cached preferences can be the *last*-inserted value rather than the first-seen value the node accepted first.
- **Prysm:** the cache `Add` is itself atomic and first-wins, but the gossip validator **ignores `Add`'s boolean return value** and always returns `ValidationAccept`. The losing message is therefore still accepted and propagated even though it was not stored.

Sequential delivery is handled correctly by both clients; this is a concurrency-only first-seen violation. I am reporting it as a low-severity spec-compliance / propagation-consistency issue and I state its limits plainly in the Impact section.

## Affected components and tested revisions

| Component | Revision examined | Relevant files |
|---|---|---|
| consensus-specs (Gloas) | `518f3954` | `specs/gloas/p2p-interface.md` |
| Lighthouse | `57c2abc1` (v8.3.3) | `beacon_node/beacon_chain/src/proposer_preferences_verification/gossip_verified_proposer_preferences.rs`, `proposer_preference_cache.rs` |
| Prysm | `96cbd592` | `beacon-chain/sync/validate_signed_proposer_preferences.go`, `beacon-chain/cache/proposer_preferences.go` |


## Vulnerability details

### Specification rule

`specs/gloas/p2p-interface.md` (consensus-specs `518f3954`), proposer-preferences gossip validation, lines 1217–1220: a message is `[IGNORE]`d unless these are the first valid preferences seen for this dependent root and slot. The seen key is `(proposal_slot, dependent_root)`, recorded at the end of validation (lines 1274–1275). First-seen is therefore a correctness rule for propagation, not merely a cache optimisation: exactly one preference set per key may be accepted by a node.

### Lighthouse root cause

In `gossip_verified_proposer_preferences.rs`:

- Lines 81–89: seen-check via `get_seen_validator(slot, dependent_root, validator)`; returns `AlreadySeen` if present.
- Lines 91–194: expensive validation — consistency checks, fork-choice, state load, proposer lookup, BLS signature verification. **This is the race window.**
- Lines 198–202: `insert_seen_validator()` followed by `insert_preferences()` — two separate calls, after validation.

In `proposer_preference_cache.rs`:

- Lines 12 and 14: `preferences` and `seen` are guarded by **two separate `RwLock`s**, so check-and-insert cannot be atomic across them.
- Lines 54–60: `insert_preferences` performs an unconditional `BTreeMap.insert((slot, root), prefs)` and returns nothing. A second concurrent inserter silently overwrites the first value; the caller cannot learn that it lost the race.
- Lines 62–83: `get_seen_validator` / `insert_seen_validator`.

Result under concurrency: both messages return success (both are gossiped onward), and the stored preference is whichever thread inserted **last**, which need not be the first-seen/first-accepted one.

### Prysm root cause

In `validate_signed_proposer_preferences.go`:

- Lines 76–78: `if cache.Has(dependentRoot, slot)` → `ValidationIgnore`.
- Lines 80–141: expensive validation (state, signature, proposal-slot checks). **Race window.**
- Lines 143–151: `cache.Add(...)` is called, its **return value is discarded**, and the function unconditionally returns `ValidationAccept`.

In `beacon-chain/cache/proposer_preferences.go`:

- Lines 96–107: `Add` is atomic under lock and first-wins — it keeps the existing entry and returns `false` if `(slot, dependentRoot)` is already present.
- Lines 139–149: `Has` is a separate read-locked scan.

Result under concurrency: the cache correctly keeps the first preference, but because the validator ignores `Add == false`, the losing conflicting message is still returned as `ValidationAccept` and propagated to peers, violating first-seen at the gossip layer.

### Why this is one bug, not two

Both clients share the same root-cause pattern — *non-atomic check-then-insert across an expensive validation window, with the insert outcome not honoured* — against the same spec rule. The fix pattern is also the same: claim the key atomically at insert time and ignore the loser.


## Attack / trigger scenario

1. A proposer for a future Gloas slot signs two conflicting proposer-preference messages for the same `(proposal_slot, dependent_root, validator_index)`: A with `fee_recipient = 0xAAAA…` and B with `fee_recipient = 0xBBBB…`. Both signatures are valid; only the proposer can create this pair.
2. A and B are delivered to a victim node concurrently, e.g. published simultaneously through two different peers / gossip paths so that two validation tasks run in parallel.
3. Both tasks pass the seen-check (nothing inserted yet), both complete validation, both insert.
4. The node accepts and re-gossips **both** A and B. On Lighthouse, the cached preference ends up as the last inserter's value; on Prysm, the cache holds the first value but B was still propagated as accepted.
5. Different nodes can therefore hold and honour different fee recipients for the same proposal slot, depending on local thread scheduling — exactly the divergence the first-seen rule exists to prevent. Builders / relays consuming preferences from different nodes may act on different values.

No signature forgery is involved and no third party can trigger this against an honest proposer who signs only one preference set.

## Impact

**Suggested severity: Low.** Suggested impact category, if the program requires selecting one: *griefing / spec first-seen violation causing inconsistent propagation* (closest available category; this is not theft or freezing of funds).

Concrete impact:

- Violation of the Gloas first-seen gossip rule in two independent clients, with both conflicting messages accepted and propagated.
- Non-deterministic, scheduling-dependent cached `fee_recipient` on Lighthouse nodes (last-writer-wins overwrite), so nodes disagree about the proposer's stated preferences for a slot.
- Downstream consumers of preferences (builders, relays, proposer tooling) can observe different values for the same `(proposal_slot, dependent_root)` from different nodes.

Honest limits (stated so triage can price this correctly):

- **Self-equivocation only.** Both messages must be signed by the proposer; nobody can forge another validator's preferences or affect another validator's slot.
- **Concurrency-only.** Sequential A-then-B is correctly ignored by both clients (shown in the PoC). Exploitability depends on the gossip validation path actually running the two validations in parallel and on hitting the validation window.
- **No direct fund loss** to third parties, no consensus-safety failure, and Gloas preferences are not yet live on mainnet.
- I therefore expect at most a low-severity / small appreciation outcome, and I am submitting mainly so the first-seen claim is made atomic before Gloas ships, while the fix is still cheap.

## Steps to reproduce

### A. Logic replica (runnable today, no client build needed)

The Python replica in the Proof of Concept section mirrors only the check-then-insert logic cited above, with a barrier forcing both threads past the seen-check before either inserts (standing in for the state/BLS work in the real validation window), plus a correct atomic first-seen control.

```bash
python3 lead1_proposer_preferences_replica.py
```

Expected: sequential second preference ignored in both clients; concurrent delivery both-accepted in both clients (200/200 in my runs); correct atomic control both-accepted 0/200. Full output is in the PoC section.

### B. Code inspection (2 minutes)

1. Lighthouse: read `gossip_verified_proposer_preferences.rs` lines 81–89 (check), 91–194 (window), 198–202 (insert); then `proposer_preference_cache.rs` lines 12, 14 (two locks) and 54–60 (unconditional overwrite).
2. Prysm: read `validate_signed_proposer_preferences.go` lines 76–78 (check), 80–141 (window), 143–151 (`Add` result ignored, always accept); then `proposer_preferences.go` lines 96–107 (`Add` returns `false` for the loser).

### C. Real-client / devnet confirmation (recommended before paying any submission fee)

Regression tests against the real APIs and a Kurtosis devnet procedure are given in Sections 8–9. I could not run Kurtosis in my research environment (no Docker), so I do **not** claim a live-network reproduction; the replica proves the logic flaw, and Section 9 is the exact procedure to prove propagation divergence on real nodes.


## Proof of concept

### Runnable replica (`lead1_proposer_preferences_replica.py`)

This is a faithful logic replica, clearly labelled as such: no Lighthouse/Prysm binary is run and no network traffic is sent. It copies the check/insert structure and lock layout from the pinned sources cited above. A and B share slot/root/validator and differ only in fee recipient; validation success is modelled as always-true after a delay, because both messages are validly signed by the proposer in the real scenario.

```python
#!/usr/bin/env python3
"""
REPLICA PoC -- NOT a real client. No Lighthouse/Prysm binary is run.
Defensive, local only. No network.

It faithfully mirrors ONLY the check-then-insert logic extracted from:

LIGHTHOUSE (pinned 57c2abc1)
  beacon_node/beacon_chain/src/proposer_preferences_verification/
    gossip_verified_proposer_preferences.rs
      L81-89   get_seen_validator(slot, dependent_root, validator) -> AlreadySeen
      L91-194  expensive validation (consistency, fork-choice, state load,
               proposer lookup, BLS signature)   <-- race window
      L198-202 insert_seen_validator(); insert_preferences()  (two calls)
    proposer_preference_cache.rs
      L12,14   preferences and seen are TWO separate RwLocks
      L54-60   insert_preferences: BTreeMap.insert((slot,root), prefs)
               = UNCONDITIONAL overwrite, returns nothing
      L62-83   get_seen_validator / insert_seen_validator

PRYSM (pinned 96cbd592)
  beacon-chain/sync/validate_signed_proposer_preferences.go
      L76-78   if cache.Has(dependentRoot, slot) -> ValidationIgnore
      L80-141  expensive validation (state, signature, proposal slot)
      L143-151 cache.Add(...)  <-- return value IGNORED; always ValidationAccept
  beacon-chain/cache/proposer_preferences.go
      L96-107  Add: under lock, if (slot,dependentRoot) exists keep old,
               return false; else append, return true  (atomic first-wins)
      L139-149 Has: read-locked scan

SPEC (consensus-specs 518f395, specs/gloas/p2p-interface.md)
      L1217-1220 [IGNORE] "These are the first valid preferences seen for
               this dependent root and slot"; key=(proposal_slot, dependent_root)
      L1274-1275 seen.proposer_preferences[prefs_key] = preferences (at end)

Assumption stated plainly: both A and B are VALIDLY SIGNED by the real
proposer for the same (proposal_slot, dependent_root, validator_index),
differing only in fee_recipient (A=0xAA.., B=0xBB..). Only the proposer
themselves can create this pair; nobody can forge another validator's.
Validation success is therefore modelled as always-true after a delay
that stands in for the state/signature work between check and insert.
"""
import threading, time
from collections import Counter

SLOT, ROOT, VAL = 100, "dependent_root_X", 42
A = {"name": "A", "fee_recipient": "0xAAAA", "slot": SLOT, "root": ROOT, "validator": VAL}
B = {"name": "B", "fee_recipient": "0xBBBB", "slot": SLOT, "root": ROOT, "validator": VAL}
WINDOW = 0.002  # stands in for fork-choice/state/BLS work between check and insert

# ---------------- Lighthouse replica ----------------
class LighthouseReplica:
    def __init__(self):
        self.preferences = {}          # (slot, root) -> pref   [own RwLock in Rust]
        self.seen = {}                 # slot -> set((root, validator)) [separate RwLock]
        self.pref_lock, self.seen_lock = threading.Lock(), threading.Lock()
        self.insert_order = []
    def get_seen_validator(self, slot, root, val):          # cache.rs L62-72
        with self.seen_lock:
            return (root, val) in self.seen.get(slot, set())
    def insert_seen_validator(self, p):                     # cache.rs L74-83
        with self.seen_lock:
            self.seen.setdefault(p["slot"], set()).add((p["root"], p["validator"]))
    def insert_preferences(self, p):                        # cache.rs L54-60: overwrite!
        with self.pref_lock:
            self.preferences[(p["slot"], p["root"])] = p
            self.insert_order.append(p["name"])
    def verify(self, p, barrier=None):                      # gossip_...rs L69-205
        if self.get_seen_validator(p["slot"], p["root"], p["validator"]):   # L81-89
            return "AlreadySeen(Ignore)"
        if barrier: barrier.wait()   # force: both passed the check before either inserts
        time.sleep(WINDOW)           # L91-194 validation window
        self.insert_seen_validator(p)   # L198-199
        self.insert_preferences(p)      # L201-202
        return "Accept"
    def cached(self): return self.preferences[(SLOT, ROOT)]["name"]

# ---------------- Prysm replica ----------------
class PrysmReplica:
    def __init__(self):
        self.preferences = {}   # slot -> list[pref]
        self.lock = threading.RLock()
        self.add_results = []
    def has(self, root, slot):                              # cache.go L139-149
        with self.lock:
            return any(p["root"] == root for p in self.preferences.get(slot, []))
    def add(self, p, slot):                                 # cache.go L96-107 first-wins
        with self.lock:
            if any(x["root"] == p["root"] for x in self.preferences.get(slot, [])):
                self.add_results.append((p["name"], False)); return False
            self.preferences.setdefault(slot, []).append(p)
            self.add_results.append((p["name"], True)); return True
    def validate(self, p, barrier=None):                    # validate_...go L21-152
        if self.has(p["root"], p["slot"]):                  # L76-78
            return "ValidationIgnore"
        if barrier: barrier.wait()
        time.sleep(WINDOW)                                  # L80-141 validation window
        self.add(p, p["slot"])                              # L143-149 return IGNORED
        return "ValidationAccept"                           # L151 always
    def cached(self): return self.preferences[SLOT][0]["name"]

# ---------------- Correct first-seen (what spec wants) ----------------
class CorrectReplica:
    """Atomic claim at insert time: check+insert under ONE lock; loser ignored."""
    def __init__(self):
        self.preferences, self.lock = {}, threading.Lock()
    def verify(self, p, barrier=None):
        if barrier: barrier.wait()
        time.sleep(WINDOW)
        with self.lock:
            if (p["slot"], p["root"]) in self.preferences:
                return "Ignore(already-seen)"
            self.preferences[(p["slot"], p["root"])] = p
            return "Accept"
    def cached(self): return self.preferences[(SLOT, ROOT)]["name"]

def sequential(cls, label):
    c = cls(); r1, r2 = c.verify(A), c.verify(B)
    print(f"[{label}] sequential A then B: A={r1}  B={r2}  cache={c.cached()}")
    return r1, r2, c.cached()

def concurrent(cls, label, trials=200):
    both_accept, cache_counter, flip = 0, Counter(), 0
    for _ in range(trials):
        c = cls(); barrier = threading.Barrier(2); results = {}
        ts = [threading.Thread(target=lambda p=p: results.__setitem__(p["name"], c.verify(p, barrier)))
              for p in (A, B)]
        # Prysm/Correct name the method differently in spirit only; unify:
        [t.start() for t in ts]; [t.join() for t in ts]
        accepts = sum(1 for v in results.values() if "Accept" in v)
        if accepts == 2: both_accept += 1
        cache_counter[c.cached()] += 1
        # Lighthouse flip = cache holds the one inserted SECOND (last writer wins),
        # i.e. not the first-inserted/first-seen preference.
        if isinstance(c, LighthouseReplica) and len(c.insert_order) == 2 \
           and c.cached() != c.insert_order[0]:
            flip += 1
    print(f"[{label}] concurrent A||B x{trials} (barrier = both pass check first): "
          f"both-accepted={both_accept}/{trials}  final-cache={dict(cache_counter)}"
          + (f"  cache!=first-inserted(flip)={flip}/{trials}" if label == "Lighthouse" else ""))
    return both_accept, cache_counter, flip

# unify Prysm method name for the harness
PrysmReplica.verify = PrysmReplica.validate

if __name__ == "__main__":
    print("=== REPLICA ONLY (not Lighthouse/Prysm binaries) ===")
    print("A and B: same slot/root/validator, both validly signed by proposer, fee A=0xAAAA B=0xBBBB\n")
    sequential(LighthouseReplica, "Lighthouse")
    sequential(PrysmReplica, "Prysm")
    sequential(CorrectReplica, "Correct-first-seen")
    print()
    concurrent(LighthouseReplica, "Lighthouse")
    concurrent(PrysmReplica, "Prysm")
    concurrent(CorrectReplica, "Correct-first-seen")
    print()
    # Deterministic interleaving, no timing luck: A checks, B checks, A inserts, B inserts
    lh = LighthouseReplica()
    assert not lh.get_seen_validator(SLOT, ROOT, VAL)   # A check passes
    assert not lh.get_seen_validator(SLOT, ROOT, VAL)   # B check passes (nothing inserted yet)
    lh.insert_seen_validator(A); lh.insert_preferences(A)  # A finishes first -> cache=A
    print(f"[Lighthouse] deterministic: A inserted first, cache={lh.cached()}")
    lh.insert_seen_validator(B); lh.insert_preferences(B)  # B finishes second
    print(f"[Lighthouse] deterministic: B inserted second, cache={lh.cached()}  <-- OVERWRITTEN, both were Accept")
    pr = PrysmReplica()
    assert not pr.has(ROOT, SLOT) and not pr.has(ROOT, SLOT)
    print(f"[Prysm] deterministic: Add(A)={pr.add(A, SLOT)} Add(B)={pr.add(B, SLOT)} cache={pr.cached()}"
          "  <-- cache keeps first, but validate() ignores Add's false and still returns ValidationAccept for B")
    print("\nVERDICT OF REPLICA: sequential second preference is rejected/ignored in BOTH clients.")
    print("Concurrency only: Lighthouse = both Accept + last-writer cache overwrite.")
    print("Prysm = both ValidationAccept (both propagate) but cache stays first-seen.")
    print("Correct atomic first-seen = exactly one Accept in all cases.")
```

### Actual output (exit code 0; re-run 2026-12-19)

```text
=== REPLICA ONLY (not Lighthouse/Prysm binaries) ===
A and B: same slot/root/validator, both validly signed by proposer, fee A=0xAAAA B=0xBBBB

[Lighthouse] sequential A then B: A=Accept  B=AlreadySeen(Ignore)  cache=A
[Prysm] sequential A then B: A=ValidationAccept  B=ValidationIgnore  cache=A
[Correct-first-seen] sequential A then B: A=Accept  B=Ignore(already-seen)  cache=A

[Lighthouse] concurrent A||B x200 (barrier = both pass check first): both-accepted=200/200  final-cache={'A': 190, 'B': 10}  cache!=first-inserted(flip)=200/200
[Prysm] concurrent A||B x200 (barrier = both pass check first): both-accepted=200/200  final-cache={'B': 176, 'A': 24}
[Correct-first-seen] concurrent A||B x200 (barrier = both pass check first): both-accepted=0/200  final-cache={'B': 192, 'A': 8}

[Lighthouse] deterministic: A inserted first, cache=A
[Lighthouse] deterministic: B inserted second, cache=B  <-- OVERWRITTEN, both were Accept
[Prysm] deterministic: Add(A)=True Add(B)=False cache=A  <-- cache keeps first, but validate() ignores Add's false and still returns ValidationAccept for B

VERDICT OF REPLICA: sequential second preference is rejected/ignored in BOTH clients.
Concurrency only: Lighthouse = both Accept + last-writer cache overwrite.
Prysm = both ValidationAccept (both propagate) but cache stays first-seen.
Correct atomic first-seen = exactly one Accept in all cases.
```

### How to read the result

- **Sequential = correct** in both clients: the second preference is ignored. This confirms the seen-check itself works.
- **Concurrent = both accepted, 200/200**, in both client replicas, while the correct atomic first-seen control accepts exactly one (both-accepted 0/200). The only difference is atomicity of check-and-insert.
- **Lighthouse flip = 200/200:** the final cache never holds the first-inserted preference; the last inserter overwrites it.
- **Prysm:** `Add(A)=True`, `Add(B)=False`, cache keeps A — but the validator discards that `false` and still returns `ValidationAccept` for B, so B propagates.
- The deterministic interleaving at the end (A checks, B checks, A inserts, B inserts) shows the flaw without any timing luck: once both checks pass before either insert, the outcome is forced.

## Recommended fix

Principle: **claim the first-seen key atomically at insert time, after validation, and ignore the loser.** Do not reserve the key before signature verification — that would let an invalid message squat the key and block the valid one. Keep the existing early seen-check as a cheap pre-filter only; correctness must come from the atomic claim.

### Prysm (one-line class fix — honour the existing `Add` result)

`Add` already implements atomic first-wins; the validator must use its return value:

```go
// validate_signed_proposer_preferences.go, replacing lines 143-151
if !s.proposerPreferencesCache.Add(cache.ProposerPreference{ /* ... */ }, slot) {
    return pubsub.ValidationIgnore, nil // lost the first-seen race
}
msg.ValidatorData = signedPreferences
return pubsub.ValidationAccept, nil
```

### Lighthouse (atomic try-insert under one lock)

Merge the seen-set and preferences under a single lock (or hold the preferences write-lock across both updates in a fixed lock order), insert only if absent, and report whether this caller won:

```rust
// proposer_preference_cache.rs
pub fn try_insert(&self, prefs: GossipVerifiedProposerPreferences) -> bool {
    let slot = prefs.signed_preferences.message.proposal_slot;
    let root = prefs.signed_preferences.message.dependent_root;
    let val  = prefs.signed_preferences.message.validator_index;
    let mut preferences = self.preferences.write();
    if preferences.contains_key(&(slot, root)) {
        return false; // first-seen already claimed
    }
    preferences.insert((slot, root), prefs);
    self.seen.write().entry(slot).or_default().insert((root, val));
    true
}

// gossip_verified_proposer_preferences.rs (caller)
if !cache.try_insert(gossip_verified.clone()) {
    return Err(ProposerPreferencesError::AlreadySeen { /* ... */ });
}
```

### Audit note

The same `Has`-then-`Add` / check-then-insert pattern should be audited wherever a spec first-seen rule guards gossip acceptance (payload envelopes, bids, and other Gloas topics), because the early check gives a false sense of correctness while the race lives in the validation window.

## 8. Real-client regression tests (prepared, not yet run)

These were written against the real APIs at the pinned revisions but **not executed** in my environment (no Go/Rust toolchain). They are regression tests to accompany a devnet PoC, not a substitute for one. Expected after the fix: exactly one accept per `(slot, dependent_root)`, the other ignored/`AlreadySeen`, and the cache holding the accepted preference. Before the fix, concurrent trials can accept both; a single passing run before the fix does not disprove the race (scheduling luck), so run many slots/trials.

- **Lighthouse (Rust):** append a concurrent conflicting-preferences test to `beacon_node/beacon_chain/tests/events.rs`, reusing `BeaconChainHarness`, `deterministic_keypairs(64)`, `proposer_lookahead`, `Domain::ProposerPreferences`, signing A (`0xaa` fee) and B (`0xbb` fee) with the proposer's key, releasing both `verify_proposer_preferences_for_gossip` calls from a `Barrier`, and asserting exactly one `Ok` per slot.
- **Prysm (Go):** append a concurrent test to `beacon-chain/sync/validate_signed_proposer_preferences_test.go`, reusing `setupSignedProposerPreferencesService(t)`, building a second message with a different `FeeRecipient` re-signed by the same proposer key, releasing both `validateSignedProposerPreferencesGossip` calls from a start channel over ~100 trials, and asserting exactly one `ValidationAccept`.

## 9. Kurtosis devnet confirmation procedure

On a machine with Docker (16 GiB RAM recommended):

1. Launch a Kurtosis `ethereum-package` devnet with Gloas enabled: e.g. 2 Lighthouse + 2 Prysm beacon nodes with matching EL clients and enough validators for proposer lookahead.
2. From the proposer's key, sign two conflicting preferences A and B for the same `(proposal_slot, dependent_root)`.
3. Inject A and B concurrently from two different peers (raw gossip publish, synchronised release); repeat over many slots to measure hit rate.
4. Per node, record: validation result for each message (Accept/Ignore), final cached fee recipient, and whether both propagated to other nodes.
5. Bounty-grade success criterion: both accepted **and** divergent cached preferences across nodes, reproducibly — not a one-off scheduling fluke.

## Disclosure and duplicate note

Researched locally and defensively against pinned public source revisions (`consensus-specs 518f3954`, `lighthouse 57c2abc1`, `prysm 96cbd592`). No traffic was sent to any real node or network. I found no public report of this exact race during my investigation, but I cannot rule out a prior private submission; if this duplicates an earlier report, I accept the duplicate outcome and would appreciate confirmation of the root cause. If triage considers this informational or out of scope because it requires proposer self-equivocation, I understand — I have stated that limit up front rather than inflating severity. A small appreciation for a valid pre-Gloas hardening fix would be gratefully received.

## References (source locations)

- consensus-specs `518f3954` — `specs/gloas/p2p-interface.md`, lines 1217–1220 (first-seen `[IGNORE]` rule), 1274–1275 (seen key recorded).
- Lighthouse `57c2abc1` — `beacon_node/beacon_chain/src/proposer_preferences_verification/gossip_verified_proposer_preferences.rs`, lines 81–89, 91–194, 198–202; `proposer_preference_cache.rs`, lines 12, 14, 54–60, 62–83.
- Prysm `96cbd592` — `beacon-chain/sync/validate_signed_proposer_preferences.go`, lines 76–78, 80–141, 143–151; `beacon-chain/cache/proposer_preferences.go`, lines 96–107, 139–149.
