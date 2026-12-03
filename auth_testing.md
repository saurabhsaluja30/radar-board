# JobRadar auth testing

Existing auth is custom (kept): Bearer token in localStorage `jobradar_token`, sessions in `user_sessions`.

## Endpoints
- POST /api/auth/register-quick {full_name, email, accept_terms, recruitment_comms} -> {token, user}. 400 without accept_terms, 400 duplicate email.
- POST /api/auth/login-code/request {email} -> always generic success; stores sha256 hash of 6-digit code in users.login_code_hash (10 min, 5 attempts).
- POST /api/auth/login-code/verify {email, code} -> {token, user}.
  For tests set a known code directly: users.login_code_hash = sha256("123456").hexdigest(), login_code_expires = future ISO, login_code_attempts = 0.
- POST /api/auth/set-password {new_password} (Bearer) -> only when the account has no password yet.
- POST /api/auth/login {email,password} (unchanged), POST /api/auth/admin/login (unchanged).
- Google (old Emergent Google auth, unchanged flow): POST /api/auth/session {session_id, accept_terms, recruitment_comms}.
  New Google users without accept_terms get {needs_terms, pending_token}; then POST /api/auth/session/complete {pending_token, accept_terms:true}.
  Can't be driven through real Google in tests: insert a pending_signups doc {token_hash: sha256(token), email, name, expires_at: datetime future} and call /session/complete.

## Records
- users: terms_accepted_at, terms_version, privacy_version, recruitment_comms_consent, welcome_sent_at.
- consent_records: type terms_privacy and recruitment_communications.
- email_logs: email_type welcome (one per account), login_code. @example.com addresses are blocked by the email provider (delivery_status failed) — use delivered@resend.dev style addresses only if a real send is needed.
