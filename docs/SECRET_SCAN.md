# Secret audit

Audited public repository: https://github.com/anish03-hub/tomato-live

Public commit: `c1bcefacb8db28eec33477baf53cf76dba90ae41`

## Results

- Fetched all public branches and tags; the remote exposed only `main`. The checkout is not shallow.
- Gitleaks v8.30.1, obtained from its official GitHub release with verified release checksum, scanned all 18 reachable commits (public history plus local development history): **no leaks found**, exit code 0.
- Used default detection rules, without custom exclusions, with output fully redacted.
- Independently checked every blob, commit message, and tag reachable from all refs and local reflogs against the locally configured database URL, database password, and JWT secret: **zero matches**. Examined 69 file blobs and 19 commit objects. Secret values were never included in this report.
- `.env` is ignored by Git.
- `whsec_aiopen_r2_test` is the intentionally public mock webhook secret required by the assignment; CI database credentials and documented test values are not production credentials.

Reproduce the pattern-based history scan:

```sh
gitleaks git . --log-opts=--all --redact=100 --report-format=json --report-path=/tmp/tomato-history-scan.json --no-banner
```

This verifies available repository history at the commit above. Automated scans cannot prove that every conceivable unknown secret is absent, nor inspect unavailable deleted remote refs or external copies. No history rewrite was necessary.
