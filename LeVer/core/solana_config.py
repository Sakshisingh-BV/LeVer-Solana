# ──────────────────────────────────────────────────────────────────────
# core/solana_config.py  — 🆕 NEW
# Solana local test configuration.
#
# Mirrors core/config.py (Anvil/EVM config) but for the Solana toolchain.
# Uses solana-test-validator for local simulation.
# ──────────────────────────────────────────────────────────────────────

import os

# ── Solana Cluster / RPC ─────────────────────────────────────────────

SOLANA_TEST_VALIDATOR_URL = os.getenv(
    "SOLANA_TEST_VALIDATOR_URL", "http://127.0.0.1:8899"
)

SOLANA_CLUSTER = os.getenv("SOLANA_CLUSTER", "localnet")

# ── CLI Paths ────────────────────────────────────────────────────────

ANCHOR_CLI = os.getenv("ANCHOR_CLI", "anchor")
SOLANA_CLI = os.getenv("SOLANA_CLI", "solana")
CARGO_KANI_CLI = os.getenv("CARGO_KANI_CLI", "cargo-kani")
SOLANA_KEYGEN_CLI = os.getenv("SOLANA_KEYGEN_CLI", "solana-keygen")

# Wall-clock limit for one `anchor build`, in seconds ($ANCHOR_BUILD_TIMEOUT).
# The first build of a run compiles every dependency, which takes several
# minutes on a 2-core Codespace; later iterations reuse that build cache.
DEFAULT_ANCHOR_BUILD_TIMEOUT = 1200
ANCHOR_BUILD_TIMEOUT_ENV = "ANCHOR_BUILD_TIMEOUT"

# ── LiteSVM dynamic tests ────────────────────────────────────────────
# Functional and adversarial tests run in-process with LiteSVM (`cargo test`);
# no local validator is started.

CARGO_CLI = os.getenv("CARGO_CLI", "cargo")

# Wall-clock limit for one `cargo test` run, in seconds ($LITESVM_TEST_TIMEOUT).
DEFAULT_LITESVM_TEST_TIMEOUT = 900
LITESVM_TEST_TIMEOUT_ENV = "LITESVM_TEST_TIMEOUT"

# Test dev-dependencies, as Anchor's own LiteSVM template pins them for the
# Anchor version above (cli/src/rust_template.rs at tag v<ANCHOR_VERSION>).
# Update them together with ANCHOR_VERSION.
LITESVM_DEV_DEPENDENCIES = {
    "litesvm": os.getenv("LITESVM_VERSION", "0.10.0"),
    "solana-message": "3.0.1",
    "solana-transaction": "3.0.2",
    "solana-signer": "3.0.0",
    "solana-keypair": "3.0.1",
}

# ── Test Keypairs (LOCAL-NET ONLY — never use on mainnet) ────────────
# These are well-known devnet/localnet keypairs for testing.

SOLANA_TEST_CONFIG = {
    "rpc_url": SOLANA_TEST_VALIDATOR_URL,
    "cluster": SOLANA_CLUSTER,
    "accounts": {
        "Deployer": {
            "role": "SYSTEM_DEPLOYER",
            "keypair_path": os.getenv(
                "SOLANA_DEPLOYER_KEYPAIR",
                os.path.expanduser("~/.config/solana/id.json"),
            ),
            "description": "Program deploy authority",
        },
        # --- Honest Users (2 accounts) ---
        "Alice": {
            "role": "HONEST_USER",
            "keypair_path": "",  # TODO: Generate or load test keypair
            "description": "Honest end-user A",
        },
        "Bob": {
            "role": "HONEST_USER",
            "keypair_path": "",  # TODO: Generate or load test keypair
            "description": "Honest end-user B",
        },
        # --- Malicious Attackers (2 accounts) ---
        "Mallory": {
            "role": "MALICIOUS_ATTACKER",
            "keypair_path": "",  # TODO: Generate or load test keypair
            "description": "Malicious attacker attempting exploits",
        },
        "Sybil": {
            "role": "MALICIOUS_ATTACKER",
            "keypair_path": "",  # TODO: Generate or load test keypair
            "description": "Sybil attacker (duplicate account aliasing)",
        },
    },
}

# ── Anchor Workspace Defaults ────────────────────────────────────────

# The devcontainer (.devcontainer/Dockerfile) exports these; the fallbacks only
# apply outside it and must match the Dockerfile ARGs.
ANCHOR_WORKSPACE_DEFAULTS = {
    "anchor_version": os.getenv("ANCHOR_VERSION", "1.0.3"),
    "solana_version": os.getenv("SOLANA_VERSION", "3.1.10"),
    "rust_version": os.getenv("RUST_VERSION", "1.91.0"),
    "program_name": "lever_target",
}


def get_simulation_agents():
    """Returns a dict of all test accounts excluding the Deployer."""
    return {
        k: v
        for k, v in SOLANA_TEST_CONFIG["accounts"].items()
        if k != "Deployer"
    }
