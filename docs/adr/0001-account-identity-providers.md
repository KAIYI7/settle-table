# ADR 0001: Account sign-in uses Google and email + password on one provider-agnostic core

- **Status:** Accepted, 2026-12-07
- **Deciders:** product owner (sign-in methods), orchestrator (structure and order)
- **Context:** [Account identity roadmap](../plans/ACCOUNT_IDENTITY_AND_MY_MEALS.md) §6 and §15.1 left the production sign-in provider open.

## Decision

1. SettleTable accounts support **Google Sign-In** and **email + password**. Guests can still take part in meals without an account.
2. Both methods attach to one account model through `account_identities(provider, provider_subject)`. Passkeys or magic links can be added later without a schema change.
3. Passwords use `hashlib.scrypt` (N=2^17, r=8, p=1). It is in the standard library, so the app needs no new dependency.
4. Accounts are **not linked automatically by email**. Password emails are unverified until an email provider exists. Auto-linking a Google sign-in to a password account with the same email would let someone pre-register a victim's address and later share their account.
5. Delivery follows the roadmap phases, each as its own HIGH-risk PR: authority foundation, then HTTP and cookies with Google OAuth, then My Meals, then recovery and hardening.

## Consequences

- No email provider is needed now. Until email verification exists, a password account can't reset a forgotten password, and someone who registers an address first holds the password login for it. Google sign-in is unaffected.
- **Update, 2026-12-23:** password reset by email now exists (`.scratch/password-reset/SPEC.md`), off until an email service is configured. Sign-up still does not check that an address belongs to the person, so accounts are still not linked by email.
- Google sign-in needs an OAuth client in Google Cloud Console. The owner creates it before Phase 2 goes live; that is an account action reserved to the owner.
