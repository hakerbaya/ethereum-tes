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
