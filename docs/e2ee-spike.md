# E2EE spike: library choice (plan Part B, phase B1)

**Recommendation: [mindroom-nio](https://github.com/mindroom-ai/mindroom-nio)
1.4.4 (`mindroom-nio[e2e]`), pinned exactly.** It is a fork of matrix-nio
whose crypto runs on vodozemac. It keeps the worker in Python, and it is
the only candidate that could sign its own device headlessly. The rest of
this PR (the encrypted adapter, the bootstrap tool, and the tests) is built
on it.

## How it was tested

There was no matrix.org account to use for testing, so the spike ran
against a throwaway **Synapse 1.166** in the dev container. The scenarios
became `worker/tests/test_e2ee_synapse.py`, which now also runs in CI. The
bot side is the real `Bot.run()`; a second nio client stands in for Element.

| Scenario (plan B6) | Result |
|---|---|
| 1. Encrypted message gets an encrypted reply; bot's device cross-signed | ✅ |
| 2. Cold start: two messages sent while the bot was asleep | ✅ both decrypted and answered |
| 3. Lost store (store and backups deleted) | ✅ new device, signed from the recovery key; the message sent to the old device gets an encrypted "please resend"; next message answered |
| 4. Corrupted store | ✅ falls back to `store.fkcs.bak.1`; bad file kept as `store.fkcs.corrupt` |
| 5. Owner adds a new device | ✅ the new device reads the bot's replies |
| 6. Pi can't read `matrix/` or see E2EE secrets | ✅ by construction (root-only dirs, `build_env` allow-list); unit-tested. Re-check live |
| 7. Server sees only `m.room.encrypted` | ✅ |
| 8. No secrets in logs or replies | ✅ the recovery key, passphrase and password are never logged; the bootstrap tool prints none of them |
| Extra: refuses to reply in an unencrypted room in E2EE mode | ✅ |
| Extra: ignores invites to other rooms | ✅ |

## Candidates

| | Language | vodozemac | Self cross-signing | Key backup / SSSS | Persistent store | Notes |
|---|---|---|---|---|---|---|
| **mindroom-nio 1.4.4** | Python | ✅ | ✅ headless (`ensure_cross_signing`) | ❌ | SQLite (peewee) | Actively maintained (5 releases in Nov 2026). Needs Python ≥ 3.12 |
| matrix-nio 0.26 | Python | ✅ (new in 0.26) | ❌ | ❌ | SQLite | Without cross-signing, Element (which excludes unverified devices) won't send keys to the bot |
| matrix-bot-sdk 0.8 + crypto-nodejs | Node | ✅ (Rust) | partial | partial | sled/SQLite | Depends on crypto-nodejs `^0.4` (current is 0.7). Its native binary is downloaded from GitHub releases at install time |
| matrix-js-sdk + rust crypto (wasm) | Node | ✅ | ✅ | ✅ | IndexedDB only | No on-disk store under Node, so state would have to be exported and imported every job |
| matrix-rust-sdk (Rust helper binary) | Rust | ✅ | ✅ | ✅ | SQLite | The most complete, but it would add a Rust build stage and a second language to maintain |
| `@beeper/pickle` | Node/WASM | — | — | — | — | Not published on npm |

Only mindroom-nio was run end to end. The others were judged from their
packages and docs; that was enough to rule them out for this phase.

## Design decisions that follow from it

- **Recovery key = the bot's two cross-signing seeds.** mindroom-nio keeps
  the master and self-signing private keys in a sidecar file next to its
  store. `MATRIX_BOT_RECOVERY_KEY` encodes exactly those two seeds, plus a
  checksum (`worker/core/recovery_key.py`). With them, a fresh store can
  sign a new device without a password or any other user-interactive auth.
  It is **not** an Element Security Key.
- **No server-side room-key backup in this phase.** Neither nio has it, and
  it adds little for this bot: it answers new messages, and any message
  sent to a lost device was encrypted for keys that no backup would hold.
  Such messages get an encrypted "please resend" instead.
- **A new device after a lost store.** The homeserver keeps a device's
  public keys and refuses new ones for the same device ID (seen in the
  spike). So a lost store means a password login as a new device, and E2EE
  mode requires `MATRIX_BOT_PASSWORD`.
- **The bot's identity is created on the owner's machine**
  (`python -m tools.e2ee_bootstrap`), never by the worker. A worker that
  finds no identity, or one that doesn't match, can't silently rotate it.
- **Replies go to all of the owner's devices** (`ignore_unverified_devices=True`).
  Only sharing with devices the owner has cross-signed is a follow-up (see
  below).
- **Python 3.13 / Debian trixie.** mindroom-nio needs Python ≥ 3.12; the
  image moves from `node:22-bookworm-slim` (3.11) to `node:22-trixie-slim`.

## Risks and follow-ups

- **mindroom-nio is a young, fast-moving fork.** Pin it exactly and read the
  changelog before bumping. The adapter only uses `AsyncClient`,
  `ensure_cross_signing` and the sidecar format, which keeps a later swap
  (to mainline nio, if it gains cross-signing, or to a Rust helper) small.
- **matrix.org uses MAS.** Uploading cross-signing keys over existing ones
  needs approval in the browser (`org.matrix.cross_signing_reset`) rather
  than a password. The bootstrap tool handles that flow, but it has only
  been tested against Synapse's password flow so far. Verify it on
  matrix.org together.
- **Follow-ups not in this PR:**
  - only share keys with owner devices the owner has cross-signed;
  - delete stale bot devices after a lost store;
  - server-side key backup.
