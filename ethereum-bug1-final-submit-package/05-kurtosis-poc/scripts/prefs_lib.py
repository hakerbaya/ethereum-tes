#!/usr/bin/env python3
"""SSZ + BLS helpers for Gloas SignedProposerPreferences (Bug 1 Kurtosis PoC).

Pure-Python, no client binary. Implements only what the injector needs:
  - hash_tree_root for ProposerPreferences / ForkData / SigningData containers
  - compute_domain(DOMAIN_PROPOSER_PREFERENCES=0x0D000000, fork_version, gvr)
  - BLS signing via py_ecc (G2ProofOfPossession, eth2 DST)
  - EIP-2333 key derivation from mnemonic (for Kurtosis default-mnemonic keys)
  - Beacon API JSON encoding of SignedProposerPreferences

Container (consensus-specs specs/gloas/p2p-interface.md):
  class ProposerPreferences(Container):
      dependent_root: Root            # Bytes32
      proposal_slot: Slot             # uint64
      validator_index: ValidatorIndex # uint64
      fee_recipient: ExecutionAddress # Bytes20
      target_gas_limit: Uint64        # uint64
  class SignedProposerPreferences(Container):
      message: ProposerPreferences
      signature: BLSSignature         # Bytes96

Self-test:  python3 prefs_lib.py --self-test
"""
import hashlib
import struct

DOMAIN_PROPOSER_PREFERENCES = bytes.fromhex("0d000000")
# GLOAS_FORK_VERSION: mainnet preset 0x07000000, minimal preset 0x07000001
# (consensus-specs configs/mainnet.yaml / configs/minimal.yaml).
# Kurtosis devnets may override fork versions in genesis config.yaml --
# ALWAYS read the actual value from the node's /eth/v1/config/spec.
GLOAS_FORK_VERSION_MAINNET = bytes.fromhex("07000000")
GLOAS_FORK_VERSION_MINIMAL = bytes.fromhex("07000001")


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _chunk(data: bytes) -> bytes:
    assert len(data) <= 32
    return data.ljust(32, b"\x00")


def _merkleize(chunks):
    """SSZ merkleize: pad to next power of two with zero chunks, pairwise hash."""
    if not chunks:
        return b"\x00" * 32
    width = 1
    while width < len(chunks):
        width *= 2
    layer = list(chunks) + [b"\x00" * 32] * (width - len(chunks))
    while len(layer) > 1:
        layer = [_sha256(layer[i] + layer[i + 1]) for i in range(0, len(layer), 2)]
    return layer[0]


def _uint64_chunk(v: int) -> bytes:
    return _chunk(struct.pack("<Q", v))


def hash_tree_root_proposer_preferences(dependent_root: bytes, proposal_slot: int,
                                       validator_index: int, fee_recipient: bytes,
                                       target_gas_limit: int) -> bytes:
    assert len(dependent_root) == 32 and len(fee_recipient) == 20
    return _merkleize([
        dependent_root,                      # Bytes32 root = itself
        _uint64_chunk(proposal_slot),
        _uint64_chunk(validator_index),
        _chunk(fee_recipient),               # Bytes20 chunk
        _uint64_chunk(target_gas_limit),
    ])


def hash_tree_root_fork_data(current_version: bytes, genesis_validators_root: bytes) -> bytes:
    assert len(current_version) == 4 and len(genesis_validators_root) == 32
    return _merkleize([_chunk(current_version), genesis_validators_root])


def compute_domain(domain_type: bytes, fork_version: bytes,
                   genesis_validators_root: bytes) -> bytes:
    fork_data_root = hash_tree_root_fork_data(fork_version, genesis_validators_root)
    return domain_type + fork_data_root[:28]


def compute_signing_root(object_root: bytes, domain: bytes) -> bytes:
    assert len(object_root) == 32 and len(domain) == 32
    return _merkleize([object_root, domain])


def sign_proposer_preferences(privkey: int, dependent_root: bytes, proposal_slot: int,
                              validator_index: int, fee_recipient: bytes,
                              target_gas_limit: int, fork_version: bytes,
                              genesis_validators_root: bytes) -> dict:
    """Return Beacon-API JSON dict for one SignedProposerPreferences."""
    from py_ecc.bls import G2ProofOfPossession as bls

    obj_root = hash_tree_root_proposer_preferences(
        dependent_root, proposal_slot, validator_index, fee_recipient, target_gas_limit)
    domain = compute_domain(DOMAIN_PROPOSER_PREFERENCES, fork_version,
                            genesis_validators_root)
    signing_root = compute_signing_root(obj_root, domain)
    signature = bls.Sign(privkey, signing_root)
    return {
        "message": {
            "dependent_root": "0x" + dependent_root.hex(),
            "proposal_slot": str(proposal_slot),
            "validator_index": str(validator_index),
            "fee_recipient": "0x" + fee_recipient.hex(),
            "target_gas_limit": str(target_gas_limit),
        },
        "signature": "0x" + signature.hex(),
    }


# ---------------------------------------------------------------- EIP-2333
def _hkdf_mod_r(ikm: bytes, key_info: bytes = b"") -> int:
    """EIP-2333 ikm_to_lamport_sk / HKDF_mod_r (SHA-256)."""
    salt = b"BLS-SIG-KEYGEN-SALT-"
    sk = 0
    while sk == 0:
        salt = _sha256(salt)
        prk = _hmac_sha256(salt, ikm + b"\x00")
        okm = b""
        t = b""
        info = key_info + struct.pack(">H", 48)  # L=48
        for i in range(1, 4):
            t = _hmac_sha256(prk, t + info + bytes([i]))
            okm += t
        sk = int.from_bytes(okm[:48], "big") % CURVE_ORDER
    return sk


def _hmac_sha256(key: bytes, msg: bytes) -> bytes:
    import hmac
    return hmac.new(key, msg, hashlib.sha256).digest()


CURVE_ORDER = 52435875175126190479447740508185965837690552500527637822603658699938581184513


def _derive_child(parent_sk: int, index: int) -> int:
    """EIP-2333 derive_child_sk with lamport PK."""
    assert 0 <= index < 2**32
    salt = index.to_bytes(4, "big")
    ikm = parent_sk.to_bytes(32, "big")
    lamport_0 = _ikm_to_lamport_sk(ikm, salt)
    lamport_1 = _ikm_to_lamport_sk(bytes(b ^ 0xFF for b in ikm), salt)
    lamport_pk = b"".join(_sha256(chunk) for chunk in _split32(lamport_0 + lamport_1))
    return _hkdf_mod_r(_sha256(lamport_pk))


def _split32(data: bytes):
    return [data[i:i + 32] for i in range(0, len(data), 32)]


def _ikm_to_lamport_sk(ikm: bytes, salt: bytes) -> bytes:
    prk = _hmac_sha256(salt, ikm)
    okm, t = b"", b""
    for i in range(1, 256 // 32 + 1):
        t = _hmac_sha256(prk, t + bytes([i]))
        okm += t
    return okm[:32 * 255]


def validator_privkey_from_mnemonic(mnemonic_phrase: str, index: int) -> int:
    """EIP-2334 signing key path m/12381/3600/{index}/0/0 from BIP39 mnemonic.

    Kurtosis ethereum-package derives genesis validator keys from a default
    mnemonic (see README: verify the mnemonic your package version uses, or
    set your own in network_params if supported). This helper lets the
    injector sign as any genesis validator on YOUR OWN devnet.
    """
    from mnemonic import Mnemonic
    seed = Mnemonic("english").to_seed(mnemonic_phrase, passphrase="")
    sk = _hkdf_mod_r(seed)
    for child in (12381, 3600, index, 0, 0):
        sk = _derive_child(sk, child)
    return sk


def _self_test() -> None:
    from py_ecc.bls import G2ProofOfPossession as bls
    priv = 123456789
    pub = bls.SkToPk(priv)
    gvr = bytes.fromhex("11" * 32)
    dep = bytes.fromhex("22" * 32)
    signed = sign_proposer_preferences(
        priv, dep, 100, 42, bytes.fromhex("aa" * 20), 60_000_000,
        GLOAS_FORK_VERSION_MAINNET, gvr)
    obj_root = hash_tree_root_proposer_preferences(
        dep, 100, 42, bytes.fromhex("aa" * 20), 60_000_000)
    domain = compute_domain(DOMAIN_PROPOSER_PREFERENCES,
                            GLOAS_FORK_VERSION_MAINNET, gvr)
    signing_root = compute_signing_root(obj_root, domain)
    sig = bytes.fromhex(signed["signature"][2:])
    assert bls.Verify(pub, signing_root, sig), "BLS verify failed"
    # A/B must differ only in fee_recipient -> different roots/signatures
    other = sign_proposer_preferences(
        priv, dep, 100, 42, bytes.fromhex("bb" * 20), 60_000_000,
        GLOAS_FORK_VERSION_MAINNET, gvr)
    assert other["signature"] != signed["signature"]
    print("self-test OK: SSZ roots + domain + BLS sign/verify")
    print("domain:", domain.hex())
    print("signing_root:", signing_root.hex())


if __name__ == "__main__":
    import sys
    if "--self-test" in sys.argv:
        _self_test()
    else:
        print(__doc__)
