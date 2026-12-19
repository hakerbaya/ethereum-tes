# Lighthouse Gloas proposer-preferences first-seen race allows concurrent conflicting preferences to overwrite cached fee recipient

## Target
Lighthouse

## Severity
Low

## Glamsterdam specific?
Yes

## Vulnerable version or commit
Lighthouse commit `57c2abc1`, Prysm commit `96cbd592`, consensus-specs commit `518f3954`

## Short description
Lighthouse Gloas proposer-preferences gossip validation checks first-seen cache, then validates, then inserts without re-checking. Two conflicting signed proposer preferences processed concurrently can both be accepted, and Lighthouse cache can be overwritten by second preference. This violates first-seen rule.

## Attack scenario
Proposer signs two different proposer preferences for same proposal slot and dependent root, with different fee recipient/gas limit. Both are gossiped concurrently to Lighthouse node. Due to check-then-insert race, both pass AlreadySeen check before either inserts. Second insert overwrites cached preference.

## Impact
Nodes/builders may disagree which proposer preference is valid for that slot. Bids matching first preference may be rejected by nodes that cached second preference, and vice versa. This can cause bid acceptance inconsistency and griefing for one slot. No fund theft or chain split claimed.

## Components
Lighthouse `gossip_verified_proposer_preferences.rs`, `proposer_preference_cache.rs`. Similar double-accept issue in Prysm `validate_signed_proposer_preferences.go`, but Prysm cache is first-wins.

## Proof of concept
Local logic replica PoC run: sequential A then B correctly gives A=Accept, B=AlreadySeen, cache=A. Concurrent A||B x200 gives both-accepted=200/200 and cache flip=200/200 in Lighthouse model. Atomic first-seen control gives both-accepted=0/200. Full PoC code and output are in attached report.

## Suggested fix
Make first-seen insertion atomic. At insert time, check and insert under same lock; if preference already exists, return AlreadySeen/Ignore and do not overwrite. In Prysm, honour `Add()` return value and return ValidationIgnore if already present.

## Additional information
Affected commits: Lighthouse `57c2abc1`, Prysm `96cbd592`, consensus-specs `518f3954`. Glamsterdam/Gloas specific. Only proposer can sign conflicting preferences. I am claiming Low severity and requesting review/appreciation if valid.
